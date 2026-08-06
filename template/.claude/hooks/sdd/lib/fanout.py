"""읽기전용 L0 팬아웃 — FO-1 리서치 렌즈 / FO-2 계획 크리틱 / FO-5 문서 드래프터.

세 팬아웃의 공통 성질은 **쓸 수 없다**는 것이다. 자식은 전부 `lease=None` 으로 띄운다.
`spawn.build_env` 는 falsy `SDD_*` 를 환경에서 **제거**하므로 자식에는 `SDD_LEASE` 가
아예 존재하지 않고, write-guard 는 리스 없는 쓰기를 기계적으로 거부한다. 격리는 지시가
아니라 능력 제거다 (A10/A12). 반환 계약도 마찬가지로 지시가 아니라 `--json-schema` 다 —
`Task` 도구에는 스키마 인자가 없어서 이 경로가 존재한다.

집계 산술은 여기서 하지 않는다. `lib/aggregate.py` 의 순수 함수가 한다 (A7/A8/A9).
실패는 조용히 사라지지 않는다: 죽은 렌즈·크리틱·드래프터는 **이름과 함께** 보고되고,
정책 임계(렌즈 2개 이상 사망)를 넘으면 `insufficient_coverage` 강등이 된다 (D-04).
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from lib import io, prompts, spawn

DEFAULT_L0_MAX = 5
TIMEOUT_S = 900.0

OK = "ok"
INSUFFICIENT = "insufficient_coverage"
DEAD_LENS_LIMIT = 2          # 죽은 렌즈가 이 수 이상이면 커버리지가 없다고 본다

#: FO-1 기본 렌즈. 서로 겹치지 않게 초점을 고정한다 (겹치면 같은 답을 N번 산다).
LENS_FOCUS: Dict[str, str] = {
    "existing": "같은 문제를 이미 푸는 코드와 중복 구현",
    "contracts": "건드릴 모듈의 공개 계약과 그 호출자",
    "tests": "재사용 가능한 픽스처·테스트 자산과 docker 의존 여부",
    "history": "과거 실패 패턴과 세션 기록에 남은 함정",
    "constraints": "외부 API·마이그레이션·설정·보안 제약",
}
DEFAULT_LENSES: Tuple[str, ...] = ("existing", "contracts", "tests", "history", "constraints")

#: FO-2 기본 차원. 저지(검증)와 달리 계획 자체를 본다.
DEFAULT_CRITIC_DIMS: Tuple[str, ...] = ("completeness", "feasibility", "risk")

#: FO-5 드래프터. `target` 은 PROJECT 상대이며 `${feature}` 만 치환된다.
DRAFT_KINDS: Tuple[Dict[str, str], ...] = (
    {"kind": "changelog", "target": "CHANGELOG.md"},
    {"kind": "session-log", "target": "specs/${feature}/session-log.md"},
    {"kind": "docs-delta", "target": "specs/${feature}/docs-delta.md"},
    {"kind": "memory", "target": "specs/_memory/${feature}.md"},
    {"kind": "checkboxes", "target": "specs/${feature}/plan.md"},
)
#: 어플라이어가 **스스로** 쓰는 종류. 나머지는 사람 결정이 필요해 `pending` 으로 넘긴다:
#: `memory` 는 등재 승인이, `checkboxes` 는 기존 본문 치환이 필요하다(추가로는 못 고친다).
AUTO_APPLY_KINDS: Tuple[str, ...] = ("changelog", "session-log", "docs-delta")

DRAFT_SEPARATOR = "\n"
#: 어플라이어가 쓰지 않는 구역. `.sdd/**` 는 러너 소유, `.claude/**` 는 하네스 소유다.
FORBIDDEN_TOP = ("..", ".sdd", ".git", ".claude")
FORBIDDEN_SPEC_SUB = ("review", "verify")


class FanoutError(ValueError):
    """호출자 버그. 렌즈 0개처럼 팬아웃 자체가 성립하지 않는 입력이다."""


# ── 공통 ────────────────────────────────────────────────────────────────────
def l0_ceiling(config: Optional[dict] = None, want: Optional[int] = None) -> int:
    """L0 동시 상한은 `config.concurrency.l0_max` 다 (구현자 상한과 별개다)."""
    conc = ((config or {}).get("concurrency") or {})
    raw = conc.get("l0_max")
    try:
        # `or DEFAULT` 로 쓰면 명시된 `l0_max: 0` 이 조용히 기본값 5로 되살아난다.
        cap = DEFAULT_L0_MAX if raw is None else int(raw)
    except (TypeError, ValueError):
        cap = DEFAULT_L0_MAX
    cap = max(1, cap)
    return cap if want is None else max(1, min(cap, int(want)))


def _spec(agent_type: str, prompt: str, schema: Any, *, where: str,
          run_id: Optional[str], model: Optional[str], effort: Optional[str],
          timeout_s: float) -> Dict[str, Any]:
    """L0 자식 1개의 스폰 스펙. `lease` 는 언제나 None 이다 — 이 팬아웃은 쓰지 않는다."""
    return {"type": agent_type, "cwd": where, "lease": None, "prompt": prompt,
            "schema": schema, "model": model, "effort": effort,
            "project_root": where, "run_id": run_id, "timeout_s": timeout_s}


def _round(jobs: Sequence[Tuple[str, Dict[str, Any]]], *, ceiling: int,
           spawn_fn: Optional[Callable[..., List[Any]]],
           ledger: Optional[Any] = None) -> List[Tuple[str, Any]]:
    """한 라운드를 띄우고 **선언 순서**로 (이름, Proc) 을 돌려준다.

    `spawn.parallel` 은 **완료 순서**로 돌려주므로 위치로 짝지으면 이름과 결과가 뒤바뀐다.
    반드시 key 로 맞춘다 (verify.judge_panel 과 같은 이유다).

    `ledger` 를 주면 L0 자식도 달러 회계에 들어간다 — 예약 → 정산, 회신되지 않은 자식의
    예약은 되돌린다(유령 예약 금지). 프로토콜은 `verify.judge_panel` 과 동일하다.
    """
    specs = []
    for _name, spec in jobs:
        if ledger is not None:
            spec["max_budget_usd"] = ledger.reserve(str(spec["key"]))
        specs.append(spec)
    procs = (spawn_fn or spawn.parallel)(specs, ceiling)
    if ledger is not None:
        settled = set()
        for proc in procs:
            key = getattr(proc, "key", None)
            if key is None:
                continue
            settled.add(key)
            ledger.settle(key, getattr(proc, "cost_usd", None),
                          kind=str(getattr(proc, "kind", "?")),
                          exhausted=bool((getattr(proc, "meta", None) or {})
                                         .get("budget_exhausted")))
        for spec in specs:
            if spec["key"] not in settled:
                ledger.release(spec["key"])
    by_key = {getattr(proc, "key", None): proc for proc in procs}
    return [(name, by_key.get(spec.get("key"))) for name, spec in jobs]


def _budget_stop(ledger: Optional[Any], what: str) -> Optional[str]:
    """상한이 소진됐으면 **띄우지 않는다**. 돈이 없다는 이유로 통과시키지도 않는다."""
    if ledger is not None and ledger.exhausted():
        return "런 비용 상한 도달 — %s 를 띄우지 않았다 (%s)" % (what, ledger.message())
    return None


def _payload(proc: Any, key: str, schema_name: str) -> Tuple[Optional[Dict[str, Any]],
                                                             Optional[str]]:
    """자식 1개의 결과를 꺼낸다. 실패는 예외가 아니라 **사유 문자열**이다 (A14/A19)."""
    if proc is None:
        return None, "%s 의 결과가 회신되지 않았다" % key
    if getattr(proc, "failed", True):
        return None, "자식 실패(%s): %s" % (getattr(proc, "kind", "?"),
                                         getattr(proc, "summary", ""))
    result = getattr(proc, "result", None)
    if not isinstance(result, dict):
        return None, "응답이 %s 객체가 아니다 (%s)" % (schema_name, key)
    return result, None


def _degradation(kind: str, message: str, **detail: Any) -> Dict[str, Any]:
    return {"kind": kind, "message": message, "detail": detail}


# ── FO-1: 리서치 렌즈 ───────────────────────────────────────────────────────
def lens_spec(item: Any, *, question: str = "",
              scope: Sequence[str] = ()) -> Dict[str, Any]:
    """문자열 또는 dict 를 렌즈 스펙으로 정규화한다."""
    data = {"name": str(item)} if not isinstance(item, dict) else dict(item)
    name = str(data.get("name") or "").strip()
    if not name:
        raise FanoutError("렌즈 이름이 비어 있다")
    return {"name": name,
            "focus": str(data.get("focus") or LENS_FOCUS.get(name, "")),
            "question": str(data.get("question") or question),
            "scope": list(data.get("scope") or scope)}


def research(lenses: Sequence[Any], *, root: str, question: str = "",
             scope: Sequence[str] = (), run_id: Optional[str] = None,
             config: Optional[dict] = None, model: Optional[str] = None,
             effort: Optional[str] = None, timeout_s: float = TIMEOUT_S,
             retries: int = 1, ceiling: Optional[int] = None, ledger: Optional[Any] = None,
             spawn_fn: Optional[Callable[..., List[Any]]] = None) -> Dict[str, Any]:
    """N개 렌즈를 병렬로 띄운다. 죽은 렌즈는 **이름을 대며** 보고되고 1회 재시도된다.

    - 실패 1개 → 이름을 대고 진행한다 (`lens-failed` 강등).
    - 실패 2개 이상 → `insufficient_coverage`. 커버리지 없는 계획을 밀어붙이지 않는다.
    - `findings` 가 빈 렌즈는 **실패가 아니다**(`"NONE found"` 는 1급 유효 답). 다만
      커버리지 회계에 보이도록 이름을 `empty[]` 에 남긴다.
    """
    where = os.path.abspath(root)
    order: List[str] = []
    specs: Dict[str, Dict[str, Any]] = {}
    for item in lenses or ():
        spec = lens_spec(item, question=question, scope=scope)
        if spec["name"] in specs:
            continue                      # 같은 렌즈를 두 번 사지 않는다
        order.append(spec["name"])
        specs[spec["name"]] = spec
    if not order:
        raise FanoutError("렌즈가 0개다 — 팬아웃할 것이 없다")

    limit = l0_ceiling(config, len(order)) if ceiling is None else max(1, int(ceiling))
    results: Dict[str, Dict[str, Any]] = {}
    attempts: Dict[str, int] = {name: 0 for name in order}
    retried: List[str] = []
    pending = list(order)
    for round_index in range(max(1, 1 + int(retries))):
        if not pending:
            break
        if round_index:
            retried.extend(pending)
        jobs: List[Tuple[str, Dict[str, Any]]] = []
        for name in pending:
            spec = specs[name]
            prompt = prompts.lens(name, focus=spec["focus"], question=spec["question"],
                                  scope=spec["scope"], project_root=where)
            job = _spec("researcher", prompt, prompts.SCHEMAS.LENS_RESULT, where=where,
                        run_id=run_id, model=model, effort=effort, timeout_s=timeout_s)
            job["key"] = "lens-%s%s" % (name, "-retry%d" % round_index if round_index else "")
            jobs.append((name, job))
        stop = _budget_stop(ledger, "리서치 렌즈")
        if stop:      # 띄우지 않았으므로 attempts 를 올리지 않는다 (없던 시도를 세지 않는다)
            for name in pending:
                results[name] = dict(_lens_record(name, None, attempts[name]), error=stop)
            pending = []
            break
        nxt: List[str] = []
        for name, proc in _round(jobs, ceiling=limit, spawn_fn=spawn_fn, ledger=ledger):
            attempts[name] += 1
            results[name] = _lens_record(name, proc, attempts[name])
            if not results[name]["ok"]:
                nxt.append(name)
        pending = nxt

    ordered = [results[name] for name in order]
    failed = [r["lens"] for r in ordered if not r["ok"]]
    empty = [r["lens"] for r in ordered if r["ok"] and not r["findings"]]
    status = INSUFFICIENT if len(failed) >= DEAD_LENS_LIMIT else OK
    degradations = [_degradation("lens-failed",
                                 "렌즈 %s 가 %d회 시도 후에도 결과를 내지 못했다: %s"
                                 % (r["lens"], r["attempts"], r["error"]),
                                 lens=r["lens"], attempts=r["attempts"])
                    for r in ordered if not r["ok"]]
    if status == INSUFFICIENT:
        degradations.append(_degradation(
            INSUFFICIENT,
            "렌즈 %d개가 죽어 리서치 커버리지가 성립하지 않는다: %s — 계속할지 사용자에게 묻는다"
            % (len(failed), ", ".join(failed)), failed=failed, total=len(order)))
    return {"status": status, "lenses": list(order), "results": ordered,
            "failed": failed, "empty": empty, "retried": sorted(set(retried)),
            "ceiling": limit, "report": research_report(ordered, failed, empty, status),
            "degradations": degradations}


def _lens_record(name: str, proc: Any, attempts: int) -> Dict[str, Any]:
    payload, error = _payload(proc, "lens-%s" % name, "LENS_RESULT")
    record = {"lens": name, "ok": False, "attempts": attempts, "findings": [],
              "confidence_and_gaps": "", "sources": [], "error": error}
    if error:
        return record
    findings = (payload or {}).get("findings")
    gaps = (payload or {}).get("confidence_and_gaps")
    if not isinstance(findings, list):
        record["error"] = "LENS_RESULT.findings 가 배열이 아니다 (스키마 위반)"
        return record
    if not isinstance(gaps, str) or not gaps.strip():
        record["error"] = "LENS_RESULT.confidence_and_gaps 가 비었다 (스키마 위반)"
        return record
    sources = (payload or {}).get("sources")
    record.update(ok=True, error=None, findings=findings, confidence_and_gaps=gaps,
                  sources=list(sources) if isinstance(sources, list) else [])
    return record


def research_report(results: Sequence[Dict[str, Any]], failed: Sequence[str],
                    empty: Sequence[str], status: str) -> str:
    """사람이 읽는 커버리지 회계. 죽은 렌즈와 빈 렌즈는 **반드시 이름이 나온다**."""
    lines = ["렌즈 %d개 중 성공 %d / 실패 %d / 빈 결과 %d"
             % (len(results), len(results) - len(failed), len(failed), len(empty))]
    for record in results:
        if record["ok"]:
            lines.append("  [ok]   %-12s findings %d, sources %d%s"
                         % (record["lens"], len(record["findings"]), len(record["sources"]),
                            "  (빈 결과 — NONE found 는 유효한 답이다)"
                            if not record["findings"] else ""))
        else:
            lines.append("  [죽음] %-12s %d회 시도: %s"
                         % (record["lens"], record["attempts"], record["error"]))
    if status == INSUFFICIENT:
        lines.append("  → %s: 실패 렌즈 %s. 계속할지 사용자에게 묻는다."
                     % (INSUFFICIENT, ", ".join(failed)))
    elif failed:
        lines.append("  → 실패 렌즈 %s 는 공백으로 남는다. 추측으로 메우지 않는다."
                     % ", ".join(failed))
    return "\n".join(lines)


# ── FO-2: 계획 크리틱 패널 ──────────────────────────────────────────────────
def critic_panel(dims: Sequence[str], paths: Sequence[str], *, root: str,
                 run_id: Optional[str] = None, config: Optional[dict] = None,
                 model: Optional[str] = None, effort: Optional[str] = None,
                 timeout_s: float = TIMEOUT_S, ceiling: Optional[int] = None,
                 ledger: Optional[Any] = None,
                 spawn_fn: Optional[Callable[..., List[Any]]] = None) -> List[Dict[str, Any]]:
    """차원마다 크리틱 1인. **작성자 서술을 받는 인자가 없다** — 격리는 능력 제거다.

    자식이 죽거나 스키마를 어기면 `score: None` 인 null 크리틱이 되고, `aggregate` 의
    전순서가 그것을 "판정 없음" 으로 접는다. 도구 실패는 절대 승인이 되지 않는다 (A19).
    """
    where = os.path.abspath(root)
    # 중복 차원은 `spawn.parallel` 의 key 를 충돌시킨다(`critic-<dim>`) — 첫 자식이 고아가 되고
    # 로그가 서로 덮어써진다. 순서를 지키며 유일화한다.
    names: List[str] = []
    for dim in dims:
        name = str(dim)
        if name.strip() and name not in names:
            names.append(name)
    if not names:
        raise FanoutError("차원이 0개다 — 팬아웃할 것이 없다")
    stop = _budget_stop(ledger, "크리틱")
    if stop:
        return [{"dimension": dim, "score": None, "findings": [], "error": stop}
                for dim in names]
    limit = l0_ceiling(config, len(names)) if ceiling is None else max(1, int(ceiling))
    jobs: List[Tuple[str, Dict[str, Any]]] = []
    for dim in names:
        job = _spec("critic", prompts.critic(dim, paths, project_root=where),
                    prompts.SCHEMAS.CRITIC_RESULT, where=where, run_id=run_id,
                    model=model, effort=effort, timeout_s=timeout_s)
        job["key"] = "critic-%s" % dim
        jobs.append((dim, job))
    out: List[Dict[str, Any]] = []
    for dim, proc in _round(jobs, ceiling=limit, spawn_fn=spawn_fn, ledger=ledger):
        payload, error = _payload(proc, "critic-%s" % dim, "CRITIC_RESULT")
        if error:
            out.append({"dimension": dim, "score": None, "findings": [], "error": error})
            continue
        item = dict(payload or {})
        item["dimension"] = dim          # 자식이 뭐라 적었든 팬아웃한 차원이 권위다
        out.append(item)
    return out


# ── FO-5: 문서 드래프터 → 단일 어플라이어 ───────────────────────────────────
def draft_items(feature: str, kinds: Sequence[str] = ()) -> List[Dict[str, str]]:
    """종류 이름을 대상 경로가 붙은 드래프트 항목으로 편다."""
    wanted = [str(k).strip() for k in kinds if str(k).strip()]
    out: List[Dict[str, str]] = []
    for item in DRAFT_KINDS:
        if wanted and item["kind"] not in wanted:
            continue
        out.append({"kind": item["kind"],
                    "target": item["target"].replace("${feature}", str(feature))})
    unknown = sorted(set(wanted) - {i["kind"] for i in DRAFT_KINDS})
    if unknown:
        raise FanoutError("알 수 없는 드래프트 종류: %s" % ", ".join(unknown))
    return out


def draft_panel(items: Sequence[Dict[str, Any]], *, root: str, context: str = "",
                sources: Sequence[str] = (), run_id: Optional[str] = None,
                config: Optional[dict] = None, model: Optional[str] = None,
                effort: Optional[str] = None, timeout_s: float = TIMEOUT_S,
                ceiling: Optional[int] = None, ledger: Optional[Any] = None,
                spawn_fn: Optional[Callable[..., List[Any]]] = None) -> List[Dict[str, Any]]:
    """드래프터를 병렬로 띄운다. **아무도 쓰지 않는다** — 반환은 텍스트뿐이다."""
    where = os.path.abspath(root)
    normalized = [dict(item) for item in items or () if str(item.get("kind") or "").strip()]
    if not normalized:
        raise FanoutError("드래프트 항목이 0개다 — 팬아웃할 것이 없다")
    stop = _budget_stop(ledger, "문서 드래프터")
    if stop:
        return [{"kind": str(i["kind"]), "target": str(i.get("target") or ""),
                 "content": "", "gaps": "", "error": stop} for i in normalized]
    limit = l0_ceiling(config, len(normalized)) if ceiling is None else max(1, int(ceiling))
    jobs: List[Tuple[str, Dict[str, Any]]] = []
    for index, item in enumerate(normalized):
        kind = str(item["kind"])
        prompt = prompts.drafter(kind, target=str(item.get("target") or ""),
                                 context=str(item.get("context") or context),
                                 sources=list(item.get("sources") or sources),
                                 project_root=where)
        job = _spec("drafter", prompt, prompts.SCHEMAS.DRAFT_RESULT, where=where,
                    run_id=run_id, model=model, effort=effort, timeout_s=timeout_s)
        job["key"] = "draft-%d-%s" % (index, kind)
        jobs.append((kind, job))
    out: List[Dict[str, Any]] = []
    harvested = _round(jobs, ceiling=limit, spawn_fn=spawn_fn, ledger=ledger)
    for item, (kind, job), (_name, proc) in zip(normalized, jobs, harvested):
        payload, error = _payload(proc, str(job["key"]), "DRAFT_RESULT")
        record = {"kind": kind, "target": str(item.get("target") or ""), "content": "",
                  "gaps": "", "error": error}
        if not error:
            content = (payload or {}).get("content")
            if not isinstance(content, str) or not content.strip():
                record["error"] = "DRAFT_RESULT.content 가 비었다 (스키마 위반)"
            else:
                record["content"] = content
                gaps = (payload or {}).get("gaps")
                record["gaps"] = gaps if isinstance(gaps, str) else ""
        out.append(record)
    return out


def resolve_target(target: Any) -> Tuple[Optional[str], Optional[str]]:
    """드래프트 대상을 PROJECT 상대 경로로 고정한다. 거부는 예외가 아니라 사유다."""
    text = str(target or "").strip().replace("\\", "/")
    if not text:
        return None, "대상 경로가 비었다"
    if os.path.isabs(text) or (len(text) > 1 and text[1] == ":"):
        return None, "절대경로는 어플라이어가 쓰지 않는다: %s" % text
    norm = os.path.normpath(text)
    parts = norm.split(os.sep)
    if norm in (".", "") or parts[0] in FORBIDDEN_TOP:
        return None, "쓰기 금지 구역이다: %s" % text
    if parts[0] == "specs" and len(parts) >= 3 and parts[2] in FORBIDDEN_SPEC_SUB:
        return None, "승인·판정 레코드 구역이다 (D-12): %s" % text
    return norm, None


def apply_drafts(drafts: Sequence[Dict[str, Any]], *, root: str,
                 auto_kinds: Sequence[str] = AUTO_APPLY_KINDS,
                 separator: str = DRAFT_SEPARATOR) -> Dict[str, Any]:
    """**단일 어플라이어**. 드래프터는 쓰지 못하고, 파일에 닿는 것은 이 함수 하나다.

    - 같은 대상을 두 드래프터가 주장하면 **양쪽 다 쓰지 않는다**(부분 적용 금지).
    - 기존 파일은 덮지 않고 뒤에 덧붙인다. 기존 내용을 지우는 경로가 없다.
    - `auto_kinds` 밖의 종류는 사람 결정이 필요하므로 `pending` 으로 넘긴다.
    """
    where = os.path.abspath(root)
    allowed = set(auto_kinds or ())
    claims: Dict[str, List[str]] = {}
    for draft in drafts or ():
        rel, _why = resolve_target(draft.get("target"))
        if rel:
            claims.setdefault(rel, []).append(str(draft.get("kind") or "?"))
    written: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    degradations: List[Dict[str, Any]] = []
    for index, draft in enumerate(drafts or ()):
        kind = str(draft.get("kind") or "draft-%d" % index)
        entry = {"kind": kind, "target": draft.get("target")}
        if draft.get("error"):
            skipped.append(dict(entry, reason="드래프터가 결과를 내지 못했다: %s"
                                % draft["error"]))
            continue
        content = str(draft.get("content") or "")
        if not content.strip():
            skipped.append(dict(entry, reason="본문이 비었다 — 빈 초안은 적용하지 않는다"))
            continue
        rel, why = resolve_target(draft.get("target"))
        if why:
            skipped.append(dict(entry, reason=why))
            degradations.append(_degradation("draft-target-rejected", why, draft=kind))
            continue
        if len(claims.get(rel or "", ())) > 1:
            reason = "여러 드래프터가 같은 대상을 주장했다: %s" % ", ".join(claims[rel])
            skipped.append(dict(entry, reason=reason))
            degradations.append(_degradation("draft-target-conflict", reason, target=rel))
            continue
        if kind not in allowed:
            pending.append(dict(entry, target=rel, content=content,
                                gaps=draft.get("gaps") or "",
                                reason="사람 결정이 필요한 종류다 — 어플라이어가 쓰지 않는다"))
            continue
        path = os.path.join(where, rel)
        body = content.rstrip("\n") + "\n"
        try:
            if os.path.exists(path):
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(separator + body)
                mode = "append"
            else:
                io.atomic_write(path, body)
                mode = "create"
        except OSError as exc:
            reason = "쓰기 실패: %s" % exc
            skipped.append(dict(entry, target=rel, reason=reason))
            degradations.append(_degradation("draft-write-failed", reason, target=rel))
            continue
        written.append({"kind": kind, "target": rel, "mode": mode,
                        "bytes": len(body.encode("utf-8")), "gaps": draft.get("gaps") or ""})
    return {"applier": "runner:single", "written": written, "skipped": skipped,
            "pending": pending, "degradations": degradations}
