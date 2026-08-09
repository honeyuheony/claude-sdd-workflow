"""`.sdd/features/<f>/state.json` — **러너가 유일한 writer** (D-20). 훅은 읽기만 한다."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib import io, project

SCHEMA = 2

# §5.2 합법 전이표. `* → abandoned` 는 ANY_TO 로 표현한다.
LEGAL_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "plan": ("planned", "abandoned"),
    "planned": ("implementing", "plan", "abandoned"),
    "implementing": ("plan", "verifying", "implementing", "abandoned"),
    "verifying": ("implementing", "closing", "abandoned"),
    "closing": ("closed", "abandoned"),
    "closed": ("abandoned",),
    "abandoned": (),
}
ANY_TO = ("abandoned",)

DONE_STATES = ("done", "done-unverified", "skipped", "adopted")
TERMINAL_STATES = DONE_STATES + ("failed",)
RUNNABLE_STATES = ("pending", "ready", "needs-rebase")

_MTIMES: Dict[str, float] = {}


class StateError(Exception):
    pass


class IllegalTransition(StateError):
    pass


def new_state(feature: str, slug: str = "", title: str = "") -> Dict[str, Any]:
    now = io.now_iso()
    return {"schema": SCHEMA, "feature": feature, "slug": slug or feature, "title": title,
            "created_at": now, "updated_at": now, "updated_by": "runner:init",
            "phase": "plan", "phase_history": [],
            # ── 아래 셋은 **게이트 근거가 아니라 감사용 스냅샷 값**이다. ───────────────
            # 코드 소비자가 0이지만 지우면 안 된다 — 지운 뒤에는 복원할 방법이 없다:
            #   phase_history  close 스냅샷에 커밋되는 **유일한** 페이즈 전이 증거
            #   plan_path      "어떤 파일로 컴파일했는가" 의 사후 증거
            #   plan_sha256    "그 파일의 어떤 본문이었는가" 의 사후 증거
            # 게이트는 이 값들을 읽지 않는다 — `plan_gate` 는 state.json 을 아예 읽지 않고
            # (D-20/D-22 의 단방향 의존) `plan.gate_status` 가 매 호출마다 재계산한다.
            # **"읽는 코드가 없다" 를 근거로 삭제 후보에 올리지 마라.** 감사가 실제로 그렇게
            # 했고, 그것이 이 주석이 존재하는 이유다.
            "plan_path": "", "plan_sha256": "",
            "review": {"backend": "auto", "gates": {}},
            "integration_branch": "", "base_sha": "", "integration_sha": "",
            "tasks": [], "acs": [],
            "verify": {"last_run": None},
            "counters": {"tasks_done": 0, "tasks_failed": 0, "tasks_skipped": 0,
                         "retries": 0, "merges": 0, "conflicts": 0, "l3_escalations": 0,
                         "denied_writes": 0, "denied_bash": 0}}


# ── load / save ────────────────────────────────────────────────────────────
def load(root: str, feature: str) -> Dict[str, Any]:
    path = project.state_path(root, feature)
    data = io.read_json(path, default=None)
    if data is None:
        raise StateError("state.json 이 없다: %s" % path)
    if not isinstance(data, dict):
        raise StateError("state.json 이 JSON 객체가 아니다: %s" % path)
    try:
        _MTIMES[path] = os.path.getmtime(path)
    except OSError:
        pass
    return data


def load_or_none(root: str, feature: str) -> Optional[Dict[str, Any]]:
    try:
        return load(root, feature)
    except StateError:
        return None


def save(root: str, state: Dict[str, Any], updated_by: str = "runner") -> str:
    feature = state.get("feature")
    if not feature:
        raise StateError("state.feature 가 비어 있다")
    path = project.state_path(root, feature)
    with io.with_flock(path + ".lock"):
        seen = _MTIMES.get(path)
        try:
            current = os.path.getmtime(path)
        except OSError:
            current = None
        if seen is not None and current is not None and current > seen:
            # 러너가 유일한 writer 라는 전제가 깨졌다. 덮어쓰되 반드시 남긴다.
            io.log("state.json 이 외부에서 수정되었다 (mtime %s > %s): %s"
                   % (current, seen, path), root)
        state["updated_at"] = io.now_iso()
        state["updated_by"] = updated_by
        io.write_json(path, state)
        try:
            _MTIMES[path] = os.path.getmtime(path)
        except OSError:
            pass
    return path


# ── 전이 ────────────────────────────────────────────────────────────────────
def assert_transition(frm: str, to: str) -> None:
    if frm not in LEGAL_TRANSITIONS:
        raise IllegalTransition("알 수 없는 phase: %s" % frm)
    if to not in LEGAL_TRANSITIONS:
        raise IllegalTransition("알 수 없는 목표 phase: %s" % to)
    if to in ANY_TO:
        return
    if to not in LEGAL_TRANSITIONS[frm]:
        raise IllegalTransition("불법 전이: %s → %s (허용: %s)"
                                % (frm, to, ", ".join(LEGAL_TRANSITIONS[frm]) or "없음"))


def transition(state: Dict[str, Any], to: str, by: str, at: Optional[str] = None) -> Dict[str, Any]:
    frm = state.get("phase") or "plan"
    assert_transition(frm, to)
    state["phase"] = to
    state.setdefault("phase_history", []).append(
        {"from": frm, "to": to, "at": at or io.now_iso(), "by": by})
    return state


# ── 태스크 질의 ─────────────────────────────────────────────────────────────
def tasks(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(state.get("tasks") or [])


def get_task(state: Dict[str, Any], tid: str) -> Optional[Dict[str, Any]]:
    for task in tasks(state):
        if task.get("tid") == tid:
            return task
    return None


def set_task(state: Dict[str, Any], tid: str, **fields: Any) -> Dict[str, Any]:
    task = get_task(state, tid)
    if task is None:
        raise StateError("알 수 없는 TID: %s" % tid)
    task.update(fields)
    return task


def _selected(task: Dict[str, Any], only: Optional[Sequence[str]]) -> bool:
    return not only or task.get("tid") in set(only)


def pending(state: Dict[str, Any], only: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    return [t for t in tasks(state)
            if _selected(t, only) and t.get("status") not in TERMINAL_STATES]


def admission_key(task: Dict[str, Any]) -> Tuple[int, str]:
    """결정적 admission 순서 (round, TID) — round 는 재시도 횟수다 (D-37)."""
    return (int(task.get("attempts") or 0), str(task.get("tid") or ""))


def ready_tasks(state: Dict[str, Any], only: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    done = {t.get("tid") for t in tasks(state) if t.get("status") in DONE_STATES}
    ready = [t for t in tasks(state)
             if _selected(t, only)
             and t.get("status") in RUNNABLE_STATES
             and all(need in done for need in (t.get("needs") or []))]
    return sorted(ready, key=admission_key)


def blocking_set(state: Dict[str, Any], only: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """왜 아무것도 진행할 수 없는지 — SchedulerDeadlock 의 본문.

    `--only` 가 선행을 범위 밖으로 밀어낸 교착은 **사용자가 만든 교착**이다. 그 사실을
    말하지 않으면 "선행 미완" 만 보고 계획을 고치러 간다 — 고칠 것은 명령줄이다.
    """
    scope = {str(t) for t in only} if only else None
    status_by_tid = {t.get("tid"): t.get("status") for t in tasks(state)}
    report: Dict[str, Any] = {}
    for task in pending(state, only):
        unmet: List[Dict[str, Any]] = []
        for need in (task.get("needs") or []):
            if status_by_tid.get(need) in DONE_STATES:
                continue
            item = {"tid": need, "status": status_by_tid.get(need, "unknown")}
            if scope is not None and str(need) not in scope:
                # 키는 **범위 밖일 때만** 붙인다 — 평시 모양을 바꾸면 이 딕셔너리를 그대로
                # 비교하는 쪽(테스트·보고)이 조용히 어긋난다.
                item["scope_excluded"] = True
            unmet.append(item)
        excluded = [u["tid"] for u in unmet if u.get("scope_excluded")]
        if unmet and excluded:
            reason = ("선행 미완 — %s 가 --only 범위 밖이라 이 런에서는 절대 끝나지 않는다"
                      % ", ".join(str(t) for t in excluded))
        elif unmet:
            reason = "선행 미완"
        else:
            reason = "실행 가능 상태가 아님 (%s)" % task.get("status")
        report[str(task.get("tid"))] = {
            "status": task.get("status"), "waiting_on": unmet,
            "scope_excluded": bool(excluded), "reason": reason,
            "last_error": task.get("last_error")}
    return report


# ── hook-events.jsonl tail-consume (D-07) ──────────────────────────────────
def _cursor_slug(feature: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(feature or "_"))


def _cursor_path(events_path: str, feature: str = "") -> str:
    """커서는 **feature 별**이다.

    전역 `hook-events.jsonl` 은 여러 feature 가 공유한다. 커서가 하나면 featA 를 소비한
    러너가 featB 의 이벤트까지 지나쳐 커서를 전진시키고, featB 는 그 이벤트를 **영원히**
    보지 못한다(실측: featB 이벤트 2건이 그대로 증발했다).
    """
    return "%s.cursor-%s" % (events_path, _cursor_slug(feature)) if feature \
        else events_path + ".cursor"


def _read_cursor(events_path: str, feature: str = "") -> int:
    for candidate in ([_cursor_path(events_path, feature)] +
                      ([_cursor_path(events_path)] if feature else [])):
        # 두 번째 후보는 구버전(전역 커서)의 위치다 — 업그레이드 직후 과거를 다시 소비하지
        # 않도록 씨앗으로만 쓴다.
        try:
            with open(candidate, "r", encoding="utf-8") as handle:
                return int((handle.read() or "0").strip() or 0)
        except (OSError, ValueError):
            continue
    return 0


def absorb_hook_events(root: str, state: Dict[str, Any],
                       run_id: Optional[str] = None,
                       save: Optional[Any] = None) -> Dict[str, Any]:
    """훅이 append 한 이벤트를 state 에 접합한다. 러너만 호출한다.

    `save` 를 주면 **커서를 전진시키기 전에** 그것을 호출한다. 커서만 먼저 전진하면
    그 사이의 크래시가 이벤트를 통째로 삼킨다 — 재소비(중복)가 유실보다 낫다.

    반환: {"applied": n, "skipped": n, "events": [...]} — 소비된 이벤트 요약.
    """
    summary: Dict[str, Any] = {"applied": 0, "skipped": 0, "events": []}
    seen = set()
    pending_cursors: List[Tuple[str, str, int]] = []
    for path in (project.hook_events_path(root, run_id or os.environ.get("SDD_RUN_ID")),
                 project.hook_events_path(root, None)):
        # 런 스코프 채널과 전역 채널을 **둘 다** 소비한다. 메인 세션 훅은 후자에 쓴다.
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        _absorb_one(path, state, summary, pending_cursors)
    if save is not None:
        save()                      # 실패하면 예외가 올라가고 커서는 그대로 남는다
    for path, feature, end in pending_cursors:
        io.atomic_write(_cursor_path(path, feature), str(end))
    return summary


def _absorb_one(path: str, state: Dict[str, Any], summary: Dict[str, Any],
                pending_cursors: List[Tuple[str, str, int]]) -> None:
    feature = str(state.get("feature") or "")
    offset = _read_cursor(path, feature)
    with open(path, "rb") as handle:  # tell/seek 를 바이트로 다루려면 바이너리여야 한다
        handle.seek(offset)
        raw = handle.read()
    if not raw:
        return
    end = offset + len(raw)
    if not raw.endswith(b"\n"):  # 마지막 줄이 잘렸다 → 다음 패스로 미룬다
        cut = raw.rfind(b"\n")
        if cut < 0:
            return
        raw = raw[:cut + 1]
        end = offset + cut + 1
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            summary["skipped"] += 1
            continue
        if not isinstance(event, dict):
            summary["skipped"] += 1
            continue
        if event.get("feature") and event.get("feature") != state.get("feature"):
            summary["skipped"] += 1
            continue
        if _apply_event(state, event):
            summary["applied"] += 1
            summary["events"].append(event)
        else:
            summary["skipped"] += 1
    pending_cursors.append((path, feature, end))


def _apply_event(state: Dict[str, Any], event: Dict[str, Any]) -> bool:
    kind = event.get("type")
    counters = state.setdefault("counters", {})
    if kind == "denied_write":
        counters["denied_writes"] = int(counters.get("denied_writes", 0)) + 1
        return True
    if kind == "denied_bash":
        counters["denied_bash"] = int(counters.get("denied_bash", 0)) + 1
        return True
    if kind == "review":
        # 키 이름은 `plan_record` 의 append 와 **짝**이다. 한쪽만 바꾸면 여기서 False 가
        # 나가고 absorb 의 skipped 가 올라 `hook-events-skipped` 강등이 발동한다.
        gate = str(event.get("gate") or "")
        if not gate:
            return False
        gates = state.setdefault("review", {}).setdefault("gates", {})
        gates[gate] = {k: event.get(k) for k in
                       ("status", "record", "approved_sha256", "current_sha256", "at", "rounds")
                       if event.get(k) is not None}
        return True
    if kind == "phase":
        to = event.get("to")
        if not to:
            return False
        if not event.get("feature"):
            # feature 없는 phase 이벤트는 **어느 feature 의 것인지 알 수 없다**. 현재 feature 에
            # 무조건 적용하면 남의 세션이 낸 전이가 이 feature 의 페이즈를 옮긴다.
            io.log("훅 phase 이벤트를 거부했다: feature 가 없다 (%s)" % to)
            return False
        try:
            transition(state, to, event.get("by") or "hook", event.get("at"))
        except IllegalTransition as exc:
            io.log("훅 phase 이벤트를 거부했다: %s" % exc)
            return False
        return True
    return False
