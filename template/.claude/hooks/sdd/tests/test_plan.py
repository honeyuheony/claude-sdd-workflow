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
sys.path.insert(0, EVENTS_DIR)   # 훅 모듈을 직접 import 해 소스를 검사하기 위해 (test_gate_never_spawns_a_process)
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

    def body(self, gate: str) -> str:
        """게이트 본문 — 구성 파트를 이어붙인 단일 문자열. 승인 해시의 유일한 입력이다."""
        return plan.gate_body(plan.parse_parts(self.md), gate) or ""

    def approve(self, gate: str, *, verdict: str = "approved", sha=None) -> str:
        body = self.body(gate)
        record = {"schema": 2, "gate": gate, "parts": list(plan.GATES[gate]),
                  "feature": self.FEATURE, "verdict": verdict,
                  "backend": "native", "recorded_by": "hook:post-exit-plan-mode",
                  "session_id": self.SESSION, "at": "2026-08-06T00:00:00Z",
                  "content": body,
                  "content_sha256": sha if sha is not None else plan.sha256_normalized(body),
                  "plan_sha256": plan.sha256_normalized(self.md), "rounds": 1,
                  "annotations_open": 0, "bypass_reason": None}
        path = plan.review_path(self.root, self.FEATURE, gate)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False)
        return path

    def approve_all(self) -> None:
        for gate in plan.GATES:
            self.approve(gate)

    def ticket(self, gate: str, *, expires_at: str = "2099-01-01T00:00:00Z",
               round_: int = 2, gate_field=None) -> str:
        path = plan.ticket_path(self.root, self.SESSION, gate)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"gate": gate if gate_field is None else gate_field, "round": round_,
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

    def test_missing_approvals_denies_with_gate_table(self) -> None:
        """거부 본문은 **모든 게이트**와 그 상태를 빠짐없이 인쇄해야 한다.

        사용자가 게이트에 관해 읽는 유일한 설명이 이 표다. 게이트 하나가 표에서 빠지면
        사람은 무엇이 남았는지 모른 채 같은 거부를 반복해서 본다.
        """
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")
        reason = json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        for gate in plan.GATES:
            self.assertIn(plan.gate_label(gate), reason)
        self.assertIn("pending", reason)

    def test_all_approved_and_hash_match_exits_zero(self) -> None:
        self.approve_all()
        self.assertPass(self.gate())

    def test_stale_approved_reopens_the_gate(self) -> None:
        self.approve_all()
        self.approve("B", sha="0" * 64)  # 승인 이후 Part 2+3+4 본문이 바뀐 상태를 흉내낸다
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
        self.approve("B", verdict="changes-requested")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_malformed_review_record_denies(self) -> None:
        self.approve_all()
        with open(plan.review_path(self.root, self.FEATURE, "A"), "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        proc = self.gate()
        self.assertEqual(self.decision(proc), "deny")
        self.assertIn("malformed",
                      json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_valid_ticket_opens_the_gate(self) -> None:
        self.ticket("B")
        self.assertPass(self.gate())

    def test_ticket_is_not_consumed_by_the_gate(self) -> None:  # D-15: 소비는 plan_record 가 한다
        path = self.ticket("B")
        self.gate()
        self.assertTrue(os.path.exists(path))

    def test_expired_ticket_does_not_open_the_gate(self) -> None:
        self.ticket("B", expires_at="2000-01-01T00:00:00Z")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_ticket_gate_mismatch_does_not_open_the_gate(self) -> None:
        """파일명과 내용의 게이트 id 가 어긋난 티켓은 통과권이 아니다.

        게이트 id 는 **문자열**이다. 이 검사를 `int()` 로 되돌리면 언제나 0 == 0 이 되어
        검사가 통째로 사라진다.
        """
        self.ticket("B", gate_field="A")
        self.assertEqual(self.decision(self.gate()), "deny")

    def test_malformed_ticket_does_not_open_the_gate(self) -> None:
        path = plan.ticket_path(self.root, self.SESSION, "B")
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

    # ── 리뷰 백엔드 ────────────────────────────────────────────────────────
    # 게이트는 리뷰 화면을 띄우지 않는다. 한때 "프롬프트가 사람에게 안 가는 모드에서는
    # 게이트가 plannotator 를 직접 몬다" 는 경로가 있었고 그 테스트가 여기 있었다.
    # 걷어낸 이유는 실측이다: ExitPlanMode 시점의 `permission_mode` 는 **언제나 `'plan'`**
    # 이라 모드 분기가 한 번도 참이 되지 않았다. 화면 선택은 메인 세션의 판단이고,
    # 승인 신호는 어느 화면을 쓰든 ExitPlanMode 하나다.

    def test_gate_never_spawns_a_process(self):
        """게이트가 외부 프로세스를 띄우면 훅 타임아웃과 무한 deny 루프가 생긴다.

        한때 게이트가 plannotator 를 detach 로 띄우고 URL 을 담아 deny 했다. 실측상
        그 분기는 한 번도 참이 되지 않았고(모드가 언제나 `'plan'`), 값도 없었다 —
        화면 선택은 메인 세션의 판단이고 승인 신호는 어느 화면을 쓰든 ExitPlanMode 하나다.
        """
        import plan_gate

        source = open(plan_gate.__file__, encoding="utf-8").read()
        for banned in ("import subprocess", "Popen", "NO_PROMPT_MODES", "start_new_session"):
            self.assertNotIn(banned, source,
                             "게이트가 %r 를 다시 들고 있다 — 화면 구동은 게이트의 일이 아니다"
                             % banned)

    def test_ticket_passes_regardless_of_permission_mode(self):
        """모드가 무엇이든 티켓이 유효하면 통과한다. 게이트는 모드로 갈라지지 않는다."""
        for mode in ("auto", "default", "plan", "bypassPermissions"):
            with self.subTest(mode=mode):
                self.ticket("B")
                self.assertPass(self.gate(permission_mode=mode))

    def test_other_tool_name_is_ignored(self) -> None:
        self.assertPass(self.gate(tool_name="Bash"))

    def test_gate_writes_no_state(self) -> None:  # D-22
        self.approve_all()
        self.gate()
        self.assertFalse(os.path.exists(
            os.path.join(self.root, ".sdd", "features", self.FEATURE, "state.json")))


class TestGateBIsAllOrNothing(HookCase):
    """게이트 B 는 구성 파트(2·3·4) 가 **하나만 없어도** 승인될 수 없다.

    이 하네스가 MoAI 보다 낫다고 주장하는 유일한 지점이 계획 승인 게이트의 fail-closed
    권위 모델(D-11/D-12/D-13/D-20/D-22)이다. 그 모델에서 게이트 B 가 가장 무른 자리인데 —
    본문이 파트 3개를 이어붙인 것이라 "일부만 승인" 이라는 경로가 성립할 수 있기 때문이다 —
    **동작은 실측으로 확인됐으나 회귀를 막을 테스트가 없었다.** 방어선은 `gate_body` 한 곳이고
    (`None` → `missing` → DENY) 그 `if` 한 줄이 지워져도 아무 테스트도 빨개지지 않았다.

    부분 이어붙이기를 허용하면 "없는 파트를 승인" 하는 경로가 생긴다. 그것이 정확히
    게이트가 막아야 하는 것이다.
    """

    def write_plan(self, md: str) -> None:
        with open(plan.plan_path(self.root, self.FEATURE), "w", encoding="utf-8") as handle:
            handle.write(md)
        self.md = md

    def drop_part(self, part: int) -> None:
        """plan.md 에서 파트 하나를 헤딩째 들어낸다."""
        bodies = plan.parse_parts(self.md)
        self.assertIsNotNone(bodies.get(part), "픽스처에 Part %d 가 없다" % part)
        kept = [bodies[p] for p in sorted(bodies) if p != part]
        self.write_plan("\n".join(["---", "feature: %s" % self.FEATURE,
                                   "parts_reviewed: [1, 2, 3, 4]", "---", ""] + kept))

    def test_each_missing_part_alone_denies_the_gate(self) -> None:
        """2·3·4 각각을 따로 지워 본다 — 어느 하나만 없어도 결과는 같아야 한다."""
        for part in plan.GATES["B"]:
            with self.subTest(missing=part):
                self.setUp()                       # 매번 온전한 plan.md 로 되돌린다
                self.drop_part(part)
                bodies = plan.parse_parts(self.md)
                self.assertIsNone(plan.gate_body(bodies, "B"),
                                  "Part %d 가 없는데 본문이 만들어졌다 — 부분 승인 경로다" % part)
                statuses = plan.gate_status(self.root, self.FEATURE)
                self.assertEqual("missing", statuses["B"]["status"])
                self.assertIsNone(statuses["B"]["current_sha256"])
                self.assertFalse(plan.all_approved(statuses))

    def test_forged_record_for_the_surviving_parts_does_not_approve(self) -> None:
        """**위조 시나리오.** Part 4 를 지우고 남은 2+3 의 해시로 레코드를 심는다.

        공격자(또는 성급한 자동화)가 "있는 것만 승인" 을 시도하는 형태다. 게이트 A 는
        정상 승인해 두어, B 하나만으로 전체가 막히는지 본다.
        """
        self.drop_part(4)
        bodies = plan.parse_parts(self.md)
        forged = plan.sha256_normalized("\n".join(bodies[p] for p in (2, 3)))
        self.approve("A")
        self.approve("B", sha=forged)

        statuses = plan.gate_status(self.root, self.FEATURE)
        self.assertEqual("approved", statuses["A"]["status"], "게이트 A 는 멀쩡해야 한다")
        self.assertEqual("missing", statuses["B"]["status"])
        self.assertFalse(plan.all_approved(statuses),
                         "남은 파트의 해시로 위조한 레코드가 게이트를 통과했다")

    def test_body_is_the_parts_joined_in_gates_order(self) -> None:
        """온전할 때의 반대편 단언 — 이것이 깨지면 위 두 테스트가 공허해진다.

        `GATES["B"]` 의 튜플 순서가 곧 이어붙이는 순서다. 순서가 바뀌면 해시가 바뀌고
        기존 승인 레코드가 전부 `stale-approved` 가 된다.
        """
        bodies = plan.parse_parts(self.md)
        self.assertEqual("\n".join(bodies[p] for p in plan.GATES["B"]),
                         plan.gate_body(bodies, "B"))
        self.approve_all()
        self.assertTrue(plan.all_approved(plan.gate_status(self.root, self.FEATURE)))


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

    def read_record(self, gate: str):
        path = plan.review_path(self.root, self.FEATURE, gate)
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
        self.ticket("B", round_=3)
        self.record(self.APPROVED)
        record = self.read_record("B")
        self.assertIsNotNone(record)
        self.assertEqual(record["verdict"], "approved")
        self.assertEqual(record["recorded_by"], "hook:post-exit-plan-mode")
        self.assertEqual(record["gate"], "B")
        self.assertEqual(record["parts"], [2, 3, 4])
        self.assertEqual(record["feature"], self.FEATURE)
        self.assertEqual(record["rounds"], 3)
        self.assertIs(record["edited_by_user"], False)

    def submit(self, gate: str) -> subprocess.CompletedProcess:
        """실제 `/sdd:review` 절차대로 **게이트 본문 그대로** 제출한다.

        예전 픽스처는 `"## Approved Plan:\\n본문 2"` 처럼 plan.md 와 다른 텍스트를 보냈고,
        그런데도 통과했다 — 코드가 `approved_text` 를 무시했기 때문이다. 즉 픽스처가
        **절차가 금지하는 제출**(요약본 제출)을 모델링하면서 통과하고 있었다.
        """
        return self.record("User has approved your plan.\n\n## Approved Plan:\n"
                           + self.body(gate))

    def test_recorded_hash_matches_the_approved_body(self) -> None:
        self.ticket("B")
        self.submit("B")
        body = self.body("B")
        self.assertEqual(self.read_record("B")["content_sha256"], plan.sha256_normalized(body))
        # `content` 는 승인 텍스트의 감사 사본이고 `classify()` 가 rstrip 한다.
        # 게이트가 보는 것은 정규화 해시(위 줄)이므로 끝 공백 차이는 계약이 아니다.
        self.assertEqual(self.read_record("B")["content"], body.rstrip())

    def test_gate_b_hash_is_the_concatenation_of_its_parts(self) -> None:
        """게이트 B 의 권위는 Part 2·3·4 를 이어붙인 **단일 해시** 하나다.

        파트별 해시는 레코드에 실리지만 감사용이고 판정에 쓰이지 않는다 — 쓰이는 순간
        승인 텍스트를 다시 파트로 쪼개는 두 번째 파서가 필요해지고 판정 경로가 둘이 된다.
        """
        self.ticket("B")
        self.submit("B")
        record = self.read_record("B")
        bodies = plan.parse_parts(self.md)
        joined = "\n".join(bodies[p] for p in (2, 3, 4))
        self.assertEqual(record["content_sha256"], plan.sha256_normalized(joined))
        self.assertEqual(sorted(record["part_sha256"]), ["2", "3", "4"])
        for part in (2, 3, 4):
            self.assertEqual(record["part_sha256"][str(part)],
                             plan.sha256_normalized(bodies[part]))

    def test_recorded_record_satisfies_the_gate(self) -> None:
        for gate in plan.GATES:
            self.ticket(gate)
            self.submit(gate)
        statuses = plan.gate_status(self.root, self.FEATURE)
        self.assertTrue(plan.all_approved(statuses), statuses)

    def test_summarised_submission_never_satisfies_the_gate(self) -> None:
        """요약본 제출은 게이트를 통과하지 못한다 — 절차 문서가 약속하는 그대로.

        게이트 B 는 본문이 3배 길어져 요약 제출의 유혹이 그만큼 커진다. 이 단언이
        약해지면 하네스가 보증하는 것은 "사람이 무언가를 승인했다" 뿐이고, **무엇을**
        승인했는지는 아무도 모르게 된다.
        """
        for gate in plan.GATES:
            self.ticket(gate)
            self.record("## Approved Plan:\n요약본 %s\n" % gate)
        self.assertFalse(plan.all_approved(plan.gate_status(self.root, self.FEATURE)))

    def test_edited_marker_sets_edited_flag(self) -> None:
        self.ticket("B")
        self.record(self.EDITED)
        self.assertIs(self.read_record("B")["edited_by_user"], True)
        self.assertEqual(self.read_record("B")["verdict"], "approved")

    def test_approved_text_that_differs_from_plan_md_does_not_certify_plan_md(self) -> None:
        """코드 리뷰 critical #2 — 레코드는 **사람이 실제로 승인한 것**을 증언해야 한다.

        예전에는 `content_sha256` 을 plan.md 본문에서 뽑고 `approved_text` 와 대조하지
        않았다(`approved_text_sha256` 는 계산만 하고 아무도 읽지 않았다). 그래서 사람이
        다이얼로그에서 본문을 고치거나 통째로 지우고 승인해도 **plan.md 가 승인된 것으로**
        기록됐다. D-12 가 보증하려는 것이 정확히 그 대조인데 그것이 없었다.

        지금은 승인된 텍스트의 해시를 기록하므로, 그것이 plan.md 와 다르면 게이트가
        `stale-approved` 로 막는다 — 사람의 편집이 조용히 버려지지 않고 plan.md 동기화를
        강제한다.
        """
        self.ticket("B")
        self.record(self.EDITED)          # 다이얼로그에서 고친 본문 = plan.md 와 다르다
        record = self.read_record("B")
        self.assertEqual(record["verdict"], "approved")      # 승인 자체는 사실이다
        self.assertIs(record["edited_by_user"], True)
        self.assertNotEqual(record["content_sha256"], plan.sha256_normalized(self.body("B")),
                            "고쳐진 승인이 plan.md 를 인증했다")
        statuses = plan.gate_status(self.root, self.FEATURE)
        self.assertEqual(statuses["B"]["status"], "stale-approved")
        self.assertFalse(plan.all_approved(statuses))

    def test_approved_text_equal_to_plan_md_certifies_it(self) -> None:
        """반대편 단언 — 정상 경로(본문 그대로 승인)는 그대로 통과해야 한다."""
        body = self.body("B")
        self.ticket("B")
        self.record("User has approved your plan.\n\n## Approved Plan:\n" + body)
        record = self.read_record("B")
        self.assertEqual(record["content_sha256"], plan.sha256_normalized(body))
        self.assertEqual(plan.gate_status(self.root, self.FEATURE)["B"]["status"], "approved")

    def test_rejected_marker_records_changes_requested(self) -> None:
        self.ticket("B")
        self.record(self.REJECTED)
        self.assertEqual(self.read_record("B")["verdict"], "changes-requested")
        self.assertFalse(any(e["type"] == "phase" for e in self.events()))

    def test_no_marker_records_nothing(self) -> None:
        self.ticket("B")
        self.record(self.NO_MARKER)
        self.assertIsNone(self.read_record("B"))

    def test_ticket_is_consumed_atomically(self) -> None:
        path = self.ticket("B")
        self.record(self.APPROVED)
        self.assertFalse(os.path.exists(path))

    def test_second_call_without_ticket_does_not_rewrite(self) -> None:
        self.ticket("B")
        self.record(self.APPROVED)
        first = self.read_record("B")["at"]
        self.record(self.EDITED)  # 티켓이 없으므로 레코드는 그대로여야 한다
        self.assertEqual(self.read_record("B")["at"], first)
        self.assertIs(self.read_record("B")["edited_by_user"], False)

    def test_expired_ticket_is_consumed_but_not_recorded(self) -> None:
        path = self.ticket("B", expires_at="2000-01-01T00:00:00Z")
        self.record(self.APPROVED)
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(self.read_record("B"))

    def test_phase_event_only_when_both_gates_approved(self) -> None:
        self.approve("A")
        self.record(self.APPROVED)
        self.assertFalse(any(e["type"] == "phase" for e in self.events()))
        self.approve("B")
        self.record(self.APPROVED)
        phases = [e for e in self.events() if e["type"] == "phase"]
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0]["to"], "planned")
        self.assertEqual(phases[0]["by"], "hook:post-exit-plan-mode")
        self.assertEqual(phases[0]["feature"], self.FEATURE)

    def test_review_event_is_appended_for_the_runner(self) -> None:
        """이벤트의 `gate` 키는 `state._apply_event` 의 소비자와 **짝**이다.

        한쪽만 이름을 바꾸면 이벤트가 조용히 버려지고(`return False`) absorb 의 skipped 가
        올라 `hook-events-skipped` 강등이 발동한다. 그래서 여기서 소비까지 확인한다.
        """
        self.ticket("B")
        self.record(self.APPROVED)
        reviews = [e for e in self.events() if e["type"] == "review"]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["gate"], "B")
        self.assertEqual(reviews[0]["status"], "approved")
        self.assertEqual(reviews[0]["approved_sha256"], reviews[0]["current_sha256"])

    def test_record_writes_no_state_json(self) -> None:  # D-20
        for gate in plan.GATES:
            self.ticket(gate)
            self.record(self.APPROVED)
        self.assertFalse(os.path.exists(
            os.path.join(self.root, ".sdd", "features", self.FEATURE, "state.json")))

    def test_non_sdd_session_records_nothing(self) -> None:
        self.record(self.APPROVED, session_id="other-session")
        self.assertIsNone(self.read_record("B"))

    def test_other_tool_name_records_nothing(self) -> None:
        self.ticket("B")
        self.record(self.APPROVED, tool_name="Bash")
        self.assertIsNone(self.read_record("B"))

    def test_malformed_stdin_is_silent(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = HOOKS_DIR
        proc = subprocess.run([sys.executable, os.path.join(EVENTS_DIR, "plan_record.py")],
                              input="not json", capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class TestEndToEnd(HookCase):
    """게이트 거부 → 훅이 두 게이트를 기록 → 게이트 개방 → plan.md 수정 → 다시 거부."""

    def gate_decision(self, **over) -> str:
        proc = run_hook("plan_gate.py", self.payload(**over))
        self.assertNotIn("allow", proc.stdout)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if proc.stdout.strip() == PASS_SENTINEL:
            return "pass"
        return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_full_cycle(self) -> None:
        self.assertEqual(self.gate_decision(), "deny")
        for gate in plan.GATES:
            self.ticket(gate)
            self.assertEqual(self.gate_decision(), "pass")  # 티켓 유효 → 제출 허용
            # 절차대로 **게이트 본문 그대로** 제출한다. 요약본을 보내면 승인 텍스트와
            # plan.md 가 어긋나 게이트가 막는다 — 그것이 D-12 의 요점이다.
            proc = run_hook("plan_record.py", self.payload(
                hook_event_name="PostToolUse",
                tool_response="## Approved Plan:\n" + self.body(gate)))
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.gate_decision(), "pass")

        with open(plan.plan_path(self.root, self.FEATURE), "a", encoding="utf-8") as handle:
            handle.write("\n### Phase 9: 몰래 추가\n- [ ] [T999] x\n  - writes: x.py\n")
        self.assertEqual(self.gate_decision(), "deny")  # D-13 stale-approved


class TestTicketProducer(HookCase):
    """D-15 의 **생산자**가 실재하는지 고정한다.

    다른 테스트는 전부 티켓을 손으로 위조하므로(`HookCase.ticket`), 생산자가 통째로
    없어도 전부 green 이었다. 실제로 없었고 그 결과 `review/gate-<id>.json` 이 영원히
    생기지 않아 phase 는 `planned` 로 갈 수 없었다. 여기서만 진짜 경로를 때린다.
    """

    def test_runner_mints_a_ticket_the_gate_accepts(self) -> None:
        minted = plan.mint_ticket(self.root, self.SESSION, "B", self.FEATURE)
        self.assertEqual(minted["path"], plan.ticket_path(self.root, self.SESSION, "B"))
        self.assertTrue(os.path.exists(minted["path"]))
        proc = run_hook("plan_gate.py", self.payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), PASS_SENTINEL)

    def test_minted_ticket_drives_plan_record_to_write_the_record(self) -> None:
        plan.mint_ticket(self.root, self.SESSION, "A", self.FEATURE)
        proc = run_hook("plan_record.py", self.payload(
            hook_event_name="PostToolUse", tool_response="## Approved Plan:\n본문"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        path = plan.review_path(self.root, self.FEATURE, "A")
        self.assertTrue(os.path.exists(path), "생산자 티켓으로 레코드가 생겨야 한다")
        with open(path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["gate"], "A")
        self.assertFalse(os.path.exists(plan.ticket_path(self.root, self.SESSION, "A")),
                         "소비는 plan_record 가 한다")

    def test_round_increments_from_the_prior_record(self) -> None:
        self.assertEqual(plan.mint_ticket(self.root, self.SESSION, "A",
                                          self.FEATURE)["ticket"]["round"], 1)
        self.approve("A")        # rounds: 1
        self.assertEqual(plan.mint_ticket(self.root, self.SESSION, "A",
                                          self.FEATURE)["ticket"]["round"], 2)

    def test_only_one_ticket_is_live_per_session(self) -> None:
        plan.mint_ticket(self.root, self.SESSION, "A", self.FEATURE)
        plan.mint_ticket(self.root, self.SESSION, "B", self.FEATURE)
        self.assertFalse(os.path.exists(plan.ticket_path(self.root, self.SESSION, "A")))
        self.assertTrue(os.path.exists(plan.ticket_path(self.root, self.SESSION, "B")))

    def test_bad_gate_and_missing_session_are_refused(self) -> None:
        for bad in ("C", "1", "", None):
            with self.assertRaises(plan.PlanError):
                plan.mint_ticket(self.root, self.SESSION, bad, self.FEATURE)
        with self.assertRaises(plan.PlanError):
            plan.mint_ticket(self.root, "", "A", self.FEATURE)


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
        self.assertIn(plan.gate_label("A"), payload["permissionDecisionReason"])

    def test_non_sdd_pass_is_also_swallowed(self) -> None:
        proc = self.dispatch("plan-gate", self.payload(session_id="other-session"))
        self.assertEqual(proc.stdout, "")

    def test_plan_record_is_observational_and_silent(self) -> None:
        self.ticket("B")
        payload = self.payload(hook_event_name="PostToolUse",
                               tool_response="## Approved Plan:\n본문\n")
        proc = self.dispatch("plan-record", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(os.path.exists(plan.review_path(self.root, self.FEATURE, "B")))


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


class TestIsolationTier(unittest.TestCase):
    """AC-01~03: `plan.isolation_for()` 의 0~5단계 판정 순서 · L3 · 선언 우선.

    이 클래스는 **순수 함수만** 검사한다. 파일시스템에 손대지 않는다 — 증거는 러너가 모아
    인자로 넘긴다는 것이 Part 2 의 지배적 제약이고, 그 제약이 이 테스트를 가능하게 한다.
    """

    #: 러너가 넘기는 증거의 형태. `_docker_fixture_scan` 결과를 `compile()` 인자로 옮긴 꼴이다.
    def evidence(self, fixtures=None, *, truncated: bool = False,
                 error=None, scanned: bool = True) -> dict:
        return {"scanned": scanned, "docker_fixtures": dict(fixtures or {}),
                "truncated": truncated, "error": error}

    def cfg(self, **isolation) -> dict:
        base = {"shared_build_paths": ["uv.lock", "pyproject.toml", "alembic/**",
                                       ".github/**", "Dockerfile*", "docker-compose*.yml"],
                "docker_fixture_names": ["db_session", "engine"],
                "docker_test_default": "L2", "fixture_scan": True}
        base.update(isolation)
        return {"isolation": base}

    def task(self, **kwargs) -> dict:
        base = {"tid": "T001", "title": "t", "writes": [], "needs": [], "verify": None,
                "ac": [], "tdd": True, "isolation": None, "model": None, "effort": None}
        base.update(kwargs)
        return base

    def call(self, task, config=None, evidence=None):
        func = getattr(plan, "isolation_for", None)
        self.assertIsNotNone(func, "plan.isolation_for 가 없다 — 티어 계산 함수가 미구현이다")
        return func(task, config=config, evidence=evidence)

    # ── AC-01: 문서된 0~5단계를 그 순서대로 ────────────────────────────────
    def test_isolation_tier_returns_level_and_reasoned_source_pair(self) -> None:
        level, source = self.call(self.task(writes=["src/a.py"]), self.cfg(),
                                  self.evidence())
        self.assertIn(level, plan.ISOLATION_LEVELS)
        self.assertTrue(source.startswith("computed:"), source)
        self.assertNotEqual(source, "computed:pending")
        # 근거는 "어느 규칙이 발동했는지" 를 말해야 한다 — `computed:` 뭉뚱그림 금지.
        self.assertGreater(len(source), len("computed:"))

    def test_isolation_tier_rule1_no_writes_is_l1_not_l0(self) -> None:
        # Part 2 결정: L0 는 `_dispatch` 배선이 없어 내보내면 기록만 L0 인 거짓 티어가 된다.
        level, source = self.call(self.task(writes=[]), self.cfg(), self.evidence())
        self.assertEqual(level, "L1")
        self.assertEqual(source, "computed:no-writes")

    def test_isolation_tier_rule3_docker_fixture_positive_case_yields_l2(self) -> None:
        # Part 4 위험: 글롭 의미론과 스캔 경로 표기가 어긋나면 규칙 3 이 **항상 거짓**이 된다.
        # 이 양성 케이스가 그 무효화를 잡는 유일한 가드다.
        task = self.task(writes=["template/.claude/hooks/sdd/tests/**"])
        ev = self.evidence({"db_session": ["template/.claude/hooks/sdd/tests/conftest.py"]})
        level, source = self.call(task, self.cfg(), ev)
        self.assertEqual(level, "L2")
        self.assertEqual(source, "computed:docker-fixture:db_session")

    def test_isolation_tier_rule3_maps_via_verify_paths_too(self) -> None:
        task = self.task(writes=["src/api/**"], verify="uv run pytest tests/api/test_db.py -q")
        ev = self.evidence({"engine": ["tests/api/test_db.py"]})
        self.assertEqual(self.call(task, self.cfg(), ev), ("L2", "computed:docker-fixture:engine"))

    def test_isolation_tier_rule3_negative_case_stays_l1(self) -> None:
        # 남의 파일에 픽스처가 있어도 이 태스크는 L2 가 아니다 (오탐이 병렬성을 죽인다).
        task = self.task(writes=["src/billing/**"], verify="uv run pytest tests/billing -q")
        ev = self.evidence({"db_session": ["tests/api/test_db.py"]})
        self.assertEqual(self.call(task, self.cfg(), ev), ("L1", "computed:default"))

    def test_isolation_tier_rule2_precedes_rule3(self) -> None:
        # 공유 빌드 경로(L3)가 docker 픽스처(L2)보다 먼저 발동해야 한다.
        task = self.task(writes=["pyproject.toml", "tests/**"])
        ev = self.evidence({"db_session": ["tests/conftest.py"]})
        level, source = self.call(task, self.cfg(), ev)
        self.assertEqual(level, "L3")
        self.assertTrue(source.startswith("computed:shared-build-path:"), source)

    def test_isolation_tier_rule3_precedes_rule4(self) -> None:
        # docker_test_default 를 L3 로 두면 규칙 4 가 이겼는지 규칙 3 이 이겼는지 구분된다.
        task = self.task(writes=["tests/**"])
        ev = self.evidence({"db_session": ["tests/conftest.py"]})
        self.assertEqual(self.call(task, self.cfg(docker_test_default="L3"), ev),
                         ("L2", "computed:docker-fixture:db_session"))

    def test_isolation_tier_rule4_root_conftest_uses_docker_test_default(self) -> None:
        task = self.task(writes=["src/billing/**"])
        ev = self.evidence({"db_session": ["tests/conftest.py"]})
        self.assertEqual(self.call(task, self.cfg(docker_test_default="L2"), ev),
                         ("L2", "computed:docker-default"))
        self.assertEqual(self.call(task, self.cfg(docker_test_default="L1"), ev),
                         ("L1", "computed:docker-default"))

    def test_isolation_tier_rule4_ignores_deep_conftest(self) -> None:
        # 루트 conftest 만 그물이다. 깊은 곳의 conftest 는 전역 강등 근거가 아니다.
        task = self.task(writes=["src/billing/**"])
        ev = self.evidence({"db_session": ["tests/api/deep/conftest.py"]})
        self.assertEqual(self.call(task, self.cfg(), ev), ("L1", "computed:default"))

    def test_isolation_tier_rule5_default_is_l1(self) -> None:
        self.assertEqual(self.call(self.task(writes=["src/a.py"]), self.cfg(), self.evidence()),
                         ("L1", "computed:default"))

    def test_isolation_tier_missing_evidence_skips_rules_3_and_4(self) -> None:
        # 증거 **부재**(단위 테스트 · --no-write 미리보기)는 실패가 아니다. 전 태스크를
        # L2 로 만들면 미리보기 한 번에 병렬성이 사라진다.
        task = self.task(writes=["tests/**"])
        for ev in (None, {}, self.evidence({"db_session": ["tests/conftest.py"]}, scanned=False)):
            level, source = self.call(task, self.cfg(), ev)
            self.assertEqual(level, "L1", ev)
            self.assertEqual(source, "computed:no-evidence", ev)

    def test_isolation_tier_scan_failure_demotes_to_l2(self) -> None:
        task = self.task(writes=["src/a.py"])
        for ev in (self.evidence(truncated=True), self.evidence(error="OSError: boom")):
            self.assertEqual(self.call(task, self.cfg(), ev), ("L2", "computed:scan-failed"), ev)

    def test_isolation_tier_scan_failure_does_not_downgrade_l3(self) -> None:
        task = self.task(writes=["uv.lock"])
        level, _ = self.call(task, self.cfg(), self.evidence(truncated=True))
        self.assertEqual(level, "L3")

    def test_isolation_tier_fixture_scan_disabled_turns_off_rules_3_and_4(self) -> None:
        task = self.task(writes=["tests/**"])
        ev = self.evidence({"db_session": ["tests/conftest.py"]})
        self.assertEqual(self.call(task, self.cfg(fixture_scan=False), ev),
                         ("L1", "computed:fixture-scan-off"))

    def test_isolation_tier_falls_back_to_default_config_isolation(self) -> None:
        # config 미전달이어도 `project.DEFAULT_CONFIG.isolation` 을 써야 한다. 빈 dict 로
        # 접으면 shared_build_paths 가 사라져 규칙 2 가 조용히 무효화된다.
        self.assertIn("pyproject.toml",
                      (project.DEFAULT_CONFIG["isolation"]["shared_build_paths"]))
        level, source = self.call(self.task(writes=["pyproject.toml"]), None, None)
        self.assertEqual(level, "L3")
        self.assertIn("pyproject.toml", source)

    def test_isolation_tier_is_pure_and_does_not_mutate_task(self) -> None:
        task = self.task(writes=["src/a.py"])
        before = json.dumps(task, sort_keys=True)
        self.call(task, self.cfg(), self.evidence())
        self.assertEqual(json.dumps(task, sort_keys=True), before)

    def test_isolation_tier_survives_bad_glob_without_raising(self) -> None:
        # 문법 오류 글롭은 rule 8 이 컴파일 에러로 잡는다. 판정 함수가 먼저 죽으면
        # 사람은 진짜 원인(문법 오류) 대신 트레이스백을 본다.
        task = self.task(writes=["src/[ab].py"])
        level, _ = self.call(task, self.cfg(), self.evidence())
        self.assertIn(level, plan.ISOLATION_LEVELS)

    # ── AC-02: 공유 빌드 경로 → L3, 근거에 걸린 경로 ───────────────────────
    def test_shared_build_path_yields_l3_and_names_matched_glob(self) -> None:
        cases = {"uv.lock": "uv.lock", "pyproject.toml": "pyproject.toml",
                 "alembic/versions/003_x.py": "alembic/**",
                 ".github/workflows/ci.yml": ".github/**",
                 "Dockerfile.test": "Dockerfile*",
                 "docker-compose.override.yml": "docker-compose*.yml"}
        for write, expected_glob in cases.items():
            level, source = self.call(self.task(writes=[write]), self.cfg(), self.evidence())
            self.assertEqual(level, "L3", write)
            self.assertEqual(source, "computed:shared-build-path:%s" % expected_glob, write)

    def test_shared_build_path_matches_when_task_glob_is_wider(self) -> None:
        # 태스크가 `alembic/**` 처럼 글롭으로 선언해도 교집합은 잡혀야 한다.
        level, source = self.call(self.task(writes=["alembic/**"]), self.cfg(), self.evidence())
        self.assertEqual((level, source), ("L3", "computed:shared-build-path:alembic/**"))

    def test_shared_build_path_negative_case_is_not_l3(self) -> None:
        for write in ("src/billing/**", "docs/architecture.md", "tests/test_x.py"):
            level, source = self.call(self.task(writes=[write]), self.cfg(), self.evidence())
            self.assertNotEqual(level, "L3", write)
            self.assertNotIn("shared-build-path", source, write)

    def test_shared_build_path_respects_configured_list_not_hardcoded(self) -> None:
        cfg = self.cfg(shared_build_paths=["package-lock.json"])
        self.assertEqual(self.call(self.task(writes=["package-lock.json"]), cfg, self.evidence()),
                         ("L3", "computed:shared-build-path:package-lock.json"))
        # 목록에 없으면 L3 가 아니다 — 규칙이 config 를 실제로 읽는다는 증거다.
        level, _ = self.call(self.task(writes=["pyproject.toml"]), cfg, self.evidence())
        self.assertNotEqual(level, "L3")

    def test_shared_build_path_empty_config_disables_rule2(self) -> None:
        cfg = self.cfg(shared_build_paths=[])
        level, source = self.call(self.task(writes=["uv.lock"]), cfg, self.evidence())
        self.assertEqual((level, source), ("L1", "computed:default"))

    # ── AC-03: 선언이 계산을 이긴다 ────────────────────────────────────────
    def test_declared_beats_computed_for_every_level(self) -> None:
        for declared in plan.ISOLATION_LEVELS:
            task = self.task(writes=["pyproject.toml"], isolation=declared)
            self.assertEqual(self.call(task, self.cfg(), self.evidence()),
                             (declared, "declared"), declared)

    def test_declared_beats_computed_over_docker_fixture_and_scan_failure(self) -> None:
        ev = self.evidence({"db_session": ["tests/conftest.py"]}, truncated=True)
        task = self.task(writes=["tests/**"], isolation="L0")
        self.assertEqual(self.call(task, self.cfg(), ev), ("L0", "declared"))

    def test_declared_beats_computed_even_without_writes(self) -> None:
        task = self.task(writes=[], isolation="L3")
        self.assertEqual(self.call(task, self.cfg(), self.evidence()), ("L3", "declared"))

    def test_declared_beats_computed_only_when_actually_declared(self) -> None:
        for empty in (None, "", "   "):
            task = self.task(writes=["pyproject.toml"], isolation=empty)
            level, source = self.call(task, self.cfg(), self.evidence())
            self.assertNotEqual(source, "declared", repr(empty))
            self.assertEqual(level, "L3", repr(empty))


class TestNoPendingIsolationSource(unittest.TestCase):
    """AC-04: `compile()` 산출물에 `computed:pending` 이 **0건**이다.

    `computed:pending` 은 "계산을 기다린다" 는 표식이었는데 그것을 바꾸는 코드가 없었다.
    그래서 모든 태스크가 소비자의 `or "L1"` 폴백으로 조용히 L1 이 됐다. 이 클래스는 그
    표식이 산출물에서 사라졌고, 그 자리에 **어느 규칙이 발동했는지 말하는 근거**가
    들어왔다는 것을 컴파일 **호출부** 수준에서 잡는다. 판정 자체는 `TestIsolationTier` 다.
    """

    P3 = """## Part 3: Tasks
### Phase 1: 판정
- [ ] [T001] 선언이 붙은 태스크
  - writes: src/base.py
  - isolation: L2
  - verify: uv run pytest tests/base -q
- [ ] [T002] 공유 빌드 경로를 건드린다
  - writes: pyproject.toml
  - verify: uv run pytest -q
- [ ] [T003] 평범한 구현
  - writes: src/auth/**
  - verify: uv run pytest tests/auth/test_refresh.py -q
- [ ] [T004] writes 를 선언하지 않았다
  - verify: echo ok
"""

    #: 근거 문자열의 유일한 계약. 이 셋 밖의 접두사는 소비자가 해석할 수 없다.
    PREFIXES = ("declared", "computed:", "escalated:")

    def evidence(self, fixtures=None, *, truncated: bool = False, error=None) -> dict:
        return {"scanned": True, "docker_fixtures": dict(fixtures or {}),
                "truncated": truncated, "error": error}

    def compile(self, part3=None, **kwargs) -> dict:
        return plan.compile(doc(part3 or self.P3), CFG, **kwargs)

    def by_tid(self, result) -> dict:
        return {t["tid"]: t for t in result["tasks"]}

    def assertNoPending(self, result) -> None:
        for task in result["tasks"]:
            source = task["isolation_source"]
            self.assertNotEqual(source, "computed:pending",
                                "%s 의 근거가 아직 pending 이다" % task["tid"])
            self.assertTrue(source.startswith(self.PREFIXES), "%s: %s" % (task["tid"], source))
            # `computed:` 하나로 뭉개면 지금 고치는 불투명이 그대로 재발한다.
            self.assertNotEqual(source, "computed:", task["tid"])
            self.assertIn(task["isolation"], plan.ISOLATION_LEVELS, task["tid"])

    # ── 산출물에 pending 이 없다 ────────────────────────────────────────────
    def test_no_pending_isolation_source_in_compiled_tasks(self) -> None:
        result = self.compile()
        self.assertEqual(result["errors"], [], plan.format_summary(result))
        self.assertEqual(len(result["tasks"]), 4)
        self.assertNoPending(result)

    def test_no_pending_isolation_source_even_when_hard_rules_fail(self) -> None:
        # 컴파일이 에러로 끝나도 태스크 레코드는 그대로 흘러간다(`--no-write` 미리보기·리포트).
        # pending 을 여기 남기면 사람이 보는 첫 화면에 그대로 뜬다.
        p3 = "## Part 3: Tasks\n- [ ] [T001] 없는 의존을 가리킨다\n  - writes: src/a.py\n  - needs: T099\n"
        result = self.compile(p3)
        self.assertFalse(result["ok"])
        self.assertNoPending(result)

    def test_no_pending_isolation_source_for_every_repo_plan(self) -> None:
        # 이 레포의 실제 plan.md 로도 확인한다 — 합성 픽스처만으로는 "정상 종료하면 0건"
        # 이라는 AC 를 사람이 쓰는 입력에 대해 주장할 수 없다.
        specs = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(HOOKS_DIR)))), "specs")
        paths = [os.path.join(specs, d, "plan.md") for d in sorted(os.listdir(specs))] \
            if os.path.isdir(specs) else []
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            self.skipTest("레포에 plan.md 가 없다")
        for path in paths:
            with self.subTest(plan=path), open(path, "r", encoding="utf-8") as handle:
                self.assertNoPending(plan.compile(handle.read(), CFG))

    # ── 그 자리에 무엇이 들어왔는가 ─────────────────────────────────────────
    def test_no_pending_isolation_source_keeps_declared_untouched(self) -> None:
        task = self.by_tid(self.compile())["T001"]
        self.assertEqual((task["isolation"], task["isolation_source"]), ("L2", "declared"))

    def test_no_pending_isolation_source_writes_computed_level_onto_task(self) -> None:
        tasks = self.by_tid(self.compile())
        self.assertEqual(tasks["T002"]["isolation"], "L3")
        self.assertTrue(tasks["T002"]["isolation_source"]
                        .startswith("computed:shared-build-path:"), tasks["T002"])
        # 증거 없이 컴파일하면 규칙 3·4 는 건너뛴다 — 부재는 실패가 아니다.
        self.assertEqual((tasks["T003"]["isolation"], tasks["T003"]["isolation_source"]),
                         ("L1", "computed:no-evidence"))
        self.assertEqual((tasks["T004"]["isolation"], tasks["T004"]["isolation_source"]),
                         ("L1", "computed:no-writes"))

    def test_no_pending_isolation_source_consumes_the_evidence_argument(self) -> None:
        # T003 은 verify 경로로 픽스처와 교차한다 → L2. 이 인자가 배선되지 않으면
        # 규칙 3 은 어떤 입력으로도 발동하지 않는다(Part 4 무효화 신호).
        ev = self.evidence({"db_session": ["tests/auth/test_refresh.py"]})
        tasks = self.by_tid(self.compile(evidence=ev))
        self.assertEqual((tasks["T003"]["isolation"], tasks["T003"]["isolation_source"]),
                         ("L2", "computed:docker-fixture:db_session"))
        self.assertEqual(tasks["T001"]["isolation_source"], "declared")
        self.assertEqual(tasks["T002"]["isolation"], "L3")

    def test_no_pending_isolation_source_derived_writes_feed_the_computation(self) -> None:
        # writes 유도(D-50)가 먼저 끝난 뒤에 판정해야 한다. 순서가 뒤집히면 유도된
        # 태스크가 전부 `computed:no-writes` 로 접힌다.
        p3 = ("## Part 3: Tasks\n- [ ] [T001] 유도로 pyproject 를 잡는다\n"
              "  - verify: uv run pytest pyproject.toml/x -q\n")
        task = self.compile(p3)["tasks"][0]
        self.assertEqual(task["writes_source"], "derived")
        self.assertNotEqual(task["isolation_source"], "computed:no-writes")

    # ── 조용하지 않다 ───────────────────────────────────────────────────────
    def test_no_pending_isolation_source_warns_when_computed_without_evidence(self) -> None:
        warnings = self.compile()["warnings"]
        for tid in ("T003", "T004"):
            hits = [w for w in warnings if tid in w and "격리" in w]
            self.assertTrue(hits, "%s 의 티어가 경고 없이 정해졌다: %s" % (tid, warnings))
        # 근거가 확실한 태스크까지 경고하면 경고가 소음이 되어 아무도 읽지 않는다.
        self.assertFalse([w for w in warnings if "T002" in w and "격리" in w], warnings)

    def test_no_pending_isolation_source_records_scan_failure_as_degradation(self) -> None:
        result = self.compile(evidence=self.evidence(error="OSError: boom"))
        tasks = self.by_tid(result)
        self.assertEqual(tasks["T003"]["isolation_source"], "computed:scan-failed")
        self.assertEqual(tasks["T003"]["isolation"], "L2")
        degraded = [d for d in result["degradations"] if d.get("tid") == "T003"]
        self.assertTrue(degraded, "보수적 강등이 degradations 에 남지 않았다: %s"
                        % result["degradations"])
        self.assertIn("isolation", degraded[0]["kind"])
        self.assertNoPending(result)

    def test_no_pending_isolation_source_degradations_are_empty_when_clean(self) -> None:
        self.assertEqual(self.compile(evidence=self.evidence())["degradations"], [])

    def test_no_pending_isolation_source_tier_distribution_is_printed(self) -> None:
        # Part 4 위험(L3 증가)의 완화: 승인 전에 분포가 보여야 한다.
        report = plan.format_summary(self.compile())
        self.assertIn("L3", report, report)
        self.assertIn("L1", report, report)


if __name__ == "__main__":
    unittest.main()
