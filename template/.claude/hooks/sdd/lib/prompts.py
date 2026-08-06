"""에이전트 호출 계약 — 프롬프트 본문 + `--json-schema` 로 넘길 스키마.

두 가지 불변을 **기계로** 강제한다(문서화가 아니다):
1. 프롬프트에 프로젝트 절대경로가 들어가면 raise 한다. 자식은 슬롯에서 돌고, 절대경로는
   슬롯 밖을 가리켜 리스 밖 쓰기를 유도한다. 경로는 언제나 OWNER_ROOT 상대다.
2. 프롬프트에 타임스탬프·runId 가 들어가면 raise 한다. 매 호출 달라지는 접두사는 프롬프트
   캐시를 무효화하고, 같은 입력이 같은 프롬프트를 만든다는 재현성 전제를 깬다.
"""

from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

ANCHORS = ("1.00", "0.75", "0.50", "0.25", "0.00")

_ABS_PATH = re.compile(r"(?<![\w./:-])(/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._+-]+)+)")
_WIN_PATH = re.compile(r"\b[A-Za-z]:\\")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}|\b)|\d{8}T\d{4,6}Z")
_RUN_ID = re.compile(r"\br_[0-9a-z]{3,}\b")
_HOME_HINT = re.compile(r"(?<![\w])~/[A-Za-z0-9._-]")


class PromptContractError(ValueError):
    """프롬프트가 불변을 위반했다. 호출자 버그이며 조용히 고치지 않는다."""


# ── 불변 강제 ───────────────────────────────────────────────────────────────
def assert_no_absolute(text: str, project_root: Optional[str] = None) -> None:
    if project_root:
        real = os.path.realpath(project_root)
        for needle in {project_root.rstrip("/"), real.rstrip("/")}:
            if needle and needle in text:
                raise PromptContractError("프롬프트에 프로젝트 절대경로가 있다: %s" % needle)
    hit = _ABS_PATH.search(text)
    if hit:
        raise PromptContractError(
            "프롬프트에 절대경로가 있다: %s (경로는 OWNER_ROOT 상대로만 쓴다)" % hit.group(1))
    if _WIN_PATH.search(text) or _HOME_HINT.search(text):
        raise PromptContractError("프롬프트에 사용자 홈/드라이브 절대경로가 있다")


def assert_no_volatile(text: str) -> None:
    hit = _TIMESTAMP.search(text) or _RUN_ID.search(text)
    if hit:
        raise PromptContractError(
            "프롬프트에 타임스탬프/runId 가 있다: %s (캐시·재현성을 깬다)" % hit.group(0))


def enforce(text: str, *, project_root: Optional[str] = None) -> str:
    assert_no_absolute(text, project_root)
    assert_no_volatile(text)
    return text


def relativize(path: str, project_root: Optional[str] = None) -> str:
    """절대경로를 PROJECT 상대로 낮춘다. 밖을 가리키면 raise."""
    if not path:
        return ""
    if not os.path.isabs(path):
        return path.replace("\\", "/")
    if not project_root:
        raise PromptContractError("절대경로를 상대로 낮출 기준(project_root)이 없다: %s" % path)
    real, base = os.path.realpath(path), os.path.realpath(project_root)
    if real != base and not real.startswith(base + os.sep):
        raise PromptContractError("PROJECT 밖 경로는 프롬프트에 넣을 수 없다")
    return os.path.relpath(real, base).replace("\\", "/")


def _bullets(items: Sequence[Any], empty: str = "(없음)") -> str:
    rows = [str(i) for i in items if str(i).strip()]
    return "\n".join("- %s" % r for r in rows) if rows else "- " + empty


# ── 스키마 ──────────────────────────────────────────────────────────────────
_FINDING = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "severity", "confidence", "class"],
    "properties": {
        "summary": {"type": "string", "minLength": 1},
        "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "class": {"type": "string", "enum": ["blocking", "optional"]},
        "file": {"type": ["string", "null"]},
        "line": {"type": ["integer", "null"]},
    },
}

TASK_RESULT: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "TASK_RESULT",
    "type": "object",
    "additionalProperties": False,
    "required": ["tid", "status", "tests_run", "baseline_delta", "claim", "gaps"],
    "properties": {
        "tid": {"type": "string", "pattern": "^T[0-9]{2,4}$"},
        "status": {"type": "string", "enum": ["done", "blocked", "failed"]},
        "files_written": {"type": "array", "items": {"type": "string"}},
        "red_evidence": {"type": "string", "minLength": 1},
        "tests_run": {
            "type": "array", "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cmd", "exit", "evidence", "tail"],
                "properties": {"cmd": {"type": "string"}, "exit": {"type": "integer"},
                               "evidence": {"type": "string"}, "tail": {"type": "string"}},
            },
        },
        "baseline_delta": {
            "type": "object",
            "additionalProperties": False,
            "required": ["resolved", "persisting", "regressions"],
            "properties": {"resolved": {"type": "array", "items": {"type": "string"}},
                           "persisting": {"type": "array", "items": {"type": "string"}},
                           "regressions": {"type": "array", "items": {"type": "string"}}},
        },
        "claim": {"type": "string"},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "residual_risk": {"type": "array", "items": {"type": "string"}},
        "blockers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["parameter", "expected", "rationale"],
                "properties": {"parameter": {"type": "string"}, "expected": {"type": "string"},
                               "rationale": {"type": "string"}},
            },
        },
    },
}

BLOCKERS: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "BLOCKERS",
    "type": "array",
    "items": TASK_RESULT["properties"]["blockers"]["items"],
}

LENS_RESULT: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "LENS_RESULT",
    "type": "object",
    "additionalProperties": False,
    "required": ["lens", "findings", "confidence_and_gaps", "sources"],
    "properties": {
        "lens": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["claim", "where"],
                      "properties": {"claim": {"type": "string", "minLength": 1},
                                     "where": {"type": "string", "minLength": 1}}},
        },
        "confidence_and_gaps": {"type": "string", "minLength": 1},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
}

CRITIC_RESULT: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "CRITIC_RESULT",
    "type": "object",
    "additionalProperties": False,
    "required": ["dimension", "score", "findings"],
    "properties": {"dimension": {"type": "string"},
                   "score": {"type": ["number", "null"]},
                   "findings": {"type": "array", "items": _FINDING}},
}

JUDGE_RESULT: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "JUDGE_RESULT",
    "type": "object",
    "additionalProperties": False,
    "required": ["dimension", "score", "findings"],
    "properties": {"dimension": {"type": "string"},
                   "score": {"type": ["number", "null"]},
                   "findings": {"type": "array", "items": _FINDING}},
}

DRAFT_RESULT: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "DRAFT_RESULT",
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "target", "content", "gaps"],
    "properties": {"kind": {"type": "string"}, "target": {"type": "string"},
                   "content": {"type": "string", "minLength": 1},
                   "gaps": {"type": "string", "minLength": 1}},
}

SCHEMAS = SimpleNamespace(TASK_RESULT=TASK_RESULT, LENS_RESULT=LENS_RESULT,
                          CRITIC_RESULT=CRITIC_RESULT, JUDGE_RESULT=JUDGE_RESULT,
                          DRAFT_RESULT=DRAFT_RESULT, BLOCKERS=BLOCKERS)


def task_result_schema(tdd: bool = False) -> Dict[str, Any]:
    """`tdd: true` 인 태스크는 `red_evidence` 가 required 로 승격된다."""
    schema = json.loads(json.dumps(TASK_RESULT))
    if tdd and "red_evidence" not in schema["required"]:
        schema["required"] = list(schema["required"]) + ["red_evidence"]
    return schema


# ── 프롬프트 ────────────────────────────────────────────────────────────────
_EVIDENCE_RULE = (
    "증거는 `<cmd> > \"$SDD_EVIDENCE_DIR/<id>.log\" 2>&1; echo exit=$?` 형태로 남기고,\n"
    "주장에는 **exit code 와 최대 50줄 tail 을 verbatim 으로 인라인**한다. 요약은 증거가 아니다."
)


def task(t: Dict[str, Any], lease: Any = None, st: Optional[Dict[str, Any]] = None, *,
         project_root: Optional[str] = None) -> str:
    """구현 태스크 프롬프트. 경로는 전부 `SDD_ROOT` 상대다."""
    state = st or {}
    tid = str(t.get("tid") or "")
    wanted = set(t.get("ac") or [])
    acs = [a for a in (state.get("acs") or []) if a.get("id") in wanted]
    lease_data = getattr(lease, "data", lease) or {}
    budget = dict(lease_data.get("budget") or t.get("budget") or {})
    verify_cmd = str(t.get("verify") or "").strip()
    tdd = bool(t.get("tdd"))
    body = """# 태스크 {tid} — {title}

당신은 이 태스크 하나를 끝까지 수행한다. 계획을 다시 세우지 않고, 태스크를 확장하지 않고,
다음 태스크를 미리 하지 않는다. 막히면 추측하지 말고 `blockers[]` 로 보고한다.

## 페이즈
{phase}

## 완료 기준 (Acceptance Criteria)
{acs}

## 쓸 수 있는 경로 (write-lease)
{writes}

이 glob 밖의 쓰기는 PreToolUse 훅이 거부한다. 설득도 우회도 없다.
경로는 전부 **`SDD_ROOT` 상대**로 다룬다. `cd` 로 작업 루트를 벗어나지 않는다.
리스 본문은 `$SDD_LEASE` 에 있고, 그 파일을 편집하려는 시도도 거부된다.

## 예산
- 총 도구 호출 {tool_calls}회, 파일당 편집 {edits_per_file}회.
- 초과하면 그 시점부터 모든 쓰기가 거부된다. 같은 파일을 반복 수정하고 있다면 접근이 틀린 것이다.

## 파일 쓰기 규율
파일 쓰기는 `Write` / `Edit` / `MultiEdit` 도구로만 한다.
`>` `>>` 리다이렉션, `tee`, `sed -i`, `cp`, `mv`, `install`, `dd`, `truncate`, `python -c` 는 거부된다.
유일한 예외는 `$SDD_EVIDENCE_DIR` 하위로의 리다이렉션(증거 기록)이다.

## 검증
{verify}

## 절차
1. **베이스라인 먼저.** 첫 편집 이전에 위 검증 명령을 실행해
   `$SDD_EVIDENCE_DIR/$SDD_TID-baseline.log` 에 남긴다. 없으면 무엇이 원래 깨져 있었는지 말할 수 없다.
{tdd_steps}
{last_step}. 검증을 다시 실행하고 베이스라인과 비교해 `resolved` / `persisting` / `regressions` 를 만든다.

{evidence}

## 반환
`TASK_RESULT` 스키마로만 답한다. `tests_run` 은 최소 1건이며 `tail` 은 verbatim 이어야 한다.
`gaps` 를 비우는 것은 "확인하지 못한 것이 없다" 는 강한 주장이다.
""".format(
        tid=tid, title=str(t.get("title") or "(제목 없음)"),
        phase=str(t.get("phase_label") or "(미지정)"),
        acs=_bullets(["%s — %s" % (a.get("id"), a.get("title")) for a in acs],
                     "이 태스크에 매인 AC 가 없다. 그렇다면 완료 판정은 검증 명령이 전부다."),
        writes=_bullets(t.get("writes") or [], "선언된 쓰기 경로가 없다 — 아무것도 쓸 수 없다"),
        tool_calls=budget.get("tool_calls", 120), edits_per_file=budget.get("edits_per_file", 6),
        verify=("`%s`" % verify_cmd) if verify_cmd
        else "검증 명령이 선언되지 않았다. 무엇으로 완료를 증명할지 `gaps` 에 적는다.",
        tdd_steps=("2. **RED 먼저.** 실패하는 테스트를 쓰고 실행해 실패 출력을 verbatim 으로 보관한다.\n"
                   "   `ImportError`/`SyntaxError`/픽스처 부재로 실패한 것은 Invalid Red 이며 증거가 아니다.\n"
                   "3. 구현한다. GREEN 을 다시 실행한다.")
        if tdd else "2. 구현한다.",
        last_step="4" if tdd else "3",
        evidence=_EVIDENCE_RULE)
    if tdd:
        body += ("\n`tdd: true` 태스크이므로 `red_evidence` 가 **required** 다."
                 " GREEN 이전에 캡처한 실패 출력의 verbatim 조각이 없으면 결과는 거부된다.\n")
    return enforce(body, project_root=project_root)


def lens(name: str, *, focus: str = "", question: str = "",
         scope: Sequence[str] = (), project_root: Optional[str] = None) -> str:
    """P1 리서치 렌즈 1개. 렌즈 이름과 초점은 호출자가 정한다."""
    body = """# 리서치 렌즈 — {name}

이 렌즈의 초점 밖은 보지 않는다. 흥미로운 발견이라도 초점 밖이면 `confidence_and_gaps` 에 1줄로만 남긴다.

## 초점
{focus}

## 답해야 할 질문
{question}

## 조사 범위 (경로는 저장소 루트 상대)
{scope}

## 규율
- **읽은 것만 말한다.** 모든 주장에는 `path` 또는 `path:line` 근거가 붙는다.
- "일반적으로 …", "보통 이런 코드베이스는 …" 은 근거가 아니라 추측이며 `confidence_and_gaps` 로 간다.
- 아무것도 못 찾았으면 `findings` 를 비우고 `confidence_and_gaps` 에 `"NONE found"` 를 쓴다.
  빈약한 근거로 findings 를 채우는 것보다 언제나 낫다.
- 도구가 없어 못 본 영역이 있으면 그 사실을 `confidence_and_gaps` 에 적는다. 조사를 중단하지는 않는다.
- 아무것도 고치지 않는다. 이 렌즈는 읽기 전용이다.

## 반환
`LENS_RESULT` 스키마로만 답한다. `sources` 에는 실제로 연 경로만 적는다.
""".format(name=name, focus=focus or "(호출자가 지정하지 않음)",
           question=question or "(호출자가 지정하지 않음)",
           scope=_bullets(scope, "저장소 전체"))
    return enforce(body, project_root=project_root)


def _anchor_table(subject: str) -> str:
    return """| 점수 | 뜻 |
|---|---|
| `1.00` | {subject} 를 반증하려 시도했고 반례를 찾지 못했다 |
| `0.75` | 요구는 충족된다. 남은 지적은 전부 `optional` 이며 정상 경로를 깨지 않는다 |
| `0.50` | 접근은 유효하나 `blocking` 지적이 1건 이상 있다. 국소 수정으로 도달 가능하다 |
| `0.25` | 요구가 충족되지 않는다. 접근을 바꿔야 한다 |
| `0.00` | 이 차원에서 아무것도 성립하지 않는다 |
| `null` | 판정 불가. 사유를 `findings` 에 1건 이상 남긴다 |""".format(subject=subject)


def critic(dim: str, paths: Sequence[str] = (), *,
           project_root: Optional[str] = None) -> str:
    """컨텍스트 격리 크리틱. 대상 파일을 직접 읽고 차원 1개만 본다.

    저지와 같은 이유로 **작성자 서술을 받는 인자가 없다** (A10/A12). 배경을 넣을 자리를
    남겨 두면 언젠가 자기 평가가 흘러들어오고, 그 순간 격리는 문서상의 약속이 된다.
    """
    body = """# 크리틱 — 차원: {dim}

당신은 이 차원 하나만 본다. 차원 밖의 문제는 점수에 반영하지 말고 `findings` 에 `optional` 로만 남긴다.
고쳐야 할 것을 찾아도 고치지 않는다. 수정은 구현자의 일이다.

## 검토 대상 (저장소 루트 상대)
{paths}

## 점수 앵커 — 다섯 값 중 하나만 쓴다
{anchors}

## findings 규율
- `class: "blocking"` — 고쳐지지 않으면 이 차원은 실패다. 무엇을 어떻게 바꿔야 하는지가 한 문장으로 읽혀야 한다.
- `class: "optional"` — 개선 제안. `optional` 만 있는 결과는 통과 판정을 뒤집지 못한다.
- 확신이 낮으면 `blocking` 으로 올리지 말고 `confidence` 를 낮춘다. 불확실성을 심각도로 표현하지 않는다.
- `file`/`line` 을 지목할 수 없는 지적은 `optional` 로 강등한다.
- 스타일 취향과 "일반적으로 권장되는" 은 findings 가 아니다.

## 반환
`CRITIC_RESULT` 스키마로만 답한다. 빈 `findings` + `score: 1.00` 은
"반례를 찾으려 했고 찾지 못했다" 는 강한 주장이다.
""".format(dim=dim, paths=_bullets(paths, "호출자가 대상을 지정하지 않았다"),
           anchors=_anchor_table("이 차원의 요구"))
    return enforce(body, project_root=project_root)


def judge(dim: str, diff_path: str, *, acs: Sequence[Dict[str, Any]] = (),
          project_root: Optional[str] = None) -> str:
    """검증 저지. diff 를 **파일로** 받아 Read 로 연다 — 셸이 없으므로 diff 를 만들 수 없다."""
    rel = relativize(diff_path, project_root)
    body = """# 저지 — 차원: {dim}

병합된 변경의 diff 만 보고 판정한다. 저장소를 탐색해 정황을 보강하지 않는다.
당신에게는 셸이 없다. diff 는 아래 **파일**에 있으니 `Read` 로 연다.

## diff 파일 (저장소 루트 상대)
`{rel}`

## 선언된 Acceptance Criteria
{acs}

## 점수 앵커 — 다섯 값 중 하나만 쓴다
{anchors}

## 판정 규율
- diff 에 없는 것을 근거로 쓰지 않는다. 보이지 않으면 그것이 `null` 사유다.
- AC 를 깨는 변경은 `class: "blocking"`. 취향 문제는 `optional`.
- `file`/`line` 은 diff 안의 경로와 줄로 지목한다.

## 반환
`JUDGE_RESULT` 스키마로만 답한다.
""".format(dim=dim, rel=rel,
           acs=_bullets(["%s — %s" % (a.get("id"), a.get("title")) for a in acs],
                        "AC 가 전달되지 않았다. 그렇다면 diff 자체의 정합성만 본다"),
           anchors=_anchor_table("이 차원의 AC"))
    return enforce(body, project_root=project_root)


def drafter(kind: str, *, target: str = "", context: str = "", sources: Sequence[str] = (),
            project_root: Optional[str] = None) -> str:
    """문서 드래프터. 텍스트만 반환하고 직접 쓰지 않는다."""
    body = """# 초안 작성 — 종류: {kind}

당신은 텍스트를 반환할 뿐 파일을 쓰지 않는다. 어플라이어가 반환값을 그대로 붙여 넣는다.

## 대상 (저장소 루트 상대)
`{target}`

## 배경
{context}

## 참고할 근거
{sources}

## 규율
- 붙여 넣어서 그대로 말이 되는 본문만 반환한다. 머리말·설명·"여기에 …를 추가하세요" 를 넣지 않는다.
- 근거가 없는 슬롯은 채우지 말고 비워 둔 뒤 `gaps` 에 적는다. 그럴듯하게 지어내지 않는다.
- 사용자가 직접 서술해야 하는 칸은 자동으로 채우지 않는다.

## 반환
`DRAFT_RESULT` 스키마로만 답한다. 확인하지 못한 것이 없으면 `gaps` 에 `"NONE found"` 를 쓴다.
""".format(kind=kind, target=relativize(target, project_root) or "(호출자가 지정하지 않음)",
           context=context or "(추가 배경 없음)", sources=_bullets(sources, "없음"))
    return enforce(body, project_root=project_root)


def fix(queue: Sequence[Dict[str, Any]], *, tid: str = "", writes: Sequence[str] = (),
        verify_cmd: str = "", project_root: Optional[str] = None) -> str:
    """blocking findings 자동 수정 큐. 지적된 것만 고치고 그 밖은 건드리지 않는다."""
    rows = []
    for index, item in enumerate(queue or (), 1):
        where = item.get("file") or ""
        if where:
            where = relativize(str(where), project_root)
            if item.get("line"):
                where = "%s:%s" % (where, item["line"])
        rows.append("%d. %s%s" % (index, item.get("summary") or "(요약 없음)",
                                  " — `%s`" % where if where else ""))
    body = """# 수정 큐 — {tid}

아래 `blocking` 지적만 고친다. 지적되지 않은 것을 함께 고치거나 리팩터링하지 않는다.
지적이 틀렸다고 판단되면 고치지 말고 `blockers[]` 에 근거와 함께 반환한다.

## 고칠 것
{rows}

## 쓸 수 있는 경로
{writes}

## 검증
{verify}

{evidence}

## 반환
`TASK_RESULT` 스키마로만 답한다. 각 지적에 대해 무엇을 바꿨는지가 `claim` 에서 읽혀야 한다.
""".format(tid=tid or "(태스크 미지정)", rows="\n".join(rows) or "1. (큐가 비어 있다)",
           writes=_bullets(writes, "선언된 쓰기 경로가 없다"),
           verify=("`%s`" % verify_cmd) if verify_cmd else "검증 명령이 선언되지 않았다.",
           evidence=_EVIDENCE_RULE)
    return enforce(body, project_root=project_root)


def as_flag(schema: Any) -> str:
    """`--json-schema` 인자로 넘길 직렬화 형태."""
    return json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
