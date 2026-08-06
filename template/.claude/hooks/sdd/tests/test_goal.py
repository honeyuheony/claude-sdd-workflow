"""G7 회귀 테스트: goal 루프 판정식 S1~S7, typed residue, 세션/압축 훅.

훅은 **실제 서브프로세스로** 돌린다(test_guards.py 와 같은 이유). in-process 호출은
stdout 버퍼링·환경 상속·`sys.exit` 를 우회해서 "block 은 exit 0 + stdout JSON" 같은
런타임 계약을 검증할 수 없다.

특히 고정하는 회귀 3건:
* **B14** — `stop_hook_active == true` 여도 루프가 계속된다(D-39). rev.1 은 이 값으로
  종료를 판정해서 goal 루프가 정확히 1회 만에 끝났다.
* **센티널 순서** — `turns_used`/`fingerprints` 는 평가 **이후에** 기록된다. 조건 명령이
  평가 중 goal.json 을 직접 읽어 `turns_used == 0` 을 확인한다.
* **write-ahead** — 평가 **이전에** `partial` residue 가 존재한다. 조건 명령이 그 파일의
  존재를 직접 검사한다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conftest  # noqa: E402
from conftest import SddTestCase  # noqa: E402

HOOKS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STOP = os.path.join(HOOKS, "events", "stop.py")
SESSION = os.path.join(HOOKS, "events", "session.py")

from lib import goal  # noqa: E402


# ── 실행 헬퍼 ───────────────────────────────────────────────────────────────
def _env(overrides=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SDD_")}
    env.pop("CLAUDE_PROJECT_DIR", None)
    env.pop("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP", None)
    for key, value in (overrides or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def run_hook(script, event, payload, env=None, timeout=60):
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return subprocess.run([sys.executable, script, event], input=raw, capture_output=True,
                          text=True, env=_env(env), timeout=timeout)


def out_json(proc):
    text = (proc.stdout or "").strip()
    return json.loads(text) if text else None


class GoalCase(SddTestCase):
    """goal.json 이 걸린 프로젝트 하나."""

    def setUp(self):
        super().setUp()
        self.root = self.project()
        self.feature = "007-token-refresh"
        os.makedirs(os.path.join(self.root, ".sdd", "features", self.feature), exist_ok=True)

    def write_goal(self, conditions, **overrides):
        g = goal.new_goal(self.feature, conditions, goal_id="g_test", session_id="s1",
                          config={"goal": {"max_turns": 8, "max_wall_s": 10800,
                                           "stagnation_n": 3}})
        g.update(overrides)
        goal.save(self.root, g)
        return g

    def write_state(self, tasks=(), **overrides):
        from lib import state

        st = state.new_state(self.feature)
        st["tasks"] = [dict(t) for t in tasks]
        st.update(overrides)
        path = os.path.join(self.root, ".sdd", "features", self.feature, "state.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(st, handle)
        return st

    def stop(self, event="stop", **payload):
        body = {"session_id": "s1", "cwd": self.root, "hook_event_name": "Stop",
                "stop_hook_active": False, "transcript_path": "/dev/null"}
        body.update(payload)
        return run_hook(STOP, event, body, env=payload.pop("_env", None))

    def goal_now(self):
        return goal.load(self.root)

    def residues(self, include_partial=False):
        return goal.pending(self.root, include_partial=include_partial)


# ── lib/goal.py ─────────────────────────────────────────────────────────────
class TestEvaluate(GoalCase):
    def test_no_conditions_is_inconclusive_not_pass(self):
        results = goal.evaluate({"conditions": []}, root=self.root, tree="t0", config={})
        self.assertEqual([r["status"] for r in results], [goal.INCONCLUSIVE])

    def test_mechanical_pass_and_fail(self):
        g = {"conditions": [{"id": "c1", "cmd": "exit 0"},
                            {"id": "c2", "cmd": "exit 3", "expect_exit": 0}]}
        results = goal.evaluate(g, root=self.root, tree="t0" + goal.snapshot.UNBOUNDED, config={})
        by_id = {r["id"]: r for r in results}
        self.assertEqual(by_id["c1"]["status"], goal.PASS)
        self.assertEqual(by_id["c2"]["status"], goal.FAIL)
        self.assertEqual(by_id["c2"]["exit"], 3)

    def test_expect_exit_nonzero_is_honored(self):
        g = {"conditions": [{"id": "c1", "cmd": "exit 2", "expect_exit": 2}]}
        results = goal.evaluate(g, root=self.root, tree="t0" + goal.snapshot.UNBOUNDED, config={})
        self.assertEqual(results[0]["status"], goal.PASS)

    def test_timeout_is_inconclusive_not_fail(self):
        g = {"conditions": [{"id": "slow", "cmd": "sleep 5", "timeout_s": 0.3}]}
        results = goal.evaluate(g, root=self.root, tree="t0" + goal.snapshot.UNBOUNDED, config={})
        self.assertEqual(results[0]["status"], goal.INCONCLUSIVE)
        self.assertIn("타임아웃", results[0]["reason"])

    def test_unknown_kind_is_inconclusive(self):
        g = {"conditions": [{"id": "x", "kind": "vibes"}]}
        results = goal.evaluate(g, root=self.root, tree="t0", config={})
        self.assertEqual(results[0]["status"], goal.INCONCLUSIVE)

    def test_state_condition_pointer(self):
        path = os.path.join(self.root, ".sdd", "features", self.feature, "state.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"verify": {"last_run": {"verdict": "PASS"}}}, handle)
        rel = os.path.relpath(path, self.root)
        cond = {"id": "c3", "kind": "state", "path": rel,
                "pointer": "/verify/last_run/verdict", "equals": "PASS"}
        self.assertEqual(goal.evaluate({"conditions": [cond]}, root=self.root,
                                       tree="t0", config={})[0]["status"], goal.PASS)
        cond2 = dict(cond, equals="FAIL")
        self.assertEqual(goal.evaluate({"conditions": [cond2]}, root=self.root,
                                       tree="t0", config={})[0]["status"], goal.FAIL)

    def test_state_condition_missing_file_or_pointer_is_inconclusive(self):
        missing = {"id": "c", "kind": "state", "path": "nope.json", "pointer": "/a", "equals": 1}
        self.assertEqual(goal.evaluate({"conditions": [missing]}, root=self.root,
                                       tree="t0", config={})[0]["status"], goal.INCONCLUSIVE)
        path = os.path.join(self.root, "x.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"a": 1}, handle)
        bad = {"id": "c", "kind": "state", "path": "x.json", "pointer": "/b", "equals": 1}
        self.assertEqual(goal.evaluate({"conditions": [bad]}, root=self.root,
                                       tree="t0", config={})[0]["status"], goal.INCONCLUSIVE)

    def test_pointer_escapes(self):
        doc = {"a/b": {"c~d": [10, 20]}}
        self.assertEqual(goal.resolve_pointer(doc, "/a~1b/c~0d/1"), (True, 20))
        self.assertEqual(goal.resolve_pointer(doc, "/a~1b/zz"), (False, None))
        self.assertEqual(goal.resolve_pointer(doc, ""), (True, doc))

    @unittest.skipUnless(shutil.which("git"), "git 필요")
    def test_snapshot_record_is_reused(self):
        from lib import snapshot

        tree = snapshot.tree_key(self.root)
        if snapshot.is_unbounded(tree):
            self.skipTest("tree_key 가 UNBOUNDED 인 환경")
        snapshot.record(self.root, "true", 0, tree=tree, tail="cached-tail")
        results = goal.evaluate({"conditions": [{"id": "c1", "cmd": "true"}]},
                                root=self.root, tree=tree, config={})
        self.assertTrue(results[0]["reused"])
        self.assertEqual(results[0]["tail"], "cached-tail")

    def test_fresh_disables_reuse(self):
        from lib import snapshot

        tree = snapshot.tree_key(self.root)
        if snapshot.is_unbounded(tree):
            self.skipTest("tree_key 가 UNBOUNDED 인 환경")
        snapshot.record(self.root, "true", 0, tree=tree, tail="cached-tail")
        results = goal.evaluate({"conditions": [{"id": "c1", "cmd": "true"}]},
                                root=self.root, tree=tree, config={}, fresh=True)
        self.assertFalse(results[0]["reused"])


class TestFingerprint(unittest.TestCase):
    def test_deterministic_and_order_insensitive(self):
        a = [{"id": "c1", "exit": 0}, {"id": "c2", "exit": 1}]
        b = [{"id": "c2", "exit": 1}, {"id": "c1", "exit": 0}]
        self.assertEqual(goal.fingerprint(a, "T"), goal.fingerprint(b, "T"))

    def test_tree_key_changes_fingerprint(self):
        a = [{"id": "c1", "exit": 0}]
        self.assertNotEqual(goal.fingerprint(a, "T1"), goal.fingerprint(a, "T2"))

    def test_missing_exit_is_question_mark_not_zero(self):
        self.assertNotEqual(goal.fingerprint([{"id": "c", "exit": None}], "T"),
                            goal.fingerprint([{"id": "c", "exit": 0}], "T"))

    def test_stagnant_needs_full_window(self):
        self.assertFalse(goal.stagnant(["a", "a"], 3))
        self.assertTrue(goal.stagnant(["b", "a", "a", "a"], 3))
        self.assertFalse(goal.stagnant(["a", "a", "b"], 3))


class TestCeilingMath(unittest.TestCase):
    def test_effective_is_min_of_config_and_runtime_cap(self):
        turns = goal.effective_turns({"goal": {"max_turns": 30}}, runtime_cap=8)
        self.assertEqual((turns["effective"], turns["source"]), (8, "runtime-cap"))
        self.assertTrue(turns["mismatch"])

    def test_config_wins_when_lower(self):
        turns = goal.effective_turns({"goal": {"max_turns": 3}}, runtime_cap=8)
        self.assertEqual((turns["effective"], turns["source"]), (3, "config"))

    def test_env_supplies_runtime_cap(self):
        with conftest.isolated_env(CLAUDE_CODE_STOP_HOOK_BLOCK_CAP="2"):
            self.assertEqual(goal.effective_turns({"goal": {"max_turns": 8}})["effective"], 2)


class TestResidue(GoalCase):
    def test_write_ahead_partial_then_clear(self):
        path = goal.write_partial(self.root, self.feature, "g_test")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(json.load(open(path, encoding="utf-8"))["exit_kind"], "partial")
        self.assertEqual(self.residues(), [])                       # 작업 큐에는 안 들어간다
        self.assertEqual(len(self.residues(include_partial=True)), 1)
        self.assertTrue(goal.clear_partial(self.root, "g_test"))
        self.assertFalse(os.path.exists(path))

    def test_typed_schema_fields(self):
        path = goal.write_residue(self.root, self.feature, "g_test", "ceiling",
                                  remaining=[goal.issue("a", "b")], next_actions=["x"],
                                  iterations_used=8, ceiling_applied=8,
                                  ceiling_source="runtime-cap")
        data = json.load(open(path, encoding="utf-8"))
        for key in ("schema", "goal_id", "feature", "exit_kind", "iterations_used",
                    "ceiling_applied", "ceiling_source", "conditions", "remaining_issues",
                    "next_actions", "created_at", "consumed_at", "consumed_by"):
            self.assertIn(key, data)
        self.assertIsNone(data["consumed_at"])
        self.assertEqual(data["remaining_issues"][0]["severity"], "blocking")

    def test_claim_records_fields_and_does_not_rename(self):
        path = goal.write_residue(self.root, self.feature, "g_test", "ceiling",
                                  remaining=[goal.issue("a", "b")])
        claimed = goal.claim_residue(self.root, "runner:test")
        self.assertEqual(claimed["path"], path)
        self.assertTrue(os.path.exists(path))                       # rename 이 아니다
        data = json.load(open(path, encoding="utf-8"))
        self.assertEqual(data["consumed_by"], "runner:test")
        self.assertIsNotNone(data["consumed_at"])
        self.assertIsNone(goal.claim_residue(self.root, "runner:test"))   # 두 번 소비 불가

    def test_pending_is_newest_first(self):
        old = goal.write_residue(self.root, self.feature, "g1", "ceiling")
        new = goal.write_residue(self.root, self.feature, "g2", "stagnation")
        data = json.load(open(old, encoding="utf-8"))
        data["created_at"] = "2000-01-01T00:00:00Z"
        with open(old, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        self.assertEqual([r["path"] for r in self.residues()], [new, old])

    def test_inject_queue_blocking_only_and_capped(self):
        goal.write_residue(self.root, self.feature, "g1", "stagnation",
                           remaining=[goal.issue("b1", "fix1"),
                                      goal.issue("opt", "later", severity="optional"),
                                      goal.issue("b2", "fix2"), goal.issue("b3", "fix3")],
                           next_actions=["T007 재실행"])
        queue = goal.inject_queue(self.root, 2, by="runner:test")
        self.assertEqual(len(queue["items"]), 2)
        self.assertTrue(all(i["severity"] == "blocking" for i in queue["items"]))
        self.assertTrue(queue["stagnation"])
        self.assertTrue(any("같은 접근" in n for n in queue["notes"]))

    def test_issues_from_state_uses_pending_tasks(self):
        st = self.write_state([{"tid": "T001", "status": "done", "title": "a"},
                               {"tid": "T002", "status": "pending", "title": "b"}])
        issues = goal.issues_from_state(st)
        self.assertEqual(len(issues), 1)
        self.assertIn("T002", issues[0]["summary"])


class TestExitSummary(GoalCase):
    def test_no_goal_is_none(self):
        self.assertEqual(goal.exit_summary(self.root)["state"], "none")

    def test_armed_is_active_and_partial_makes_it_interrupted(self):
        self.write_goal([{"id": "c1", "cmd": "true"}])
        self.assertEqual(goal.exit_summary(self.root)["state"], "active")
        goal.write_partial(self.root, self.feature, "g_test")
        self.assertEqual(goal.exit_summary(self.root)["state"], "interrupted")

    def test_disarmed_without_exit_kind_is_unknown_exit(self):
        """D-42: 런타임 캡에 걸려 강제 종료되면 residue 가 없다. 그것을 이름으로 남긴다."""
        self.write_goal([{"id": "c1", "cmd": "true"}], armed=False)
        self.assertEqual(goal.exit_summary(self.root)["state"], "unknown-exit")

    def test_disarmed_with_exit_kind_reports_it(self):
        self.write_goal([{"id": "c1", "cmd": "true"}], armed=False, exit_kind="ceiling")
        self.assertEqual(goal.exit_summary(self.root)["state"], "ceiling")

    def test_malformed_is_reported_not_raised(self):
        with open(goal.goal_path(self.root), "w", encoding="utf-8") as handle:
            handle.write("{")
        self.assertEqual(goal.exit_summary(self.root)["state"], "malformed")


class TestSuspendMarker(GoalCase):
    def test_roundtrip_and_single_consume(self):
        goal.suspend(self.root, "rate_limit", ttl_s=60)
        got = goal.consume_suspend(self.root)
        self.assertEqual(got["error"], "rate_limit")
        self.assertFalse(got["expired"])
        self.assertIsNone(goal.consume_suspend(self.root))

    def test_malformed_goal_json_raises(self):
        with open(goal.goal_path(self.root), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(goal.GoalError):
            goal.load(self.root)


# ── events/stop.py — §11.2 S1~S7 ────────────────────────────────────────────
class TestStopDecisions(GoalCase):
    def test_s1_no_goal_file_is_silent(self):
        proc = self.stop()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_s1_disarmed_goal_is_silent(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}], armed=False)
        proc = self.stop()
        self.assertEqual(proc.stdout.strip(), "")
        self.assertEqual(int(self.goal_now()["turns_used"]), 0)   # 평가조차 하지 않는다

    def test_s2_suspend_marker_is_consumed_and_turn_skipped(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}])
        goal.suspend(self.root, "overloaded")
        proc = self.stop()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertFalse(os.path.exists(goal.suspend_path(self.root)))
        self.assertEqual(int(self.goal_now()["turns_used"]), 0)   # 그냥 보낸 턴이다

    def test_s5b_all_pass_terminates_with_goal_done(self):
        self.write_goal([{"id": "c1", "cmd": "exit 0"}])
        proc = self.stop()
        self.assertEqual(proc.stdout.strip(), "")
        g = self.goal_now()
        self.assertFalse(g["armed"])
        self.assertTrue(os.path.exists(goal.done_path(self.root)))
        self.assertEqual(self.residues(), [])

    def test_s5e_block_is_exit0_with_stdout_json(self):
        self.write_goal([{"id": "c1", "cmd": "echo BOOMLINE; exit 1"}])
        proc = self.stop()
        self.assertEqual(proc.returncode, 0)          # exit 2 는 stdout 을 버린다
        body = out_json(proc)
        self.assertEqual(body["decision"], "block")
        reason = body["reason"]
        for needle in ("c1", "echo BOOMLINE", "exit: 1", "증거:", "BOOMLINE",
                       "재계획하지 말고"):
            self.assertIn(needle, reason)
        self.assertTrue(self.goal_now()["armed"])     # 루프는 계속된다

    def test_b14_stop_hook_active_true_still_continues(self):
        """rev.1 은 stop_hook_active 로 종료해 루프가 1회 만에 죽었다 (D-39)."""
        self.write_goal([{"id": "c1", "cmd": "exit 1"}])
        proc = self.stop(stop_hook_active=True)
        self.assertEqual(out_json(proc)["decision"], "block")
        g = self.goal_now()
        self.assertTrue(g["armed"])
        self.assertTrue(g["stop_hook_active_seen"])   # 기록은 한다
        self.assertEqual(int(g["turns_used"]), 1)

    def test_sentinel_is_recorded_after_evaluation(self):
        """조건 명령이 평가 도중 goal.json 을 읽어 turns_used == 0 을 확인한다."""
        probe = ("%s -c \"import json,sys;d=json.load(open('.sdd/run/goal.json'));"
                 "sys.exit(0 if d['turns_used']==0 and not d['fingerprints'] else 9)\""
                 % sys.executable)
        self.write_goal([{"id": "probe", "cmd": probe}])
        proc = self.stop()
        self.assertEqual(proc.stdout.strip(), "", "probe 가 실패하면 block 이 나온다")
        g = self.goal_now()
        self.assertEqual(int(g["turns_used"]), 1)
        self.assertEqual(len(g["fingerprints"]), 1)

    def test_write_ahead_partial_exists_during_evaluation(self):
        probe = "test -f .sdd/residue/g_test-partial.json"
        self.write_goal([{"id": "probe", "cmd": probe}])
        proc = self.stop()
        self.assertEqual(proc.stdout.strip(), "", "평가 시점에 partial residue 가 없었다")
        self.assertFalse(os.path.exists(goal.partial_path(self.root, "g_test")))

    def test_partial_is_left_behind_when_hook_dies(self):
        """훅이 kill 되면 흔적이 남는다 — partial 이 그 자체로 증거다."""
        self.write_goal([{"id": "slow", "cmd": "sleep 30"}])
        proc = subprocess.Popen([sys.executable, STOP, "stop"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, env=_env())
        proc.stdin.write(json.dumps({"session_id": "s1", "cwd": self.root,
                                     "stop_hook_active": False}).encode())
        proc.stdin.close()
        self._wait_for(goal.partial_path(self.root, "g_test"))
        proc.kill()
        proc.wait(timeout=10)
        self.assertTrue(os.path.exists(goal.partial_path(self.root, "g_test")))
        self.assertEqual(self.residues(), [])       # 작업 큐를 오염시키지는 않는다

    def _wait_for(self, path, timeout=20.0):
        import time as _t

        deadline = _t.time() + timeout
        while _t.time() < deadline:
            if os.path.exists(path):
                return
            _t.sleep(0.05)
        self.fail("파일이 생기지 않았다: %s" % path)

    def test_s5a_first_inconclusive_is_context_not_block(self):
        self.write_goal([{"id": "slow", "cmd": "sleep 5", "timeout_s": 0.3}])
        proc = self.stop()
        body = out_json(proc)
        self.assertNotIn("decision", body)                     # 연속 block 캡을 안 쓴다
        self.assertEqual(body["hookSpecificOutput"]["hookEventName"], "Stop")
        self.assertIn("무결론", body["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.goal_now()["last_inconclusive"], ["slow"])
        self.assertEqual(self.residues(), [])

    def test_s5a_second_consecutive_inconclusive_terminates(self):
        self.write_goal([{"id": "slow", "cmd": "sleep 5", "timeout_s": 0.3}])
        self.stop()
        self.stop()
        g = self.goal_now()
        self.assertFalse(g["armed"])
        kinds = [r["exit_kind"] for r in self.residues()]
        self.assertIn("inconclusive", kinds)

    def test_s5d_ceiling_writes_typed_residue(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}], effective_max_turns=2,
                        runtime_block_cap=2, stagnation_n=99)
        self.assertEqual(out_json(self.stop())["decision"], "block")
        self.stop()
        g = self.goal_now()
        self.assertFalse(g["armed"])
        residue = self.residues()[0]
        self.assertEqual(residue["exit_kind"], "ceiling")
        self.assertEqual(residue["iterations_used"], 2)
        self.assertEqual(residue["ceiling_applied"], 2)
        self.assertTrue(residue["remaining_issues"])

    def test_s5c_stagnation_writes_typed_residue(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}], stagnation_n=2,
                        effective_max_turns=99, runtime_block_cap=99)
        self.stop()
        self.stop()
        g = self.goal_now()
        self.assertFalse(g["armed"])
        self.assertEqual(self.residues()[0]["exit_kind"], "stagnation")

    def test_wall_clock_ceiling(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}], effective_max_turns=99,
                        runtime_block_cap=99, stagnation_n=99,
                        started_at="2000-01-01T00:00:00Z",
                        ceiling={"max_turns": 99, "max_wall_s": 10})
        self.stop()
        self.assertEqual(self.residues()[0]["exit_kind"], "ceiling")

    def test_cap_mismatch_is_reported_to_degradations(self):
        self.write_goal([{"id": "c1", "cmd": "exit 1"}], runtime_block_cap=None)
        with open(os.path.join(self.root, ".sdd", "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"goal": {"max_turns": 30}}, fh)
        self.stop(_env={"CLAUDE_CODE_STOP_HOOK_BLOCK_CAP": "8"})
        path = os.path.join(self.root, ".sdd", "run", "degradations.json")
        kinds = [d["kind"] for d in json.load(open(path, encoding="utf-8"))]
        self.assertIn("goal-cap-mismatch", kinds)
        self.assertEqual(int(self.goal_now()["effective_max_turns"]), 8)

    def test_malformed_goal_is_quarantined_with_residue(self):
        with open(goal.goal_path(self.root), "w", encoding="utf-8") as handle:
            handle.write("{oops")
        proc = self.stop()
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(os.path.exists(goal.goal_path(self.root) + ".malformed"))
        self.assertEqual(self.residues()[0]["exit_kind"], "inconclusive")

    def test_no_conditions_never_reports_done(self):
        self.write_goal([])
        self.stop()
        self.assertFalse(os.path.exists(goal.done_path(self.root)))


class TestStopFailure(GoalCase):
    def test_writes_suspend_marker_and_is_silent(self):
        proc = run_hook(STOP, "stop-failure",
                        {"session_id": "s1", "cwd": self.root, "error": "rate_limit",
                         "error_details": {"retry_after": 30}})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")     # 출력은 어차피 무시된다 (F-13)
        data = json.load(open(goal.suspend_path(self.root), encoding="utf-8"))
        self.assertEqual(data["error"], "rate_limit")
        self.assertIn("expires_at", data)

    def test_does_not_read_stop_reason(self):
        source = open(STOP, encoding="utf-8").read()
        self.assertNotIn('"stopReason"', source)
        self.assertNotIn("'stopReason'", source)
        self.assertNotIn("transcript_path", source)   # 반-목표 9: 트랜스크립트 고고학 금지


# ── events/session.py ───────────────────────────────────────────────────────
class TestSessionHooks(GoalCase):
    def session(self, event, **payload):
        body = {"session_id": "s1", "cwd": self.root, "source": "startup"}
        body.update(payload)
        return run_hook(SESSION, event, body)

    def test_session_start_context_is_capped_and_typed(self):
        self.write_state([{"tid": "T001", "status": "pending", "title": "x" * 400}] * 6)
        for index in range(4):
            goal.write_residue(self.root, self.feature, "g%d" % index, "ceiling",
                               remaining=[goal.issue("x" * 300, "y" * 300)])
        proc = self.session("session-start")
        body = out_json(proc)
        self.assertEqual(body["hookSpecificOutput"]["hookEventName"], "SessionStart")
        text = body["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode("utf-8")), 2000)
        self.assertIn("residue", text)

    def test_session_start_writes_caps(self):
        self.session("session-start")
        for path in (os.path.join(self.root, ".sdd", "run", "sessions", "s1", "caps.json"),
                     os.path.join(self.root, ".sdd", "run", "caps.json")):
            caps = json.load(open(path, encoding="utf-8"))
            for key in ("nproc", "gh", "docker", "claude", "plannotator"):
                self.assertIn(key, caps)

    def test_session_start_reclaims_stale_enforce(self):
        from lib import io

        io.write_json(os.path.join(self.root, ".sdd", "run", "enforce.json"),
                      {"schema": 2, "run_id": "r_old", "pid": conftest.dead_pid(),
                       "started_at": "2000-01-01T00:00:00Z",
                       "expires_at": "2000-01-01T00:00:00Z"})
        self.session("session-start")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".sdd", "run", "enforce.json")))

    def test_session_start_does_not_write_state(self):
        self.write_state([{"tid": "T001", "status": "pending"}])
        path = os.path.join(self.root, ".sdd", "features", self.feature, "state.json")
        before = open(path, encoding="utf-8").read()
        self.session("session-start")
        self.assertEqual(open(path, encoding="utf-8").read(), before)

    def test_session_end_turns_live_goal_into_residue(self):
        self.write_state([{"tid": "T002", "status": "pending", "title": "남은 일"}])
        self.write_goal([{"id": "c1", "cmd": "exit 1"}])
        self.session("session-end", reason="clear")
        self.assertFalse(self.goal_now()["armed"])
        residue = self.residues()[0]
        self.assertEqual(residue["exit_kind"], "abort")
        self.assertTrue(any("T002" in i["summary"] for i in residue["remaining_issues"]))

    def test_session_end_stamps_active_context_without_autofill(self):
        self.write_state([{"tid": "T001", "status": "done"}])
        self.session("session-end", reason="exit")
        path = os.path.join(self.root, "specs", "_memory", "active-context.md")
        text = open(path, encoding="utf-8").read()
        self.assertIn("## %s" % self.feature, text)
        self.assertIn("- 마지막 세션 종료:", text)
        self.assertIn("- 다음 할 일: \n", text + "\n")   # 사용자 슬롯은 비어 있다
        self.session("session-end", reason="exit")       # 두 번 돌려도 섹션은 하나다
        text2 = open(path, encoding="utf-8").read()
        self.assertEqual(text2.count("## %s" % self.feature), 1)
        self.assertEqual(text2.count("- 마지막 세션 종료:"), 1)

    def test_session_end_preserves_user_written_lines(self):
        path = os.path.join(self.root, "specs", "_memory", "active-context.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("## %s\n- 다음 할 일: 리프레시 토큰 회전\n- 메모: 사용자가 쓴 줄\n"
                         % self.feature)
        self.write_state()
        self.session("session-end")
        text = open(path, encoding="utf-8").read()
        self.assertIn("리프레시 토큰 회전", text)
        self.assertIn("사용자가 쓴 줄", text)

    def test_pre_compact_memo(self):
        self.write_state([{"tid": "T003", "status": "running", "slot": ".sdd/worktrees/pool-1"}],
                         verify={"last_run": {"run_id": "r_1", "verdict": "FAIL",
                                              "report": "specs/x/verify/r_1.json"}})
        goal.write_residue(self.root, self.feature, "g1", "verify_fail")
        self.session("pre-compact", trigger="auto")
        path = os.path.join(self.root, ".sdd", "run", "compact-memo.md")
        text = open(path, encoding="utf-8").read()
        self.assertLessEqual(len(text.encode("utf-8")), 2000)
        self.assertIn("T003", text)
        self.assertIn("FAIL", text)
        self.assertIn("미소비 residue: 1건", text)

    def test_unknown_subcommand_is_silent(self):
        proc = run_hook(SESSION, "session-middle", {"cwd": self.root})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_uninstalled_scope_is_fail_open(self):
        outside = os.path.join(self.tmpdir, "plain")
        os.makedirs(outside, exist_ok=True)
        for event in ("session-start", "session-end", "pre-compact"):
            proc = run_hook(SESSION, event, {"cwd": outside, "session_id": "s9"})
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
