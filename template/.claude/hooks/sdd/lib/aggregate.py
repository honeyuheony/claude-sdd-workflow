"""판정 산술 (A10-M5/A11/A19) — **순수 함수**. 부작용 0, 외부 의존 0.

이 모듈은 파일도 읽지 않고 프로세스도 띄우지 않으며 `lib.*` 를 import 하지 않는다.

**저지 패널은 이 하네스에 없다.** `a52bfee` 가 걷어냈고, 그 뒤로 `cmd_verify` 는 언제나
`judges=[]` 를 넘겼다 — 조화평균·임계·차원 점수·null/zero 단계는 프로덕션에서 한 번도
평가되지 않는 코드였다. 그 산술과, 그것이 채우던 항상 비어 있는 출력 키들을 걷어냈다.
판정은 **AC 와 배치**가 한다. 그 사실은 `judge_layer: "absent"` 로 리포트에 남는다.

전순서(총 순서, 위에서부터 첫 매치에서 확정):

  1. must-pass AC 실패        → FAIL          (가중 점수와 무관한 방화벽, A10-M5)
  2. must-pass AC 무결론/미검증 → INCONCLUSIVE  (A11 공허한 통과 / A19)
  3. 그 외                    → PASS

AC 가 0 건이면 PASS 가 아니라 INCONCLUSIVE 다 — `0 == 0` 은 공허한 비교다.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
BYPASSED = "BYPASSED"          # A19: 명시적 우회만. 실패의 자동 통과는 금지.

# AC 상태 (lib/plan.py 의 AC 레코드 + 레이어 2 러너가 채운다)
AC_PASS = "PASS"
AC_FAIL = "FAIL"
AC_INCONCLUSIVE = "INCONCLUSIVE"
AC_UNVERIFIED = "UNVERIFIED"

PRECEDENCE = ("must-pass-fail", "must-pass-inconclusive", "ac-only")


# ── 정규화 ──────────────────────────────────────────────────────────────────
def normalize_ac(raw: Any, index: int = 0) -> Dict[str, Any]:
    """알 수 없는 값은 **더 무겁게** 접는다 — 모르는 상태를 PASS 로 읽지 않는다."""
    if not isinstance(raw, dict):
        return {"id": "AC-?%d" % index, "status": AC_INCONCLUSIVE, "must_pass": True,
                "class": None, "reason": "AC 레코드가 객체가 아니다"}
    status = str(raw.get("status") or AC_UNVERIFIED).strip().upper()
    if status not in (AC_PASS, AC_FAIL, AC_INCONCLUSIVE, AC_UNVERIFIED):
        status = AC_INCONCLUSIVE
    return {"id": str(raw.get("id") or "AC-?%d" % index), "status": status,
            "must_pass": bool(raw.get("must_pass", True)),
            "class": raw.get("class"), "reason": raw.get("reason") or ""}


# ── 집계 본체 ───────────────────────────────────────────────────────────────
def compute_verdict(acs: Any) -> Dict[str, Any]:
    """전순서 집계. 입력을 변형하지 않고 새 dict 를 돌려준다."""
    norm_acs = [normalize_ac(a, i) for i, a in enumerate(acs or [])]
    result = {"verdict": INCONCLUSIVE, "reason": "", "step": PRECEDENCE[0],
              "acs": norm_acs, "judge_layer": "absent",
              "must_pass_failures": [a["id"] for a in norm_acs
                                     if a["must_pass"] and a["status"] == AC_FAIL],
              "must_pass_unresolved": [a["id"] for a in norm_acs if a["must_pass"]
                                       and a["status"] in (AC_INCONCLUSIVE, AC_UNVERIFIED)]}

    def decide(verdict: str, step: str, reason: str) -> Dict[str, Any]:
        result.update({"verdict": verdict, "step": step, "reason": reason})
        return result

    # 1. must-pass AC 실패 → FAIL
    if result["must_pass_failures"]:
        return decide(FAIL, "must-pass-fail",
                      "must-pass AC 실패: %s" % ", ".join(result["must_pass_failures"]))

    # 2. must-pass AC 무결론 → INCONCLUSIVE. PASS 와 등가가 아니다 (A11/A19).
    if not norm_acs:
        return decide(INCONCLUSIVE, "must-pass-inconclusive",
                      "AC 가 0 건이다 — 0 == 0 은 공허한 비교다")
    if result["must_pass_unresolved"]:
        return decide(INCONCLUSIVE, "must-pass-inconclusive",
                      "must-pass AC 가 무결론이다: %s"
                      % ", ".join(result["must_pass_unresolved"]))

    # 3. must-pass 가 전부 해결됐고 실패가 없다 → PASS.
    # **무엇으로 판정했는지**를 reason 에 남긴다 — 이 문장이 PR 본문의 승인 고지로 그대로 간다.
    return decide(PASS, "ac-only",
                  "저지 패널 없이 AC %d건과 배치로만 판정했다 (must-pass 전부 통과)"
                  % len(norm_acs))


def summarize(verdict: Dict[str, Any]) -> str:
    """한 줄 요약(사람용). 판정 그 자체는 아니다."""
    return "%s — %s" % (verdict.get("verdict"), verdict.get("reason"))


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
