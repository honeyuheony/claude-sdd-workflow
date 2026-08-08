"""판정 산술 (A7/A8/A9/A19) — **순수 함수**. 부작용 0, 외부 의존 0.

이 모듈은 파일도 읽지 않고 프로세스도 띄우지 않으며 `lib.*` 를 import 하지 않는다.
LLM 메타 저지는 없다. 5번째 저지가 이견을 매끄럽게 만들면 이견의 정보가 사라진다.

전순서(총 순서, 위에서부터 첫 매치에서 확정):

  1. null judge                → INCONCLUSIVE   "3/4 는 약한 판정이 아니라 판정 없음이다"
  2. zero score                → FAIL
  3. must-pass AC 실패          → FAIL
  4. critical(blocking) finding → FAIL
  5. must-pass AC 무결론/미검증  → INCONCLUSIVE   (A11 공허한 통과 / A19)
  6. 그 외                      → **조화평균** vs 임계

산술평균이 아니라 조화평균인 이유: 한 차원이 약하면 판정 전체가 끌려 내려가야 한다.
산술평균은 강한 차원이 약한 차원을 가린다.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
BYPASSED = "BYPASSED"          # A19: 명시적 우회만. 실패의 자동 통과는 금지.
VERDICTS = (PASS, FAIL, INCONCLUSIVE, BYPASSED)

DEFAULT_THRESHOLD = 0.75       # 루브릭 앵커 0.25/0.50/0.75/1.00 의 세 번째
CRITICAL = "critical"
BLOCKING = "blocking"
OPTIONAL = "optional"
SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}

# AC 상태 (lib/plan.py 의 AC 레코드 + 레이어 2 러너가 채운다)
AC_PASS = "PASS"
AC_FAIL = "FAIL"
AC_INCONCLUSIVE = "INCONCLUSIVE"
AC_UNVERIFIED = "UNVERIFIED"

PRECEDENCE = ("null-judge", "zero-score", "must-pass-fail", "critical-finding",
              "must-pass-inconclusive", "harmonic-mean")


# ── 정규화 ──────────────────────────────────────────────────────────────────
def _num(value: Any) -> Optional[float]:
    """숫자만 점수로 받는다. bool/문자열/None 은 전부 '판정 없음'이다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def normalize_judge(raw: Any, index: int = 0) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {"dimension": "judge-%d" % index, "score": None,
                "findings": [], "null_reason": "저지 응답이 객체가 아니다"}
    score = _num(raw.get("score"))
    reason = None
    if raw.get("error"):
        score, reason = None, str(raw.get("error"))
    elif score is None:
        reason = "score 가 숫자가 아니다 (null 판정)"
    elif not (0.0 <= score <= 1.0):
        score, reason = None, "score 가 0..1 범위 밖이다: %r" % raw.get("score")
    findings = raw.get("findings")
    return {"dimension": str(raw.get("dimension") or "judge-%d" % index),
            "score": score,
            "findings": normalize_findings(findings if isinstance(findings, list) else []),
            "null_reason": reason}


def normalize_findings(raw: Iterable[Any]) -> List[Dict[str, Any]]:
    """정규화는 멱등이다. 알 수 없는 값은 **더 무겁게** 접는다(침묵 강등 금지)."""
    out: List[Dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            out.append({"summary": str(item)[:400], "severity": CRITICAL,
                        "confidence": 1.0, "class": BLOCKING, "file": None, "line": None,
                        "dimension": None, "malformed": True})
            continue
        klass = str(item.get("class") or "").strip().lower()
        severity = str(item.get("severity") or "").strip().lower()
        bad = klass not in (BLOCKING, OPTIONAL) or severity not in SEVERITY_RANK
        if klass not in (BLOCKING, OPTIONAL):
            klass = BLOCKING       # A9: 알 수 없는 분류는 blocking
        if severity not in SEVERITY_RANK:
            severity = CRITICAL    # 심각도를 모르면 최악으로 본다 (fail-closed)
        confidence = _num(item.get("confidence"))
        out.append({"summary": str(item.get("summary") or "")[:400],
                    "severity": severity, "confidence": 1.0 if confidence is None else confidence,
                    "class": klass, "file": item.get("file"), "line": item.get("line"),
                    "dimension": item.get("dimension"),
                    "malformed": bool(item.get("malformed") or bad)})
    return out


def normalize_ac(raw: Any, index: int = 0) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {"id": "AC-?%d" % index, "status": AC_INCONCLUSIVE, "must_pass": True,
                "class": None, "reason": "AC 레코드가 객체가 아니다"}
    status = str(raw.get("status") or AC_UNVERIFIED).strip().upper()
    if status not in (AC_PASS, AC_FAIL, AC_INCONCLUSIVE, AC_UNVERIFIED):
        status = AC_INCONCLUSIVE
    return {"id": str(raw.get("id") or "AC-?%d" % index), "status": status,
            "must_pass": bool(raw.get("must_pass", True)),
            "class": raw.get("class"), "reason": raw.get("reason") or ""}


# ── A9: find-wide / filter-narrow ───────────────────────────────────────────
def filter_findings(findings: Iterable[Any]) -> Dict[str, List[Dict[str, Any]]]:
    """소비 단계 브레이크. optional 만 있는 목록은 PASS 를 뒤집지 못한다.

    발견 단계에서는 전부 보고한다(걸러질 지적을 내는 편이 버그를 조용히 버리는 것보다 낫다).
    """
    normalized = normalize_findings(findings)
    blocking = [f for f in normalized if f["class"] == BLOCKING]
    optional = [f for f in normalized if f["class"] == OPTIONAL]
    return {"blocking": blocking, "optional": optional,
            "critical": [f for f in blocking if f["severity"] == CRITICAL],
            "all": normalized}


def harmonic_mean(scores: Sequence[float]) -> Optional[float]:
    values = [float(s) for s in scores]
    if not values or any(v <= 0.0 for v in values):
        return None
    return len(values) / sum(1.0 / v for v in values)


def _conflicts(judges: Sequence[Dict[str, Any]]) -> List[str]:
    """같은 차원을 본 **두 저지**가 서로 다른 최고 severity 를 보고했는가 (A8)."""
    seen: Dict[str, List[int]] = {}
    for judge in judges:
        worst = max([SEVERITY_RANK.get(f["severity"], 0) for f in judge["findings"]] or [0])
        seen.setdefault(judge["dimension"], []).append(worst)
    return sorted(dim for dim, ranks in seen.items()
                  if len(ranks) > 1 and len(set(ranks)) > 1)


# ── 집계 본체 ───────────────────────────────────────────────────────────────
def compute_verdict(judges: Any, acs: Any, opts: Optional[dict] = None) -> Dict[str, Any]:
    """전순서 집계. 입력을 변형하지 않고 새 dict 를 돌려준다."""
    options = dict(opts or {})
    threshold = _num(options.get("threshold"))
    threshold = DEFAULT_THRESHOLD if threshold is None else threshold
    required = [str(d) for d in (options.get("required_dimensions") or [])]

    norm_judges = [normalize_judge(j, i) for i, j in enumerate(judges or [])]
    norm_acs = [normalize_ac(a, i) for i, a in enumerate(acs or [])]
    all_findings: List[Dict[str, Any]] = []
    for judge in norm_judges:
        for finding in judge["findings"]:
            item = dict(finding)
            item["dimension"] = judge["dimension"]
            all_findings.append(item)
    buckets = filter_findings(all_findings)
    dimensions = {j["dimension"]: j["score"] for j in norm_judges}
    result = {"verdict": INCONCLUSIVE, "reason": "", "step": PRECEDENCE[0],
              "score": None, "threshold": threshold, "dimensions": dimensions,
              "judges": norm_judges, "acs": norm_acs,
              "blocking_findings": buckets["blocking"],
              "optional_findings": buckets["optional"],
              "critical_findings": buckets["critical"],
              "must_pass_failures": [a["id"] for a in norm_acs
                                     if a["must_pass"] and a["status"] == AC_FAIL],
              "must_pass_unresolved": [a["id"] for a in norm_acs if a["must_pass"]
                                       and a["status"] in (AC_INCONCLUSIVE, AC_UNVERIFIED)],
              "conflicts": _conflicts(norm_judges), "binding": False}

    def decide(verdict: str, step: str, reason: str) -> Dict[str, Any]:
        result.update({"verdict": verdict, "step": step, "reason": reason})
        result["binding"] = is_binding(result)
        return result

    # ── 저지 레이어의 부재는 두 가지다. 섞으면 하네스가 영원히 close 할 수 없다. ──
    #
    #   (a) 레이어가 **존재하는데** 판정이 0건이다 → 저지가 죽었거나 스키마가 깨졌다.
    #       그것은 판정 없음이고 INCONCLUSIVE 다. 아래 1번이 그 경우다.
    #   (b) 레이어가 **구조적으로 없다**(`judges_expected: False`) → 이 하네스에는 저지
    #       팬아웃이 없다. 그때는 저지 유래 단계(1·2·4·6)를 건너뛰고 AC 와 배치로만 판정한다.
    #
    # (b) 를 (a) 로 취급하면 전순서 1번에서 무조건 INCONCLUSIVE 가 되고, INCONCLUSIVE 는
    # PASS 가 아니므로 `/sdd:close` 가 언제나 거부한다 — 실측으로 확인한 상태다.
    # 대신 **저지가 없었다는 사실을 판정에 박아** PR 본문이 그것을 싣게 한다.
    expected = options.get("judges_expected", True)
    result["judge_layer"] = "present" if expected else "absent"

    # 1. null judge → INCONCLUSIVE. 3/4 는 약한 판정이 아니라 판정 없음이다.
    if expected and not norm_judges:
        return decide(INCONCLUSIVE, "null-judge", "저지 판정이 0건이다 — 판정 없음")
    nulls = [j for j in norm_judges if j["score"] is None]
    if nulls:
        return decide(INCONCLUSIVE, "null-judge",
                      "판정하지 못한 차원이 있다: %s"
                      % ", ".join("%s(%s)" % (j["dimension"], j["null_reason"] or "null")
                                  for j in nulls))
    missing = [d for d in required if d not in dimensions]
    if missing:
        return decide(INCONCLUSIVE, "null-judge",
                      "요구된 차원이 회신되지 않았다: %s" % ", ".join(missing))

    # 2. zero score → FAIL
    zeros = [j["dimension"] for j in norm_judges if j["score"] == 0.0]
    if zeros:
        return decide(FAIL, "zero-score", "0 점 차원: %s" % ", ".join(zeros))

    # 3. must-pass AC 실패 → FAIL (가중 점수와 무관한 방화벽, A10-M5)
    if result["must_pass_failures"]:
        return decide(FAIL, "must-pass-fail",
                      "must-pass AC 실패: %s" % ", ".join(result["must_pass_failures"]))

    # 4. critical(blocking) finding → FAIL. optional 은 여기 도달하지 못한다 (A9).
    if buckets["critical"]:
        return decide(FAIL, "critical-finding",
                      "critical 지적 %d 건: %s" % (len(buckets["critical"]),
                                                 buckets["critical"][0]["summary"][:120]))

    # 5. must-pass AC 무결론 → INCONCLUSIVE. PASS 와 등가가 아니다 (A11/A19).
    if not norm_acs:
        return decide(INCONCLUSIVE, "must-pass-inconclusive",
                      "AC 가 0 건이다 — 0 == 0 은 공허한 비교다")
    if result["must_pass_unresolved"]:
        return decide(INCONCLUSIVE, "must-pass-inconclusive",
                      "must-pass AC 가 무결론이다: %s"
                      % ", ".join(result["must_pass_unresolved"]))

    # 6. 조화평균 vs 임계 — 저지 레이어가 있을 때만 의미가 있다.
    if not expected:
        # 여기까지 왔다는 것은 must-pass AC 가 전부 해결됐고 실패도 critical 지적도 없다는 뜻이다.
        # 저지 점수가 없으므로 조화평균을 계산할 대상이 없다. PASS 로 결론하되 **무엇으로
        # 판정했는지**를 reason 에 남긴다 — 이 문장이 PR 본문의 승인 고지로 그대로 간다.
        return decide(PASS, "ac-only",
                      "저지 패널 없이 AC %d건과 배치로만 판정했다 (must-pass 전부 통과)"
                      % len(norm_acs))

    mean = harmonic_mean([j["score"] for j in norm_judges])  # type: ignore[misc]
    result["score"] = None if mean is None else round(mean, 6)
    if mean is None:
        return decide(INCONCLUSIVE, "harmonic-mean", "조화평균을 계산할 수 없다")
    if mean >= threshold:
        return decide(PASS, "harmonic-mean",
                      "조화평균 %.4f ≥ 임계 %.4f" % (mean, threshold))
    return decide(FAIL, "harmonic-mean", "조화평균 %.4f < 임계 %.4f" % (mean, threshold))


# ── 자문 패널 (FO-2 계획 크리틱) ────────────────────────────────────────────
PANEL_PROCEED = "proceed"
PANEL_REVISE = "revise"
PANEL_INCONCLUSIVE = "inconclusive"


def suggestion_order(finding: Dict[str, Any]) -> Tuple[Any, ...]:
    """제안 정렬의 전순서. 같은 입력이 언제나 같은 순서를 낸다 (동점도 결정적)."""
    return (-SEVERITY_RANK.get(str(finding.get("severity") or ""), 0),
            0 if finding.get("class") == BLOCKING else 1,
            str(finding.get("dimension") or ""), str(finding.get("summary") or ""),
            str(finding.get("file") or ""), int(finding.get("line") or 0))


def compute_panel(critics: Any, opts: Optional[dict] = None) -> Dict[str, Any]:
    """계획 크리틱 패널의 결정적 집계. **판정이 아니라 제안**이다.

    `compute_verdict` 와 두 가지가 다르다: AC 를 보지 않고(계획 단계에는 실행 증거가 아직
    없다), 결과가 게이트가 아니다. 정규화·필터·조화평균은 같은 함수를 쓴다 — 산술이 둘로
    갈라지면 그 순간 계약도 둘이 된다. `applied: False` 는 계약이다: 이 결과는 자동 적용되지
    않으며 사용자에게 **기계 제안**으로만 제시된다.
    """
    options = dict(opts or {})
    threshold = _num(options.get("threshold"))
    threshold = DEFAULT_THRESHOLD if threshold is None else threshold
    norm = [normalize_judge(c, i) for i, c in enumerate(critics or [])]
    findings: List[Dict[str, Any]] = []
    for critic in norm:
        for finding in critic["findings"]:
            item = dict(finding)
            item["dimension"] = critic["dimension"]
            findings.append(item)
    buckets = filter_findings(findings)
    nulls = [{"dimension": c["dimension"], "reason": c["null_reason"] or "판정 없음"}
             for c in norm if c["score"] is None]
    scored = [c["score"] for c in norm if c["score"] is not None]
    mean = harmonic_mean(scored) if scored else None      # type: ignore[arg-type]
    if buckets["blocking"]:
        recommendation, reason = PANEL_REVISE, (
            "blocking 지적 %d건 — 사람에게 제출하기 전에 반영 대상이다" % len(buckets["blocking"]))
    elif not norm or nulls or mean is None:
        recommendation, reason = PANEL_INCONCLUSIVE, (
            "판정하지 못한 차원이 있다: %s" % ", ".join(n["dimension"] for n in nulls)
            if nulls else "크리틱 결과가 0건이다 — 판정 없음")
    elif mean < threshold:
        recommendation, reason = PANEL_REVISE, (
            "조화평균 %.4f < 임계 %.4f" % (mean, threshold))
    else:
        recommendation, reason = PANEL_PROCEED, (
            "조화평균 %.4f ≥ 임계 %.4f, blocking 지적 없음" % (mean, threshold))
    return {"recommendation": recommendation, "reason": reason, "applied": False,
            "score": None if mean is None else round(mean, 6), "threshold": threshold,
            "dimensions": {c["dimension"]: c["score"] for c in norm},
            "critics": norm, "nulls": nulls, "conflicts": _conflicts(norm),
            "blocking_findings": buckets["blocking"],
            "optional_findings": buckets["optional"],
            "critical_findings": buckets["critical"],
            "suggestions": sorted(buckets["all"], key=suggestion_order)}


def is_binding(verdict: Any) -> bool:
    """A8: 값싼 판정이 구속력을 갖는 조건. 상위 판정이 함의하는 조건도 **방어적으로 재검사**한다.

    LLM 이 만든 payload 가 망가져서 상위 판정이 잘못 나와도 이 함수는 독립적으로 거른다.
    """
    if not isinstance(verdict, dict):
        return False
    if verdict.get("verdict") != PASS:
        return False
    judges = verdict.get("judges") or []
    if not isinstance(judges, list) or not judges:
        return False
    for judge in judges:
        if not isinstance(judge, dict):
            return False
        score = _num(judge.get("score"))
        if score is None or score == 0.0:      # null / zero 재검사
            return False
        for finding in judge.get("findings") or []:
            if not isinstance(finding, dict):
                return False
            if str(finding.get("severity") or "").lower() == CRITICAL \
                    and str(finding.get("class") or BLOCKING).lower() != OPTIONAL:
                return False
    for ac in verdict.get("acs") or []:
        if not isinstance(ac, dict):
            return False
        if ac.get("must_pass", True) and str(ac.get("status") or "").upper() != AC_PASS:
            return False
    if verdict.get("conflicts"):               # 같은 차원에 상충 severity → 비구속
        return False
    return True


def summarize(verdict: Dict[str, Any]) -> str:
    """한 줄 요약(사람용). 판정 그 자체는 아니다."""
    score = verdict.get("score")
    return "%s — %s%s" % (verdict.get("verdict"), verdict.get("reason"),
                          "" if score is None else " (조화평균 %.4f)" % score)


def gate_allows_close(verdict: Any) -> Tuple[bool, str]:
    """`/sdd:close` 게이트. INCONCLUSIVE 는 PASS 와 등가가 아니다."""
    if not isinstance(verdict, dict):
        return False, "판정 레코드가 없다"
    value = verdict.get("verdict")
    if value == PASS:
        return True, "PASS"
    if value == BYPASSED:
        return False, "BYPASSED 는 통과가 아니다 — 사용자 명시 우회 기록이 필요하다"
    return False, "%s 는 PASS 가 아니다: %s" % (value, verdict.get("reason") or "")
