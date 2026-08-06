#!/usr/bin/env python3
"""Stop + StopFailure 훅 — 무인 실행의 심장 (§11.2, D-39 ~ D-42).

디스패처가 `stop` / `stop-failure` 를 `$1` 로 넘긴다.

**실측에 근거한 세 가지 금기**

1. `stop_hook_active` 를 **판정에 쓰지 않는다**(D-39/B14). 이 값은 첫 block 이후 같은 루프
   내내 true 로 유지되므로, 이것으로 종료를 결정하면 goal 루프가 정확히 1회 만에 끝나고
   max_turns/stagnation/ceiling/residue 경로가 전부 죽은 코드가 된다. 여기서는 goal.json 에
   **기록만** 한다.
2. `stopReason` 을 **읽지 않는다**(D-40/F-12). Stop 입력 스키마에 그런 필드가 없다. API 에러
   복구 신호는 StopFailure 가 남기는 `.sdd/run/goal-suspend` 마커로 받는다.
3. block 은 `{"decision":"block","reason":…}` + **exit 0** 이다. exit 2 는 stdout 을 버린다.

종료 판정은 **파싱된 진단**(exit code / JSON Pointer 값)에서 기계적으로 나온다. 모델의 완료
문장은 표시용이며 판정 권한이 없다(D-42, 반-목표 19).
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BLOCK_HEAD = "[SDD goal] 목표 조건이 아직 충족되지 않았다 — 계속한다"
NO_REPLAN = "재계획하지 말고 다음 항목을 실행하라. 계획을 다시 쓰는 것은 진전이 아니다."
REASON_CAP = 6000
CONTEXT_CAP = 2000


# ── 보조 ────────────────────────────────────────────────────────────────────
def _degrade(io, project, root: str, kind: str, message: str, **detail) -> None:
    """침묵 강등 금지 (D-04): degradations.json + 화면 양쪽에 남긴다."""
    path = os.path.join(project.run_dir(root, os.environ.get("SDD_RUN_ID")),
                        "degradations.json")
    try:
        current = io.read_json(path, default=[])
    except Exception:  # noqa: BLE001
        current = []
    if not isinstance(current, list):
        current = [current]
    current.append({"kind": kind, "message": message, "at": io.now_iso(), "detail": detail})
    try:
        io.write_json(path, current)
    except OSError:
        pass
    io.log("[goal] 강등 %s: %s" % (kind, message), root)


def _queue_head(goal, root: str, feature: str, limit: int = 3):
    """residue 큐 head. 훅은 **소비하지 않는다** — 소비는 러너/SessionStart 몫이다."""
    head = []
    for res in goal.pending(root, feature)[:limit]:
        for item in (res.get("remaining_issues") or []):
            if isinstance(item, dict) and item.get("severity") != "optional":
                head.append("%s → %s" % (item.get("summary"), item.get("suggested_action")))
            if len(head) >= limit:
                return head
    return head


def block_reason(io, goal, root: str, g: dict, results, turns: dict, feature: str) -> str:
    """BLOCK 본문 필수 구성: 조건 id + 명령 + exit + 증거 경로 + tail 20줄 + 큐 head + 지시."""
    lines = [BLOCK_HEAD,
             "turn %d/%d (ceiling_source=%s)" % (int(g.get("turns_used") or 0),
                                                 turns["effective"], turns["source"])]
    for r in results:
        if r.get("status") == goal.PASS:
            continue
        lines.append("")
        lines.append("[%s] %s" % (r.get("id"), r.get("status")))
        lines.append("  명령: %s" % (r.get("cmd") or "(없음)"))
        lines.append("  exit: %s (기대 %s)" % (r.get("exit"), r.get("expect_exit")))
        lines.append("  증거: %s" % (r.get("evidence") or "(없음)"))
        if r.get("reason"):
            # 무결론은 "왜 모르는지"가 본문이고, 그 밖은 스냅샷 인용/기록 경로다 (A1).
            label = "사유" if r.get("status") == goal.INCONCLUSIVE else "비고"
            lines.append("  %s: %s" % (label, r.get("reason")))
        if r.get("tail"):
            lines.append("  tail:")
            lines.extend("    " + t for t in str(r.get("tail")).splitlines()[-20:])
    head = _queue_head(goal, root, feature)
    if head:
        lines.append("")
        lines.append("미소비 residue 큐:")
        lines.extend("  - " + h for h in head)
    lines.append("")
    lines.append(NO_REPLAN)
    return io.truncate("\n".join(lines), REASON_CAP)


def _finish(io, goal, root: str, g: dict, feature: str, exit_kind: str, results, turns: dict,
            st, next_actions) -> str:
    """종료 경로 공통: armed=false + typed residue. residue 없는 종료는 unknown-exit 다."""
    g["armed"] = False
    g["exit_kind"] = exit_kind
    g["ended_at"] = io.now_iso()
    remaining = goal.issues_from_results(results) + goal.issues_from_state(st)
    path = goal.write_residue(root, feature, str(g.get("goal_id") or ""), exit_kind,
                              conditions=[goal.condition_record(r) for r in results],
                              remaining=remaining, next_actions=next_actions,
                              iterations_used=int(g.get("turns_used") or 0),
                              ceiling_applied=turns["effective"],
                              ceiling_source=turns["source"])
    io.log("[goal] 종료 exit_kind=%s residue=%s (%s)"
           % (exit_kind, path, goal.summarize(results)), root)
    return path


# ── StopFailure (fire-and-forget) ───────────────────────────────────────────
def handle_stop_failure(io, goal, root: str, event: dict) -> int:
    """출력도 exit code 도 런타임이 무시한다(F-13). 마커를 남기는 것 외에 할 수 있는 게 없다."""
    error = str(event.get("error") or "unknown")
    try:
        path = goal.suspend(root, error, details=event.get("error_details"))
        io.log("[goal] StopFailure(%s) → goal-suspend 기록: %s" % (error, path), root)
    except OSError as exc:
        io.log("[goal] goal-suspend 를 쓸 수 없다: %s" % exc, root)
    return 0


# ── Stop (§11.2 S1~S7) ──────────────────────────────────────────────────────
def handle_stop(io, project, goal, snapshot, state, root: str, event: dict) -> int:
    # S1 ────────────────────────────────────────────────────────────────────
    try:
        g = goal.load(root)
    except goal.GoalError as exc:
        moved = goal.quarantine(root)
        _degrade(io, project, root, "goal-malformed", str(exc), quarantined=moved)
        goal.write_residue(root, "", "g_unknown", "inconclusive",
                           remaining=[goal.issue("goal.json 을 판독할 수 없다: %s" % exc,
                                                 "sdd goal --off 후 조건을 다시 건다",
                                                 source="goal")],
                           next_actions=["goal.json 을 다시 만든다"])
        return 0
    if not g or not g.get("armed"):
        return 0

    # S2 ── 복구 신호는 stopReason 이 아니라 마커다 (D-40) ───────────────────
    suspended = goal.consume_suspend(root)
    if suspended is not None:
        io.log("[goal] goal-suspend 소비 (error=%s, expired=%s) — 이번 턴은 그냥 보낸다"
               % (suspended.get("error"), suspended.get("expired")), root)
        return 0

    feature = str(g.get("feature") or "")
    if not feature:
        feature = project.active_feature(root, str(event.get("session_id") or "")) or ""
    try:
        cfg = project.load_config(root)
    except project.ProjectError as exc:
        cfg = {}
        _degrade(io, project, root, "config-unreadable", str(exc))

    # ★ 기록만 한다. 판정에 쓰면 루프가 1회 만에 끝난다 (D-39/B14).
    g["stop_hook_active_seen"] = bool(event.get("stop_hook_active"))
    g["last_stop_at"] = io.now_iso()
    g["session_id"] = event.get("session_id") or g.get("session_id")

    turns = goal.effective_turns(cfg, runtime_cap=_goal_runtime_cap(g))
    g["runtime_block_cap"] = turns["runtime_cap"]
    g["effective_max_turns"] = turns["effective"]
    g["ceiling_source"] = turns["source"]
    if turns["mismatch"] and not g.get("cap_mismatch_reported"):
        g["cap_mismatch_reported"] = True
        _degrade(io, project, root, "goal-cap-mismatch",
                 "config.goal.max_turns=%d 와 런타임 연속 block 캡=%d 이 다르다 → 실효 %d 회"
                 % (turns["config_max"], turns["runtime_cap"], turns["effective"]),
                 env=goal.RUNTIME_CAP_ENV)

    goal_id = str(g.get("goal_id") or "g_unknown")
    st = state.load_or_none(root, feature) if feature else None

    # S3 ── ★ write-ahead: 평가 **전에** partial residue 를 먼저 쓴다 ─────────
    used_before = int(g.get("turns_used") or 0)
    try:
        goal.write_partial(root, feature, goal_id,
                           conditions=[{"id": c.get("id"), "cmd": c.get("cmd") or c.get("path")}
                                       for c in (g.get("conditions") or [])
                                       if isinstance(c, dict)],
                           remaining=goal.issues_from_state(st),
                           iterations_used=used_before,
                           ceiling_applied=turns["effective"],
                           ceiling_source=turns["source"])
    except OSError as exc:
        _degrade(io, project, root, "partial-residue-failed", str(exc))

    try:
        tree = snapshot.tree_key(root)
    except Exception as exc:  # noqa: BLE001 — 키를 못 만들면 캐시만 못 쓴다
        tree = "notree" + snapshot.UNBOUNDED
        _degrade(io, project, root, "tree-key-failed", str(exc))
    results = goal.evaluate(g, root=root, tree=tree, config=cfg)

    # S4 ────────────────────────────────────────────────────────────────────
    fp = goal.fingerprint(results, tree)
    inconclusive = [r["id"] for r in results if r["status"] == goal.INCONCLUSIVE]
    repeat_inc = sorted(set(inconclusive) & set(g.get("last_inconclusive") or []))

    # S6 ── ★ 센티널은 평가 **이후에** 기록한다 ─────────────────────────────
    g["turns_used"] = used_before + 1
    g["fingerprints"] = (list(g.get("fingerprints") or []) + [fp])[-goal.MAX_FINGERPRINTS:]
    g["last_inconclusive"] = inconclusive
    g["last_tree_key"] = tree
    g["last_results"] = [goal.condition_record(r) for r in results]

    stagnation_n = int(g.get("stagnation_n") or goal.DEFAULT_STAGNATION_N)
    wall_limit = float((g.get("ceiling") or {}).get("max_wall_s") or goal.DEFAULT_MAX_WALL_S)
    started = io.parse_iso(g.get("started_at") or g.get("created_at"))
    elapsed = None if started is None else max(0.0, time.time() - started)

    # S5 ── 전순서 (a → e) ──────────────────────────────────────────────────
    decision, payload = "block", ""
    if inconclusive and repeat_inc:                                        # (a) 2연속
        decision = "inconclusive"
    elif inconclusive:                                                     # (a) 1회차
        decision = "context"
    elif all(r["status"] == goal.PASS for r in results):                   # (b)
        decision = "done"
    elif goal.stagnant(g["fingerprints"], stagnation_n):                   # (c)
        decision = "stagnation"
    elif used_before + 1 >= turns["effective"] or (elapsed is not None and elapsed > wall_limit):
        decision = "ceiling"                                               # (d)

    if decision == "done":
        g["armed"] = False
        g["exit_kind"] = "done"
        g["ended_at"] = io.now_iso()
        io.write_json(goal.done_path(root),
                      {"schema": goal.SCHEMA, "goal_id": goal_id, "feature": feature,
                       "at": io.now_iso(), "turns_used": g["turns_used"],
                       "tree_key": tree, "fingerprint": fp,
                       "conditions": [goal.condition_record(r) for r in results]})
        io.log("[goal] 모든 조건 PASS → 종료 (%s)" % goal.summarize(results), root)
    elif decision == "inconclusive":
        _finish(io, goal, root, g, feature, "inconclusive", results, turns, st,
                ["무결론 조건 %s 를 사람이 확인한다" % ", ".join(repeat_inc)])
    elif decision == "stagnation":
        _finish(io, goal, root, g, feature, "stagnation", results, turns, st,
                ["같은 접근을 재시도하지 않는다 — 컨텍스트 격리된 sdd-critic (effort: max) 으로 escalation"])
    elif decision == "ceiling":
        _finish(io, goal, root, g, feature, "ceiling", results, turns, st,
                ["ceiling %d 회 소진. sdd build --resume 으로 이어서 실행한다" % turns["effective"]])
    elif decision == "context":
        payload = ("[SDD goal] 무결론 조건: %s. 도구 실패는 승인이 아니다 — "
                   "같은 조건이 다음 턴에도 무결론이면 residue 를 남기고 종료한다.\n%s"
                   % (", ".join(inconclusive), goal.summarize(results)))
    else:
        payload = block_reason(io, goal, root, g, results, turns, feature)

    try:
        goal.save(root, g)
    except OSError as exc:
        _degrade(io, project, root, "goal-save-failed", str(exc))
    goal.clear_partial(root, goal_id)   # 정상 종료 — write-ahead 흔적을 지운다

    if decision == "context":
        return io.context(payload, CONTEXT_CAP, hook_event_name="Stop")
    if decision == "block":
        return io.block(payload)
    return 0


def _goal_runtime_cap(g: dict):
    """goal.json 에 이미 기록된 런타임 캡이 있으면 그것을 쓴다(러너가 관측한 값)."""
    value = g.get("runtime_block_cap")
    return value if isinstance(value, int) and value > 0 else None


def main(argv) -> int:
    from lib import io, project

    event_name = str(argv[1] if len(argv) > 1 else "stop").strip().lower()
    try:
        event = io.read_event()
    except Exception as exc:  # noqa: BLE001 — 페이로드 불량으로 세션을 죽이지 않는다
        io.log("stop: malformed hook payload — 판정하지 않는다 (%s)" % exc)
        return 0
    try:
        root = project.find_root(event.get("cwd"))
    except project.ProjectError as exc:
        io.log("stop: PROJECT 해석 실패 — 판정하지 않는다 (%s)" % exc)
        return 0
    if root is None:
        return 0   # 미설치 스코프 = 유일한 문서화된 fail-open

    from lib import goal, snapshot, state

    if event_name == "stop-failure":
        return handle_stop_failure(io, goal, root, event)
    return handle_stop(io, project, goal, snapshot, state, root, event)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except SystemExit:
        raise
    except BaseException as _exc:  # noqa: BLE001 — 훅 오류가 세션을 죽이면 안 된다
        try:
            sys.stderr.write("sdd stop internal error: %s\n" % _exc)
        except BaseException:
            pass
    sys.exit(0)
