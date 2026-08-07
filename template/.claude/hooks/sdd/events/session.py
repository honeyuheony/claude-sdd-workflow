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
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

#: 브리핑 상한. 넘으면 잘라낸다 — 항상 로딩되는 예산(tests/test_template_tree.py)을 지킨다.
BUDGET_B = 2000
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
        rows.append("  미소비 residue %d건" % residue_n)
    if phase == "plan":
        rows.append("  다음: 4파트 승인이 남았다 → `/sdd:review <N>`")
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
    if not live:
        return 0                      # 알릴 것이 없으면 아무것도 넣지 않는다

    try:
        residue_n = len(glob.glob(os.path.join(project.sdd_dir(root), "residue", "*.json")))
    except Exception:
        residue_n = 0

    rows = ["[SDD] 진행 중인 작업이 있다. 지금 상태:"]
    for feature, state in live:
        rows.extend(_lines_for(feature, state, residue_n))

    restored = None
    if session_id and not project.active_feature(root, session_id):
        if len(live) == 1:
            try:
                project.set_active_feature(root, session_id, live[0][0])
                restored = live[0][0]
            except Exception:
                restored = None
        else:
            rows.append("활성 feature 후보가 %d개라 자동 지정하지 않았다 — "
                        "`/sdd:review` 가 정확히 지정한다." % len(live))
    if restored:
        rows.append("세션 활성 feature 를 %s 로 복원했다 (후보가 하나였다)." % restored)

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
