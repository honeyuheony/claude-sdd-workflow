"""G6 — 검증 2레이어(명령 실행 / AC 러너) + 순수 집계 테스트.

스냅샷 테스트는 **실제 임시 git 저장소**에서 돈다. 저지 호출만 fake 로 대체한다
(API 호출 0회). unittest 는 conftest 를 자동 로딩하지 않으므로 명시적으로 import 한다.
"""

from __future__ import annotations

import copy
import inspect
import json
import os
import shutil
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from conftest import SddTestCase, make_project  # noqa: E402

from lib import aggregate, project, runner, state, verify  # noqa: E402

HAS_GIT = shutil.which("git") is not None
FEATURE_ID = "007-demo"


def ac(ident, status="PASS", must_pass=True, klass="functional"):
    return {"id": ident, "status": status, "must_pass": must_pass, "class": klass}


# ════════════════════════════════════════════════════════════════════════════
# lib/aggregate.py — 순수 집계 (A10-M5/A11/A19)
#
# **저지 패널은 이 하네스에 없다.** 조화평균·임계·차원 점수·null/zero 단계와 findings
# 정책은 `cmd_verify` 가 언제나 `judges=[]` 를 넘기는 동안 한 번도 평가되지 않았고
# 그래서 걷어냈다. 그 테스트들도 함께 지웠다 — **도달하지 못하는 코드를 검사하는 테스트는
# 커버리지를 부풀릴 뿐 아무것도 막지 못한다.** 남은 것이 실제로 판정하는 전부다.
# ════════════════════════════════════════════════════════════════════════════
class TestAggregatePrecedence(unittest.TestCase):
    """전순서 3단계. 각 단계는 그 아래 단계를 **가린다**."""

    def test_clean_acs_pass_and_say_what_judged(self):
        out = aggregate.compute_verdict([ac("AC-01")])
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertEqual(out["step"], "ac-only")
        self.assertEqual(out["judge_layer"], "absent")
        self.assertIn("저지 패널 없이", out["reason"])

    def test_must_pass_failure_is_fail(self):
        """must-pass AC 방화벽 (A10-M5). 다른 AC 가 전부 통과해도 뒤집지 못한다."""
        out = aggregate.compute_verdict([ac("AC-01", "FAIL"), ac("AC-02", "PASS")])
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "must-pass-fail")
        self.assertEqual(out["must_pass_failures"], ["AC-01"])

    def test_must_pass_failure_outranks_inconclusive(self):
        """1번이 2번을 가린다 — 실패가 있으면 무결론으로 흐려지지 않는다."""
        out = aggregate.compute_verdict([ac("AC-01", "FAIL"), ac("AC-02", "INCONCLUSIVE")])
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "must-pass-fail")

    def test_optional_ac_failure_does_not_fail(self):
        out = aggregate.compute_verdict([ac("AC-01", "FAIL", must_pass=False),
                                         ac("AC-02", "PASS")])
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertEqual(out["must_pass_failures"], [])

    def test_must_pass_inconclusive_is_inconclusive_never_pass(self):
        out = aggregate.compute_verdict([ac("AC-01", "INCONCLUSIVE")])
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "must-pass-inconclusive")

    def test_unverified_must_pass_ac_is_inconclusive(self):
        """UNVERIFIED 는 '검사하지 않았다' 다 — 통과가 아니다 (A19)."""
        out = aggregate.compute_verdict([ac("AC-01", "UNVERIFIED")])
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["must_pass_unresolved"], ["AC-01"])

    def test_zero_acs_is_a_vacuous_comparison(self):
        # A11: 0 == 0 은 공허하다. AC 가 0건이면 통과가 아니다.
        out = aggregate.compute_verdict([])
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertIn("공허", out["reason"])

    def test_precedence_constant_matches_documented_order(self):
        """`docs/architecture.md` 가 이 상수를 전순서의 **정본**으로 지목한다."""
        self.assertEqual(aggregate.PRECEDENCE,
                         ("must-pass-fail", "must-pass-inconclusive", "ac-only"))


class TestNormalizeAcIsFailClosed(unittest.TestCase):
    """모르는 상태를 PASS 로 읽으면 판정이 조용히 느슨해진다."""

    def test_non_object_record_is_inconclusive_and_must_pass(self):
        out = aggregate.compute_verdict(["AC-01 통과함"])
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["acs"][0]["status"], aggregate.AC_INCONCLUSIVE)
        self.assertTrue(out["acs"][0]["must_pass"])

    def test_unknown_status_is_inconclusive_not_pass(self):
        out = aggregate.compute_verdict([{"id": "AC-01", "status": "아마도"}])
        self.assertEqual(out["acs"][0]["status"], aggregate.AC_INCONCLUSIVE)
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)

    def test_missing_status_defaults_to_unverified(self):
        out = aggregate.compute_verdict([{"id": "AC-01"}])
        self.assertEqual(out["acs"][0]["status"], aggregate.AC_UNVERIFIED)
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)

    def test_must_pass_defaults_to_true(self):
        """`must_pass` 를 안 적었다고 방화벽에서 빠지면 안 된다."""
        out = aggregate.compute_verdict([{"id": "AC-01", "status": "FAIL"}])
        self.assertEqual(out["verdict"], aggregate.FAIL)

    def test_lowercase_status_is_accepted(self):
        out = aggregate.compute_verdict([{"id": "AC-01", "status": "pass"}])
        self.assertEqual(out["verdict"], aggregate.PASS)


class TestAggregatePurity(unittest.TestCase):
    def test_inputs_are_not_mutated(self):
        acs = [ac("AC-01")]
        before = copy.deepcopy(acs)
        aggregate.compute_verdict(acs)
        self.assertEqual(before, acs)

    def test_module_imports_nothing_from_lib(self):
        source = inspect.getsource(aggregate)
        self.assertNotIn("from lib", source)
        self.assertNotIn("import lib", source)

    def test_gate_blocks_close_unless_pass(self):
        self.assertEqual(aggregate.gate_allows_close({"verdict": "PASS"})[0], True)
        self.assertEqual(aggregate.gate_allows_close({"verdict": "INCONCLUSIVE"})[0], False)
        self.assertEqual(aggregate.gate_allows_close({"verdict": "BYPASSED"})[0], False)
        self.assertEqual(aggregate.gate_allows_close(None)[0], False)

    def test_close_gate_refuses_the_vacuous_verdict(self):
        allowed, _ = aggregate.gate_allows_close(aggregate.compute_verdict([]))
        self.assertFalse(allowed)


# ════════════════════════════════════════════════════════════════════════════
# ════════════════════════════════════════════════════════════════════════════
@unittest.skipUnless(HAS_GIT, "git 없음")
class FakeProc:
    """spawn.Proc 의 최소 대역. 저지 호출은 API 를 때리지 않는다."""

    def __init__(self, key, result=None, failed=False, kind="ok", summary=""):
        self.key, self.result, self.failed = key, result, failed
        self.kind, self.summary = kind, summary


@unittest.skipUnless(HAS_GIT, "git 없음")
class TestVerifyLayers(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj")

    def test_timeout_is_not_evidence(self):
        res = verify.run("sleep 5", root=self.root, name="slow", timeout_s=0.3)
        self.assertEqual(res["exit"], verify.EXIT_TIMEOUT)
        self.assertFalse(res["ran"], "타임아웃은 측정이 아니다 — 증거로 세면 안 된다")
        self.assertTrue(res["degradations"])

    def test_batch_runs_every_item_even_after_a_failure(self):
        """`&&` 단축 평가 금지 — 앞 항목이 실패해도 뒤 항목이 전부 돈다."""
        items = [{"cmd": "printf one"}, {"cmd": "sh -c 'exit 3'"}, {"cmd": "printf three"}]
        out = verify.batch(items, root=self.root)
        self.assertEqual(len(out["results"]), 3)
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"], ["batch-01"])
        logs = [r["log_path"] for r in out["results"]]
        self.assertEqual(len(set(logs)), 3)               # 항목마다 별도 로그
        for path in logs:
            self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(out["results"][2]["exit"], 0)    # 실패 뒤 항목도 실제로 돌았다

    def test_batch_flags_shell_connectors_as_degradation(self):
        out = verify.batch(["printf a && printf b"], root=self.root)
        self.assertTrue(any("단축 평가" in d for d in out["degradations"]))

    def test_ac_without_verify_is_inconclusive_never_pass(self):
        out = verify.run_acs([{"id": "AC-01", "title": "t", "class": "functional"}],
                             root=self.root)
        entry = out["results"][0]
        self.assertEqual(entry["status"], aggregate.AC_INCONCLUSIVE)
        self.assertIn("verify 명령이 없다", entry["reason"])

    def test_vacuous_pass_is_inconclusive(self):
        """A11: exit 0 이어도 어서션 0건이면 PASS 가 아니다."""
        acs = [{"id": "AC-01", "title": "t", "class": "functional",
                "verify": "printf 'no tests ran'", "expect_exit": 0, "must_pass": True}]
        out = verify.run_acs(acs, root=self.root)
        self.assertEqual(out["results"][0]["status"], aggregate.AC_INCONCLUSIVE)
        self.assertIn("0건", out["results"][0]["reason"])
        self.assertTrue(out["gaps"])          # 그 class 에 반증 프로브가 0건

    def test_expect_exit_mismatch_is_fail(self):
        acs = [{"id": "AC-01", "title": "t", "class": "functional",
                "verify": "sh -c 'printf boom; exit 2'", "expect_exit": 0, "must_pass": True}]
        out = verify.run_acs(acs, root=self.root)
        self.assertEqual(out["results"][0]["status"], aggregate.AC_FAIL)
        self.assertEqual(out["results"][0]["exit"], 2)

    def test_nonzero_expect_exit_is_honored(self):
        acs = [{"id": "AC-01", "title": "t", "class": "negative",
                "verify": "sh -c 'printf denied; exit 1'", "expect_exit": 1, "must_pass": True}]
        out = verify.run_acs(acs, root=self.root)
        self.assertEqual(out["results"][0]["status"], aggregate.AC_PASS)
        self.assertEqual(out["gaps"], [])

    def test_only_ac_filter_skips_the_rest(self):
        acs = [{"id": "AC-01", "verify": "printf ok", "class": "functional"},
               {"id": "AC-02", "verify": "printf ok2", "class": "functional"}]
        out = verify.run_acs(acs, root=self.root, only=["AC-02"])
        self.assertEqual(out["results"][0]["status"], "SKIPPED")
        self.assertEqual(out["results"][1]["status"], aggregate.AC_PASS)

    def test_skipped_ac_never_becomes_evidence(self):
        """실측 회귀: `sdd verify --only-ac <ID>` 가 **언제나** 렌더 실패로 끝났다.

        `run_acs` 는 SKIPPED 엔트리에도 `cmd`(= AC 의 `verify:` 문자열)를 남기고 `exit` 은
        None 이다. `cmd_verify` 의 증거 필터가 `if r.get("cmd")` 였던 동안 그 엔트리가
        Evidence 로 들어갔고 `assert_evidence` 가 `exit` 부재로 거부했다 — 그리고 이 하네스에서
        **렌더 실패는 곧 판정 실패**(`report["ok"] = False`)다. 증거는 실행한 것만이다.
        """
        acs = [{"id": "AC-01", "verify": "printf ok", "class": "functional"},
               {"id": "AC-02", "verify": "printf ok2", "class": "functional"}]
        out = verify.run_acs(acs, root=self.root, only=["AC-01"])
        picked = [r for r in out["results"] if r.get("cmd") and r.get("exit") is not None]
        self.assertEqual(["AC-01"], [r["id"] for r in picked],
                         "실행되지 않은 AC 가 증거 후보에 남았다")
        verify.assert_evidence(runner._evidence(picked))   # 예외가 나면 그 자체가 회귀다

    def test_runner_for_matches_the_scheduler_injection_contract(self):
        """G5 의 `schedule.VERIFY_RUNNER` 는 (cmd, cwd=, test_lease=, feature=, fresh=,
        timeout_s=) 로 부르고 exit/tail 을 기대한다."""
        runner = verify.runner_for(self.root)
        params = inspect.signature(runner).parameters
        for name in ("cwd", "test_lease", "feature", "fresh", "timeout_s"):
            self.assertIn(name, params)
        out = runner("printf ok", cwd=self.root, feature="007", fresh=True)
        self.assertEqual(out["exit"], 0)
        self.assertIn("tail", out)

    def test_ac_results_feed_the_aggregator(self):
        acs = [{"id": "AC-01", "verify": "printf 'no tests ran'", "class": "functional",
                "must_pass": True}]
        layer2 = verify.run_acs(acs, root=self.root)
        out = aggregate.compute_verdict(layer2["results"])
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "must-pass-inconclusive")


@unittest.skipUnless(HAS_GIT, "git 없음")
class TestBatchLayerReachesTheVerdict(SddTestCase):
    """코드 리뷰에서 나온 critical: **배치 레이어가 판정에 도달하지 않았다.**

    `cmd_verify` 는 `ac_records = acs["results"] + [coverage if enabled]` 만 집계에 넣고
    `batch["ok"]`/`batch["failed"]` 는 아무도 소비하지 않았다. `batch["results"]` 는
    증거 렌더용 `results` 로만 흘렀다.

    결과: `config.verify.batch` 의 pytest·ruff·mypy 가 exit 1 이어도 AC 만 통과하면
    `verdict: PASS` → `report.ok: True` → `gate_allows_close` 통과 → `/sdd:close` 가
    **테스트가 깨진 채로 PR 을 연다.**

    바로 위 주석이 "판정은 AC 와 배치로만 이뤄졌다" 고 말하는데 코드가 그것을 배신했다.
    저지 레이어가 구조적으로 없는 이 하네스에서 배치는 판정의 **절반**이다.
    """

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj")

    def _state(self, ac_cmd="exit 0"):
        st = state.new_state(FEATURE_ID, "demo", "데모")
        st["phase"] = "implementing"
        st["acs"] = [{"id": "AC-01", "title": "통과하는 AC", "class": "functionality",
                      "must_pass": True, "verify": ac_cmd, "expect_exit": 0,
                      "status": "UNVERIFIED"}]
        state.save(self.root, st, "test")
        return st

    def _verify(self, batch_cmd):
        cfg = project.load_config(self.root)
        cfg.setdefault("verify", {})["batch"] = [{"cmd": batch_cmd, "test_lease": False}]
        cfg["verify"]["final"] = "exit 0"
        cfg.setdefault("verify", {}).setdefault("coverage", {})["enabled"] = False
        ctx = runner.Ctx(self.root, {"feature": FEATURE_ID}, [], [])
        ctx.cfg = cfg
        return runner.cmd_verify(ctx)

    def test_failing_batch_command_cannot_produce_pass(self):
        self._state()
        report = self._verify("exit 1")
        self.assertFalse(report["batch"]["ok"])
        self.assertNotEqual(report["verdict"]["verdict"], aggregate.PASS,
                            "배치가 exit 1 인데 PASS 가 났다 — 게이트가 장식이다")
        self.assertFalse(report["ok"])
        allowed, _ = aggregate.gate_allows_close(report["verdict"])
        self.assertFalse(allowed, "close 게이트가 깨진 배치를 통과시켰다")

    def test_failing_batch_is_named_in_the_verdict(self):
        """무엇이 실패했는지 판정에 남아야 한다 — 이름 없는 FAIL 은 고칠 수 없다."""
        self._state()
        report = self._verify("exit 1")
        ids = [a["id"] for a in report["verdict"]["acs"]]
        self.assertTrue(any(str(i).startswith("BATCH") for i in ids), ids)
        self.assertTrue(report["verdict"]["must_pass_failures"])

    def test_passing_batch_still_passes(self):
        """반대편 단언 — 통과하는 배치가 판정을 막지 않는다."""
        self._state()
        report = self._verify("exit 0")
        self.assertTrue(report["batch"]["ok"])
        self.assertEqual(report["verdict"]["verdict"], aggregate.PASS,
                         report["verdict"].get("reason"))
        self.assertTrue(report["ok"])


class TestCoverageGate(SddTestCase):
    """커버리지 게이트 — 기본 OFF, 미달은 must-pass FAIL, 파싱 실패는 INCONCLUSIVE (A19)."""

    #: pytest-cov `--cov-report=term` 요약의 실제 형태.
    TERM_REPORT = (r"Name             Stmts   Miss  Cover\n"
                   r"------------------------------------\n"
                   r"src/a.py            40      6    85%\n"
                   r"------------------------------------\n"
                   r"TOTAL               40      6    85%\n")

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj")

    def cfg(self, **over):
        base = {"enabled": True, "cmd": "printf '%s' \"%s\"" % ("%b", self.TERM_REPORT),
                "min": 80, "regex": verify.DEFAULT_COVERAGE_REGEX}
        base.update(over)
        return {"verify": {"coverage": base}}

    # ── 파서 ────────────────────────────────────────────────────────────────
    def test_parses_pytest_cov_total_line(self):
        percent, why = verify.parse_coverage(self.TERM_REPORT.replace(r"\n", "\n"))
        self.assertEqual(85.0, percent)
        self.assertEqual("", why)

    def test_parses_fractional_percent(self):
        percent, _ = verify.parse_coverage("TOTAL     100     3   96.5%")
        self.assertEqual(96.5, percent)

    def test_unparseable_output_is_a_reason_never_zero(self):
        percent, why = verify.parse_coverage("모든 테스트 통과")
        self.assertIsNone(percent)                 # 0.0 으로 접으면 무조건 FAIL 이 된다
        self.assertIn("찾지 못했다", why)

    def test_regex_is_overridable_from_config(self):
        percent, _ = verify.parse_coverage("lines......: 73.4% (11 of 15 lines)",
                                           r"lines\.+:\s*(\d+(?:\.\d+)?)%")
        self.assertEqual(73.4, percent)

    def test_broken_regex_is_reported_not_raised(self):
        percent, why = verify.parse_coverage("TOTAL 90%", "(unclosed")
        self.assertIsNone(percent)
        self.assertIn("컴파일할 수 없다", why)

    # ── 배치 통합 ───────────────────────────────────────────────────────────
    def test_disabled_by_default_and_runs_nothing(self):
        """도구가 없는 프로젝트에서 조용히 실패하면 안 된다 — 기본은 꺼짐이다."""
        out = verify.batch(["printf ok"], root=self.root)
        self.assertFalse(out["coverage"]["enabled"])
        self.assertEqual(verify.COVERAGE_SKIPPED, out["coverage"]["status"])
        self.assertTrue(out["ok"])
        self.assertEqual([], [r["name"] for r in out["results"]
                              if r["name"] == verify.COVERAGE_NAME])

    def test_above_threshold_passes(self):
        out = verify.batch([], root=self.root, config=self.cfg())
        self.assertEqual(aggregate.AC_PASS, out["coverage"]["status"])
        self.assertEqual(85.0, out["coverage"]["percent"])
        self.assertTrue(out["ok"])
        self.assertTrue(os.path.isfile(out["results"][0]["log_path"]))

    def test_below_threshold_is_a_must_pass_failure(self):
        out = verify.batch([], root=self.root, config=self.cfg(min=90))
        cov = out["coverage"]
        self.assertEqual(aggregate.AC_FAIL, cov["status"])
        self.assertTrue(cov["must_pass"])
        self.assertIn("85.00%", cov["reason"])
        self.assertFalse(out["ok"])
        self.assertIn(verify.COVERAGE_NAME, out["failed"])
        verdict = aggregate.compute_verdict([cov])
        self.assertEqual(aggregate.FAIL, verdict["verdict"])
        self.assertEqual("must-pass-fail", verdict["step"])
        self.assertEqual([verify.COVERAGE_AC_ID], verdict["must_pass_failures"])

    def test_unparseable_output_is_inconclusive_not_pass(self):
        """exit 0 이어도 퍼센트를 못 읽으면 통과가 아니다 (A19)."""
        out = verify.batch([], root=self.root, config=self.cfg(cmd="printf 'all good'"))
        cov = out["coverage"]
        self.assertEqual(aggregate.AC_INCONCLUSIVE, cov["status"])
        self.assertEqual(0, cov["exit"])
        self.assertFalse(out["ok"])
        self.assertTrue(any("커버리지 게이트" in d for d in out["degradations"]))
        verdict = aggregate.compute_verdict([cov])
        self.assertEqual(aggregate.INCONCLUSIVE, verdict["verdict"])
        self.assertEqual("must-pass-inconclusive", verdict["step"])

    def test_failing_command_is_a_failure_not_a_silent_skip(self):
        out = verify.batch([], root=self.root, config=self.cfg(cmd="sh -c 'printf boom; exit 2'"))
        self.assertEqual(aggregate.AC_FAIL, out["coverage"]["status"])
        self.assertIn("exit 2", out["coverage"]["reason"])
        self.assertIn(verify.COVERAGE_NAME, out["failed"])

    def test_timeout_is_inconclusive_not_fail(self):
        """타임아웃은 '측정하지 못함'이다 — 코드가 틀렸다는 주장이 아니다."""
        out = verify.batch([], root=self.root, config=self.cfg(cmd="sleep 5"), timeout_s=0.3)
        self.assertEqual(aggregate.AC_INCONCLUSIVE, out["coverage"]["status"])
        self.assertEqual(verify.EXIT_TIMEOUT, out["coverage"]["exit"])

    def test_enabled_without_cmd_is_inconclusive_with_degradation(self):
        out = verify.batch([], root=self.root, config=self.cfg(cmd="  "))
        self.assertEqual(aggregate.AC_INCONCLUSIVE, out["coverage"]["status"])
        self.assertTrue(out["coverage"]["degradations"])
        self.assertFalse(out["ok"])

    def test_non_numeric_min_is_inconclusive(self):
        out = verify.batch([], root=self.root, config=self.cfg(min="80%"))
        self.assertEqual(aggregate.AC_INCONCLUSIVE, out["coverage"]["status"])
        self.assertIn("숫자가 아니다", out["coverage"]["reason"])

    def test_coverage_runs_alongside_other_batch_items(self):
        out = verify.batch(["printf one", "printf two"], root=self.root, config=self.cfg())
        names = sorted(r["name"] for r in out["results"])
        self.assertEqual(["batch-00", "batch-01", verify.COVERAGE_NAME], names)
        self.assertEqual(3, len({r["log_path"] for r in out["results"]}))


class TestBaselineFromChildResults(SddTestCase):
    """Baseline-attribution 은 **자식 회신에서** 온다 — 그리고 출처를 밝힌다.

    실측 회귀: `cmd_verify` 가 `baseline={"base_sha": …}` 를 넘기는데 렌더는
    `resolved`/`persisting`/`regressions` 를 읽었다. 키가 어긋나 항상 `Regression (0)` 이
    나왔고, 커밋된 실런 산출물 6건이 전부 그 문자열을 담고 있다 — **측정하지 않은 것을
    사실 주장으로 렌더한 것이다.** 데이터는 그동안 디스크에 있었다: 자식은
    `prompts.TASK_RESULT` 가 `baseline_delta` 를 required 로 요구해 반드시 보고하고
    `schedule._ledger` 가 `result_ref` 가 가리키는 파일에 통째로 쓴다.
    """

    def child(self, tid, resolved=(), persisting=(), regressions=()):
        rel = os.path.join(".sdd", "run", "r1", "results", "%s.json" % tid)
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"tid": tid, "result": {"tid": tid, "status": "done",
                       "baseline_delta": {"resolved": list(resolved),
                                          "persisting": list(persisting),
                                          "regressions": list(regressions)}}}, handle)
        return {"tid": tid, "result_ref": rel}

    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)

    def test_child_reports_are_unioned_and_labeled_self_reported(self):
        tasks = [self.child("T001", resolved=["t::a"], persisting=["t::b"]),
                 self.child("T002", resolved=["t::a"], regressions=["t::c"])]
        out = verify.baseline_from_tasks(self.root, tasks)
        self.assertEqual(verify.BASELINE_SELF_REPORTED, out["source"])
        self.assertEqual(2, out["tasks"])
        self.assertEqual(["t::a"], out["resolved"])      # 두 태스크가 겹쳐 보고해도 한 번만
        self.assertEqual(["t::b"], out["persisting"])
        self.assertEqual(["t::c"], out["regressions"])

    def test_no_child_reply_never_claims_zero(self):
        """빌드를 안 돌렸으면 `0건` 이 아니라 '측정하지 않았다' 다."""
        self.assertEqual({"source": verify.BASELINE_NONE},
                         verify.baseline_from_tasks(self.root, [{"tid": "T001"}]))

    def test_missing_or_broken_result_file_is_not_counted_as_zero(self):
        for tasks in ([{"tid": "T1", "result_ref": ".sdd/run/r1/results/gone.json"}],
                      [{"tid": "T2", "result_ref": ""}], []):
            self.assertEqual(verify.BASELINE_NONE,
                             verify.baseline_from_tasks(self.root, tasks)["source"])

    def test_render_states_the_source_before_the_numbers(self):
        tasks = [self.child("T001", regressions=["t::c"])]
        text = verify.render_verdict(
            aggregate.compute_verdict([ac("AC-01")]), claim="c",
            evidence=[{"cmd": "x", "exit": 0, "path": "/p.log", "tail": "ok"}],
            baseline=verify.baseline_from_tasks(self.root, tasks))
        section = text.split("## Baseline-attribution")[1].split("## Gaps")[0]
        self.assertIn("자식이 스스로 보고한 값", section)
        self.assertLess(section.index("스스로 보고한"), section.index("Resolved"),
                        "출처가 숫자보다 먼저 와야 한다")
        self.assertIn("Regression (1): t::c", section)
        self.assertIn("조용한 수용은 금지", section)

    def test_render_omits_the_counts_when_nothing_was_measured(self):
        """`Resolved (0)` 은 '셌는데 0' 이라는 뜻이다. 세지 않았으면 그 줄을 내지 않는다."""
        text = verify.render_verdict(
            aggregate.compute_verdict([ac("AC-01")]), claim="c",
            evidence=[{"cmd": "x", "exit": 0, "path": "/p.log", "tail": "ok"}],
            baseline=verify.baseline_from_tasks(self.root, []))
        section = text.split("## Baseline-attribution")[1].split("## Gaps")[0]
        self.assertIn("측정하지 않았다", section)
        for label in ("Resolved (0)", "Persisting (0)", "Regression (0)"):
            self.assertNotIn(label, section)


class TestVerdictRender(unittest.TestCase):

    def verdict(self):
        return aggregate.compute_verdict([ac("AC-01")])

    def evidence(self):
        return [{"cmd": "uv run pytest -q", "exit": 0, "path": "/p/pytest.log",
                 "tail": "12 passed in 1.20s", "ran": True}]

    def test_five_sections_are_present_with_verbatim_tail(self):
        text = verify.render_verdict(self.verdict(), claim="AC-01 을 충족한다",
                                     evidence=self.evidence(),
                                     baseline={"resolved": ["E1"], "persisting": [],
                                               "regressions": []},
                                     gaps=[], residual=["미확인 위험"])
        for section in ("## Claim", "## Evidence", "## Baseline-attribution",
                        "## Gaps", "## Residual-risk"):
            self.assertIn(section, text)
        self.assertIn("12 passed in 1.20s", text)       # verbatim tail
        self.assertIn("exit 0", text)
        self.assertIn("/p/pytest.log", text)            # 경로 강제

    def test_summarized_evidence_is_a_schema_violation(self):
        for broken in ({"cmd": "x", "exit": 0, "path": "/p.log"},          # tail 없음
                       {"cmd": "x", "exit": 0, "tail": "ok"},              # 경로 없음
                       {"cmd": "x", "path": "/p.log", "tail": "ok"}):      # exit 없음
            with self.assertRaises(verify.EvidenceSchemaViolation):
                verify.render_verdict(self.verdict(), claim="c", evidence=[broken])

    def test_empty_evidence_is_a_schema_violation(self):
        with self.assertRaises(verify.EvidenceSchemaViolation):
            verify.render_verdict(self.verdict(), claim="c", evidence=[])

    def test_regression_section_prints_the_no_silent_acceptance_rule(self):
        text = verify.render_verdict(self.verdict(), claim="c", evidence=self.evidence(),
                                     baseline={"regressions": ["src/a.py:12"]})
        self.assertIn("src/a.py:12", text)
        self.assertIn("조용한 수용은 금지", text)

    def test_empty_gaps_is_rendered_as_a_strong_assertion(self):
        text = verify.render_verdict(self.verdict(), claim="c", evidence=self.evidence())
        self.assertIn("빈 Gaps 는 그 자체로 강한 주장", text)


if __name__ == "__main__":
    unittest.main()
