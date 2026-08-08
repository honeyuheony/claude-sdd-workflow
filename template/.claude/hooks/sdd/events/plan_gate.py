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

# 권한 프롬프트가 **사람에게 가지 않는** 모드 (F-32). 바이너리 실측 enum 은
# acceptEdits/auto/bypassPermissions/default/dontAsk/plan 여섯이고, 설명은 이렇다:
#   'auto'              - Use a model classifier to approve/deny permission prompts.
#   'dontAsk'           - Don't prompt for permissions, deny if not pre-approved.
#   'bypassPermissions' - Bypass all permission checks.
# plannotator 는 `PermissionRequest` 훅으로 붙으므로 이 셋에서는 **발화조차 하지 않는다**
# (실측: auto 모드에서 승인했는데 plannotator 세션이 하나도 만들어지지 않았다).
# 예전에는 bypassPermissions 하나만 알고 있어서, auto 모드가 게이트를 그냥 통과하고
# 승인 레코드에 `backend:"plannotator"` 가 박혔다 — 돌지도 않은 리뷰를 돌았다고 적는 거짓 보증.
NO_PROMPT_MODES = ("bypassPermissions", "auto", "dontAsk")
PASS_SENTINEL = '{"sddHookDecision":"pass"}'
HEAD = "[SDD plan-gate] 거부: 계획 승인 게이트"

#: plannotator 준비를 기다리는 상한. 훅 타임아웃(디스패처 20s)보다 넉넉히 짧아야 한다.
PLANNOTATOR_READY_S = 12.0
PLANNOTATOR_POLL_S = 0.25
_URL_RE = None  # 지연 컴파일 (import 비용을 게이트 평시 경로에 얹지 않는다)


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
    """판정은 `project.review_backend()` 하나다. 여기서 다시 판정하지 않는다.

    예전에는 `caps.json` 을 읽었는데 그 파일의 **산출자가 존재하지 않아** 언제나 native 로
    떨어졌다. 같은 질문에 `sdd doctor` 는 `plannotator()` 로 "있다" 고 답해 두 답이 갈렸다.
    """
    del session_id  # 백엔드는 세션에 따라 달라지지 않는다
    return project.review_backend(root)


# ── plannotator 리뷰 구동 (F-32 / F-33 / F-34) ──────────────────────────────
# `PermissionRequest` 가 죽는 모드에서는 게이트가 리뷰를 **직접 몬다**. `PreToolUse` 는
# 모든 권한 모드에서 발화하므로(F-10) 이것이 모드 독립적인 유일한 경로다.
#
# 동기 호출은 금지다: 훅의 stderr 는 사용자에게 보이지 않으므로 리뷰 URL 이 증발하고
# 세션이 타임아웃까지 조용히 멈춘다. 그래서 detach → URL 파싱 → **deny 메시지에 URL 을 실어**
# 사용자에게 보낸다. 사용자가 승인하면 result-file 이 생기고, 모델이 ExitPlanMode 를
# 다시 호출할 때 그것을 읽어 통과시킨다.
#
# 이 함수군이 쓰는 것은 `.sdd/run/plannotator/**` 의 **일회성 리뷰 아티팩트뿐**이다.
# state.json 도 review/part-N.json 도 쓰지 않는다 — D-22 의 불변은 그대로다.
def _review_dir(project, root: str) -> str:
    return os.path.join(project.run_dir(root), "plannotator")


def _review_paths(project, root: str, body_sha: str):
    base = os.path.join(_review_dir(project, root), body_sha[:16])
    return base + ".json", base + ".log"


def _read_url(log_path: str):
    global _URL_RE
    if _URL_RE is None:
        import re
        _URL_RE = re.compile(r"https?://(?:localhost|127\.0\.0\.1)[:/][^\s]*")
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return None
    hit = _URL_RE.search(text)
    return hit.group(0) if hit else None


def _spawn_plannotator(project, root: str, target: str, result_path: str, log_path: str):
    """detach 로 띄우고 URL 이 잡힐 때까지 짧게 기다린다. 반환: (url, error).

    "쓸 수 있는가" 판정은 `project.plannotator()` **한 곳**이다. 여기서 `which` 를 다시
    부르면 판정처가 둘이 되고, `$SDD_PLANNOTATOR=0` 같은 오버라이드가 한쪽에만 먹는다
    (테스트가 실제 서버를 띄워 버리는 사고가 정확히 그 경로였다).
    """
    import subprocess
    import time

    if not project.plannotator(root):
        return None, "plannotator 를 쓸 수 없다 (미설치이거나 $SDD_PLANNOTATOR 로 꺼져 있다)"
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    try:
        with open(log_path, "wb") as errfh:
            subprocess.Popen(
                ["plannotator", "annotate", target, "--gate", "--json",
                 "--require-approval", "--result-file", result_path],
                cwd=root, stdin=subprocess.DEVNULL, stdout=errfh, stderr=errfh,
                start_new_session=True)
    except Exception as exc:                      # noqa: BLE001 — 기동 실패는 강등이지 deny 가 아니다
        return None, "plannotator 를 띄울 수 없다: %s" % exc
    deadline = time.time() + PLANNOTATOR_READY_S
    while time.time() < deadline:
        url = _read_url(log_path)
        if url:
            return url, None
        time.sleep(PLANNOTATOR_POLL_S)
    return None, "plannotator 가 %.0f초 안에 리뷰 URL 을 내지 않았다" % PLANNOTATOR_READY_S


def _record_outcome(io, project, root: str, body_sha: str, **fields) -> None:
    """`plan_record` 가 `backend` 를 정직하게 적을 수 있게 판정 근거를 남긴다."""
    path = os.path.join(_review_dir(project, root), body_sha[:16] + ".outcome.json")
    try:
        io.write_json(path, dict(fields, plan_body_sha256=body_sha, at=io.now_iso()))
    except Exception as exc:                      # noqa: BLE001 — 기록 실패가 게이트를 막지 않는다
        io.log("plan-gate: 리뷰 판정을 남기지 못했다: %s" % exc, root)


def _drive_review(io, project, plan, root: str, feature: str, part: int, body: str):
    """반환: ("approved"|"rejected"|"pending"|"unavailable", 사용자에게 보일 문구)."""
    body_sha = plan.sha256_normalized(body)
    result_path, log_path = _review_paths(project, root, body_sha)

    decided = io.read_json(result_path, default=None)
    if isinstance(decided, dict) and decided.get("decision"):
        verdict = str(decided["decision"]).lower()
        if verdict == "approved":
            _record_outcome(io, project, root, body_sha,
                            backend="plannotator", decision="approved", via="gate")
            return "approved", ""
        _record_outcome(io, project, root, body_sha,
                        backend="plannotator", decision=verdict, via="gate")
        try:
            os.unlink(result_path)      # 다음 제출은 새 리뷰다
        except OSError:
            pass
        return "rejected", "plannotator 리뷰 판정: %s" % verdict

    target = os.path.relpath(plan.plan_path(root, feature), root)
    url, error = _spawn_plannotator(project, root, target, result_path, log_path)
    if error:
        _record_outcome(io, project, root, body_sha,
                        backend="native", decision="unavailable", reason=error)
        return "unavailable", error
    return "pending", "\n".join([
        "  feature : %s   Part %d" % (feature, part),
        "  문서    : %s" % target,
        "",
        "리뷰 화면을 열었다. **브라우저에서 이 주소를 열고 검토·승인하라**:",
        "",
        "    %s" % url,
        "",
        "승인하면 판정이 기록된다. 그 뒤 ExitPlanMode 를 **다시 호출**하면 통과한다.",
        "(이 세션의 권한 모드에서는 plannotator 플러그인 훅이 발화하지 않으므로",
        " 게이트가 리뷰를 직접 몰고 있다.)",
        "",
        "**이 주소를 열 수 없는 환경이면**(원격 세션·모바일·Remote Control) 다음으로 진행한다:",
        "",
        "    SDD_PLANNOTATOR=0 을 세션 환경에 두고 ExitPlanMode 를 다시 호출한다",
        "",
        "그러면 백엔드가 native 로 떨어지고 승인 레코드에 그 사실이 박힌다. 계획은 여전히",
        "Artifact 로 읽을 수 있고(리뷰 커맨드 §2), 승인 자체는 사람이 하므로 보증은 그대로다 —",
        "잃는 것은 주석 UI 뿐이다. **같은 deny 를 반복해서 받지 마라. 문은 여기 있다.**",
    ])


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
            # `PermissionRequest` 가 발화하지 않는 모드다(F-32). 예전에는 여기서 무조건 거부하고
            # "대화형 세션에서 다시 하라" 고 돌려보냈다. 이제는 게이트가 리뷰를 **직접 몬다** —
            # `PreToolUse` 는 모든 권한 모드에서 발화하므로 이 경로가 모드 독립적이다(F-33).
            try:
                md_now = plan.read_plan(root, feature)
                body = plan.parse_parts(md_now).get(part)
            except Exception as exc:              # noqa: BLE001
                return io.deny("%s\n\n  Part %d 본문을 읽을 수 없다: %s" % (HEAD, part, exc))
            if body is None:
                return io.deny("%s\n\n  plan.md 에 Part %d 본문이 없다" % (HEAD, part))

            verdict, note = _drive_review(io, project, plan, root, feature, part, body)
            if verdict == "approved":
                io.log("plan-gate 통과: 게이트 주도 plannotator 승인 part=%s feature=%s"
                       % (part, feature), root)
                return _pass()
            if verdict in ("pending", "rejected"):
                io.log("plan-gate 보류(%s): part=%s feature=%s mode=%s"
                       % (verdict, part, feature, mode), root)
                return io.deny("\n".join([
                    HEAD, "",
                    "  permission_mode : %s" % mode,
                    "  backend         : plannotator (게이트 주도)",
                    "", note]))
            # unavailable — 리뷰 화면을 띄울 수 없다. **거부하지 않는다.**
            # 승인의 위조 불가능성은 PostToolUse 가 여전히 보장하고(F-34), 잃는 것은 주석 UI 뿐이다.
            # 잃었다는 사실은 리뷰 판정 아티팩트에 남아 `plan_record` 가 backend:"native" 로 적는다.
            io.log("plan-gate 강등: plannotator 리뷰 불가 — native 로 진행한다 (%s)" % note, root)
            return _pass()

        io.log("plan-gate 통과: 사이클 제출 티켓 part=%s round=%s feature=%s "
               "mode=%r backend=%s degraded=%s"
               % (part, data.get("round"), feature, mode, backend, degraded), root)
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
