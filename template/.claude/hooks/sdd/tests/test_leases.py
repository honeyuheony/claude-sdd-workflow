"""G1 회귀 테스트: glob 픽스처 전건, SDD_LEASE 해석, disjoint, 예산, test-lease,
그리고 find_root(D-18) / state 전이·이벤트 접합(§5)."""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conftest  # noqa: E402  (sys.path 세팅이 먼저 필요하다)
from conftest import SddTestCase, dead_pid, isolated_env, make_lease, testdata  # noqa: E402

from lib import io, leases, project, runner, state  # noqa: E402


class TestGlobFixture(unittest.TestCase):
    def test_fixture_has_at_least_60_cases(self) -> None:
        self.assertGreaterEqual(len(testdata("globs.json")["cases"]), 60)

    def test_every_fixture_case(self) -> None:
        for case in testdata("globs.json")["cases"]:
            got = leases.match(case["path"], [case["pattern"]])
            self.assertEqual(got, case["expect"],
                             "pattern=%r path=%r expect=%r got=%r"
                             % (case["pattern"], case["path"], case["expect"], got))

    def test_char_class_is_rejected(self) -> None:
        for pattern in testdata("globs.json")["invalid_patterns"]:
            with self.assertRaises(leases.GlobSyntaxError):
                leases.match("a.py", [pattern])

    def test_match_over_multiple_globs(self) -> None:
        globs = ["src/auth/**", "tests/auth/test_refresh.py"]
        self.assertTrue(leases.match("src/auth/a/b.py", globs))
        self.assertTrue(leases.match("tests/auth/test_refresh.py", globs))
        self.assertFalse(leases.match("src/billing/invoice.py", globs))
        self.assertFalse(leases.match("src/auth/a/b.py", []))


class TestSubsetAndDisjoint(unittest.TestCase):
    def test_subset_and_not_covered(self) -> None:
        globs = ["src/auth/**"]
        self.assertTrue(leases.subset(["src/auth/a.py", "src/auth/x/b.py"], globs))
        self.assertFalse(leases.subset(["src/auth/a.py", "src/billing/c.py"], globs))
        self.assertEqual(leases.not_covered(["src/auth/a.py", "src/billing/c.py"], globs),
                         ["src/billing/c.py"])

    def test_disjoint_truth_table(self) -> None:
        table = [
            (["src/auth/**"], ["src/billing/**"], True),
            (["src/auth/**"], ["src/auth/x.py"], False),
            (["src/**"], ["src/auth/x.py"], False),
            (["tests/a.py"], ["tests/b.py"], True),
            (["**"], ["src/auth/x.py"], False),
            (["src/a/**"], ["src/b/**"], True),
            ([], ["src/**"], True),
            (["src/*.py"], ["src/*.ts"], False),          # 양쪽 와일드카드 → 보수적으로 겹침
            (["src/auth/**"], ["src/auth"], True),        # 말미 ** 는 디렉토리 자신을 포함하지 않는다
            (["alembic/**", "src/models/token.py"], ["src/auth/**"], True),
            (["alembic/**", "src/models/token.py"], ["src/models/**"], False),
        ]
        for left, right, expected in table:
            self.assertEqual(leases.disjoint(left, right), expected, "%r vs %r" % (left, right))
            self.assertEqual(leases.disjoint(right, left), expected, "%r vs %r" % (right, left))


class TestResolve(SddTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.project()

    def test_unset(self) -> None:
        res = leases.resolve()
        self.assertEqual(res.status, leases.STATUS_UNSET)
        self.assertFalse(res.ok)

    def test_missing_file(self) -> None:
        os.environ["SDD_LEASE"] = os.path.join(self.root, ".sdd", "leases", "nope.json")
        self.assertEqual(leases.resolve().status, leases.STATUS_MISSING)

    def test_empty_writes_resolves_ok(self) -> None:
        # 회귀: writes 를 truthiness 로 검사하면 [] 가 "필드 누락" 으로 접히고
        # resolve() 가 malformed 를 낸다. 그러면 bash_guard 가 그 태스크의
        # **모든** Bash 호출을 거부해, 읽기 전용 태스크가 `echo` 한 줄도
        # 실행하지 못한 채 죽는다. 실증에서 예제 plan 이 이 경로로 교착했다.
        path = conftest.make_lease(self.root, "f1", "T001", [])
        os.environ["SDD_LEASE"] = path
        res = leases.resolve()
        self.assertEqual(res.status, leases.STATUS_OK)
        self.assertTrue(res.ok)
        self.assertEqual(list(res.writes), [])

    def test_writes_key_absent_is_still_malformed(self) -> None:
        # 위 완화가 "writes 를 아예 안 쓴 리스" 까지 통과시키지는 않는다.
        path = os.path.join(self.root, ".sdd", "leases", "nowrites.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"tid": "T001", "feature": "f1", "root": self.root}, handle)
        os.environ["SDD_LEASE"] = path
        res = leases.resolve()
        self.assertEqual(res.status, leases.STATUS_MALFORMED)
        self.assertIn("writes", res.reason or "")

    def test_malformed_json(self) -> None:
        path = os.path.join(self.root, ".sdd", "leases", "bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        os.environ["SDD_LEASE"] = path
        res = leases.resolve()
        self.assertEqual(res.status, leases.STATUS_MALFORMED)
        self.assertIn("파싱", res.reason or "")

    def test_missing_required_field_is_malformed(self) -> None:
        path = make_lease(self.root, "f1", "T001", ["src/**"])
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        del data["root"]
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.environ["SDD_LEASE"] = path
        self.assertEqual(leases.resolve().status, leases.STATUS_MALFORMED)

    def test_expired(self) -> None:
        path = make_lease(self.root, "f1", "T001", ["src/**"],
                          expires_at="2000-01-01T00:00:00Z")
        os.environ["SDD_LEASE"] = path
        res = leases.resolve()
        self.assertEqual(res.status, leases.STATUS_EXPIRED)
        self.assertFalse(res.ok)

    def test_missing_expires_at_is_expired(self) -> None:
        path = make_lease(self.root, "f1", "T001", ["src/**"], expires_at=None)
        os.environ["SDD_LEASE"] = path
        self.assertEqual(leases.resolve().status, leases.STATUS_EXPIRED)

    def test_ok(self) -> None:
        path = make_lease(self.root, "f1", "T003", ["src/auth/**"])
        os.environ["SDD_LEASE"] = path
        res = leases.resolve()
        self.assertTrue(res.ok)
        self.assertEqual(res.root, os.path.realpath(self.root))
        self.assertEqual(res.writes, ["src/auth/**"])

    def test_env_argument_overrides_process_env(self) -> None:
        path = make_lease(self.root, "f1", "T003", ["src/auth/**"])
        self.assertTrue(leases.resolve(env={"SDD_LEASE": path}).ok)
        self.assertEqual(leases.resolve(env={}).status, leases.STATUS_UNSET)


class TestWriteAndBudget(SddTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.project()

    def test_write_creates_lease(self) -> None:
        task = {"tid": "T003", "writes": ["src/auth/**"], "isolation": "L1"}
        lease = leases.write(task, self.root, "abc123", project_root=self.root, feature="f1")
        self.assertTrue(os.path.isfile(lease.path))
        self.assertEqual(lease.path, project.lease_path(self.root, "f1", "T003"))
        self.assertEqual(lease.data["root"], os.path.realpath(self.root))
        self.assertEqual(lease.data["budget"]["tool_calls"], 120)
        self.assertFalse(io.expired(lease.data["expires_at"]))

    def test_exec_ac_reaches_the_lease(self) -> None:
        """plan.md 「실행 경로 AC」가 리스에 닿는지. 미배선이면 계획의 상한이 장식이 된다.

        `tool_calls` 는 자식의 `--max-turns` 이기도 하다 — 실측으로 계획에 12 를 적었는데
        자식 argv 는 `--max-turns 120` 이었다.
        """
        exec_ac = {"tool_calls_max": 12, "edits_per_file_max": 3,
                   "forbidden_bash": ["git push", "rm -rf"]}
        lease = leases.write({"tid": "T003", "writes": ["src/a.py"]}, self.root, "abc123",
                             project_root=self.root, feature="f1", exec_ac=exec_ac)
        self.assertEqual(lease.data["budget"]["tool_calls"], 12)
        self.assertEqual(lease.data["budget"]["edits_per_file"], 3)
        self.assertEqual(lease.data["forbidden_bash"], ["git push", "rm -rf"])

    def test_task_budget_outranks_exec_ac_which_outranks_config(self) -> None:
        base = {"tid": "T004", "writes": ["src/a.py"]}
        exec_ac = {"tool_calls_max": 12, "edits_per_file_max": 3}
        self.assertEqual(
            leases.write(dict(base, budget={"tool_calls": 7}), self.root, "s",
                         project_root=self.root, feature="f1",
                         exec_ac=exec_ac).data["budget"]["tool_calls"], 7)
        self.assertEqual(
            leases.write(base, self.root, "s", project_root=self.root, feature="f1",
                         exec_ac=exec_ac).data["budget"]["tool_calls"], 12)
        self.assertEqual(
            leases.write(base, self.root, "s", project_root=self.root,
                         feature="f1").data["budget"]["tool_calls"], 120)

    def test_unparseable_exec_ac_falls_back_instead_of_crashing(self) -> None:
        lease = leases.write({"tid": "T005", "writes": ["src/a.py"]}, self.root, "s",
                             project_root=self.root, feature="f1",
                             exec_ac={"tool_calls_max": "열둘", "forbidden_bash": ["", "  "]})
        self.assertEqual(lease.data["budget"]["tool_calls"], 120)
        self.assertEqual(lease.data["forbidden_bash"], [])

    def test_bump_budget_increments_and_heartbeats(self) -> None:
        path = make_lease(self.root, "f1", "T003", ["src/auth/**"],
                          heartbeat_at="2000-01-01T00:00:00Z")
        updated = leases.bump_budget(path, "src/auth/a.py")
        self.assertEqual(updated["budget"]["tool_calls_used"], 1)
        self.assertEqual(updated["budget"]["edits"]["src/auth/a.py"], 1)
        self.assertNotEqual(updated["heartbeat_at"], "2000-01-01T00:00:00Z")

    def test_tool_call_budget_is_enforced(self) -> None:
        path = make_lease(self.root, "f1", "T003", ["src/**"],
                          budget={"tool_calls": 2, "edits_per_file": 6,
                                  "tool_calls_used": 0, "edits": {}})
        leases.bump_budget(path, "src/a.py")
        leases.bump_budget(path, "src/a.py")
        with self.assertRaises(leases.BudgetExceeded):
            leases.bump_budget(path, "src/a.py")

    def test_per_file_budget_is_enforced(self) -> None:
        path = make_lease(self.root, "f1", "T003", ["src/**"],
                          budget={"tool_calls": 99, "edits_per_file": 1,
                                  "tool_calls_used": 0, "edits": {}})
        leases.bump_budget(path, "src/a.py")
        with self.assertRaises(leases.BudgetExceeded):
            leases.bump_budget(path, "src/a.py")
        leases.bump_budget(path, "src/b.py")  # 다른 파일은 여전히 가능

    def test_release_and_reclaim(self) -> None:
        alive = make_lease(self.root, "f1", "T001", ["src/**"])
        stale = make_lease(self.root, "f1", "T002", ["tests/**"],
                           expires_at="2000-01-01T00:00:00Z")
        self.assertEqual(leases.reclaim_expired(self.root), [stale])
        self.assertTrue(os.path.isfile(alive))
        self.assertTrue(leases.release(self.root, "f1", "T001"))
        self.assertFalse(os.path.isfile(alive))

    def test_release_all_scopes_by_feature(self) -> None:
        make_lease(self.root, "f1", "T001", ["src/**"])
        other = make_lease(self.root, "f2", "T001", ["src/**"])
        leases.release_all(self.root, "f1")
        self.assertTrue(os.path.isfile(other))

    def test_relative_root_is_rejected(self) -> None:
        with self.assertRaises(leases.LeaseError):
            leases.release("relative/path", "f1", "T001")


class TestTestLease(SddTestCase):
    CONFIG = {"schema": 2, "test_lease": {"enabled": True, "wait_s": 0, "ttl_s": 3600,
                                          "compose_project": "sdd_${feature}",
                                          "teardown_cmd": "touch teardown-${feature}.marker"}}

    def setUp(self) -> None:
        super().setUp()
        self.root = self.project(config=self.CONFIG)

    def test_o_excl_blocks_second_holder(self) -> None:
        path = leases.testlease_acquire(self.root, "f1")
        self.assertTrue(os.path.isfile(path))
        with self.assertRaises(leases.TestLeaseBusy):
            leases.testlease_acquire(self.root, "f1", wait_s=0)

    def test_release_runs_teardown(self) -> None:
        leases.testlease_acquire(self.root, "f1")
        self.assertTrue(leases.testlease_release(self.root, "f1"))
        self.assertFalse(os.path.exists(project.test_lease_path(self.root)))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "teardown-f1.marker")))

    def test_stale_holder_is_reclaimed(self) -> None:
        io.write_json(project.test_lease_path(self.root),
                      {"schema": 2, "kind": "test", "feature": "old", "pid": dead_pid(),
                       "expires_at": "2000-01-01T00:00:00Z"})
        path = leases.testlease_acquire(self.root, "f1", wait_s=0)
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "teardown-old.marker")))

    def test_reclaim_spares_live_holder(self) -> None:
        io.write_json(project.test_lease_path(self.root),
                      {"schema": 2, "kind": "test", "feature": "live", "pid": os.getpid(),
                       "expires_at": "2000-01-01T00:00:00Z"})
        self.assertEqual(leases.reclaim_expired(self.root), [])
        self.assertTrue(os.path.isfile(project.test_lease_path(self.root)))

    def test_disabled_config_skips_lease(self) -> None:
        root = self.project("noleaese", config={"test_lease": {"enabled": False}})
        self.assertIsNone(leases.testlease_acquire(root, "f1"))

    def test_run_injects_compose_project_and_releases(self) -> None:
        cmd = "%s -c \"import os;print(os.environ['COMPOSE_PROJECT_NAME'])\"" % sys.executable
        proc = leases.testlease_run(self.root, "f1", cmd)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "sdd_f1")
        self.assertFalse(os.path.exists(project.test_lease_path(self.root)))


class TestFindRoot(SddTestCase):
    def test_env_wins(self) -> None:
        root = self.project()
        os.environ["SDD_PROJECT_DIR"] = root
        self.assertEqual(project.find_root("/"), root)

    def test_marker_walk_upwards(self) -> None:
        root = self.project()
        deep = os.path.join(root, "src", "auth")
        os.makedirs(deep)
        self.assertEqual(project.find_root(deep), root)

    def test_no_marker_returns_none(self) -> None:
        self.assertIsNone(project.find_root(self.tmpdir))

    def test_claude_project_dir_is_not_trusted(self) -> None:
        os.environ["CLAUDE_PROJECT_DIR"] = self.project()
        self.assertIsNone(project.find_root(self.tmpdir))

    def test_worktree_slot_resolves_to_project_not_slot(self) -> None:
        root = self.project()
        slot = conftest.make_worktree(root, "pool-1")
        self.assertEqual(project.find_root(slot), root)

    def test_project_dir_pointing_into_pool_is_rejected(self) -> None:
        root = self.project()
        slot = conftest.make_worktree(root, "pool-1")
        os.environ["SDD_PROJECT_DIR"] = slot
        with self.assertRaises(project.WorktreeRootError):
            project.find_root(slot)

    def test_relative_marker_content_is_an_error(self) -> None:
        root = self.project()
        with open(os.path.join(root, ".sdd", ".root"), "w", encoding="utf-8") as handle:
            handle.write("../proj\n")
        with self.assertRaises(project.ProjectError):
            project.find_root(root)

    def test_armed_is_fail_closed_on_garbage(self) -> None:
        root = self.project()
        self.assertIsNone(project.armed(root))
        io.atomic_write(project.enforce_path(root), "{ not json")
        with self.assertRaises(project.EnforceUnreadable):
            project.armed(root)

    def test_armed_reclaims_stale_enforce(self) -> None:
        root = self.project()
        io.write_json(project.enforce_path(root),
                      {"run_id": "r1", "pid": dead_pid(), "expires_at": "2000-01-01T00:00:00Z"})
        self.assertIsNone(project.armed(root))
        self.assertFalse(os.path.exists(project.enforce_path(root)))

    def test_armed_without_expires_at_stays_armed(self) -> None:
        root = self.project()
        io.write_json(project.enforce_path(root), {"run_id": "r1", "pid": dead_pid()})
        self.assertIsNotNone(project.armed(root))  # 만료를 확인할 수 없으면 무장 유지

    def test_load_config_hands_out_a_deep_copy(self) -> None:
        """얕은 복사면 호출자가 중첩 절을 손대는 순간 전역 기본값이 오염된다."""
        root = self.project()
        cfg = project.load_config(root)
        self.assertIsNot(cfg["verify"], project.DEFAULT_CONFIG["verify"])
        cfg["verify"].pop("final", None)
        cfg["verify"]["batch"].clear()
        self.assertEqual("uv run pytest -q", project.DEFAULT_CONFIG["verify"]["final"])
        self.assertEqual(3, len(project.DEFAULT_CONFIG["verify"]["batch"]))
        self.assertTrue(project.load_config(root)["verify"].get("final"))

    def test_plannotator_detection_is_a_single_function(self) -> None:
        """탐지는 lib/project.plannotator 한 곳뿐이다 — 소비자가 각자 판정하면 답이 갈린다."""
        from lib import doctor

        root = self.project()
        for value, expected in (("1", True), ("0", False), ("true", True), ("no", False)):
            with isolated_env(SDD_PLANNOTATOR=value):
                self.assertIs(expected, project.plannotator(root), value)
        with isolated_env(SDD_PLANNOTATOR="1"):
            ctx = runner.Ctx(root, {}, [], [])
            found = [c for c in doctor.cmd_doctor(ctx)["checks"] if c["id"] == "plannotator"]
        self.assertEqual(1, len(found))
        self.assertIn("탐지됨", found[0]["message"])

    def test_review_backend_agrees_with_doctor(self) -> None:
        """실측 회귀: `doctor` 는 "있다", 게이트는 "native" 라고 답했다.

        게이트가 `caps.json` 을 읽어 판정했는데 그 파일의 **산출자가 존재하지 않아서**
        언제나 native 로 떨어졌다. 사용자는 doctor 가 준비됐다고 하는데 리뷰 화면이
        안 뜨는 상태를 만난다. 두 답을 같은 함수에서 뽑는다.
        """
        root = self.project()
        for value, expected in (("1", "plannotator"), ("0", "native")):
            with isolated_env(SDD_PLANNOTATOR=value):
                self.assertEqual(expected, project.review_backend(root), value)

    def test_review_backend_honors_explicit_config(self) -> None:
        """명시 선언은 설치 여부를 이긴다 — 사용자가 끄겠다면 끄는 것이다."""
        import json as _json

        root = self.project()
        cfg = os.path.join(root, ".sdd", "config.json")
        with open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"review": {"backend": "native"}}, fh)
        project.load_config.cache_clear() if hasattr(project.load_config, "cache_clear") else None
        with isolated_env(SDD_PLANNOTATOR="1"):
            self.assertEqual("native", project.review_backend(root))

    def test_autonomy_defaults_to_assist(self) -> None:
        self.assertEqual(project.autonomy(), "assist")
        with isolated_env(SDD_AUTONOMY="auto"):
            self.assertEqual(project.autonomy(), "auto")
        with isolated_env(SDD_AUTONOMY="semi"):
            self.assertEqual(project.autonomy(), "assist")


class TestState(SddTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.project()
        self.st = state.new_state("007-token-refresh", "token-refresh", "제목")
        self.st["tasks"] = [
            {"tid": "T001", "status": "done", "needs": [], "attempts": 0},
            {"tid": "T002", "status": "pending", "needs": ["T001"], "attempts": 1},
            {"tid": "T003", "status": "pending", "needs": ["T002"], "attempts": 0},
        ]
        state.save(self.root, self.st, "runner:test")

    def test_transitions(self) -> None:
        state.assert_transition("plan", "planned")
        state.assert_transition("implementing", "implementing")
        state.assert_transition("closed", "abandoned")
        for frm, to in (("plan", "implementing"), ("planned", "closing"),
                        ("verifying", "closed"), ("abandoned", "plan")):
            with self.assertRaises(state.IllegalTransition):
                state.assert_transition(frm, to)

    def test_ready_and_pending_and_blocking(self) -> None:
        self.assertEqual([t["tid"] for t in state.ready_tasks(self.st)], ["T002"])
        self.assertEqual([t["tid"] for t in state.pending(self.st)], ["T002", "T003"])
        self.assertEqual([t["tid"] for t in state.pending(self.st, ["T003"])], ["T003"])
        blocking = state.blocking_set(self.st)
        self.assertEqual(blocking["T003"]["waiting_on"], [{"tid": "T002", "status": "pending"}])

    def test_save_load_roundtrip(self) -> None:
        state.set_task(self.st, "T002", status="running")
        state.save(self.root, self.st, "runner:build")
        again = state.load(self.root, "007-token-refresh")
        self.assertEqual(state.get_task(again, "T002")["status"], "running")
        self.assertEqual(again["updated_by"], "runner:build")

    def test_absorb_hook_events_is_tail_consuming(self) -> None:
        path = project.hook_events_path(self.root, None)
        for event in ({"type": "denied_write", "feature": "007-token-refresh"},
                      {"type": "denied_bash"},
                      {"type": "denied_write", "feature": "other-feature"},
                      {"type": "phase", "from": "plan", "to": "planned",
                       "by": "hook:plan-record", "feature": "007-token-refresh"}):
            io.append_event(path, event)
        summary = state.absorb_hook_events(self.root, self.st)
        self.assertEqual(summary["applied"], 3)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(self.st["counters"]["denied_writes"], 1)
        self.assertEqual(self.st["phase"], "planned")
        self.assertEqual(self.st["phase_history"][-1]["by"], "hook:plan-record")
        self.assertEqual(state.absorb_hook_events(self.root, self.st)["applied"], 0)

    def test_absorb_ignores_partial_last_line(self) -> None:
        path = project.hook_events_path(self.root, None)
        io.append_event(path, {"type": "denied_bash"})
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"type":"denied_bash"')  # 개행 없는 잘린 줄
        self.assertEqual(state.absorb_hook_events(self.root, self.st)["applied"], 1)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("}\n")
        self.assertEqual(state.absorb_hook_events(self.root, self.st)["applied"], 1)
        self.assertEqual(self.st["counters"]["denied_bash"], 2)

    def test_absorb_consumes_run_scoped_and_global_channels(self) -> None:
        io.append_event(project.hook_events_path(self.root, "r_9a1c"), {"type": "denied_write"})
        io.append_event(project.hook_events_path(self.root, None), {"type": "denied_write"})
        summary = state.absorb_hook_events(self.root, self.st, run_id="r_9a1c")
        self.assertEqual(summary["applied"], 2)
        self.assertEqual(self.st["counters"]["denied_writes"], 2)

    def test_illegal_phase_event_is_refused(self) -> None:
        io.append_event(project.hook_events_path(self.root, None),
                        {"type": "phase", "to": "closed", "feature": "007-token-refresh"})
        summary = state.absorb_hook_events(self.root, self.st)
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(self.st["phase"], "plan")


class TestPathNormalizationIsFailClosed(SddTestCase):
    """경로 정규화가 경로를 **다른 경로로 바꾸면** 관측 write-set 게이트가 fail-open 한다."""

    def test_leading_space_filename_is_not_absorbed_by_a_lease(self):
        # 회귀: _norm 이 경로에서도 공백을 떼어 ' spaced.py' 가 'spaced.py' 로 둔갑했다.
        # 그러면 리스에 없는 파일이 리스 안에 있는 것으로 매치되어 통합 게이트가 통과한다.
        self.assertFalse(leases.match(" spaced.py", ["spaced.py"]))
        self.assertFalse(leases.subset([" spaced.py"], ["spaced.py"]))
        self.assertTrue(leases.match("spaced.py", ["spaced.py"]))

    def test_patterns_may_still_be_written_with_slack(self):
        # 패턴 쪽 공백은 저작 편의라 계속 떼어 준다 — 경로만 엄격하다.
        self.assertEqual(leases.normalize_pattern("  src/**  "), "src/**")
        self.assertTrue(leases.match("src/a.py", ["  src/**  "]))


class TestLeaseCarriesHolderPid(SddTestCase):
    """리스 생존 판정의 근거는 run_id 가 아니라 보유 프로세스다 (M13).

    run_id 는 환경변수로 자식에게 상속되므로, 같은 값을 가진 두 러너를 구분하지 못한다.
    그 상태에서 러너 B 의 회수 로직이 러너 A 의 살아 있는 태스크를 잔재로 오인해 뺏는다.
    """

    def test_write_records_the_holder_pid(self) -> None:
        root = self.project()
        task = {"tid": "T001", "writes": ["src/**"], "isolation": "L1"}
        lease = leases.write(task, root, "abc123", project_root=root, feature="f1")
        self.assertEqual(lease.data.get("pid"), os.getpid())

    def test_pid_survives_a_round_trip_through_disk(self) -> None:
        root = self.project()
        task = {"tid": "T002", "writes": ["src/**"], "isolation": "L1"}
        lease = leases.write(task, root, "abc123", project_root=root, feature="f1")
        on_disk = io.read_json(lease.path, default={})
        self.assertEqual(on_disk.get("pid"), os.getpid())
        self.assertIn("run_id", on_disk)


if __name__ == "__main__":
    unittest.main(verbosity=2)
