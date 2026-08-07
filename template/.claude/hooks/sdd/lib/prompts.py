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


SCHEMAS = SimpleNamespace(TASK_RESULT=TASK_RESULT, BLOCKERS=BLOCKERS)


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


def as_flag(schema: Any) -> str:
    """`--json-schema` 인자로 넘길 직렬화 형태."""
    return json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
