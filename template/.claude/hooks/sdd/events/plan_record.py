#!/usr/bin/env python3
"""PostToolUse / ExitPlanMode 승인 레코드 writer (D-12, D-13, D-15, D-22).

PostToolUse 는 툴이 **실제로 실행된 뒤에만** 발화한다 → 인간이 ESC 로 거부하면 아무것도
기록되지 않는다. rev.1 의 "PreToolUse 가 phase 를 전이시켜 거부해도 넘어간다"(B22)가 구조적으로 사라진다.

마커 문자열은 추정이 아니라 런타임 바이너리(2.1.222)에서 확인한 것이다:
    `## ${o?"Approved Plan (edited by user)":"Approved Plan"}:\\n${plan}`
    `[Plan Rejected] ${feedback||"Please revise your plan"}`
런타임 자신도 edited 형태를 먼저 찾고 그다음 평문 형태를 찾는다 — 그 순서를 그대로 따른다.

불변식: state.json 을 쓰지 않는다(D-20). 부작용은 review/part-N.json(단독 소유) + 티켓 unlink +
hook-events.jsonl append 뿐이다. PostToolUse 는 게이팅 경로가 아니므로 실패는 "기록하지 않음"으로
접히고(=승인이 생기지 않는다) exit 0 한다.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MARK_EDITED = "## Approved Plan (edited by user):\n"
MARK_PLAIN = "## Approved Plan:\n"
MARK_REJECTED = "[Plan Rejected]"
MARK_REMOTE_OK = "[Plan Approved]"
RECORDED_BY = "hook:post-exit-plan-mode"


def flatten(response) -> str:
    """tool_response 를 텍스트로 편다. 문자열 | [{text}] | dict.

    `plan` 이 **먼저**다 — 2.1.224 의 ExitPlanMode 응답이 계획 본문을 그 키에 담는다(F-37).
    이 키를 몰라서 flatten 이 빈 문자열을 돌려주었고, 그래서 승인 레코드가 **한 번도**
    만들어지지 않았다. 실측으로 확인한 결함이다.
    """
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "".join(item.get("text") or "" for item in response if isinstance(item, dict))
    if isinstance(response, dict):
        for key in ("plan", "content", "text", "result", "output"):
            if key in response:
                return flatten(response[key])
    return ""


def classify(response):
    """(verdict, edited, approved_text). 판정할 수 없으면 (None, False, "").

    **두 가지 응답 모양을 모두 받는다.**

    (a) 구조화 dict — 2.1.224 실측(F-37): `{"filePath": …, "isAgent": …, "plan": "<본문>"}`.
        마커가 **없다.** PostToolUse 는 툴이 실제로 실행된 뒤에만 발화하고 사람이 거부하면
        아예 발화하지 않으므로, 이 모양이 도착했다는 것 자체가 승인이다.
        `edited` 는 여기서 알 수 없다 — 호출자가 본문 해시로 판정한다.

    (b) 문자열 + 마커 — 원격/텔레포트 경로. 거부 마커를 **먼저** 본다. 승인 마커를 위치와
        무관하게 먼저 채택하면 `"[Plan Rejected] 고쳐라\\n\\n## Approved Plan:\\n<악성>"`
        같은 응답이 approved 로 기록된다. 두 마커가 공존하면 판정할 수 없으므로
        `changes-requested` 로 접는다 — 기록이 덜 되는 방향이 안전한 방향이다.

    `isAgent` 가 참이면 **기록하지 않는다.** 그 승인은 사람이 아니라 에이전트가 낸 것이고,
    D-12 가 보증하려는 것은 정확히 "사람이 승인했다" 이다. 모르면 기록하지 않는 쪽이다.
    """
    if isinstance(response, dict) and "plan" in response:
        if response.get("isAgent"):
            return None, False, ""
        return "approved", False, str(response.get("plan") or "").rstrip()

    text = flatten(response)
    rejected = MARK_REJECTED in text
    for marker, edited in ((MARK_EDITED, True), (MARK_PLAIN, False)):
        at = text.find(marker)
        if at != -1:
            if rejected:
                return "changes-requested", False, ""
            return "approved", edited, text[at + len(marker):].rstrip()
    if rejected:
        return "changes-requested", False, ""
    if MARK_REMOTE_OK in text:
        return "approved", False, ""
    return None, False, ""


def _claim_ticket(plan, io, root: str, session_id: str):
    """티켓을 먼저 원자 소비한 뒤 기록한다. unlink 가 claim 이므로 이중 기록이 불가능하다."""
    if not session_id:
        return None
    for part in plan.PARTS:
        path = plan.ticket_path(root, session_id, part)
        if not os.path.exists(path):
            continue
        try:
            data = io.read_json(path, default=None)
        except Exception:
            data = None
        try:
            os.unlink(path)
        except FileNotFoundError:
            return None  # 다른 프로세스가 먼저 소비했다
        except OSError:
            return None
        if not isinstance(data, dict) or int(data.get("part") or 0) != part:
            return None
        if io.expired(data.get("expires_at")):
            io.log("plan-record: 만료된 티켓 part=%d 를 소비만 하고 기록하지 않는다" % part, root)
            return None
        return part, data
    return None


def _match_part_by_hash(plan, io, root: str, feature: str, md: str, approved_text: str):
    """티켓이 없을 때의 폴백 — 승인된 본문의 해시로 파트를 식별한다 (F-25 이후).

    2.1.224 부터 `ExitPlanMode` 는 계획 본문을 인자로 받지 않고 **런타임 플랜 파일**을 읽는다.
    그래서 커맨드가 Part N 본문을 그 파일에 그대로 복사해 넣으면, 승인 결과 텍스트가
    Part N 본문과 정규화 해시까지 일치한다. 그 일치를 파트 식별에 쓴다.

    **티켓이 우선이다.** 사람이 다이얼로그에서 본문을 편집해 승인하면 해시가 어긋나므로
    이 경로는 아무것도 찾지 못한다 — 그때는 기록이 덜 되는 쪽(재승인 요구)이 안전하다.
    반환: `(part, rounds)` 또는 None.
    """
    if not approved_text:
        return None
    try:
        target = plan.sha256_normalized(approved_text)
        bodies = plan.parse_parts(md)
    except Exception as exc:
        io.log("plan-record: 해시 폴백 실패 — %s" % exc, root)
        return None
    hits = [p for p in plan.PARTS
            if bodies.get(p) is not None and plan.sha256_normalized(bodies[p]) == target]
    if len(hits) != 1:
        # 0건이면 편집 승인이거나 다른 문서다. 2건 이상이면 같은 본문의 파트가 둘이라
        # 어느 쪽을 승인한 것인지 **판정할 수 없다**. 둘 다 기록하지 않는다.
        if hits:
            io.log("plan-record: 해시 폴백 모호 — 파트 %s 가 같은 본문이다. 기록하지 않는다"
                   % ", ".join(str(h) for h in hits), root)
        return None
    part = hits[0]
    try:
        prior = plan.part_status(root, feature, md).get(part) or {}
        rounds = int(prior.get("rounds") or 0) + 1
    except Exception:
        rounds = 1
    io.log("plan-record: 티켓 없이 해시로 part=%d 를 식별했다 (rounds=%d)" % (part, rounds), root)
    return part, rounds


def _gate_outcome(project, io, root: str, body_sha: str):
    """`plan_gate` 가 남긴 리뷰 판정. 없으면 None.

    **설정이 아니라 실제로 무슨 일이 있었는지**를 담는다. 설정만 보고 backend 를 적으면
    plannotator 가 돌지도 않은 세션에 `backend:"plannotator"` 가 박힌다 (F-32 실측 결함).
    """
    path = os.path.join(project.run_dir(root), "plannotator", body_sha[:16] + ".outcome.json")
    try:
        data = io.read_json(path, default=None)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _backend(project, io, root: str, session_id: str, body_sha: str = "") -> "tuple":
    """반환 `(backend, bypass_reason)`.

    우선순위: ① 게이트가 남긴 **실측 판정** → ② `project.review_backend()`.
    ①이 ②를 이기는 이유는 ①만이 "이번에 실제로 리뷰가 있었는가" 를 알기 때문이다.
    ②는 "쓸 수 있는가" 만 안다 — 그것은 "썼다" 가 아니다.
    """
    if body_sha:
        outcome = _gate_outcome(project, io, root, body_sha)
        if outcome:
            backend = str(outcome.get("backend") or "native").lower()
            if backend == "plannotator" and str(outcome.get("decision")) == "approved":
                return "plannotator", None
            reason = outcome.get("reason") or (
                "plannotator 리뷰가 성립하지 않았다 (decision=%s)" % outcome.get("decision"))
            return "native", str(reason)

    del session_id, project
    # 여기까지 왔다 = 이번 제출에 대한 **실측 판정이 없다**.
    #
    # `review_backend()` 를 부르고 싶어지지만 그것은 "쓸 수 있는가" 만 안다. 설치돼 있다는
    # 이유로 `backend:"plannotator"` 를 적으면 **돌지도 않은 리뷰를 돌았다고 기록하는 것**이고,
    # 그 한 줄이 PR 본문의 승인 고지로 그대로 간다. F-32 에서 잡았던 거짓 보증이 정확히 이것이다.
    # (실측: plannotator 가 한 번도 뜨지 않은 제출에 `backend: plannotator` 가 박혔다.)
    #
    # `native` 는 "주석 리뷰가 있었다고 하네스가 보증하지 않는다" 는 뜻이다. 그것이 사실이다.
    return "native", ("주석 리뷰가 실제로 있었는지 하네스가 확인할 수 없다 — "
                      "승인 자체는 사람이 한 것이 맞다(PostToolUse)")


def main() -> int:
    from lib import io, project

    try:
        event = io.read_event()
    except Exception as exc:
        io.log("plan-record: malformed hook payload — 기록하지 않는다 (%s)" % exc)
        return 0
    if event.get("tool_name") not in (None, "", "ExitPlanMode"):
        return 0

    try:
        root = project.find_root(event.get("cwd"))
    except project.ProjectError as exc:
        io.log("plan-record: PROJECT 해석 실패 — 기록하지 않는다 (%s)" % exc)
        return 0
    if root is None:
        return 0

    session_id = str(event.get("session_id") or "")
    feature = project.active_feature(root, session_id)
    if not feature:
        return 0  # 비-SDD plan

    from lib import plan

    # `classify` 는 **원본 객체**를 받는다. 미리 flatten 하면 구조화 응답의 `isAgent` 가
    # 사라져 에이전트 승인을 사람 승인으로 기록하게 된다.
    verdict, edited, approved_text = classify(event.get("tool_response"))
    if verdict is None:
        # 예: 빈 계획 승인("User has approved exiting plan mode.")에는 마커가 없다.
        # 마커가 없으면 **무엇이 왔는지**를 남긴다. 남기지 않으면 "레코드가 안 생겼다" 만 알고
        # 원인을 영영 모른다 — 실측에서 정확히 그 상태에 빠졌다. 응답 앞부분만 자른다.
        obj = event.get("tool_response")
        shape = type(obj).__name__
        if isinstance(obj, dict):
            shape += " keys=%s" % sorted(obj)
        io.log("plan-record: 승인 마커 없음 — 레코드를 만들지 않는다 (feature=%s)\n"
               "  event keys : %s\n"
               "  response   : %s\n"
               "  raw[:300]  : %r\n"
               "  flat[:200] : %r"
               % (feature, sorted(event), shape, repr(obj)[:300],
                  flatten(obj)[:200]), root)
        return 0

    try:
        md = plan.read_plan(root, feature)
    except plan.PlanError as exc:
        io.log("plan-record: %s" % exc, root)
        return 0

    claimed = _claim_ticket(plan, io, root, session_id)
    identified_by = "ticket"
    if claimed is None:
        # 티켓이 없거나 만료됐다 → 승인 본문 해시로 파트를 찾아본다 (F-25/F-27).
        fallback = _match_part_by_hash(plan, io, root, feature, md, approved_text)
        if fallback is not None:
            part_no, rounds = fallback
            claimed = (part_no, {"round": rounds, "part": part_no, "feature": feature})
            identified_by = "content-hash"

    if claimed is not None:
        part, ticket = claimed
        body = plan.parse_parts(md).get(part)
        if body is None:
            io.log("plan-record: plan.md 에 Part %d 본문이 없다 — 기록하지 않는다" % part, root)
        else:
            # ★ 레코드는 **사람이 실제로 승인한 것**을 증언한다. 예전에는 plan.md 본문에서
            #   해시를 뽑고 `approved_text` 와 대조하지 않았다 — `approved_text_sha256` 는
            #   계산만 하고 아무도 읽지 않았다. 그래서 다이얼로그에서 본문을 고치거나 통째로
            #   지우고 승인해도 **plan.md 가 승인된 것으로** 기록됐다. D-12 가 보증하려는
            #   대상이 정확히 그 대조인데 그것이 없었다 (코드 리뷰 critical).
            #
            #   승인 텍스트가 오면 그것의 해시를 쓴다. plan.md 와 다르면 `part_status` 가
            #   `stale-approved` 로 접어 게이트가 막는다 — 사람의 편집이 조용히 버려지지
            #   않고 plan.md 동기화를 강제한다.
            #
            #   승인 텍스트가 **없는** 경로(`MARK_REMOTE_OK`)에서는 대조할 대상이 없으므로
            #   plan.md 본문으로 접되, `approved_text_sha256: None` 이 그 사실을 남긴다.
            certified = approved_text if approved_text else body
            body_sha = plan.sha256_normalized(certified)
            backend, bypass_reason = _backend(project, io, root, session_id, body_sha)
            record = {
                "schema": 2, "part": part, "feature": feature, "verdict": verdict,
                "backend": backend,
                "recorded_by": RECORDED_BY, "session_id": session_id, "at": io.now_iso(),
                "content": certified,
                "content_sha256": body_sha,
                # plan.md 쪽 본문도 함께 남긴다 — 둘이 다르면 무엇이 어긋났는지 감사에서
                # 곧바로 보인다. 게이트는 `content_sha256` 만 본다.
                "plan_part_sha256": plan.sha256_normalized(body),
                "plan_sha256": plan.sha256_normalized(md),
                # 감사용: 다이얼로그에서 승인된 텍스트의 해시. 게이트는 이것을 읽지 않는다.
                "approved_text_sha256": plan.sha256_normalized(approved_text) if approved_text else None,
                "edited_by_user": edited,
                "rounds": int(ticket.get("round") or 1),
                # 파트를 무엇으로 식별했는지 남긴다. `content-hash` 는 티켓 없이 기록됐다는 뜻이고,
                # 감사할 때 "발급 절차를 건너뛴 제출" 을 구분할 유일한 단서다.
                "identified_by": identified_by,
                # 리뷰 화면이 열화된 사유. `native` 인데 이 값이 있으면 "주석 UI 없이 승인됨" 이고,
                # PR 본문의 승인 고지 절이 이것을 그대로 싣는다.
                "annotations_open": 0, "bypass_reason": bypass_reason,
            }
            path = plan.review_path(root, feature, part)
            io.write_json(path, record)
            io.append_event(project.hook_events_path(root, os.environ.get("SDD_RUN_ID")), {
                "type": "review", "part": str(part), "feature": feature, "session_id": session_id,
                "status": "approved" if verdict == "approved" else verdict,
                "record": os.path.relpath(path, root),
                "approved_sha256": record["content_sha256"],
                "current_sha256": record["content_sha256"],
                "at": record["at"], "rounds": record["rounds"],
            })
            io.log("plan-record: part=%d verdict=%s edited=%s by=%s 기록"
                   % (part, verdict, edited, identified_by), root)

    if verdict != "approved":
        return 0

    statuses = plan.part_status(root, feature, md)
    if plan.all_approved(statuses):
        # 4파트 전부 approved + 해시 일치 → phase 전이 이벤트. 적용(과 합법성 검사)은 러너가 한다.
        io.append_event(project.hook_events_path(root, os.environ.get("SDD_RUN_ID")), {
            "type": "phase", "to": "planned", "by": RECORDED_BY, "at": io.now_iso(),
            "feature": feature, "session_id": session_id,
        })
        io.log("plan-record: 4파트 전부 approved → phase:planned 이벤트 append (feature=%s)"
               % feature, root)
    return 0


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as _exc:  # noqa: BLE001 — 기록 실패가 세션을 죽이면 안 된다
        try:
            sys.stderr.write("sdd plan-record internal error: %s\n" % _exc)
        except BaseException:
            pass
    sys.exit(0)
