#!/usr/bin/env python3
"""PreToolUse / ExitPlanMode 게이트 (§6.4, D-11, D-13, D-22).

불변식 4개:
  * state.json 을 **읽지 않는다**. 권위는 specs/*/review/gate-<id>.json + plan.md 실측 해시다.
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

PASS_SENTINEL = '{"sddHookDecision":"pass"}'
HEAD = "[SDD plan-gate] 거부: 계획 승인 게이트"

# 이 게이트는 **리뷰 화면을 띄우지 않는다.** 한때 "권한 프롬프트가 사람에게 가지 않는
# 모드에서는 게이트가 plannotator 를 직접 몬다" 는 경로가 있었으나 걷어냈다. 이유 둘:
#   1. 실측상 발화하지 않았다. ExitPlanMode 시점의 `permission_mode` 는 **언제나 `'plan'`**
#      이다(플랜모드 자체가 하나의 권한 모드다). 그래서 모드 분기가 한 번도 참이 되지 않았다.
#   2. 값이 없었다. 화면을 어디에 띄울지는 메인 세션이 판단하면 되는 일이고(로컬이면
#      plannotator, 원격·모바일이면 Artifact), **승인 신호는 어느 쪽이든 ExitPlanMode 하나**다.
# 사용자 입장에서 할 일은 "보고 승인한다" 뿐이고, 그 신호는 환경과 무관하게 동일하다.


def _pass() -> int:
    sys.stdout.write(PASS_SENTINEL)
    sys.stdout.flush()
    return 0


def _ticket(plan, root: str, session_id: str):
    """유효한 1회용 티켓이 있으면 (gate, data). 소비는 plan_record 가 한다 (D-15)."""
    from lib import io

    for gate in plan.GATES:
        path = plan.ticket_path(root, session_id, gate)
        if not os.path.exists(path):
            continue
        try:
            data = io.read_json(path, default=None)
        except Exception:
            return None  # 손상된 티켓은 통과권이 아니다 (fail-closed)
        if not isinstance(data, dict):
            return None
        # 게이트 id 는 **문자열**이다. 여기서 int() 로 읽으면 언제나 0 이 되어 이 검사가
        # 통째로 무효화된다 — 티켓 파일명과 내용의 불일치를 잡는 것이 이 줄의 전부다.
        if str(data.get("gate") or "").strip().upper() != gate:
            return None
        if io.expired(data.get("expires_at")):
            return None
        return gate, data
    return None



def _deny_body(plan, statuses, feature: str, root: str) -> str:
    return "\n".join([
        HEAD, "",
        "  feature   : %s" % feature,
        "  plan      : %s" % os.path.relpath(plan.plan_path(root, feature), root),
        "",
        plan.format_gate_table(statuses), "",
        "게이트 A(Part 1)·B(Part 2+3+4) 가 둘 다 approved 이고 승인 해시가 현재 본문과 "
        "일치해야 계획 모드를 나갈 수 있다.",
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

    ticket = _ticket(plan, root, session_id)
    if ticket is not None:
        gate, data = ticket
        io.log("plan-gate 통과: 사이클 제출 티켓 gate=%s round=%s feature=%s mode=%r"
               % (gate, data.get("round"), feature,
                  str(event.get("permission_mode") or "")), root)
        return _pass()  # 3. 티켓 유효 — 소비는 plan_record 가 한다

    try:
        md = plan.read_plan(root, feature)
    except plan.PlanError as exc:
        return io.deny("%s\n\n  %s" % (HEAD, exc))

    try:
        statuses = plan.gate_status(root, feature, md)
    except Exception as exc:
        return io.deny("%s\n\n  승인 레코드를 판정할 수 없다: %s" % (HEAD, exc))

    if plan.all_approved(statuses):
        return _pass()  # 4. 두 게이트 다 approved + 해시 일치 — 상태 전이는 하지 않는다(D-22)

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
