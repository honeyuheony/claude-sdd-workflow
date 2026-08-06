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
#
# `.claude/settings.json` 만 막는 것은 구멍이었다. 런타임 설정 우선순위는 실측으로
#   userSettings < projectSettings < localSettings < flagSettings < policySettings
# 이라 `.claude/settings.local.json` 이 `.claude/settings.json` 을 **이긴다**. 거기
# `env.SDD_PROJECT_DIR` 한 줄만 넣으면 가드가 엉뚱한 루트를 PROJECT 로 잡아 통째로
# 무장해제된다. `.mcp.json` / `.claude/agents/**` / `.claude/plugins/**` 도 같은 등급의
# 실행 표면이다 — 모델이 스스로 도구·훅·에이전트를 늘릴 수 있으면 하네스는 없는 것과 같다.
# 그래서 `.claude/**` 전체와 `.mcp.json` 을 접두 glob 으로 접는다.
HARNESS_GLOBS = (".claude/**", ".mcp.json", ".mcp/**", ".sdd/**")
#: 위 glob 들의 **최상위 디렉토리**. `**` 는 1세그먼트 이상을 요구하므로 디렉토리 자체
#: (`rsync -a evil/ .claude/`, `tar -C .claude`)는 따로 잡아야 한다.
HARNESS_AREA_DIRS = (".claude", ".sdd", ".mcp")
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


# 리스 해석 실패는 원인마다 복구 방법이 다르다. 한 문장으로 뭉뚱그리면
# "만료됐다" 는 거짓 원인과 존재하지 않는 복구 명령을 인쇄하게 된다.
def _lease_failure_message(res) -> str:
    import os
    import lib.leases as _lz
    path = res.path or os.environ.get("SDD_LEASE") or "(SDD_LEASE 미설정)"
    if res.status == _lz.STATUS_MISSING:
        cause = "리스 파일이 사라졌다 (빌드가 중단됐거나 잔재가 정리됐다)"
        fix = "`sdd status --json` 으로 런 상태를 확인하고, 무장 잔재면 `sdd build --abort`"
    elif res.status == _lz.STATUS_EXPIRED:
        cause = "리스 TTL 이 지났다"
        fix = "`sdd build --abort` 로 잔재를 정리한 뒤 빌드를 다시 실행한다"
    elif "writes" in (res.reason or ""):
        cause = "이 태스크에 선언된 write-set 이 없다"
        fix = "plan.md Part 3 의 해당 태스크에 `writes:` 를 채우거나 태스크를 지운다"
    else:
        cause = "리스를 해석할 수 없다"
        fix = "`sdd status --json` 으로 확인하고, 복구가 안 되면 `sdd build --abort`"
    return ("리스 해석 실패 — %s.\n  사유: %s\n  SDD_LEASE : %s\n  복구: %s"
            % (cause, res.reason, path, fix))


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
def slot_base(target: str, root: str = "") -> str:
    """target 이 워크트리 슬롯 안이면 그 슬롯 경로. 아니면 빈 문자열.

    판정 자체는 `lib/project.slot_base` 한 곳에만 있다 (M7). 여기는 호출 지점을 안 바꾸려는
    얇은 위임이다.
    """
    from lib import project
    return project.slot_base(root, target)


def repo_rel(root: str, target: str):
    """§6.3 검사용 레포 상대경로. 슬롯 안이면 **슬롯 기준**이다.

    슬롯 기준으로 접지 않으면 슬롯 안의 모든 쓰기가 `.sdd/**` 에 걸려버린다.
    """
    import os
    base = slot_base(target, root) or root
    rel = os.path.relpath(os.path.abspath(target), base).replace(os.sep, "/")
    return None if rel == ".." or rel.startswith("../") else rel


def harness_area_reason(root: str, target: str):
    """대상이 하네스 디렉토리 **자체**(`.claude`, `.sdd`)인가. glob 이 못 잡는 한 칸이다."""
    rel = repo_rel(root, target)
    if rel is None or rel not in HARNESS_AREA_DIRS:
        return None
    return ("하네스 자가수정 금지: 하네스 디렉토리 자체를 겨냥한 명령은 판정할 수 없다\n"
            "  대상 : %s\n"
            "  하네스는 하네스 레포에서 고치고 `sdd doctor --update` 로 배포한다." % rel)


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

    # 2. targets — PROJECT 보다 먼저 모은다. 스코프는 cwd 가 아니라 **대상**이기 때문이다.
    targets = _targets(tool_input, cwd)
    if not targets:
        return _deny("malformed hook payload: 편집 대상 경로가 없다 (tool=%s)"
                     % event.get("tool_name"))

    # 3. PROJECT (D-18). 미설치만 fail-open 이다.
    #    cwd 를 프로젝트 밖에 두고 file_path 만 절대경로로 주는 우회를 막으려고, cwd 로 못
    #    찾으면 각 대상 경로의 조상에서 다시 찾는다.
    try:
        root = project.find_root_for(cwd, targets)
    except project.ProjectError as exc:
        return _deny("%s\n  복구: `sdd doctor` 로 `.sdd/.root` 존재·내용을 확인한다." % exc)
    if root is None:
        return _pass()

    # 4. 무조건 deny (§6.3)
    for target in targets:
        reason = forbidden_reason(root, target, leases) or harness_area_reason(root, target)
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
        return _deny(_lease_failure_message(res))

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
