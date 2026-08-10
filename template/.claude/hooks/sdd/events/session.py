#!/usr/bin/env python3
"""SessionStart 브리핑 — 다음 세션이 "지금 어디였는지" 를 스스로 알게 한다.

왜 필요한가: 기계 재개는 이미 된다(`state.json` + residue, D-37). 문제는 **재개해야 한다는
사실을 다음 세션이 모른다**는 것이었다. `.sdd/` 는 git 비추적이라 상태가 이 체크아웃에만
있고, 추적되는 스냅샷은 close 때만 생긴다. 세션을 새로 열면 아무도 `sdd status` 를
떠올리지 않는다. 이 훅이 그 한 조각을 메운다.

두 가지를 한다.
  1. `additionalContext` 로 현재 상태를 요약해 모델 컨텍스트에 넣는다.
  2. 활성 feature 후보가 **정확히 하나일 때만** `active-feature` 를 복원한다.
     여럿이면 쓰지 않고 목록만 알린다 — 추측해서 쓰면 병렬 세션이 남의 feature 를 잡는다.
     (권위 있는 writer 는 `runner.cmd_review` 다. 여기서는 그것이 없을 때의 복원일 뿐이다.)

**게이팅 훅이 아니다.** 무엇이 터져도 exit 0 이고, 아무것도 출력하지 않으면 세션은 그냥
평소대로 시작한다. 하네스 미설치 레포에서 조용히 빠지는 것이 정상 동작이다 —
설치가 유저 레벨이므로 이 훅은 **모든 프로젝트에서** 발화한다.
"""

from __future__ import annotations

import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

#: 브리핑 상한. 넘으면 잘라낸다 — 항상 로딩되는 예산(tests/test_template_tree.py)을 지킨다.
BUDGET_B = 2000
#: `specs/<feature>/` 의 커밋된 close 스냅샷. **존재 자체가 "close 를 통과했다" 는 신호다**
#: — 내용의 `phase` 는 전이 전 값이라 믿을 수 없다(`_features` 아래 주석 참조).
SNAPSHOT_NAME = "state-snapshot.json"

#: `handoff-YYYY-MM-DD.md` — 이 형태만 이름으로 정렬한다 (나머지는 mtime).
_ISO_HANDOFF = re.compile(r"^handoff-\d{4}-\d{2}-\d{2}\.md$")
DORMANT = ("closed", "abandoned")


def _features(io, project, root: str):
    """`(feature, state)` 목록. 읽을 수 없는 것은 건너뛴다(브리핑은 게이트가 아니다)."""
    out = []
    pattern = os.path.join(project.sdd_dir(root), "features", "*", "state.json")
    for path in sorted(glob.glob(pattern)):
        data = io.read_json(path, default=None)
        if isinstance(data, dict) and data.get("feature"):
            out.append((str(data["feature"]), data))
    return out


def _task_counts(state) -> "tuple":
    tasks = state.get("tasks") or []
    done = sum(1 for t in tasks if t.get("status") in
               ("done", "done-unverified", "skipped", "adopted"))
    failed = sum(1 for t in tasks if t.get("status") == "failed")
    return len(tasks), done, failed


def _latest_handoff(root: str, project) -> str:
    """가장 최신 핸드오프의 레포 상대 경로. 없으면 빈 문자열.

    목적 2("세션을 지워도 이어간다")에서 새 세션이 **가장 먼저 보는 화면**이 이 브리핑이다.
    진행 중인 feature 가 없다고 침묵하면, 이어받을 실마리가 레포에 있는데도 새 세션은
    그것을 모른다. 파일명을 약속하지 않고 **glob 의 마지막**을 쓴다 — 이름을 못박으면
    존재한 적 없는 파일을 가리키는 유령 참조가 또 생긴다(그 전례가 이 레포에 있다).
    """
    paths = glob.glob(os.path.join(root, "specs", "_memory", "handoff-*.md"))
    # **문자열 최댓값은 이름 규약이 없으면 틀린다.** 파일을 만드는 것은 절차가 아니라 모델이라
    # `handoff-2026-8-9.md`(zero-pad 없음)나 `handoff-final.md` 가 섞일 수 있고, 그러면
    # `'8' > '0'`·`'f' > '2'` 로 낡은 파일이 영원히 이긴다 — 브리핑은 "이 파일부터 읽어라"
    # 라고 단정하므로 스스로 회복하지 않는다. ISO 날짜만 정렬하고, 하나도 없으면 mtime 으로 떨어진다.
    dated = [p for p in paths if _ISO_HANDOFF.match(os.path.basename(p))]
    if dated:
        return project.rel(root, max(dated))
    if not paths:
        return ""
    return project.rel(root, max(paths, key=lambda p: (os.path.getmtime(p), p)))


def _lines_for(feature: str, state, residue_n: int) -> "list":
    total, done, failed = _task_counts(state)
    phase = str(state.get("phase") or "?")
    rows = ["- %s · phase %s · 태스크 %d/%d" % (feature, phase, done, total)]
    if failed:
        rows.append("  실패한 태스크 %d개 — `sdd status <TID> --why` 로 이유를 본다" % failed)
    verdict = ((state.get("verify") or {}).get("last_run") or {}).get("verdict") or {}
    if verdict:
        rows.append("  마지막 판정: %s" % (verdict.get("verdict") or verdict))
    if residue_n:
        # 처분 명령을 함께 인쇄한다. 이 경고는 스스로 사라지지 않는다 — `sdd residue --consume`
        # 이 유일한 소비 경로이고, 그것을 부르지 않으면 매 세션 같은 줄이 다시 나온다.
        rows.append("  미소비 residue %d건 — `sdd residue` 로 보고 "
                    "`sdd residue --consume <goal_id|파일명|all> --reason R` 로 처분한다"
                    % residue_n)
    if phase == "plan":
        rows.append("  다음: 계획 승인 게이트 2개(A=Part 1, B=Part 2+3+4)가 남았다 "
                    "→ `/sdd:review <A|B>`")
    elif phase in ("planned", "implementing"):
        rows.append("  다음: `/sdd:build` — 완료분은 건너뛰고 pending 부터 이어간다")
    elif phase == "verifying":
        rows.append("  다음: `/sdd:verify`")
    elif phase == "closing":
        rows.append("  다음: `/sdd:close`")
    return rows


def main() -> int:
    from lib import io, project

    try:
        event = io.read_event()
    except Exception:
        return 0
    try:
        root = project.find_root(event.get("cwd"))
    except Exception:
        return 0
    if root is None:
        return 0                      # 하네스 미설치 스코프 — 조용히 빠진다

    session_id = str(event.get("session_id") or "")
    try:
        found = _features(io, project, root)
    except Exception:
        return 0

    live = [(f, s) for f, s in found if str(s.get("phase") or "") not in DORMANT]

    # 계획을 쓰는 중인 feature 는 `state.json` 이 **아직 없다** — P5 컴파일이 처음 만든다(D-07).
    # 그런데 세션 id 가 필요한 시점은 P2~P4 리뷰이고, 그것은 P5 보다 **앞이다**.
    # state.json 만 보면 정확히 필요한 구간에서 브리핑이 침묵한다(실측: 그래서 리뷰가 막혔다).
    #
    # **끝난 feature 는 빼야 한다.** `.sdd/features/` 는 git 비추적이라 새 체크아웃에서는
    # 비어 있고, 그러면 `found` 가 0 이라 닫힌 feature 도 전부 "계획 작성 중" 으로 잡혔다.
    # 실측: `/clear` 직후 첫 화면이 `phase: closed` 인 001·002·003 을 계획 작성 중이라 부르고
    # `/sdd:review` 를 권했다 — **유일한 진입점이 사용자를 잘못된 행동으로 유도했다.**
    # 커밋된 `specs/<f>/state-snapshot.json` 이 그 feature 의 마지막 phase 를 알고 있다.
    # **판정은 스냅샷의 `phase` 가 아니라 파일의 존재다.** `cmd_close` 는 verify PASS 게이트
    # 뒤에 스냅샷을 쓰고 **그 다음에** `closing → closed` 로 전이한다(`runner.py`). 그래서
    # 정상적으로 한 번 close 한 feature 의 스냅샷은 `phase: "verifying"` 이지 `"closed"` 가
    # 아니다 — phase 로 거르면 아무것도 걸러지지 않는다. 이 레포의 001~003 이 `closed` 인 것은
    # `sdd close` 가 우연히 **두 번** 돌았기 때문이고, 그 우연 위에 필터를 세울 수 없다.
    #
    # 스냅샷을 쓰는 코드는 `cmd_close` 하나뿐이고 그것은 verify PASS 뒤에만 쓴다. 따라서
    # **파일이 있다 = 이 feature 는 검증을 통과하고 close 경로에 들어갔다** 가 정확한 신호다.
    known = {f for f, _ in found}
    drafting = []
    for path in sorted(glob.glob(os.path.join(root, "specs", "[0-9]*", "plan.md"))):
        feature = os.path.basename(os.path.dirname(path))
        if feature in known:
            continue
        if os.path.exists(os.path.join(os.path.dirname(path), SNAPSHOT_NAME)):
            continue                       # close 를 통과했다 — "계획 작성 중" 이 아니다
        drafting.append(feature)

    # 진행 중인 작업이 없어도 **이어받을 실마리**는 있을 수 있다. 목적 2("세션을 지워도
    # 이어간다")에서 새 세션이 가장 먼저 보는 화면이 여기이므로, 최신 핸드오프를 가리킨다.
    handoff = _latest_handoff(root, project)
    if not live and not drafting and not handoff:
        return 0                      # 알릴 것이 없으면 아무것도 넣지 않는다

    try:
        residue_n = len(glob.glob(os.path.join(project.sdd_dir(root), "residue", "*.json")))
    except Exception:
        residue_n = 0

    head = "[SDD] 진행 중인 작업이 있다. 지금 상태:" if (live or drafting) \
        else "[SDD] 진행 중인 작업은 없다."
    rows = [head]
    for feature, state in live:
        rows.extend(_lines_for(feature, state, residue_n))
    for feature in drafting:
        rows.append("- %s · 계획 작성 중 (아직 컴파일 전이라 state 가 없다)" % feature)
        rows.append("  다음: 리뷰 사이클 → `/sdd:review <A|B>`, 끝나면 `sdd plan-compile`")

    if handoff:
        rows.append("이어받을 것: `%s` — 세션을 이어간다면 **이 파일부터 읽어라.**" % handoff)

    restored = None
    if session_id and not project.active_feature(root, session_id):
        if len(live) == 1:
            try:
                project.set_active_feature(root, session_id, live[0][0])
                restored = live[0][0]
            except Exception:
                restored = None
        elif len(live) > 1:
            rows.append("활성 feature 후보가 %d개라 자동 지정하지 않았다 — "
                        "`/sdd:review` 가 정확히 지정한다." % len(live))
        # live 가 0 이면(계획 작성 중뿐) 지정할 대상이 없다. "0개라 지정 안 했다" 는
        # 사실이지만 사용자에게 아무 정보도 주지 않는다 — 말하지 않는다.
    if restored:
        rows.append("세션 활성 feature 를 %s 로 복원했다 (후보가 하나였다)." % restored)

    # ★ 세션 id 를 모델에게 알려 주는 **유일한 채널**이다.
    # 런타임은 `CLAUDE_SESSION_ID` 를 Bash 환경에 내보내지 않는다(실측). 그래서 모델은
    # 자기 세션 id 를 알 방법이 없고, `sdd review` 는 그것 없이는 티켓을 발급할 수 없어
    # exit 2 로 끊긴다 — 즉 리뷰 사이클이 통째로 막힌다. 훅은 payload 로 받으므로 안다.
    if session_id:
        rows.append("이 세션 id 는 `%s` 다. 리뷰 제출은 "
                    "`sdd review --feature <f> --gate <A|B> --session %s` 로 한다."
                    % (session_id, session_id))
    rows.append("자세히: `.claude/hooks/sdd/sdd status`. 이 요약을 사용자에게 그대로 옮기지 말고, "
                "물어보면 답하라.")

    # `io.context()` 가 SessionStart 봉투와 잘라내기를 이미 갖고 있다. 다시 만들지 않는다.
    return io.context("\n".join(rows), cap=BUDGET_B)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as _exc:      # noqa: BLE001 — 브리핑 실패가 세션을 죽이면 안 된다
        try:
            sys.stderr.write("sdd session hook internal error: %s\n" % _exc)
        except BaseException:
            pass
    sys.exit(0)
