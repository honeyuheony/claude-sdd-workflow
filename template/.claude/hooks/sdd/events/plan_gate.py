#!/usr/bin/env python3
"""PreToolUse / ExitPlanMode 게이트 (§6.4, D-11, D-13, D-22).

불변식 4개:
  * state.json 을 **읽지 않는다**. 권위는 specs/*/review/part-N.json + plan.md 실측 해시다.
  * 어떤 상태도 **쓰지 않는다**(D-22). 전이는 PostToolUse plan_record 가 한다.
  * 어떤 경로에서도 명시 허용 결정을 내지 않는다(D-11) — 명시 허용은 permission request 를
    건너뛰어 plannotator 훅을 무력화한다.
  * 예외·파싱 실패·부재는 전부 DENY 로 귀결된다. 유일한 fail-open 은 하네스 미설치(root None).

"통과" 는 침묵이 아니라 PASS_SENTINEL 이다: 디스패처가 게이팅 이벤트의 빈 stdout 을 하드 deny 로
처리하므로(sdd-hook.sh) 통과를 명시적으로 말해야 한다. 이것은 런타임에 나가는 판정이 아니다 —
디스패처가 삼키고 런타임에는 빈 stdout 이 전달되므로 D-11(명시 allow 금지)과 양립한다.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 프롬프트가 뜰 수 없는 모드. plannotator 백엔드는 PermissionRequest 훅으로 동작하므로
# 이 모드에서는 리뷰 자체가 발생하지 않는다. 바이너리 실측 모드명: default/acceptEdits/plan/
# bypassPermissions — 이 중 승인 프롬프트를 전부 건너뛰는 것은 bypassPermissions 뿐이다.
NO_PROMPT_MODES = ("bypassPermissions",)
PASS_SENTINEL = '{"sddHookDecision":"pass"}'
HEAD = "[SDD plan-gate] 거부: 계획 승인 게이트"


def _pass() -> int:
    sys.stdout.write(PASS_SENTINEL)
    sys.stdout.flush()
    return 0


def _ticket(plan, root: str, session_id: str):
    """유효한 1회용 티켓이 있으면 (part, data). 소비는 plan_record 가 한다 (D-15)."""
    from lib import io

    for part in plan.PARTS:
        path = plan.ticket_path(root, session_id, part)
        if not os.path.exists(path):
            continue
        try:
            data = io.read_json(path, default=None)
        except Exception:
            return None  # 손상된 티켓은 통과권이 아니다 (fail-closed)
        if not isinstance(data, dict):
            return None
        if int(data.get("part") or 0) != part:
            return None
        if io.expired(data.get("expires_at")):
            return None
        return part, data
    return None


def _backend(project, root: str, session_id: str) -> str:
    cfg = project.load_config(root)
    declared = str(((cfg.get("review") or {}).get("backend") or "auto")).lower()
    if declared in ("plannotator", "native"):
        return declared
    from lib import io

    for path in (os.path.join(project.session_dir(root, session_id), "caps.json"),
                 os.path.join(project.run_dir(root), "caps.json")):
        try:
            caps = io.read_json(path, default=None)
        except Exception:
            continue
        if isinstance(caps, dict) and "plannotator" in caps:
            return "plannotator" if caps.get("plannotator") else "native"
    return "native"


def _deny_body(plan, statuses, feature: str, root: str) -> str:
    return "\n".join([
        HEAD, "",
        "  feature   : %s" % feature,
        "  plan      : %s" % os.path.relpath(plan.plan_path(root, feature), root),
        "",
        plan.format_part_table(statuses), "",
        "4개 파트가 전부 approved 이고 승인 해시가 현재 본문과 일치해야 계획 모드를 나갈 수 있다.",
        "승인 레코드는 모델이 쓸 수 없다 — PostToolUse 훅만 기록한다(D-12).",
        "복구: 위 표의 조치를 수행한 뒤 다시 ExitPlanMode 를 호출하라.",
    ])


def main() -> int:
    from lib import io, project

    try:
        event = io.read_event()
    except Exception as exc:
        return io.deny("%s\n\n  malformed hook payload: %s" % (HEAD, exc))

    if event.get("tool_name") not in (None, "", "ExitPlanMode"):
        return _pass()  # 매처가 잘못 걸린 경우. 우리 관할이 아니다.

    try:
        root = project.find_root(event.get("cwd"))
    except project.ProjectError as exc:
        return io.deny("%s\n\n  %s" % (HEAD, exc))
    if root is None:
        return _pass()  # 1. 하네스 미설치 스코프 — 문서화된 유일한 fail-open

    session_id = str(event.get("session_id") or "")
    try:
        feature = project.active_feature(root, session_id)
    except Exception as exc:
        return io.deny("%s\n\n  활성 feature 를 읽을 수 없다: %s" % (HEAD, exc))
    if not feature:
        return _pass()  # 2. 비-SDD plan. 게이트 대상이 아니다.

    from lib import plan

    mode = str(event.get("permission_mode") or "")
    backend = _backend(project, root, session_id)
    degraded = backend == "plannotator" and mode in NO_PROMPT_MODES

    ticket = _ticket(plan, root, session_id)
    if ticket is not None:
        part, data = ticket
        if degraded:
            # 로깅된 강등으로 끝내지 않는다: 리뷰 사이클 제출은 프롬프트가 있어야 성립한다.
            io.log("plan-gate 강등: backend=plannotator, permission_mode=%s, feature=%s part=%s"
                   % (mode, feature, part), root)
            return io.deny("\n".join([
                HEAD, "",
                "  permission_mode : %s" % mode,
                "  backend         : plannotator",
                "",
                "이 모드에서는 승인 프롬프트가 뜨지 않아 plannotator 리뷰가 발생할 수 없다.",
                "Part %d 제출을 기계적으로 보증할 수 없으므로 거부한다." % part,
                "복구: 대화형 세션(permission_mode=default)에서 /sdd:review %d 를 다시 실행하라." % part,
            ]))
        io.log("plan-gate 통과: 사이클 제출 티켓 part=%s round=%s feature=%s"
               % (part, data.get("round"), feature), root)
        return _pass()  # 3. 티켓 유효 — 소비는 plan_record 가 한다

    try:
        md = plan.read_plan(root, feature)
    except plan.PlanError as exc:
        return io.deny("%s\n\n  %s" % (HEAD, exc))

    try:
        statuses = plan.part_status(root, feature, md)
    except Exception as exc:
        return io.deny("%s\n\n  승인 레코드를 판정할 수 없다: %s" % (HEAD, exc))

    if plan.all_approved(statuses):
        if degraded:
            io.log("plan-gate 고지: 승인 레코드가 native/비대화형 경로로 생성됨 (feature=%s)"
                   % feature, root)
        return _pass()  # 4. 전부 approved + 해시 일치 — 상태 전이는 하지 않는다(D-22)

    return io.deny(_deny_body(plan, statuses, feature, root))  # 5.


def _fail_closed(exc: BaseException) -> int:
    """import 실패까지 포함해 무엇이 터져도 deny JSON 한 개만 남긴다."""
    try:
        from lib import io

        return io.deny("%s\n\n  sdd plan-gate internal error: %s" % (HEAD, exc))
    except BaseException:
        sys.stdout.write('{"hookSpecificOutput":{"hookEventName":"PreToolUse",'
                         '"permissionDecision":"deny","permissionDecisionReason":'
                         '"[SDD plan-gate] 내부 오류 — fail-closed"}}')
        return 0


if __name__ == "__main__":
    try:
        _rc = main()
    except SystemExit:
        raise
    except BaseException as _exc:  # noqa: BLE001 — 게이팅 훅은 무엇이 터져도 DENY 여야 한다
        _rc = _fail_closed(_exc)
    sys.exit(_rc)
