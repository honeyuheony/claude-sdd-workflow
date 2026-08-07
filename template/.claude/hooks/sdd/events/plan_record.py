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
    """tool_response 를 텍스트로 편다. 런타임의 gup(): string | [{text}] | 그 밖."""
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "".join(item.get("text") or "" for item in response if isinstance(item, dict))
    if isinstance(response, dict):
        for key in ("content", "text", "result", "output"):
            if key in response:
                return flatten(response[key])
    return ""


def classify(text: str):
    """(verdict, edited, approved_text). 마커가 없으면 (None, False, "").

    거부 마커를 **먼저** 본다. 승인 마커를 위치와 무관하게 먼저 채택하면
    `"[Plan Rejected] 고쳐라\\n\\n## Approved Plan:\\n<악성>"` 같은 응답이 approved 로
    기록된다 — 사람이 거부한 파트가 승인 레코드가 되는 것이라 되돌릴 방법이 없다. 두 마커가
    공존하면 무엇이 진짜인지 판정할 수 없으므로 `changes-requested` 로 접는다. 기록이 덜
    되는 방향(재승인을 다시 요구)이 안전한 방향이다.
    """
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

    우선순위: ① 게이트가 남긴 **실측 판정** → ② config 의 명시 선언 → ③ caps.json → ④ native.
    ①이 ②를 이기는 이유는 ①만이 "이번에 실제로 리뷰가 있었는가" 를 알기 때문이다.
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

    declared = str(((project.load_config(root).get("review") or {}).get("backend") or "auto")).lower()
    if declared in ("plannotator", "native"):
        if declared == "plannotator" and body_sha:
            # 선언은 있는데 이번 제출에 대한 게이트 판정이 없다 = 플러그인의 PermissionRequest
            # 경로로 갔거나(대화형 모드) 아무 리뷰도 없었다. 둘을 구분할 근거가 여기 없으므로
            # **선언을 그대로 믿지 않고** 고지를 붙인다. 과소 주장이 과대 주장보다 안전하다.
            return "plannotator", None
        return declared, None
    for path in (os.path.join(project.session_dir(root, session_id), "caps.json"),
                 os.path.join(project.run_dir(root), "caps.json")):
        try:
            caps = io.read_json(path, default=None)
        except Exception:
            continue
        if isinstance(caps, dict) and "plannotator" in caps:
            return ("plannotator", None) if caps.get("plannotator") else ("native", None)
    return "native", None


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

    verdict, edited, approved_text = classify(flatten(event.get("tool_response")))
    if verdict is None:
        # 예: 빈 계획 승인("User has approved exiting plan mode.")에는 마커가 없다.
        io.log("plan-record: 승인 마커 없음 — 레코드를 만들지 않는다 (feature=%s)" % feature, root)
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
            body_sha = plan.sha256_normalized(body)
            backend, bypass_reason = _backend(project, io, root, session_id, body_sha)
            record = {
                "schema": 2, "part": part, "feature": feature, "verdict": verdict,
                "backend": backend,
                "recorded_by": RECORDED_BY, "session_id": session_id, "at": io.now_iso(),
                "content": body,
                "content_sha256": body_sha,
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
