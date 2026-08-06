"""lib/budget.py — 달러 비용 상한 (SAFETY).

**자식 `claude -p` 는 이 파일에서 단 한 번도 실제 작업으로 뜨지 않는다.** 유일한 예외가
`TestCliCapability` 인데, 그마저 **파서 프로브**(잘못된 인자를 줘서 CLI 가 거부하게 만든다)라
API 호출이 0 이고 비용이 0 이다. 플래그가 실재하는지를 문서가 아니라 바이너리에 묻는다.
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
import test_schedule as ts  # noqa: E402  (FakeSpawn/FakePool/FakeGit 재사용)
from conftest import SddTestCase  # noqa: E402

from lib import budget, io, project, schedule, spawn, state  # noqa: E402

FEATURE = ts.FEATURE
CLI_PATH = os.path.join(conftest.HOOKS_DIR, "sdd")


# ── CLI 능력 (실측: 문서가 아니라 바이너리에 묻는다) ────────────────────────
class TestCliCapability(unittest.TestCase):
    """`--max-budget-usd` 가 **실재하고** 어떤 인자를 받는지. 추정 금지."""

    @classmethod
    def setUpClass(cls):
        cls.cli = os.environ.get("SDD_CLAUDE_BIN") or "claude"
        if not shutil.which(cls.cli):
            raise unittest.SkipTest("claude 실행파일이 없다 — 능력 프로브를 건너뛴다")

    def test_flag_is_listed_in_help(self):
        out = subprocess.run([self.cli, "--help"], capture_output=True, text=True, timeout=120)
        self.assertIn("--max-budget-usd", out.stdout + out.stderr)

    def test_argument_must_be_a_positive_number(self):
        """파서 프로브. 값 검증 단계에서 죽으므로 API 호출도 비용도 0이다."""
        out = subprocess.run([self.cli, "-p", "--max-budget-usd", "abc", "x"],
                             capture_output=True, text=True, timeout=120)
        blob = out.stdout + out.stderr
        self.assertIn("--max-budget-usd", blob)
        self.assertIn("positive number", blob)

    def test_zero_is_rejected_so_we_never_emit_it(self):
        out = subprocess.run([self.cli, "-p", "--max-budget-usd", "0", "x"],
                             capture_output=True, text=True, timeout=120)
        self.assertIn("greater than 0", out.stdout + out.stderr)
        self.assertIsNone(budget.amount(0))   # 우리 파서도 0 을 미설정으로 접는다


# ── 금액 정규화 ─────────────────────────────────────────────────────────────
class TestAmount(unittest.TestCase):
    def test_positive_numbers_pass(self):
        for raw, want in ((1, 1.0), ("2.5", 2.5), (0.0001, 0.0001)):
            self.assertEqual(want, budget.amount(raw))

    def test_non_positive_and_junk_are_unset(self):
        for raw in (0, -1, "0", "", None, "abc", [], {}, float("nan")):
            self.assertIsNone(budget.amount(raw), repr(raw))

    def test_booleans_are_not_amounts(self):
        """`True` 는 float 로 1.0 이 된다 — 상한 $1 로 오독되면 안 된다."""
        self.assertIsNone(budget.amount(True))
        self.assertIsNone(budget.amount(False))

    def test_format_is_accepted_by_the_cli_parser(self):
        self.assertEqual("0.000100", budget.format_usd(0.0001))
        self.assertEqual("5.000000", budget.format_usd(5))


class TestClause(unittest.TestCase):
    def test_default_config_leaves_both_caps_unset(self):
        """기본값은 **미설정**이어야 한다 — 임의의 금액을 대신 정해 주면 근거 없는 안심이다."""
        caps = budget.clause(project.default_config())
        self.assertIsNone(caps["run_usd"])
        self.assertIsNone(caps["child_usd"])
        self.assertFalse(budget.configured(project.default_config()))

    def test_either_cap_counts_as_configured(self):
        self.assertTrue(budget.configured({"budget": {"run_usd": 5}}))
        self.assertTrue(budget.configured({"budget": {"child_usd": 0.5}}))
        self.assertFalse(budget.configured({"budget": {"run_usd": 0, "child_usd": None}}))


# ── argv (자식 상한은 CLI 가 스스로 끊는다) ─────────────────────────────────
class TestArgv(unittest.TestCase):
    def test_cap_is_emitted_as_a_cli_flag(self):
        argv = spawn.build_argv("implementer", "프롬프트", max_budget_usd=0.5)
        self.assertIn("--max-budget-usd", argv)
        self.assertEqual("0.500000", argv[argv.index("--max-budget-usd") + 1])

    def test_no_cap_emits_no_flag(self):
        for cap in (None, 0, -3, "abc"):
            self.assertNotIn("--max-budget-usd",
                             spawn.build_argv("implementer", "p", max_budget_usd=cap), repr(cap))

    def test_sub_micro_cap_is_not_emitted_as_zero(self):
        """`%.6f` 로 0.000000 이 되는 잔액을 실으면 CLI 가 거부한다 — 아예 붙이지 않는다."""
        argv = spawn.build_argv("implementer", "p", max_budget_usd=1e-9)
        self.assertNotIn("--max-budget-usd", argv)


# ── reap 회계 (실패한 자식도 돈은 썼다) ─────────────────────────────────────
#: 실측 봉투(claude 2.1.222, `--max-budget-usd 0.00001`). exit 는 **0** 이고 is_error 다.
EXHAUSTED_ENVELOPE = {
    "is_error": True, "num_turns": 1, "session_id": "s1", "total_cost_usd": 0.000587,
    "terminal_reason": "budget_exhausted", "subtype": "error_max_budget_usd",
    "errors": ["Reached maximum budget ($0.00001)"], "type": "result",
}


class TestReapAccounting(SddTestCase):
    def _proc(self, envelope, exit_code=0):
        out = os.path.join(self.tmpdir, "out.json")
        err = os.path.join(self.tmpdir, "err.log")
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle)
        with open(err, "w", encoding="utf-8") as handle:
            handle.write("")
        proc = spawn.Proc(key="T001", agent_type="implementer", argv=(), cwd=self.tmpdir,
                          out_path=out, err_path=err)
        return spawn.reap(proc, exit_code)

    def test_budget_exhausted_child_is_its_own_kind(self):
        proc = self._proc(EXHAUSTED_ENVELOPE)
        self.assertEqual(spawn.KIND_BUDGET, proc.kind)
        self.assertTrue(proc.failed)
        self.assertIn("--max-budget-usd", proc.summary)

    def test_cost_survives_the_failure_path(self):
        """★ 회귀 방지: 성공 경로에서만 회계하면 실패한 자식의 비용이 조용히 사라진다."""
        proc = self._proc(EXHAUSTED_ENVELOPE)
        self.assertEqual(0.000587, proc.cost_usd)
        self.assertEqual(0.000587, proc.record()["cost_usd"])

    def test_cost_survives_a_schema_violation(self):
        proc = self._proc({"type": "result", "subtype": "success", "result": "JSON 아님",
                           "total_cost_usd": 1.25})
        self.assertTrue(proc.failed)
        self.assertEqual(1.25, proc.cost_usd)

    def test_success_still_records_cost(self):
        proc = self._proc({"type": "result", "subtype": "success", "total_cost_usd": 0.5,
                           "structured_output": {"ok": True}})
        self.assertEqual(spawn.KIND_OK, proc.kind)
        self.assertEqual(0.5, proc.cost_usd)

    def test_missing_cost_is_none_not_zero(self):
        proc = self._proc({"type": "result", "subtype": "success",
                           "structured_output": {"ok": True}})
        self.assertIsNone(proc.cost_usd)


# ── 원장 ────────────────────────────────────────────────────────────────────
class TestLedger(SddTestCase):
    def ledger(self, **caps):
        return budget.Ledger.load(self.project(git_init=False), "r_b",
                                  {"budget": caps} if caps else None)

    def test_no_cap_means_no_flag_and_no_stop(self):
        led = self.ledger()
        self.assertIsNone(led.reserve("a"))
        self.assertTrue(led.admits())
        led.settle("a", 999.0)
        self.assertTrue(led.admits())          # 상한이 없으면 멈출 근거도 없다

    def test_child_cap_is_the_min_of_child_and_remaining(self):
        led = self.ledger(run_usd=1.0, child_usd=0.4)
        self.assertEqual(0.4, led.child_cap())
        led.settle("x", 0.8)                   # 잔액 0.2 < child_usd 0.4
        self.assertAlmostEqual(0.2, led.child_cap())

    def test_reservations_stop_parallel_children_from_sharing_the_same_dollar(self):
        """★ 예약이 없으면 자식 N개가 각자 잔액 전부를 상한으로 받아 런 상한이 N배로 뚫린다."""
        led = self.ledger(run_usd=1.0)
        self.assertEqual(1.0, led.reserve("a"))
        self.assertFalse(led.admits())         # 잔액이 전부 선점됐다
        led.settle("a", 0.25)
        self.assertTrue(led.admits())
        self.assertAlmostEqual(0.75, led.child_cap())

    def test_run_cap_reached_blocks_admission(self):
        led = self.ledger(run_usd=0.5)
        led.reserve("a")
        led.settle("a", 0.5)
        self.assertTrue(led.exhausted())
        self.assertFalse(led.admits())

    def test_unknown_cost_is_charged_conservatively_not_zero(self):
        """비용을 모를 때 0 으로 접으면 상한이 종이 위에만 남는다."""
        led = self.ledger(run_usd=1.0, child_usd=0.6)
        led.reserve("a")
        entry = led.settle("a", None)
        self.assertTrue(entry["assumed"])
        self.assertEqual(0.6, entry["cost_usd"])
        self.assertEqual(0.6, led.spent_usd)
        self.assertEqual(1, led.unknown)

    def test_release_undoes_a_reservation_without_charging(self):
        led = self.ledger(run_usd=1.0)
        led.reserve("a")
        led.release("a")
        self.assertEqual(0.0, led.spent_usd)
        self.assertEqual(1.0, led.child_cap())

    def test_release_also_undoes_the_child_count_when_there_is_no_cap(self):
        """상한이 없으면 예약도 없다. 그래도 `children` 은 늘었으므로 되돌려야 한다 —
        안 그러면 뜨지도 못한 자식이 보고서에 영원히 1명으로 남는다."""
        led = self.ledger()
        self.assertIsNone(led.reserve("a"))
        led.release("a")
        self.assertEqual(0, led.children)

    def test_a_run_cap_alone_no_longer_collapses_concurrency_to_one(self):
        """실측(수정 전): `run_usd` 만 설정하면 첫 자식이 **잔액 전부**를 예약해
        available()==0 → exhausted() 가 되어 ceiling 4 에서도 동시 실행이 1 이었다.
        `child_usd` 가 없으면 `run_usd / ceiling` 을 기본 자식 상한으로 유도한다."""
        led = self.ledger(run_usd=10.0)
        led.ceiling = 4
        self.assertEqual(2.5, led.derived_child_usd())
        caps = [led.reserve("T%d" % i) for i in range(4)]
        self.assertEqual([2.5, 2.5, 2.5, 2.5], caps)
        self.assertEqual(0.0, led.available())
        self.assertTrue(all(c > 0 for c in caps), "상한 0(=무제한) 자식이 떴다")

    def test_an_explicit_child_cap_is_never_shrunk_by_the_derivation(self):
        led = self.ledger(run_usd=10.0, child_usd=1.0)
        led.ceiling = 4
        self.assertIsNone(led.derived_child_usd())
        self.assertEqual(1.0, led.child_cap())

    def test_assumed_cost_is_reported_separately_from_measured_spend(self):
        """보수 계상은 상한을 지키기 위해 필요하지만, 실측 소비와 뒤섞이면 '왜 상한에
        닿았는지' 가 사라진다 (실측: 타임아웃 자식 하나가 1.0/1.0 을 만들었다)."""
        led = self.ledger(run_usd=1.0, child_usd=0.5)
        led.reserve("a")
        led.settle("a", None, kind="timeout")
        self.assertEqual(0.5, led.assumed_usd)
        self.assertEqual(0.5, led.snapshot()["assumed_usd"])
        self.assertIn("보수 계상", led.message())

    def test_ledger_is_a_file_so_detached_runs_and_status_agree(self):
        root = self.project(git_init=False)
        led = budget.Ledger.load(root, "r_p", {"budget": {"run_usd": 2.0}})
        led.reserve("a")
        led.settle("a", 0.75)
        self.assertTrue(os.path.isfile(budget.ledger_path(root, "r_p")))
        again = budget.Ledger.load(root, "r_p", {"budget": {"run_usd": 2.0}})
        self.assertEqual(0.75, again.spent_usd)     # 재개가 소비를 이어받는다
        self.assertAlmostEqual(1.25, again.child_cap())
        self.assertEqual(0.75, budget.status(root, "r_p", {"budget": {"run_usd": 2.0}})
                         ["spent_usd"])

    def test_config_is_authoritative_for_caps_on_resume(self):
        root = self.project(git_init=False)
        budget.Ledger.load(root, "r_c", {"budget": {"run_usd": 1.0}}).settle("a", 0.9)
        raised = budget.Ledger.load(root, "r_c", {"budget": {"run_usd": 5.0}})
        self.assertEqual(5.0, raised.run_usd)
        self.assertTrue(raised.admits())            # 상한을 올리면 이어서 진행된다

    def test_line_segment_is_absent_until_there_is_something_to_show(self):
        self.assertIsNone(budget.line_segment({"configured": False, "spent_usd": 0.0}))
        self.assertEqual("usd 0.42/5.00",
                         budget.line_segment({"configured": True, "spent_usd": 0.42,
                                              "run_usd": 5.0}))
        self.assertEqual("usd 0.42/-",
                         budget.line_segment({"configured": True, "spent_usd": 0.42,
                                              "run_usd": None}))


# ── 스케줄러 통합 ───────────────────────────────────────────────────────────
class CostlyProc(ts.FakeProc):
    def __init__(self, key, cost, **kw):
        super().__init__(key, **kw)
        self.cost_usd = cost
        self.meta = {"budget_exhausted": False}


class CostlySpawn(ts.FakeSpawn):
    """자식마다 정해진 금액을 쓴 것처럼 회신한다. `claude` 는 여전히 뜨지 않는다."""

    def __init__(self, cost=0.4):
        super().__init__()
        self.cost = cost
        self.caps = {}

    def agent(self, **kwargs):
        self.calls.append(kwargs)
        tid = kwargs.get("tid") or kwargs.get("key")
        self.caps[tid] = kwargs.get("max_budget_usd")
        return CostlyProc(tid, self.cost)


class TestSchedulerBudget(SddTestCase):
    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git 이 없다")
        # ★ 진짜 git 레포다. `schedule.run` 은 boot 에서 pre-flight 를 거치고 pre-flight 는
        #   (일부러) 페이크가 아니라 실제 gitq 를 쓴다 — 러너 강제가 테스트용 스텁으로
        #   우회되면 이 검사는 아무것도 증명하지 못한다.
        self.root = self.project()
        self.saved = (schedule.spawn, schedule.pool, schedule.gitq)
        self.spawn = CostlySpawn()
        schedule.spawn = self.spawn
        schedule.pool = ts.FakePool(self.root)
        schedule.gitq = ts.FakeGit()
        schedule.gitq.observed = __import__("lib.gitq", fromlist=["gitq"]).ChangeSet(())

    def tearDown(self):
        schedule.spawn, schedule.pool, schedule.gitq = self.saved
        super().tearDown()

    def scheduler(self, tasks, caps, ceiling=1):
        st = ts.mkstate(tasks, integration_sha="a" * 40, base_sha="a" * 40)
        state.save(self.root, st, "test")
        cfg = dict(project.load_config(self.root), budget=caps)
        sch = schedule.Scheduler(self.root, FEATURE, config=cfg, run_id="r_bud", st=st)
        sch.ceiling = ceiling
        return sch

    def test_per_child_cap_rides_on_the_child_argv(self):
        sch = self.scheduler([ts.task("T001")], {"child_usd": 0.3, "run_usd": None})
        sch.loop()
        self.assertEqual(0.3, self.spawn.caps["T001"])

    def test_run_cap_stops_admission_and_writes_typed_residue(self):
        """자식마다 $0.4 를 쓰고 런 상한은 $0.9 다 — 4개 전부는 절대 뜰 수 없다."""
        sch = self.scheduler([ts.task("T00%d" % i, writes=["src/t%d/**" % i])
                              for i in range(1, 5)],
                             {"run_usd": 0.9, "child_usd": 0.4})
        sch.loop()
        self.assertTrue(sch.budget_stopped, "런 상한에 닿았는데 멈추지 않았다")
        self.assertLess(len(self.spawn.calls), 4, "상한을 넘겨서도 자식을 계속 띄웠다")
        self.assertTrue(state.pending(sch.st), "상한으로 멈췄는데 미실행 태스크가 없다")
        residues = [io.read_json(p) for p in sch.residue]
        entry = next(r for r in residues if r["exit_kind"] == budget.EXIT_KIND)
        self.assertTrue(entry["remaining_issues"], "미실행 태스크가 잔여 이슈로 남지 않았다")
        self.assertTrue(any(d["kind"] == budget.EXIT_KIND for d in sch.degradations),
                        "침묵 강등 — budget-exhausted 가 degradations 에 없다")

    def test_the_last_child_gets_the_remaining_balance_not_the_full_child_cap(self):
        """잔액이 자식 상한보다 적으면 **잔액**이 실린다. 그것이 총액을 묶는 유일한 수단이다."""
        sch = self.scheduler([ts.task("T00%d" % i, writes=["src/t%d/**" % i])
                              for i in range(1, 4)],
                             {"run_usd": 0.9, "child_usd": 0.4})
        sch.loop()
        caps = [self.spawn.caps[tid] for tid in ("T001", "T002", "T003")
                if tid in self.spawn.caps]
        self.assertEqual([0.4, 0.4], caps[:2])
        self.assertAlmostEqual(0.1, caps[2], places=6)
        self.assertTrue(all(c > 0 for c in caps), "상한 0(=무제한)인 자식이 떴다")

    def test_in_flight_children_are_harvested_not_killed(self):
        """상한 도달이 진행 중 자식을 죽이는 근거가 되면 죽은 위임이 성공으로 둔갑한다 (A14)."""
        sch = self.scheduler([ts.task("T001"), ts.task("T002", writes=["src/t002/**"])],
                             {"run_usd": 0.5, "child_usd": 0.5}, ceiling=2)
        sch.loop()
        for tid in [c.get("tid") for c in self.spawn.calls]:
            self.assertIn(tid, sch.succeeded + sch.failed,
                          "%s 가 회수되지 않았다 (원장에도 결과에도 없다)" % tid)

    def test_report_is_not_ok_when_the_run_stopped_on_budget(self):
        st = ts.mkstate([ts.task("T00%d" % i, writes=["src/t%d/**" % i]) for i in range(1, 4)],
                        integration_sha="a" * 40, base_sha="a" * 40)
        state.save(self.root, st, "test")
        cfg = dict(project.load_config(self.root),
                   budget={"run_usd": 0.5, "child_usd": 0.5},
                   verify={**project.load_config(self.root)["verify"], "final": "exit 0"})
        report = schedule.run(self.root, FEATURE, config=cfg, run_id="r_stop", st=st)
        self.assertFalse(report["ok"], "상한 때문에 태스크를 남기고도 성공이라 보고했다")
        self.assertTrue(report["budget_stopped"])
        self.assertEqual(0.5, report["budget"]["run_usd"])
        self.assertGreater(report["budget"]["spent_usd"], 0.0)

    def test_a_run_cap_alone_keeps_the_scheduler_parallel(self):
        """스케줄러 경로에서도 같은 것을 고정한다 — ceiling 3 이면 자식 3개가 함께 뜬다."""
        sch = self.scheduler([ts.task("T00%d" % i, writes=["src/t%d/**" % i])
                              for i in range(1, 4)],
                             {"run_usd": 9.0, "child_usd": None}, ceiling=3)
        sch.budget.ceiling = 3
        self.assertEqual(3, sch._admit())
        self.assertEqual([3.0, 3.0, 3.0], [sch.budget.reserved[t] for t in
                                           ("T001", "T002", "T003")])

    def test_budget_squeeze_on_concurrency_is_degraded_not_silent(self):
        sch = self.scheduler([ts.task("T00%d" % i, writes=["src/t%d/**" % i])
                              for i in range(1, 4)],
                             {"run_usd": 0.5, "child_usd": 0.5}, ceiling=3)
        sch._admit()
        self.assertIn("budget-concurrency", [d["kind"] for d in sch.degradations])

    def test_unknown_cost_is_degraded_not_swallowed(self):
        sch = self.scheduler([ts.task("T001")], {"run_usd": 1.0, "child_usd": 0.5})
        self.spawn.cost = None
        sch.loop()
        kinds = [d["kind"] for d in sch.degradations]
        self.assertIn("budget-unknown-cost", kinds)
        self.assertEqual(0.5, sch.budget.spent_usd)   # 예약분을 보수 계상


# ── 안전 바닥: auto + 상한 미설정이면 goal 무장을 거부한다 ──────────────────
class TestGoalSafetyFloor(SddTestCase):
    def run_cli(self, root, *argv, **env):
        environ = dict(os.environ)
        environ.pop("SDD_PROJECT_DIR", None)
        environ.setdefault("SDD_AUTONOMY", "assist")
        environ.update({k: v for k, v in env.items() if v is not None})
        return subprocess.run([sys.executable, CLI_PATH] + list(argv), cwd=root, env=environ,
                              capture_output=True, text=True, timeout=120)

    def _feature(self, root, name="001-a"):
        os.makedirs(os.path.join(root, ".sdd", "features", name), exist_ok=True)
        return name

    def _config(self, root, caps):
        cfg = project.default_config()
        cfg["budget"] = caps
        io.write_json(os.path.join(root, ".sdd", "config.json"), cfg)

    def test_auto_without_a_cap_refuses_to_arm(self):
        root = self.project()
        feat = self._feature(root)
        proc = self.run_cli(root, "goal", "--feature", feat, "true", SDD_AUTONOMY="auto")
        payload = json.loads(proc.stdout)
        self.assertEqual(1, proc.returncode, proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("budget.run_usd", payload["error"])
        self.assertFalse(os.path.exists(os.path.join(root, ".sdd", "run", "goal.json")),
                         "무장을 거부했는데 goal.json 이 생겼다")

    def test_auto_with_a_cap_arms(self):
        root = self.project()
        feat = self._feature(root)
        self._config(root, {"run_usd": 5.0, "child_usd": 0.5})
        proc = self.run_cli(root, "goal", "--feature", feat, "true", SDD_AUTONOMY="auto")
        payload = json.loads(proc.stdout)
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertTrue(payload["armed"])

    def test_a_zero_cap_is_not_a_cap(self):
        """`budget.run_usd: 0` 은 CLI 가 거부하는 값이다 — 설정된 것으로 세면 안 된다."""
        root = self.project()
        feat = self._feature(root)
        self._config(root, {"run_usd": 0, "child_usd": 0})
        proc = self.run_cli(root, "goal", "--feature", feat, "true", SDD_AUTONOMY="auto")
        self.assertEqual(1, proc.returncode, proc.stdout)
        self.assertIn("budget.run_usd", json.loads(proc.stdout)["error"])

    def test_assist_grade_does_not_require_a_cap(self):
        """상한 요구는 **무인 실행**의 바닥이다. assist 는 이미 다른 이유로 거부된다."""
        root = self.project()
        proc = self.run_cli(root, "goal", "--feature", self._feature(root), "true")
        self.assertIn("SDD_AUTONOMY", json.loads(proc.stdout)["error"])


# ── 노출 (status / statusline) ──────────────────────────────────────────────
class TestStatusExposure(TestGoalSafetyFloor):
    def test_status_reports_spend_and_cap(self):
        root = self.project()
        self._config(root, {"run_usd": 4.0, "child_usd": 0.25})
        led = budget.Ledger.load(root, "r_s", project.load_config(root))
        led.reserve("a")
        led.settle("a", 1.5)
        proc = self.run_cli(root, "status", "--run", "r_s")
        spend = json.loads(proc.stdout)["budget"]
        self.assertEqual(4.0, spend["run_usd"])
        self.assertEqual(0.25, spend["child_usd"])
        self.assertEqual(1.5, spend["spent_usd"])

    def test_status_line_carries_the_dollar_segment(self):
        root = self.project()
        self._config(root, {"run_usd": 4.0, "child_usd": None})
        led = budget.Ledger.load(root, "r_l", project.load_config(root))
        led.settle("a", 1.5)
        proc = self.run_cli(root, "status", "--line", "--run", "r_l")
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("usd 1.50/4.00", proc.stdout)
        with self.assertRaises(ValueError):
            json.loads(proc.stdout)          # 여전히 문서화된 유일한 비-JSON 출력이다

    def test_line_shape_is_unchanged_when_no_cap_is_configured(self):
        proc = self.run_cli(self.project(), "status", "--line")
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertNotIn("usd ", proc.stdout)
        self.assertEqual(6, len(proc.stdout.strip().split(" │ ")), proc.stdout)


if __name__ == "__main__":
    unittest.main()
