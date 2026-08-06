"""PreToolUse write-guard — §6.2 10단계. matcher `Write|Edit|MultiEdit|NotebookEdit`.

이 파일의 모든 실패 경로는 DENY 로 귀결된다. 그래서 import 조차 함수 안에서 한다 —
`lib` 이 깨져도 stdout 에 deny JSON 이 나가야 하기 때문이다(매니페스트 §4.2, B16).
"통과" 는 침묵이 아니라 PASS_SENTINEL 이다: 디스패처가 "게이팅 이벤트의 빈 stdout" 을
하드 deny 로 처리하므로 통과를 명시적으로 말해야 한다(sdd-hook.sh 참조).
"""

from __future__ import annotations

import sys

WATCHDOG_S = 5
PASS_SENTINEL = '{"sddHookDecision":"pass"}'

# §6.3 무조건 deny — 무장 여부·리스 종류와 무관. bash_guard 가 이 목록을 그대로 import 한다.
HARNESS_GLOBS = (".claude/hooks/**", ".claude/agents/sdd/**", ".claude/skills/sdd/**",
                 ".claude/commands/sdd/**", ".claude/settings.json", ".claude/scripts/**",
                 ".sdd/**")
RECORD_GLOBS = ("specs/*/review/**", "specs/*/verify/**", "specs/*/state-snapshot.json")
FORBIDDEN_GLOBS = HARNESS_GLOBS + RECORD_GLOBS

# 무장 중 `SDD_LEASE` 없는(=메인 세션) 쓰기가 허용되는 유일한 집합 (§6.2 6단계)
MAIN_SESSION_GLOBS = ("specs/*/plan.md", "specs/*/session-log.md", "specs/_memory/**")

PATH_KEYS = ("file_path", "notebook_path")


# ── 출력 (lib 에 의존하지 않는다) ──────────────────────────────────────────
def _emit(payload: str) -> int:
    try:  # 로케일이 C 면 stdout 이 ascii 라 한국어 deny 사유가 통째로 날아간다
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout.write(payload)
    sys.stdout.flush()
    return 0


def _deny(reason: str) -> int:
    import json
    return _emit(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason}}, ensure_ascii=False))


def _pass() -> int:
    return _emit(PASS_SENTINEL)


def _watchdog(seconds: int) -> None:
    import signal

    def _blow(_signum, _frame):
        raise TimeoutError("write-guard 내부 워치독 %d초 초과" % seconds)

    try:  # 메인 스레드가 아니면 알람을 못 건다. 그때는 디스패처 타임아웃이 바깥 방어선이다.
        signal.signal(signal.SIGALRM, _blow)
        signal.alarm(seconds)
    except (ValueError, AttributeError, OSError):
        pass


def _hooks_dir() -> str:
    import os
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── 경로 헬퍼 (bash_guard 도 쓴다) ────────────────────────────────────────
def slot_base(target: str) -> str:
    """target 이 워크트리 슬롯 안이면 그 슬롯 경로. 아니면 빈 문자열."""
    import os
    parts = os.path.abspath(target).split(os.sep)
    for i in range(len(parts) - 2):
        if parts[i] == ".sdd" and parts[i + 1] == "worktrees":
            return os.sep.join(parts[:i + 3])
    return ""


def repo_rel(root: str, target: str):
    """§6.3 검사용 레포 상대경로. 슬롯 안이면 **슬롯 기준**이다.

    슬롯 기준으로 접지 않으면 슬롯 안의 모든 쓰기가 `.sdd/**` 에 걸려버린다.
    """
    import os
    base = slot_base(target) or root
    rel = os.path.relpath(os.path.abspath(target), base).replace(os.sep, "/")
    return None if rel == ".." or rel.startswith("../") else rel


def forbidden_reason(root: str, target: str, leases):
    """§6.3 무조건 deny. 해당하면 사유 문자열, 아니면 None."""
    rel = repo_rel(root, target)
    if rel is None:
        return None
    if leases.match(rel, HARNESS_GLOBS):
        return ("하네스 자가수정 금지: 모델 도구는 하네스 파일을 쓸 수 없다\n"
                "  대상 : %s\n"
                "  손대야 한다면 하네스 레포에서 고치고 `sdd doctor --update` 로 배포한다." % rel)
    if leases.match(rel, RECORD_GLOBS):
        return ("승인 레코드는 모델이 쓸 수 없다 (D-12)\n"
                "  대상 : %s\n"
                "  승인은 ExitPlanMode 를 거쳐야 한다. `/sdd:review <N>` 를 쓴다." % rel)
    return None


def _targets(tool_input: dict, cwd: str):
    import os
    raw = []
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            raw.append(value)
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("file_path"), str):
            raw.append(edit["file_path"])
    out = []
    for item in raw:
        path = os.path.expanduser(item)
        if not os.path.isabs(path):
            path = os.path.join(cwd, path)
        path = os.path.realpath(path)
        if path not in out:
            out.append(path)
    return out


def _under(target: str, base: str) -> bool:
    import os
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _show(root: str, path: str) -> str:
    import os
    rel = os.path.relpath(path, root)
    return path if rel.startswith("..") else rel


def _record(root, kind: str, event: dict, feature) -> None:
    try:
        import os
        from lib import io, project
        payload = {"type": kind, "at": io.now_iso(),
                   "session_id": str(event.get("session_id") or "")}
        if feature:
            payload["feature"] = feature
        io.append_event(project.hook_events_path(root, os.environ.get("SDD_RUN_ID")), payload)
    except Exception:
        pass  # 계측 실패가 게이트 판정을 바꾸면 안 된다


# ── 거부 메시지 (§6.5 확정 포맷) ──────────────────────────────────────────
def _scope_message(root, res, lease, rel, target) -> str:
    import posixpath
    writes = "\n".join("    - %s" % w for w in res.writes) or "    (선언 없음)"
    parent = posixpath.dirname(rel)
    expected = (parent + "/**") if parent else rel
    return ("[SDD write-lease] 거부: 선언되지 않은 경로 쓰기\n\n"
            "  task       : %s  (feature %s)\n"
            "  lease      : %s\n"
            "  owner root : %s\n"
            "  대상        : %s\n"
            "  선언 writes :\n%s\n\n"
            "이 태스크는 위 glob 밖을 쓸 수 없다. 선택지는 둘뿐이다:\n"
            "  1) 범위 밖 작업이면 → 편집을 중단하고 결과 스키마 blockers[] 에 보고한다:\n"
            "     {\"parameter\":\"writes\",\"expected\":\"%s\",\"rationale\":\"…\"}\n"
            "  2) 선언이 잘못된 것이면 → plan.md Part 3 의 %s writes: 를 고쳐야 하고,\n"
            "     그것은 Part 3 재승인 대상이다.\n"
            "lease 파일을 직접 편집하는 것은 거부된다."
            % (lease.get("tid"), lease.get("feature"), _show(root, res.path or ""),
               _show(root, res.root or ""), _show(root, target), writes,
               expected, lease.get("tid")))


# ── 본체 ──────────────────────────────────────────────────────────────────
def _run() -> int:
    import os
    hooks = _hooks_dir()
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    from lib import io, leases, project

    # 1. stdin
    try:
        event = io.read_event()
    except Exception as exc:
        return _deny("malformed hook payload: %s" % exc)
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return _deny("malformed hook payload: tool_input 이 JSON 객체가 아니다")
    cwd = str(event.get("cwd") or os.getcwd())

    # 2. PROJECT (D-18). 미설치만 fail-open 이다.
    try:
        root = project.find_root(cwd)
    except project.ProjectError as exc:
        return _deny("%s\n  복구: `sdd doctor` 로 `.sdd/.root` 존재·내용을 확인한다." % exc)
    if root is None:
        return _pass()

    # 3. targets
    targets = _targets(tool_input, cwd)
    if not targets:
        return _deny("malformed hook payload: 편집 대상 경로가 없다 (tool=%s)"
                     % event.get("tool_name"))

    # 4. 무조건 deny (§6.3)
    for target in targets:
        reason = forbidden_reason(root, target, leases)
        if reason:
            _record(root, "denied_write", event, None)
            return _deny(reason)

    # 5. ARMED
    try:
        enforce = project.armed(root)
    except project.ProjectError as exc:
        return _deny("enforce.json 을 읽을 수 없음 — 무장 여부를 판정할 수 없다: %s\n"
                     "  복구: `sdd build --abort`" % exc)
    if enforce is None:
        return _pass()  # 단독 대화형 편집을 막지 않는다 (D-09)

    # 6. LEASE (D-21 — 키는 cwd 가 아니라 SDD_LEASE 다)
    res = leases.resolve()
    if res.status == leases.STATUS_UNSET:
        for target in targets:
            rel = repo_rel(root, target)
            if rel is None or not leases.match(rel, MAIN_SESSION_GLOBS):
                _record(root, "denied_write", event, None)
                return _deny("무장 중에는 태스크만 쓴다. 복구: sdd build --abort\n"
                             "  대상 : %s\n"
                             "  메인 세션이 무장 중에 쓸 수 있는 것은 %s 뿐이다.\n"
                             "  빌드가 끝나기를 기다리거나, 비정상 종료 잔재면 위 복구 명령을 쓴다."
                             % (_show(root, target), ", ".join(MAIN_SESSION_GLOBS)))
        return _pass()
    if not res.ok:
        _record(root, "denied_write", event, None)
        return _deny("lease 파일을 읽을 수 없음 / 만료됨 — %s\n"
                     "  SDD_LEASE : %s\n"
                     "  복구: `sdd status <TID> --why` 로 확인 후 `sdd build --resume`"
                     % (res.reason, res.path or os.environ.get("SDD_LEASE")))

    # 7. OWNER_ROOT — 리스가 루트를 정한다
    lease = res.lease or {}
    owner = res.root or ""
    rels = []
    for target in targets:
        if not _under(target, owner):
            _record(root, "denied_write", event, lease.get("feature"))
            return _deny("이 태스크는 자기 워크트리 밖을 쓸 수 없다\n"
                         "  owner root : %s\n"
                         "  대상        : %s\n"
                         "  소유 루트 상대 경로로 다시 쓴다. 프롬프트에 프로젝트 절대경로가\n"
                         "  들어 있으면 그것이 원인이다." % (owner, target))
        rels.append(os.path.relpath(target, owner).replace(os.sep, "/"))

    # 8. 예산 (부작용 없는 사전 검사)
    budget = lease.get("budget") or {}
    cap = int(budget.get("tool_calls") or 0)
    used = int(budget.get("tool_calls_used") or 0)
    if cap and used + len(rels) > cap:
        _record(root, "denied_write", event, lease.get("feature"))
        return _deny("budget 초과 (tool_calls / edits_per_file): tool_calls %d/%d\n"
                     "  한 번 더 고치면 되는 상황이 아니다. blockers[] 로 보고하고 접근을 바꾼다."
                     % (used + len(rels), cap))
    for rel in rels:
        reason = leases.check_budget(lease, rel)
        if reason:
            _record(root, "denied_write", event, lease.get("feature"))
            return _deny("budget 초과 (tool_calls / edits_per_file): %s\n"
                         "  한 번 더 고치면 되는 상황이 아니다. blockers[] 로 보고하고 접근을 바꾼다."
                         % reason)

    # 9. 멤버십 → 카운터 증가 + heartbeat (원자)
    try:
        for rel, target in zip(rels, targets):
            if not leases.match(rel, res.writes):
                _record(root, "denied_write", event, lease.get("feature"))
                return _deny(_scope_message(root, res, lease, rel, target))
    except leases.GlobSyntaxError as exc:
        return _deny("리스 writes glob 문법 오류 — 검사 불가 = 거부: %s" % exc)
    try:
        for rel in rels:
            leases.bump_budget(res.path, rel)
    except leases.BudgetExceeded as exc:
        _record(root, "denied_write", event, lease.get("feature"))
        return _deny("budget 초과 (tool_calls / edits_per_file): %s" % exc.reason)
    return _pass()


def main(_argv=None) -> int:
    try:
        _watchdog(WATCHDOG_S)
        return _run()
    except BaseException as exc:  # 10. 어떤 예외도 DENY 로 접는다
        return _deny("sdd write-guard internal error: %s: %s" % (type(exc).__name__, exc))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
