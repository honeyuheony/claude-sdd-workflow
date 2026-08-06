#!/usr/bin/env python3
"""SessionStart + SessionEnd + PreCompact 훅 (매니페스트 §4.2, D-04, D-19, D-46).

디스패처가 `session-start` / `session-end` / `pre-compact` 를 `$1` 로 넘긴다.

불변식 세 가지.

1. **전부 fail-open.** 게이팅 이벤트가 아니다. 어떤 실패도 exit 0 이고, 실패는 stderr +
   `.sdd/logs/hook.log` 로만 새어 나간다. 세션 부팅을 막을 권한이 없다.
2. **state.json 을 쓰지 않는다**(D-20). 러너가 유일한 writer 다. 여기서 하는 쓰기는
   `caps.json`, `hook-events.jsonl`, `compact-memo.md`, `specs/_memory/active-context.md`,
   residue 뿐이다.
3. **SessionStart 의 `additionalContext` 는 2,000 B 하드 truncate**(D-46). 항상 로딩되는
   레이어라 예산이 상한이고, 넘치면 잘라서라도 지킨다.

`active-context.md` 는 **자동 채움 금지** 원칙을 보존한다 — 기계가 아는 사실(종료 시각,
phase, 태스크 수)만 갱신하고 사용자 서술 슬롯은 빈 채로 둔다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CONTEXT_CAP = 2000
MEMO_CAP = 2000
MEMO_NAME = "compact-memo.md"
MEMORY_DIR = os.path.join("specs", "_memory")
ACTIVE_CONTEXT = "active-context.md"
FAILURE_PATTERNS = "failure-patterns.md"
COMPOSE_PREFIX = "sdd_"
DOCKER_TIMEOUT_S = 3.0

#: 사용자 서술 슬롯. 기계는 이 줄을 만들기만 하고 **채우지 않는다**.
USER_SLOTS = ("- 다음 할 일: ", "- 메모: ")


# ── 능력 탐지 (D-04) ────────────────────────────────────────────────────────
def detect_caps(root: str) -> dict:
    """`plannotator` 판정은 `lib/project.plannotator` 단일 함수가 한다 — doctor 와 같은 답을
    내야 하므로 여기서 따로 휴리스틱을 들지 않는다."""
    from lib import project

    return {"schema": 2, "at": None, "nproc": os.cpu_count() or 1,
            "gh": bool(shutil.which("gh")), "docker": bool(shutil.which("docker")),
            "claude": bool(shutil.which("claude")), "git": bool(shutil.which("git")),
            "plannotator": project.plannotator(root)}


def _orphan_worktrees(root: str, project, io, config: dict):
    """등록부에 없는 슬롯 디렉토리. **표시만** 한다 — SessionStart 는 파괴적이지 않다."""
    from lib import pool

    try:
        base = pool.pool_root(root, config)
        registry = pool.registry_dir(root)
    except Exception:  # noqa: BLE001
        return []
    known = set()
    try:
        for name in os.listdir(registry):
            if not name.endswith(".json"):
                continue
            entry = io.read_json(os.path.join(registry, name), default=None)
            if isinstance(entry, dict) and entry.get("path"):
                known.add(os.path.realpath(str(entry["path"])))
    except (OSError, ValueError):
        pass
    orphans = []
    try:
        for name in sorted(os.listdir(base)):
            path = os.path.realpath(os.path.join(base, name))
            if os.path.isdir(path) and path not in known:
                orphans.append(path)
    except OSError:
        return []
    return orphans


def _orphan_stacks(root: str, features):
    """살아 있는 `sdd_*` compose 스택 중 활성 feature 에 대응하지 않는 것."""
    if not shutil.which("docker"):
        return []
    try:
        proc = subprocess.run(["docker", "compose", "ls", "--format", "json"],
                              capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    live = {COMPOSE_PREFIX + f for f in features if f}
    out = []
    for row in rows if isinstance(rows, list) else []:
        name = str((row or {}).get("Name") or "")
        if name.startswith(COMPOSE_PREFIX) and name not in live:
            out.append(name)
    return out


# ── feature / state 조회 ────────────────────────────────────────────────────
def _features(root: str):
    base = os.path.join(root, ".sdd", "features")
    try:
        return sorted(n for n in os.listdir(base)
                      if os.path.isfile(os.path.join(base, n, "state.json")))
    except OSError:
        return []


def active_feature(root: str, project, state, session_id: str):
    """세션 마커가 우선. 없으면 **가장 최근에 갱신된 미종료 feature** 로 추정한다."""
    named = project.active_feature(root, session_id)
    if named:
        return named, state.load_or_none(root, named)
    best, best_st, best_at = None, None, ""
    for feature in _features(root):
        st = state.load_or_none(root, feature)
        if not st or st.get("phase") in ("closed", "abandoned"):
            continue
        at = str(st.get("updated_at") or "")
        if at >= best_at:
            best, best_st, best_at = feature, st, at
    return best, best_st


def _task_counts(st):
    tasks = (st or {}).get("tasks") or []
    from lib import state as state_mod

    done = [t for t in tasks if t.get("status") in state_mod.DONE_STATES]
    return len(done), len(tasks)


def _recent_failures(root: str, limit: int = 3):
    """`specs/_memory/failure-patterns.md` 의 마지막 항목들. 목록/헤딩 줄만 본다."""
    path = os.path.join(root, MEMORY_DIR, FAILURE_PATTERNS)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    picked = [ln.strip() for ln in lines
              if ln.strip().startswith("- ") or ln.strip().startswith("## ")]
    return [p[:100] for p in picked[-limit:]]


# ── SessionStart ────────────────────────────────────────────────────────────
def session_start(io, project, state, goal, root: str, event: dict) -> int:
    session_id = str(event.get("session_id") or "")
    notes = []

    if session_id:
        try:
            os.makedirs(project.session_dir(root, session_id), exist_ok=True)
        except OSError as exc:
            notes.append("세션 디렉토리 생성 실패: %s" % exc)

    try:
        config = project.load_config(root)
    except project.ProjectError as exc:
        config = {}
        notes.append("config.json 을 읽을 수 없다: %s" % exc)

    caps = detect_caps(root)
    caps["at"] = io.now_iso()
    for path in ([os.path.join(project.session_dir(root, session_id), "caps.json")]
                 if session_id else []) + [os.path.join(project.run_dir(root), "caps.json")]:
        try:
            io.write_json(path, caps)
        except OSError as exc:
            notes.append("caps.json 을 쓸 수 없다: %s" % exc)
    for name in ("gh", "docker", "claude", "plannotator"):
        if not caps.get(name):
            notes.append("%s 없음" % name)

    # stale enforce.json 회수 — 조건은 만료 **확인** + PID 부재 둘 다다 (fail-closed).
    try:
        enforce = project.armed(root)
    except project.EnforceUnreadable as exc:
        enforce = None
        notes.append("enforce.json 판독 불가: %s" % exc)
    if enforce:
        notes.append("무장 중 (run_id=%s)" % enforce.get("run_id"))

    from lib import leases

    try:
        reclaimed = leases.reclaim_expired(root)
    except Exception as exc:  # noqa: BLE001
        reclaimed, notes = [], notes + ["리스 회수 실패: %s" % exc]

    feature, st = active_feature(root, project, state, session_id)
    orphans = _orphan_worktrees(root, project, io, config)
    stacks = _orphan_stacks(root, _features(root))

    lines = ["[SDD] 세션 시작 (%s)" % (event.get("source") or event.get("matcher") or "startup")]
    if feature:
        done, total = _task_counts(st)
        lines.append("feature=%s phase=%s tasks %d/%d"
                     % (feature, (st or {}).get("phase") or "?", done, total))
        pend = [t for t in ((st or {}).get("tasks") or [])
                if t.get("status") not in ("done", "done-unverified", "skipped", "adopted")][:5]
        if pend:
            lines.append("미완 태스크: " + ", ".join(
                "%s(%s)" % (t.get("tid"), t.get("status")) for t in pend))
        last = ((st or {}).get("verify") or {}).get("last_run") or {}
        if last:
            lines.append("마지막 verify: %s (run=%s, report=%s)"
                         % (last.get("verdict"), last.get("run_id"), last.get("report")))
        keys = [a.get("snapshot_key") for a in ((st or {}).get("acs") or [])
                if a.get("snapshot_key")]
        if keys:
            lines.append("snapshot key: %s" % keys[-1])
    else:
        lines.append("활성 feature 없음 — /sdd:plan 으로 시작한다")

    unconsumed = goal.pending(root)
    lines.append("미소비 residue: %d건" % len(unconsumed))
    if unconsumed:
        top = unconsumed[0]
        lines.append("  최신: exit_kind=%s issues=%d"
                     % (top.get("exit_kind"), len(top.get("remaining_issues") or [])))
    partials = [r for r in goal.pending(root, include_partial=True)
                if r.get("exit_kind") == "partial"]
    if partials:
        lines.append("★ partial residue %d건 — 직전 goal 훅이 평가 도중 중단됐다" % len(partials))
    if reclaimed:
        lines.append("만료 리스 회수: %d건" % len(reclaimed))
    if orphans:
        lines.append("고아 워크트리 %d개: %s" % (len(orphans), ", ".join(orphans[:2])))
    if stacks:
        lines.append("고아 compose 스택: %s" % ", ".join(stacks[:3]))
    failures = _recent_failures(root)
    if failures:
        lines.append("최근 실패 패턴:")
        lines.extend("  " + f for f in failures)
    if notes:
        lines.append("강등/주의: " + "; ".join(notes[:4]))

    return io.context("\n".join(lines), CONTEXT_CAP, hook_event_name="SessionStart")


# ── SessionEnd ──────────────────────────────────────────────────────────────
def session_end(io, project, state, goal, root: str, event: dict) -> int:
    session_id = str(event.get("session_id") or "")
    feature, st = active_feature(root, project, state, session_id)

    try:
        io.append_event(project.hook_events_path(root, os.environ.get("SDD_RUN_ID")),
                        {"type": "session_end", "at": io.now_iso(), "session_id": session_id,
                         "feature": feature or None,
                         "reason": event.get("reason") or event.get("source")})
    except OSError as exc:
        io.log("session-end: 이벤트 append 실패 (%s)" % exc, root)

    from lib import leases

    try:
        reclaimed = leases.reclaim_expired(root)
    except Exception as exc:  # noqa: BLE001
        reclaimed = []
        io.log("session-end: 리스 회수 실패 (%s)" % exc, root)

    # 미완 goal → residue. 세션이 사라졌으므로 루프도 무장 해제한다.
    try:
        g = goal.load(root)
    except goal.GoalError as exc:
        g = None
        io.log("session-end: goal.json 판독 불가 (%s)" % exc, root)
    if g and g.get("armed"):
        goal_id = str(g.get("goal_id") or "g_unknown")
        remaining = goal.issues_from_state(st)
        path = goal.write_residue(root, str(g.get("feature") or feature or ""), goal_id, "abort",
                                  conditions=list(g.get("last_results") or []),
                                  remaining=remaining,
                                  next_actions=["sdd build --resume 으로 이어서 실행한다"],
                                  iterations_used=int(g.get("turns_used") or 0),
                                  ceiling_applied=int(g.get("effective_max_turns") or 0),
                                  ceiling_source=str(g.get("ceiling_source") or "config"))
        g["armed"] = False
        g["exit_kind"] = "abort"
        g["ended_at"] = io.now_iso()
        try:
            goal.save(root, g)
            goal.clear_partial(root, goal_id)
        except OSError as exc:
            io.log("session-end: goal.json 저장 실패 (%s)" % exc, root)
        io.log("session-end: 미완 goal → residue %s" % path, root)

    if feature:
        stamp_active_context(io, root, feature, st, session_id,
                             str(event.get("reason") or event.get("source") or "end"))
    io.log("session-end: feature=%s 리스회수=%d" % (feature, len(reclaimed)), root)
    return 0


def stamp_active_context(io, root: str, feature: str, st, session_id: str, reason: str) -> str:
    """feature 섹션의 **기계가 아는 줄만** 갱신한다. 사용자 서술 슬롯은 건드리지 않는다(D-19)."""
    path = os.path.join(root, MEMORY_DIR, ACTIVE_CONTEXT)
    done, total = _task_counts(st)
    heading = "## %s" % feature
    machine = ["- 마지막 세션 종료: %s (session=%s, reason=%s)"
               % (io.now_iso(), session_id or "?", reason),
               "- 진행: phase=%s tasks %d/%d" % ((st or {}).get("phase") or "?", done, total)]
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        lines = ["# active-context", "",
                 "feature 별 섹션 배열. 기계는 종료 스탬프와 진행만 쓰고, 서술은 사용자가 쓴다.", ""]

    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index
            break
    if start is None:
        block = [heading] + machine + list(USER_SLOTS) + [""]
        lines = lines + ([""] if lines and lines[-1].strip() else []) + block
    else:
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if lines[index].startswith("## "):
                end = index
                break
        body = [ln for ln in lines[start + 1:end]
                if not ln.startswith("- 마지막 세션 종료:") and not ln.startswith("- 진행:")]
        lines = lines[:start + 1] + machine + body + lines[end:]
    try:
        io.atomic_write(path, "\n".join(lines).rstrip("\n") + "\n")
    except OSError as exc:
        io.log("session-end: active-context.md 갱신 실패 (%s)" % exc, root)
    return path


# ── PreCompact ──────────────────────────────────────────────────────────────
def pre_compact(io, project, state, goal, root: str, event: dict) -> int:
    session_id = str(event.get("session_id") or "")
    feature, st = active_feature(root, project, state, session_id)
    done, total = _task_counts(st)
    lines = ["# SDD compact memo", "",
             "생성 %s (trigger=%s)" % (io.now_iso(), event.get("trigger") or event.get("matcher")
                                       or "?"),
             "feature=%s phase=%s tasks %d/%d"
             % (feature or "(없음)", (st or {}).get("phase") or "?", done, total)]

    running = [t for t in ((st or {}).get("tasks") or [])
               if t.get("status") in ("running", "integrating", "needs-rebase")]
    if running:
        lines.append("진행 중 TID: " + ", ".join(
            "%s(%s slot=%s)" % (t.get("tid"), t.get("status"), t.get("slot") or "-")
            for t in running[:5]))

    lines.append("")
    lines.append("## 마지막 검증")
    last = ((st or {}).get("verify") or {}).get("last_run") or {}
    if last:
        lines.append("- verdict=%s run=%s report=%s"
                     % (last.get("verdict"), last.get("run_id"), last.get("report")))
    shown = 0
    try:
        g = goal.load(root)
    except goal.GoalError:
        g = None
    for rec in ((g or {}).get("last_results") or []):
        lines.append("- %s: `%s` exit=%s evidence=%s"
                     % (rec.get("id"), rec.get("cmd"), rec.get("last_exit"),
                        rec.get("evidence") or "(없음)"))
        shown += 1
        if shown >= 4:
            break
    if not shown:
        for ac in ((st or {}).get("acs") or [])[:4]:
            lines.append("- %s: `%s` status=%s evidence=%s"
                         % (ac.get("id"), ac.get("verify"), ac.get("status"),
                            ac.get("evidence") or "(없음)"))
            shown += 1
    if not shown and not last:
        lines.append("- (검증 기록 없음 — 재개 시 반드시 새로 실행한다)")

    unconsumed = goal.pending(root)
    lines.append("")
    lines.append("## 미소비 residue: %d건" % len(unconsumed))
    for res in unconsumed[:3]:
        lines.append("- %s exit_kind=%s issues=%d"
                     % (os.path.basename(str(res.get("path"))), res.get("exit_kind"),
                        len(res.get("remaining_issues") or [])))

    path = os.path.join(project.run_dir(root), MEMO_NAME)
    try:
        io.atomic_write(path, io.truncate("\n".join(lines) + "\n", MEMO_CAP))
    except OSError as exc:
        io.log("pre-compact: memo 를 쓸 수 없다 (%s)" % exc, root)
    return 0


# ── 진입점 ──────────────────────────────────────────────────────────────────
HANDLERS = {"session-start": session_start, "session-end": session_end,
            "pre-compact": pre_compact}


def main(argv) -> int:
    from lib import io, project

    name = str(argv[1] if len(argv) > 1 else "session-start").strip().lower()
    handler = HANDLERS.get(name)
    if handler is None:
        io.log("session: 미지 이벤트 %r" % name)
        return 0
    try:
        event = io.read_event()
    except Exception as exc:  # noqa: BLE001 — 관찰 훅은 세션을 막지 않는다
        io.log("session(%s): malformed hook payload (%s)" % (name, exc))
        return 0
    try:
        root = project.find_root(event.get("cwd"))
    except project.ProjectError as exc:
        io.log("session(%s): PROJECT 해석 실패 (%s)" % (name, exc))
        return 0
    if root is None:
        return 0

    from lib import goal, state

    return handler(io, project, state, goal, root, event)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except SystemExit:
        raise
    except BaseException as _exc:  # noqa: BLE001 — 관찰 훅 오류가 세션을 죽이면 안 된다
        try:
            sys.stderr.write("sdd session internal error: %s\n" % _exc)
        except BaseException:
            pass
    sys.exit(0)
