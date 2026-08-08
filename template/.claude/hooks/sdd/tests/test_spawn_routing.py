"""AC-02/AC-05 회귀: 태스크 서브키 → 컴파일 → 라우팅 → 자식 argv → 원장 기록의 사슬.

이 사슬은 예전에 **양 끝이 끊겨 있었다** — `spawn.build_argv` 는 `--model`/`--effort` 를
방출할 줄 알았고 `schedule.model_for/effort_for` 는 폴백까지 있었지만, 입력이 둘 다
도달 불가능해 언제나 `None` 이었다. 여기서는 끊겼던 지점을 하나씩 잠근다:
컴파일이 서브키를 받는가 / 값이 argv 토큰이 되는가 / 미지정이면 플래그가 안 붙는가 /
선택된 셀이 `Proc.record()` 에 남는가.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conftest  # noqa: E402  (sys.path 세팅이 먼저 필요하다)
from conftest import SddTestCase  # noqa: E402

from lib import plan, project, schedule, spawn  # noqa: E402

CFG = {"defaults": {"tdd": True, "budget": {"tool_calls": 120, "edits_per_file": 6}}}

PART1 = """## Part 1: Context & Requirements
### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 자식 추론 강도 라우팅 | 강도를 조절할 방법이 지금 하나도 없다 |
| **안 한다** | 모델 이름 검증 | 목록을 우리가 들면 낡는다 |

### Acceptance Criteria

#### AC-01: 강도가 자식 argv 에 도달한다
- **WHEN** 태스크에 `effort:` 를 적으면
- **THE SYSTEM SHALL** argv 에 `--effort` 로 나타난다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 120
- `edits_per_file_max:` 6
- `forbidden_bash:` git push, rm -rf
- `required_verification:` bash tests/run-all.sh
"""

PART2 = """## Part 2: Technical Design
| 파일 | 변경 |
|---|---|
| `src/routing.py` | 신규 |
"""

PART4 = """## Part 4: Risks & Verification
위험 없음.
"""


def doc(part3: str) -> str:
    return "\n".join(["---", "feature: 001-effort-routing", "parts_reviewed: [1, 2, 3, 4]", "---",
                      "", PART1, PART2, part3, PART4])


def task_of(result: dict, tid: str) -> dict:
    for task in result["tasks"]:
        if task["tid"] == tid:
            return task
    raise AssertionError("태스크 %s 가 컴파일 결과에 없다: %s" % (tid, plan.format_summary(result)))


def flag_value(argv, flag: str):
    """`--flag value` 인접쌍의 값. 플래그가 없으면 None (부재와 빈값을 구분한다)."""
    if flag not in argv:
        return None
    index = argv.index(flag)
    return argv[index + 1] if index + 1 < len(argv) else ""


# ── AC-02: 태스크가 정한 셀이 argv 까지 간다 ────────────────────────────────
class TestTaskCellReachesArgv(unittest.TestCase):
    P3 = """## Part 3: Tasks
### Phase 1: 라우팅
- [ ] [T001] 강도를 올려 붙이는 태스크
  - writes: src/routing.py
  - verify: bash tests/run-all.sh
  - model: claude-opus-4-6
  - effort: high
  - ac: AC-01
"""

    def setUp(self) -> None:
        self.result = plan.compile(doc(self.P3), CFG)
        self.task = task_of(self.result, "T001")

    def test_compile_accepts_model_and_effort_subkeys(self) -> None:
        self.assertEqual([], self.result["errors"], plan.format_summary(self.result))
        self.assertEqual("high", self.task["effort"])
        self.assertEqual("claude-opus-4-6", self.task["model"])

    def test_new_subkeys_do_not_leak_into_isolation(self) -> None:
        # Part 4 위험: `_apply_task_key` 의 마지막 else 가 isolation 전용이라 새 키가
        # 그리로 흘러 오파싱되면 컴파일이 엉뚱한 에러를 낸다.
        #
        # 이 단언은 원래 `isolation is None` 이었다. 그때는 티어를 **아무도 계산하지
        # 않았기 때문에** None 이 맞았고, 즉 이 테스트는 결함(002)을 사실로 박제하고
        # 있었다. 002 가 계산을 붙인 지금은 값이 있는 것이 정상이므로, 원래 의도인
        # "새 키가 isolation 자리로 흘러들지 않는다" 를 그 의도대로 다시 쓴다.
        self.assertIn(self.task["isolation"], plan.ISOLATION_LEVELS)
        self.assertTrue(str(self.task["isolation_source"]).startswith("computed:"),
                        self.task["isolation_source"])
        # 오파싱이면 `model`/`effort` 값이 isolation 자리에 박힌다 — 그것만 아니면 된다.
        self.assertNotIn(self.task["isolation"], ("claude-opus-4-6", "high"))
        self.assertEqual([], [e for e in self.result["errors"] if "isolation" in e["message"]],
                         plan.format_summary(self.result))

    def test_selected_cell_becomes_argv_tokens(self) -> None:
        argv = spawn.build_argv("implementer", "프롬프트",
                                model=schedule.model_for(self.task, CFG),
                                effort=schedule.effort_for(self.task, CFG))
        self.assertEqual("high", flag_value(argv, "--effort"), argv)
        self.assertEqual("claude-opus-4-6", flag_value(argv, "--model"), argv)
        self.assertEqual("프롬프트", argv[-1], argv)  # 프롬프트는 마지막 위치 인자다

    def test_task_overrides_config_default(self) -> None:
        cfg = dict(CFG, agents={"implementer_model": "cfg-model", "implementer_effort": "low"})
        self.assertEqual("high", schedule.effort_for(self.task, cfg))
        self.assertEqual("claude-opus-4-6", schedule.model_for(self.task, cfg))

    def test_config_default_applies_when_task_is_silent(self) -> None:
        cfg = dict(CFG, agents={"implementer_model": "cfg-model", "implementer_effort": "medium"})
        silent = {"tid": "T099"}
        argv = spawn.build_argv("implementer", "프롬프트",
                                model=schedule.model_for(silent, cfg),
                                effort=schedule.effort_for(silent, cfg))
        self.assertEqual("medium", flag_value(argv, "--effort"), argv)
        self.assertEqual("cfg-model", flag_value(argv, "--model"), argv)


# ── 기록: 선택된 셀이 원장에 남는다 ─────────────────────────────────────────
class TestSelectedCellIsRecorded(SddTestCase):
    def _spawned(self, **routing):
        """실제 CLI 없이 자식을 띄운다 — 스폰이 실패해도 argv·셀은 Proc 에 남는다."""
        return spawn.agent(type="implementer", cwd=self.tmpdir, prompt="프롬프트",
                           log_dir=os.path.join(self.tmpdir, "spawnlog"),
                           cli=os.path.join(self.tmpdir, "no-such-claude-bin"), **routing)

    def test_record_carries_model_and_effort(self) -> None:
        record = self._spawned(model="claude-opus-4-6", effort="xhigh").record()
        self.assertEqual("claude-opus-4-6", record["model"])
        self.assertEqual("xhigh", record["effort"])

    def test_record_keeps_unspecified_cell_as_null(self) -> None:
        record = self._spawned().record()
        self.assertIn("model", record)   # 키 자체는 언제나 있다 — 미지정도 값이다
        self.assertIn("effort", record)
        self.assertIsNone(record["model"])
        self.assertIsNone(record["effort"])

    def test_failed_spawn_still_carries_argv_and_cell(self) -> None:
        proc = self._spawned(model="claude-opus-4-6", effort="max")
        self.assertEqual("spawn-failed", proc.kind)   # 죽은 위임도 기록은 남는다
        self.assertEqual("max", flag_value(list(proc.argv), "--effort"), proc.argv)
        self.assertEqual("claude-opus-4-6", flag_value(list(proc.argv), "--model"), proc.argv)


# ── AC-05: 미지정이면 기존 동작 그대로 ──────────────────────────────────────
class TestUnspecifiedKeepsLegacyArgv(unittest.TestCase):
    P3 = """## Part 3: Tasks
### Phase 1: 라우팅
- [ ] [T001] 아무것도 안 정하는 태스크
  - writes: src/routing.py
  - verify: bash tests/run-all.sh
  - ac: AC-01
"""

    def setUp(self) -> None:
        self.result = plan.compile(doc(self.P3), CFG)
        self.task = task_of(self.result, "T001")

    def test_silent_task_and_default_config_emit_no_flags(self) -> None:
        cfg = project.DEFAULT_CONFIG
        self.assertIsNone(schedule.model_for(self.task, cfg))
        self.assertIsNone(schedule.effort_for(self.task, cfg))
        argv = spawn.build_argv("implementer", "프롬프트",
                                model=schedule.model_for(self.task, cfg),
                                effort=schedule.effort_for(self.task, cfg))
        self.assertNotIn("--model", argv, argv)
        self.assertNotIn("--effort", argv, argv)

    def test_default_config_ships_the_cell_unset(self) -> None:
        self.assertIn("agents", project.DEFAULT_CONFIG)
        agents = project.DEFAULT_CONFIG["agents"]
        self.assertIsNone(agents.get("implementer_model"))
        self.assertIsNone(agents.get("implementer_effort"))

    def test_empty_values_do_not_emit_flags(self) -> None:
        argv = spawn.build_argv("implementer", "프롬프트", model="", effort="")
        self.assertNotIn("--model", argv, argv)
        self.assertNotIn("--effort", argv, argv)

    def test_missing_agents_node_is_not_a_crash(self) -> None:
        # 낡은 config.json (agents 없음) 을 그대로 읽어도 예전 argv 로 돌아간다.
        self.assertIsNone(schedule.effort_for(self.task, {"schema": 2}))
        self.assertIsNone(schedule.model_for(self.task, None))


# ── 컴파일: 닫힌 집합 밖의 강도는 에러다 ────────────────────────────────────
class TestInvalidEffortIsCompileError(unittest.TestCase):
    P3 = """## Part 3: Tasks
### Phase 1: 라우팅
- [ ] [T001] 오타난 강도
  - writes: src/routing.py
  - verify: bash tests/run-all.sh
  - effort: ultrahigh
  - ac: AC-01
"""

    def setUp(self) -> None:
        self.result = plan.compile(doc(self.P3), CFG)

    def test_compile_rejects_unknown_effort(self) -> None:
        self.assertFalse(self.result["ok"], plan.format_summary(self.result))
        self.assertTrue([e for e in self.result["errors"] if "ultrahigh" in e["text"]],
                        plan.format_summary(self.result))

    def test_error_prints_the_allowed_set(self) -> None:
        printed = " ".join("%s %s" % (e["message"], e["expected"]) for e in self.result["errors"])
        for level in plan.EFFORT_LEVELS:
            self.assertIn(level, printed, printed)

    def test_bad_value_is_not_silently_kept(self) -> None:
        # 오타를 조용히 무시하면 사용자는 강도를 올렸다고 믿는데 자식은 기본값으로 돈다.
        task = task_of(self.result, "T001")
        self.assertIsNone(task["effort"])
        argv = spawn.build_argv("implementer", "프롬프트",
                                effort=schedule.effort_for(task, CFG))
        self.assertNotIn("--effort", argv, argv)


if __name__ == "__main__":
    unittest.main()
