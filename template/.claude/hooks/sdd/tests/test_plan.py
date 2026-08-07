"""G3 회귀 테스트: plan.md 컴파일러 하드룰 11개, B31 회귀, plan_gate 판정, plan_record 기록."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conftest  # noqa: E402  (sys.path 세팅이 먼저 필요하다)
from conftest import SddTestCase  # noqa: E402

from lib import plan, project  # noqa: E402

HOOKS_DIR = conftest.HOOKS_DIR
EVENTS_DIR = os.path.join(HOOKS_DIR, "events")
sys.path.insert(0, EVENTS_DIR)   # 훅 모듈의 상수를 직접 검사하기 위해 (예: NO_PROMPT_MODES)
DISPATCHER = os.path.join(HOOKS_DIR, "sdd-hook.sh")
# 게이팅 훅의 "통과" 는 침묵이 아니다 — 디스패처가 빈 stdout 을 하드 deny 로 접는다.
PASS_SENTINEL = '{"sddHookDecision":"pass"}'

CFG = {"defaults": {"tdd": True, "budget": {"tool_calls": 120, "edits_per_file": 6}},
       "verify": {"default_for": {"tests/**": "uv run pytest ${path} -q",
                                  "src/**": "uv run pytest -q"}}}

PART1 = """## Part 1: Context & Requirements
### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 토큰 자동 갱신 | 만료마다 사람이 다시 로그인한다 |
| **안 한다** | 토큰 폐기 정책 | 갱신이 먼저다 |

### Acceptance Criteria

#### AC-01: 만료 토큰 자동 갱신
- **WHEN** access token 이 만료된 상태로 보호 API 를 호출하면
- **THE SYSTEM SHALL** refresh token 으로 1회 재발급 후 원 요청을 재시도한다
- `verify:` uv run pytest tests/auth/test_refresh.py -q
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 200
- `edits_per_file_max:` 8
- `forbidden_bash:` git push, rm -rf
- `required_verification:` uv run pytest
"""

PART2 = """## Part 2: Technical Design
| 파일 | 변경 |
|---|---|
| `src/auth/refresh.py` | 신규 |
"""

PART4 = """## Part 4: Risks & Verification
위험 없음.
"""


def doc(part3: str, part1: str = PART1, part2: str = PART2) -> str:
    return "\n".join(["---", "feature: 007-token-refresh", "parts_reviewed: [1, 2, 3, 4]", "---",
                      "", part1, part2, part3, PART4])


def rules(result) -> list:
    return [e["rule"] for e in result["errors"]]


def run_hook(script: str, payload: dict, extra_env=None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = HOOKS_DIR
    env.update(extra_env or {})
    return subprocess.run([sys.executable, os.path.join(EVENTS_DIR, script)],
                          input=json.dumps(payload), capture_output=True, text=True, env=env)


# ────────────────────────────────────────────────────────────────────────────
class TestNormalParse(unittest.TestCase):
    P3 = """## Part 3: Tasks
### Phase 2: Auth
- [ ] [T003] || refresh 로테이션 구현
  - writes: src/auth/**, tests/auth/test_refresh.py
  - needs: T001
  - verify: uv run pytest tests/auth/test_refresh.py -q
  - ac: AC-01
- [ ] [T001] 기반 정리
  - writes: src/base.py
  - verify: uv run pytest tests/base -q
"""

    def setUp(self) -> None:
        self.result = plan.compile(doc(self.P3), CFG)

    def test_no_errors(self) -> None:
        self.assertEqual(self.result["errors"], [], plan.format_summary(self.result))

    def test_task_fields(self) -> None:
        task = self.result["tasks"][0]
        self.assertEqual(task["tid"], "T003")
        self.assertTrue(task["parallel_marked"])
        self.assertEqual(task["phase_label"], "Phase 2: Auth")
        self.assertEqual(task["writes"], ["src/auth/**", "tests/auth/test_refresh.py"])
        self.assertEqual(task["needs"], ["T001"])
        self.assertEqual(task["ac"], ["AC-01"])
        self.assertTrue(task["tdd"])  # config.defaults.tdd

    def test_ac_five_fields(self) -> None:
        ac = self.result["acs"][0]
        self.assertEqual(ac["id"], "AC-01")
        self.assertEqual(ac["title"], "만료 토큰 자동 갱신")
        self.assertEqual(ac["verify"], "uv run pytest tests/auth/test_refresh.py -q")
        self.assertEqual(ac["expect_exit"], 0)
        self.assertEqual(ac["class"], "functionality")
        self.assertIs(ac["must_pass"], True)

    def test_exec_ac_is_machine_consumed(self) -> None:
        self.assertEqual(self.result["exec_ac"]["tool_calls_max"], 200)
        self.assertEqual(self.result["exec_ac"]["edits_per_file_max"], 8)
        self.assertEqual(self.result["exec_ac"]["forbidden_bash"], ["git push", "rm -rf"])

    def test_summary_shape_is_forced(self) -> None:  # D-51
        self.assertEqual(set(self.result["summary"]), {"tasks", "acs", "ignored_lines", "warnings"})
        self.assertEqual(self.result["summary"]["tasks"], 2)
        self.assertEqual(self.result["summary"]["acs"], 1)
        self.assertEqual(self.result["summary"]["ignored_lines"], 0)
        self.assertIn("{tasks: 2, acs: 1, ignored_lines: 0", plan.format_summary(self.result))

    def test_parts_and_frontmatter(self) -> None:
        self.assertEqual(self.result["parts_present"], [1, 2, 3, 4])
        self.assertEqual(self.result["frontmatter"]["feature"], "007-token-refresh")


class TestHardRules(unittest.TestCase):
    def test_rule1_zero_tasks(self) -> None:
        self.assertIn(1, rules(plan.compile(doc("## Part 3: Tasks\n설명만 있다.\n"), CFG)))

    def test_rule2_parallel_without_writes(self) -> None:
        result = plan.compile(doc("## Part 3: Tasks\n- [ ] [T001] || 병렬인데 선언이 없다\n"), CFG)
        self.assertIn(2, rules(result))

    def test_rule2_not_raised_when_serial(self) -> None:
        result = plan.compile(doc("## Part 3: Tasks\n- [ ] [T001] 직렬이라 괜찮다\n"), CFG)
        self.assertNotIn(2, rules(result))

    def test_rule3_cycle_prints_whole_path(self) -> None:
        p3 = ("## Part 3: Tasks\n"
              "- [ ] [T001] a\n  - needs: T003\n  - writes: a.py\n"
              "- [ ] [T002] b\n  - needs: T001\n  - writes: b.py\n"
              "- [ ] [T003] c\n  - needs: T002\n  - writes: c.py\n")
        errors = [e for e in plan.compile(doc(p3), CFG)["errors"] if e["rule"] == 3]
        self.assertEqual(len(errors), 1)
        for tid in ("T001", "T002", "T003"):
            self.assertIn(tid, errors[0]["message"])

    def test_rule3_self_loop(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - needs: T001\n  - writes: a.py\n"
        self.assertIn(3, rules(plan.compile(doc(p3), CFG)))

    def test_rule4_unknown_need(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - needs: T099\n  - writes: a.py\n"
        errors = [e for e in plan.compile(doc(p3), CFG)["errors"] if e["rule"] == 4]
        self.assertEqual(len(errors), 1)
        self.assertIn("T099", errors[0]["message"])

    def test_rule5_duplicate_tid(self) -> None:
        p3 = ("## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
              "- [ ] [T001] 또 a\n  - writes: b.py\n")
        self.assertIn(5, rules(plan.compile(doc(p3), CFG)))

    def test_rule6_zero_acs(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        result = plan.compile(doc(p3, part1="## Part 1: Context & Requirements\n### 한눈에\n\n| | 무엇 |\n|---|---|\n| **한다** | x |\n| **안 한다** | y |\n\n설명뿐.\n"), CFG)
        self.assertIn(6, rules(result))

    def test_rule7_unparseable_expect_exit(self) -> None:
        part1 = PART1.replace("- `expect_exit:` 0", "- `expect_exit:` 영")
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        self.assertIn(7, rules(plan.compile(doc(p3, part1=part1), CFG)))

    def test_rule7_not_error_without_verify(self) -> None:
        part1 = PART1.replace("- `verify:` uv run pytest tests/auth/test_refresh.py -q\n", "")
        part1 = part1.replace("- `expect_exit:` 0", "- `expect_exit:` 영")
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        self.assertNotIn(7, rules(plan.compile(doc(p3, part1=part1), CFG)))

    def test_rule8_overlap_is_warning_not_error(self) -> None:
        p3 = ("## Part 3: Tasks\n### Phase 1: X\n"
              "- [ ] [T001] || a\n  - writes: src/auth/**\n"
              "- [ ] [T002] || b\n  - writes: src/auth/token.py\n")
        result = plan.compile(doc(p3), CFG)
        self.assertEqual(result["errors"], [], plan.format_summary(result))
        self.assertTrue(any("직렬화" in w for w in result["warnings"]))

    def test_rule8_not_raised_across_phases(self) -> None:
        p3 = ("## Part 3: Tasks\n### Phase 1: X\n- [ ] [T001] || a\n  - writes: src/auth/**\n"
              "### Phase 2: Y\n- [ ] [T002] || b\n  - writes: src/auth/token.py\n")
        self.assertFalse(any("직렬화" in w for w in plan.compile(doc(p3), CFG)["warnings"]))

    def test_rule9_missing_exec_ac_is_warning_with_defaults(self) -> None:
        part1 = PART1.split("### 실행 경로")[0]
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        result = plan.compile(doc(p3, part1=part1), CFG)
        self.assertEqual(result["errors"], [], plan.format_summary(result))
        self.assertTrue(any("실행 경로 AC 미기재" in w for w in result["warnings"]))
        self.assertEqual(result["exec_ac"]["tool_calls_max"], 120)
        self.assertEqual(result["exec_ac"]["edits_per_file_max"], 6)

    def test_rule10_taskish_line_is_error_with_line_and_text(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T1] 자릿수가 모자란 TID\n"
        errors = [e for e in plan.compile(doc(p3), CFG)["errors"] if e["rule"] == 10]
        self.assertEqual(len(errors), 1)
        self.assertIsNotNone(errors[0]["line"])
        self.assertIn("T1", errors[0]["text"])
        self.assertTrue(errors[0]["expected"])

    def test_rule10_variants(self) -> None:
        for bad in ("- [~] [T003] 이상한 체크박스",
                    "- [] [T003] 체크박스 공백 없음",
                    "* [ ] [T003] 별표 불릿",
                    "- [ ] T003 대괄호 없음"):
            with self.subTest(bad=bad):
                result = plan.compile(doc("## Part 3: Tasks\n%s\n" % bad), CFG)
                self.assertIn(10, rules(result), bad)

    def test_rule11_typo_subkey_is_error_not_silence(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n  - verifies: pytest -q\n"
        errors = [e for e in plan.compile(doc(p3), CFG)["errors"] if e["rule"] == 11]
        self.assertEqual(len(errors), 1)
        self.assertIn("verifies", errors[0]["message"])
        self.assertIn("verify", errors[0]["expected"])

    def test_rule11_covers_write_need_typos(self) -> None:
        for bad in ("write", "need", "verifys", "ac_ids", "isolate"):
            with self.subTest(key=bad):
                p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n  - %s: x\n" % bad
                self.assertIn(11, rules(plan.compile(doc(p3), CFG)), bad)

    def test_rule11_in_ac_block(self) -> None:
        part1 = PART1.replace("- `class:` functionality", "- `klass:` functionality")
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        self.assertIn(11, rules(plan.compile(doc(p3, part1=part1), CFG)))


class TestB31Regressions(unittest.TestCase):
    """B31: 사람이 손으로 고친 한 줄이 조용히 사라지면 안 된다."""

    def test_uppercase_checkbox_is_parsed_not_dropped(self) -> None:
        p3 = "## Part 3: Tasks\n- [X] [T001] 마이그레이션 추가\n  - writes: alembic/**\n"
        result = plan.compile(doc(p3), CFG)
        self.assertEqual([t["tid"] for t in result["tasks"]], ["T001"])
        self.assertEqual(result["summary"]["tasks"], 1)
        self.assertEqual(result["ignored_lines"], [])

    def test_lowercase_x_checkbox(self) -> None:
        p3 = "## Part 3: Tasks\n- [x] [T001] a\n  - writes: a.py\n"
        self.assertEqual(len(plan.compile(doc(p3), CFG)["tasks"]), 1)

    def test_three_and_four_space_indent_subkeys_attach(self) -> None:
        for indent in ("  ", "   ", "    "):
            with self.subTest(width=len(indent)):
                p3 = ("## Part 3: Tasks\n- [ ] [T001] a\n"
                      "%s- writes: src/a.py\n%s- needs: \n" % (indent, indent))
                result = plan.compile(doc(p3), CFG)
                self.assertEqual(result["tasks"][0]["writes"], ["src/a.py"])
                self.assertEqual(result["ignored_lines"], [])

    def test_misindented_subkey_is_error_not_silent_drop(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n     - writes: src/a.py\n"
        result = plan.compile(doc(p3), CFG)
        self.assertIn(10, rules(result))
        self.assertNotIn("src/a.py", result["tasks"][0]["writes"])

    def test_tid_four_digits_and_two_digits(self) -> None:
        p3 = ("## Part 3: Tasks\n- [ ] [T01] a\n  - writes: a.py\n"
              "- [ ] [T1234] b\n  - writes: b.py\n")
        result = plan.compile(doc(p3), CFG)
        self.assertEqual([t["tid"] for t in result["tasks"]], ["T01", "T1234"])
        self.assertEqual(result["errors"], [], plan.format_summary(result))

    def test_fenced_examples_do_not_produce_tasks_or_errors(self) -> None:
        p3 = ("## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n\n"
              "```\n- [ ] [T999] 예시일 뿐\n```\n")
        result = plan.compile(doc(p3), CFG)
        self.assertEqual([t["tid"] for t in result["tasks"]], ["T001"])
        self.assertEqual(result["errors"], [], plan.format_summary(result))


class TestDerivation(unittest.TestCase):
    def test_writes_derived_from_verify_path(self) -> None:
        p3 = ("## Part 3: Tasks\n- [ ] [T001] a\n"
              "  - verify: uv run pytest tests/auth/test_refresh.py -q\n")
        result = plan.compile(doc(p3), CFG)
        task = result["tasks"][0]
        self.assertEqual(task["writes"], ["tests/auth/test_refresh.py"])
        self.assertEqual(task["writes_source"], "derived")
        self.assertTrue(any(s["field"] == "writes" for s in result["suggestions"]))

    def test_writes_derived_from_part2_impact_table(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] src/auth/refresh.py 를 고친다\n"
        task = plan.compile(doc(p3), CFG)["tasks"][0]
        self.assertEqual(task["writes"], ["src/auth/refresh.py"])

    def test_verify_derived_from_config_default_for(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: tests/auth/test_a.py\n"
        task = plan.compile(doc(p3), CFG)["tasks"][0]
        self.assertEqual(task["verify"], "uv run pytest tests/auth/test_a.py -q")
        self.assertEqual(task["verify_source"], "derived")

    def test_derivation_failure_on_parallel_is_rule2(self) -> None:
        p3 = "## Part 3: Tasks\n- [ ] [T001] || 아무 경로 힌트가 없다\n"
        self.assertIn(2, rules(plan.compile(doc(p3), CFG)))


class TestNormalizedHash(unittest.TestCase):
    def test_whitespace_insensitive(self) -> None:
        a = "## Part 3: Tasks\n- [ ] [T001] a\n  - writes: a.py\n"
        b = "## Part 3:   Tasks\n- [ ] [T001] a   \n\t- writes: a.py\n\n\n"
        self.assertEqual(plan.sha256_normalized(a), plan.sha256_normalized(b))

    def test_blank_line_runs_collapse_but_do_not_vanish(self) -> None:
        one = "a\n\nb\n"
        many = "a\n\n\n\n\nb\n"
        none = "a\nb\n"
        self.assertEqual(plan.sha256_normalized(one), plan.sha256_normalized(many))
        self.assertNotEqual(plan.sha256_normalized(one), plan.sha256_normalized(none))

    def test_content_sensitive(self) -> None:
        a = "- [ ] [T001] a\n"
        b = "- [ ] [T002] a\n"
        self.assertNotEqual(plan.sha256_normalized(a), plan.sha256_normalized(b))

    def test_is_hex_sha256(self) -> None:
        digest = plan.sha256_normalized("x")
        self.assertEqual(len(digest), 64)
        int(digest, 16)


# ────────────────────────────────────────────────────────────────────────────
class HookCase(SddTestCase):
    FEATURE = "007-token-refresh"
    SESSION = "sess-abc"

    P3 = ("## Part 3: Tasks\n- [ ] [T001] a\n  - writes: src/a.py\n"
          "  - verify: uv run pytest -q\n")

    def setUp(self) -> None:
        super().setUp()
        self.root = self.project(git_init=False)
        self.md = doc(self.P3)
        path = plan.plan_path(self.root, self.FEATURE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.md)
        session = conftest.os.path.join(self.root, ".sdd", "run", "sessions", self.SESSION)
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "active-feature"), "w", encoding="utf-8") as handle:
            handle.write(self.FEATURE + "\n")

    def payload(self, **over) -> dict:
        event = {"session_id": self.SESSION, "transcript_path": "/dev/null", "cwd": self.root,
                 "hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode",
                 "tool_input": {"plan": "본문"}, "tool_use_id": "tu_1",
                 "permission_mode": "plan", "prompt_id": "p1", "effort": "high"}
        event.update(over)
        return event

    def approve(self, part: int, *, verdict: str = "approved", sha=None) -> str:
        body = plan.parse_parts(self.md).get(part) or ""
        record = {"schema": 2, "part": part, "feature": self.FEATURE, "verdict": verdict,
                  "backend": "native", "recorded_by": "hook:post-exit-plan-mode",
                  "session_id": self.SESSION, "at": "2026-08-06T00:00:00Z",
                  "content": body,
                  "content_sha256": sha if sha is not None else plan.sha256_normalized(body),
                  "plan_sha256": plan.sha256_normalized(self.md), "rounds": 1,
                  "annotations_open": 0, "bypass_reason": None}
        path = plan.review_path(self.root, self.FEATURE, part)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False)
        return path

    def approve_all(self) -> None:
        for part in plan.PARTS:
            self.approve(part)

    def ticket(self, part: int, *, expires_at: str = "2099-01-01T00:00:00Z",
               round_: int = 2, part_field=None) -> str:
        path = plan.ticket_path(self.root, self.SESSION, part)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"part": part if part_field is None else part_field, "round": round_,
                       "issued_at": "2026-08-06T00:00:00Z", "expires_at": expires_at,
                       "nonce": "n1"}, handle)
        return path


class TestPlanGate(HookCase):
    def gate(self, env=None, **over) -> subprocess.CompletedProcess:
        # ★ 기본으로 plannotator 를 **끈다**. 켜 두면 게이트가 실제 서버를 띄우고
        #   고정 포트(19432)를 점유한 채 프로세스가 남는다(실측: 테스트 1회에 1개 유출).
        #   켜야 하는 테스트만 명시적으로 env 를 넘긴다.
        extra = {"SDD_PLANNOTATOR": "0"}
        extra.update(env or {})
        proc = run_hook("plan_gate.py", self.payload(**over), extra_env=extra)
        self.assertNotIn("allow", proc.stdout, "plan_gate 는 절대 allow 를 내지 않는다 (D-11)")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def decision(self, proc) -> str:
        if proc.stdout.strip() == PASS_SENTINEL:
            return "pass"
        return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]

    def assertPass(self, proc) -> None:
        self.assertEqual(proc.stdout.strip(), PASS_SENTINEL,
                         "게이팅 훅의 통과는 PASS_SENTINEL 이어야 한다 (빈 stdout = 하드 deny)")

    def test_no_project_root_exits_zero_silently(self) -> None:
        self.assertPass(self.gate(cwd=self.tmpdir))

    def test_non_sdd_plan_exits_zero(self) -> None:
        self.assertPass(self.gate(session_id="other-session"))

    def test_missing_approvals_denies_with_part_table(self) -> None:
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")
        reason = json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        for part in plan.PARTS:
            self.assertIn("Part %d" % part, reason)
        self.assertIn("pending", reason)

    def test_all_approved_and_hash_match_exits_zero(self) -> None:
        self.approve_all()
        self.assertPass(self.gate())

    def test_stale_approved_reopens_the_gate(self) -> None:
        self.approve_all()
        self.approve(3, sha="0" * 64)  # 승인 이후 Part 3 본문이 바뀐 상태를 흉내낸다
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")
        self.assertIn("stale-approved",
                      json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_plan_md_edit_after_approval_is_detected(self) -> None:
        self.approve_all()
        with open(plan.plan_path(self.root, self.FEATURE), "a", encoding="utf-8") as handle:
            handle.write("\n- [ ] [T999] 몰래 추가한 태스크\n  - writes: x.py\n")
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")

    def test_changes_requested_record_is_not_approval(self) -> None:
        self.approve_all()
        self.approve(2, verdict="changes-requested")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_malformed_review_record_denies(self) -> None:
        self.approve_all()
        with open(plan.review_path(self.root, self.FEATURE, 1), "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")
        self.assertIn("malformed",
                      json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_valid_ticket_opens_the_gate(self) -> None:
        self.ticket(2)
        self.assertPass(self.gate())

    def test_ticket_is_not_consumed_by_the_gate(self) -> None:  # D-15: 소비는 plan_record 가 한다
        path = self.ticket(2)
        self.gate()
        self.assertTrue(os.path.exists(path))

    def test_expired_ticket_does_not_open_the_gate(self) -> None:
        self.ticket(2, expires_at="2000-01-01T00:00:00Z")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_ticket_part_mismatch_does_not_open_the_gate(self) -> None:
        self.ticket(2, part_field=3)
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_malformed_ticket_does_not_open_the_gate(self) -> None:
        path = plan.ticket_path(self.root, self.SESSION, 2)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{{{")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_malformed_stdin_denies(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = HOOKS_DIR
        proc = subprocess.run([sys.executable, os.path.join(EVENTS_DIR, "plan_gate.py")],
                              input="not json", capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"],
                         "deny")
        self.assertIn("malformed hook payload", proc.stdout)

    def test_missing_plan_md_denies(self) -> None:
        os.unlink(plan.plan_path(self.root, self.FEATURE))
        self.assertEqual(self.decision(self.gate()), "deny")

    # ── plannotator 백엔드 (F-32 / F-33 / F-34) ────────────────────────────
    def _declare_plannotator(self) -> None:
        with open(os.path.join(self.root, ".sdd", "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"review": {"backend": "plannotator"}}, fh)

    def _outcome_path(self, part: int) -> str:
        body = plan.parse_parts(plan.read_plan(self.root, self.FEATURE))[part]
        sha = plan.sha256_normalized(body)
        return os.path.join(project.run_dir(self.root), "plannotator",
                            sha[:16] + ".outcome.json")

    def _result_path(self, part: int) -> str:
        return self._outcome_path(part).replace(".outcome.json", ".json")

    def test_no_prompt_modes_cover_auto_and_dontask(self) -> None:
        """실측 F-32: `auto`/`dontAsk` 에서도 PermissionRequest 훅은 발화하지 않는다.

        예전에는 `bypassPermissions` 하나만 알고 있어서 `auto` 세션이 게이트를 그냥
        통과하고 승인 레코드에 `backend:"plannotator"` 가 박혔다 — 돌지도 않은 리뷰다.
        """
        import plan_gate  # noqa: F401  (events/ 는 sys.path 에 있다)

        for mode in ("bypassPermissions", "auto", "dontAsk"):
            self.assertIn(mode, plan_gate.NO_PROMPT_MODES, "%s 가 빠져 있다" % mode)

    def test_no_prompt_mode_degrades_to_native_when_plannotator_unavailable(self) -> None:
        """리뷰 화면을 못 띄워도 **거부하지 않는다** (F-34).

        승인의 위조 불가능성은 PostToolUse 가 여전히 보장하고 잃는 것은 주석 UI 뿐이다.
        대신 그 사실이 판정 아티팩트에 남아야 한다 — 그래야 backend 를 정직하게 적는다.
        """
        self._declare_plannotator()
        self.ticket(2)
        self.assertPass(self.gate(permission_mode="auto"))
        outcome = json.load(open(self._outcome_path(2), encoding="utf-8"))
        self.assertEqual("native", outcome["backend"])
        self.assertEqual("unavailable", outcome["decision"])
        self.assertTrue(outcome.get("reason"), "강등 사유가 비어 있으면 침묵 강등이다")

    def test_no_prompt_mode_passes_on_recorded_approval(self) -> None:
        """사용자가 브라우저에서 승인해 result-file 이 생긴 뒤의 재호출은 통과한다."""
        self._declare_plannotator()
        self.ticket(2)
        result = self._result_path(2)
        os.makedirs(os.path.dirname(result), exist_ok=True)
        with open(result, "w", encoding="utf-8") as fh:
            json.dump({"decision": "approved"}, fh)
        self.assertPass(self.gate(permission_mode="auto"))
        outcome = json.load(open(self._outcome_path(2), encoding="utf-8"))
        self.assertEqual(("plannotator", "approved", "gate"),
                         (outcome["backend"], outcome["decision"], outcome["via"]))

    def test_no_prompt_mode_denies_on_recorded_rejection(self) -> None:
        self._declare_plannotator()
        self.ticket(2)
        result = self._result_path(2)
        os.makedirs(os.path.dirname(result), exist_ok=True)
        with open(result, "w", encoding="utf-8") as fh:
            json.dump({"decision": "changes_requested"}, fh)
        proc = self.gate(permission_mode="auto")
        self.assertEqual("deny", self.decision(proc))
        self.assertFalse(os.path.exists(result), "판정을 소비하지 않으면 다음 제출이 같은 답을 재사용한다")

    def test_plannotator_backend_in_normal_mode_allows_ticket_path(self) -> None:
        """`default` 는 프롬프트가 사람에게 가므로 플러그인 훅에 맡기고 게이트는 비켜선다."""
        self._declare_plannotator()
        self.ticket(2)
        self.assertPass(self.gate(permission_mode="default"))
        self.assertFalse(os.path.exists(self._outcome_path(2)),
                         "대화형 모드에서는 게이트가 리뷰를 몰지 않는다")

    def test_other_tool_name_is_ignored(self) -> None:
        self.assertPass(self.gate(tool_name="Bash"))

    def test_gate_writes_no_state(self) -> None:  # D-22
        self.approve_all()
        self.gate()
        self.assertFalse(os.path.exists(
            os.path.join(self.root, ".sdd", "features", self.FEATURE, "state.json")))


class TestPlanRecord(HookCase):
    APPROVED = ("User has approved your plan. You can now start coding.\n\n"
                "## Approved Plan:\n### Part 2\n본문입니다\n")
    EDITED = ("User has approved your plan.\n\n"
              "## Approved Plan (edited by user):\n### Part 2\n사용자가 고친 본문\n")
    REJECTED = "[Plan Rejected] 이 부분을 다시 보라"
    NO_MARKER = "User has approved exiting plan mode. You can now proceed."

    def record(self, response, **over) -> subprocess.CompletedProcess:
        payload = self.payload(hook_event_name="PostToolUse", tool_response=response, **over)
        proc = run_hook("plan_record.py", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def read_record(self, part: int):
        path = plan.review_path(self.root, self.FEATURE, part)
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def events(self) -> list:
        path = os.path.join(self.root, ".sdd", "run", "hook-events.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_approved_marker_writes_record(self) -> None:
        self.ticket(2, round_=3)
        self.record(self.APPROVED)
        record = self.read_record(2)
        self.assertIsNotNone(record)
        self.assertEqual(record["verdict"], "approved")
        self.assertEqual(record["recorded_by"], "hook:post-exit-plan-mode")
        self.assertEqual(record["part"], 2)
        self.assertEqual(record["feature"], self.FEATURE)
        self.assertEqual(record["rounds"], 3)
        self.assertIs(record["edited_by_user"], False)

    def test_recorded_hash_matches_plan_md_part_body(self) -> None:
        self.ticket(2)
        self.record(self.APPROVED)
        body = plan.parse_parts(self.md)[2]
        self.assertEqual(self.read_record(2)["content_sha256"], plan.sha256_normalized(body))
        self.assertEqual(self.read_record(2)["content"], body)

    def test_recorded_record_satisfies_the_gate(self) -> None:
        for part in plan.PARTS:
            self.ticket(part)
            self.record(self.APPROVED)
        statuses = plan.part_status(self.root, self.FEATURE)
        self.assertTrue(plan.all_approved(statuses), statuses)

    def test_edited_marker_sets_edited_flag(self) -> None:
        self.ticket(2)
        self.record(self.EDITED)
        self.assertIs(self.read_record(2)["edited_by_user"], True)
        self.assertEqual(self.read_record(2)["verdict"], "approved")

    def test_rejected_marker_records_changes_requested(self) -> None:
        self.ticket(2)
        self.record(self.REJECTED)
        self.assertEqual(self.read_record(2)["verdict"], "changes-requested")
        self.assertFalse(any(e["type"] == "phase" for e in self.events()))

    def test_no_marker_records_nothing(self) -> None:
        self.ticket(2)
        self.record(self.NO_MARKER)
        self.assertIsNone(self.read_record(2))

    def test_ticket_is_consumed_atomically(self) -> None:
        path = self.ticket(2)
        self.record(self.APPROVED)
        self.assertFalse(os.path.exists(path))

    def test_second_call_without_ticket_does_not_rewrite(self) -> None:
        self.ticket(2)
        self.record(self.APPROVED)
        first = self.read_record(2)["at"]
        self.record(self.EDITED)  # 티켓이 없으므로 레코드는 그대로여야 한다
        self.assertEqual(self.read_record(2)["at"], first)
        self.assertIs(self.read_record(2)["edited_by_user"], False)

    def test_expired_ticket_is_consumed_but_not_recorded(self) -> None:
        path = self.ticket(2, expires_at="2000-01-01T00:00:00Z")
        self.record(self.APPROVED)
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(self.read_record(2))

    def test_phase_event_only_when_all_four_approved(self) -> None:
        self.approve(1)
        self.approve(2)
        self.approve(3)
        self.record(self.APPROVED)
        self.assertFalse(any(e["type"] == "phase" for e in self.events()))
        self.approve(4)
        self.record(self.APPROVED)
        phases = [e for e in self.events() if e["type"] == "phase"]
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0]["to"], "planned")
        self.assertEqual(phases[0]["by"], "hook:post-exit-plan-mode")
        self.assertEqual(phases[0]["feature"], self.FEATURE)

    def test_review_event_is_appended_for_the_runner(self) -> None:
        self.ticket(2)
        self.record(self.APPROVED)
        reviews = [e for e in self.events() if e["type"] == "review"]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["part"], "2")
        self.assertEqual(reviews[0]["status"], "approved")
        self.assertEqual(reviews[0]["approved_sha256"], reviews[0]["current_sha256"])

    def test_record_writes_no_state_json(self) -> None:  # D-20
        for part in plan.PARTS:
            self.ticket(part)
            self.record(self.APPROVED)
        self.assertFalse(os.path.exists(
            os.path.join(self.root, ".sdd", "features", self.FEATURE, "state.json")))

    def test_non_sdd_session_records_nothing(self) -> None:
        self.record(self.APPROVED, session_id="other-session")
        self.assertIsNone(self.read_record(2))

    def test_other_tool_name_records_nothing(self) -> None:
        self.ticket(2)
        self.record(self.APPROVED, tool_name="Bash")
        self.assertIsNone(self.read_record(2))

    def test_malformed_stdin_is_silent(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = HOOKS_DIR
        proc = subprocess.run([sys.executable, os.path.join(EVENTS_DIR, "plan_record.py")],
                              input="not json", capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class TestEndToEnd(HookCase):
    """게이트 거부 → 훅이 4파트를 기록 → 게이트 개방 → plan.md 수정 → 다시 거부."""

    def gate_decision(self, **over) -> str:
        proc = run_hook("plan_gate.py", self.payload(**over))
        self.assertNotIn("allow", proc.stdout)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if proc.stdout.strip() == PASS_SENTINEL:
            return "pass"
        return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_full_cycle(self) -> None:
        self.assertEqual(self.gate_decision(), "deny")
        for part in plan.PARTS:
            self.ticket(part)
            self.assertEqual(self.gate_decision(), "pass")  # 티켓 유효 → 제출 허용
            proc = run_hook("plan_record.py", self.payload(
                hook_event_name="PostToolUse",
                tool_response="## Approved Plan:\n본문 %d\n" % part))
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.gate_decision(), "pass")

        with open(plan.plan_path(self.root, self.FEATURE), "a", encoding="utf-8") as handle:
            handle.write("\n### Phase 9: 몰래 추가\n- [ ] [T999] x\n  - writes: x.py\n")
        self.assertEqual(self.gate_decision(), "deny")  # D-13 stale-approved


class TestTicketProducer(HookCase):
    """D-15 의 **생산자**가 실재하는지 고정한다.

    다른 테스트는 전부 티켓을 손으로 위조하므로(`HookCase.ticket`), 생산자가 통째로
    없어도 전부 green 이었다. 실제로 없었고 그 결과 `review/part-N.json` 이 영원히
    생기지 않아 phase 는 `planned` 로 갈 수 없었다. 여기서만 진짜 경로를 때린다.
    """

    def test_runner_mints_a_ticket_the_gate_accepts(self) -> None:
        minted = plan.mint_ticket(self.root, self.SESSION, 2, self.FEATURE)
        self.assertEqual(minted["path"], plan.ticket_path(self.root, self.SESSION, 2))
        self.assertTrue(os.path.exists(minted["path"]))
        proc = run_hook("plan_gate.py", self.payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), PASS_SENTINEL)

    def test_minted_ticket_drives_plan_record_to_write_the_record(self) -> None:
        plan.mint_ticket(self.root, self.SESSION, 3, self.FEATURE)
        proc = run_hook("plan_record.py", self.payload(
            hook_event_name="PostToolUse", tool_response="## Approved Plan:\n본문"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        path = plan.review_path(self.root, self.FEATURE, 3)
        self.assertTrue(os.path.exists(path), "생산자 티켓으로 레코드가 생겨야 한다")
        with open(path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["part"], 3)
        self.assertFalse(os.path.exists(plan.ticket_path(self.root, self.SESSION, 3)),
                         "소비는 plan_record 가 한다")

    def test_round_increments_from_the_prior_record(self) -> None:
        self.assertEqual(plan.mint_ticket(self.root, self.SESSION, 1,
                                          self.FEATURE)["ticket"]["round"], 1)
        self.approve(1)          # rounds: 1
        self.assertEqual(plan.mint_ticket(self.root, self.SESSION, 1,
                                          self.FEATURE)["ticket"]["round"], 2)

    def test_only_one_ticket_is_live_per_session(self) -> None:
        plan.mint_ticket(self.root, self.SESSION, 1, self.FEATURE)
        plan.mint_ticket(self.root, self.SESSION, 4, self.FEATURE)
        self.assertFalse(os.path.exists(plan.ticket_path(self.root, self.SESSION, 1)))
        self.assertTrue(os.path.exists(plan.ticket_path(self.root, self.SESSION, 4)))

    def test_bad_part_and_missing_session_are_refused(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.mint_ticket(self.root, self.SESSION, 5, self.FEATURE)
        with self.assertRaises(plan.PlanError):
            plan.mint_ticket(self.root, "", 1, self.FEATURE)


@unittest.skipUnless(os.path.isfile(DISPATCHER), "sdd-hook.sh 가 아직 없다")
class TestThroughDispatcher(HookCase):
    """디스패처 경유 계약: 게이팅 이벤트의 빈 stdout 은 하드 deny 다(B16).

    훅을 직접 호출하는 다른 테스트들은 이 계약을 볼 수 없으므로 여기서만 고정한다.
    """

    def dispatch(self, event: str, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", DISPATCHER, event], input=json.dumps(payload),
                              capture_output=True, text=True, env=dict(os.environ))

    def test_pass_is_swallowed_so_runtime_sees_nothing(self) -> None:
        self.approve_all()
        proc = self.dispatch("plan-gate", self.payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "통과는 런타임에 빈 stdout 으로 도달해야 한다")

    def test_deny_reaches_the_runtime_verbatim(self) -> None:
        proc = self.dispatch("plan-gate", self.payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(payload["permissionDecision"], "deny")
        self.assertIn("Part 1", payload["permissionDecisionReason"])

    def test_non_sdd_pass_is_also_swallowed(self) -> None:
        proc = self.dispatch("plan-gate", self.payload(session_id="other-session"))
        self.assertEqual(proc.stdout, "")

    def test_plan_record_is_observational_and_silent(self) -> None:
        self.ticket(2)
        payload = self.payload(hook_event_name="PostToolUse",
                               tool_response="## Approved Plan:\n본문\n")
        proc = self.dispatch("plan-record", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(os.path.exists(plan.review_path(self.root, self.FEATURE, 2)))


class TestMarkerContract(unittest.TestCase):
    """런타임 바이너리 2.1.222 에서 확인한 문자열이다. 임의로 바꾸면 승인 판정이 무너진다."""

    def test_marker_literals(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "plan_record_mod", os.path.join(EVENTS_DIR, "plan_record.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        self.assertEqual(module.MARK_EDITED, "## Approved Plan (edited by user):\n")
        self.assertEqual(module.MARK_PLAIN, "## Approved Plan:\n")
        self.assertEqual(module.MARK_REJECTED, "[Plan Rejected]")

    def test_edited_form_wins_over_plain_form(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "plan_record_mod2", os.path.join(EVENTS_DIR, "plan_record.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        text = "## Approved Plan (edited by user):\n본문"
        self.assertEqual(module.classify(text), ("approved", True, "본문"))
        self.assertEqual(module.flatten([{"type": "text", "text": "a"}, {"text": "b"}]), "ab")
        self.assertEqual(module.classify("아무 마커도 없다")[0], None)


if __name__ == "__main__":
    unittest.main()
