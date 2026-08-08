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
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from conftest import SddTestCase, git, make_project  # noqa: E402

from lib import aggregate, project, runner, state, verify  # noqa: E402

HAS_GIT = shutil.which("git") is not None
FEATURE_ID = "007-demo"


def judge_result(dim, score, findings=()):
    return {"dimension": dim, "score": score, "findings": list(findings)}


def ac(ident, status="PASS", must_pass=True, klass="functional"):
    return {"id": ident, "status": status, "must_pass": must_pass, "class": klass}


def finding(summary="문제", severity="critical", klass="blocking"):
    return {"summary": summary, "severity": severity, "confidence": 0.9, "class": klass,
            "file": None, "line": None}


# ════════════════════════════════════════════════════════════════════════════
# lib/aggregate.py — 순수 집계 (A7/A8/A9/A11/A19)
# ════════════════════════════════════════════════════════════════════════════
class TestAggregatePrecedence(unittest.TestCase):
    """전순서 6케이스. 각 단계는 그 아래 단계를 **가린다**."""

    def test_null_judge_is_inconclusive_not_a_weak_pass(self):
        # 3/4 는 약한 판정이 아니라 판정 없음이다. 평균 내면 안 된다.
        judges = [judge_result("d1", 1.0), judge_result("d2", 1.0), judge_result("d3", None)]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "null-judge")
        self.assertIsNone(out["score"])

    def test_no_judges_at_all_is_inconclusive(self):
        """레이어가 **있는데** 0건이면 판정 없음이다. 저지가 죽었다는 뜻이므로 PASS 가 아니다."""
        out = aggregate.compute_verdict([], [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "null-judge")
        self.assertEqual(out["judge_layer"], "present")


class TestAbsentJudgeLayer(unittest.TestCase):
    """저지 레이어의 **구조적 부재**는 '판정 없음' 과 다르다.

    실측 회귀: `a52bfee` 가 저지 팬아웃을 걷어냈는데 `runner.cmd_verify` 의 호출부가 남아
    없는 `verify.judge_panel` 을 불렀다(정상 경로에서 AttributeError). 호출부만 지우면
    이번에는 전순서 1번이 저지 0건을 INCONCLUSIVE 로 접고, INCONCLUSIVE 는 PASS 가 아니라
    `/sdd:close` 가 언제나 거부한다 — **하네스가 어떤 feature 도 끝낼 수 없게 된다.**
    그래서 부재를 명시하고(`judges_expected: False`) AC 와 배치로만 판정한다.
    """

    def test_absent_layer_passes_on_clean_acs(self):
        out = aggregate.compute_verdict([], [ac("AC-01")], {"judges_expected": False})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertEqual(out["step"], "ac-only")
        self.assertEqual(out["judge_layer"], "absent")
        self.assertIn("저지 패널 없이", out["reason"])

    def test_absent_layer_keeps_the_must_pass_firewall(self):
        """저지가 없다고 AC 방화벽까지 사라지면 안 된다."""
        out = aggregate.compute_verdict(
            [], [ac("AC-01", status=aggregate.AC_FAIL)], {"judges_expected": False})
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "must-pass-fail")

    def test_absent_layer_keeps_the_vacuity_guard(self):
        """AC 0건은 여전히 공허하다 — 저지 부재가 그것을 통과로 만들지 않는다."""
        out = aggregate.compute_verdict([], [], {"judges_expected": False})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "must-pass-inconclusive")

    def test_absent_layer_keeps_unresolved_inconclusive(self):
        out = aggregate.compute_verdict(
            [], [ac("AC-01", status=aggregate.AC_UNVERIFIED)], {"judges_expected": False})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)

    def test_close_gate_still_refuses_inconclusive(self):
        allowed, _ = aggregate.gate_allows_close(
            aggregate.compute_verdict([], [], {"judges_expected": False}))
        self.assertFalse(allowed)

    def test_missing_required_dimension_is_inconclusive(self):
        out = aggregate.compute_verdict([judge_result("d1", 1.0)], [ac("AC-01")],
                                        {"required_dimensions": ["d1", "d2"]})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertIn("d2", out["reason"])

    def test_zero_score_is_fail_and_outranks_must_pass(self):
        judges = [judge_result("d1", 0.0), judge_result("d2", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01", "FAIL")], {})
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "zero-score")

    def test_must_pass_failure_is_fail_regardless_of_score(self):
        judges = [judge_result("d1", 1.0), judge_result("d2", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01", "FAIL"), ac("AC-02", "PASS")], {})
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "must-pass-fail")
        self.assertEqual(out["must_pass_failures"], ["AC-01"])

    def test_optional_ac_failure_does_not_fail(self):
        judges = [judge_result("d1", 1.0), judge_result("d2", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01", "FAIL", must_pass=False),
                                                 ac("AC-02", "PASS")], {})
        self.assertEqual(out["verdict"], aggregate.PASS)

    def test_critical_blocking_finding_is_fail(self):
        judges = [judge_result("d1", 1.0, [finding()]), judge_result("d2", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertEqual(out["step"], "critical-finding")

    def test_must_pass_inconclusive_is_inconclusive_never_pass(self):
        judges = [judge_result("d1", 1.0), judge_result("d2", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01", "INCONCLUSIVE")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "must-pass-inconclusive")

    def test_unverified_must_pass_ac_is_inconclusive(self):
        judges = [judge_result("d1", 1.0)]
        out = aggregate.compute_verdict(judges, [ac("AC-01", "UNVERIFIED")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)

    def test_zero_acs_is_a_vacuous_comparison(self):
        # A11: 0 == 0 은 공허하다. AC 가 0건이면 통과가 아니다.
        out = aggregate.compute_verdict([judge_result("d1", 1.0)], [], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertIn("공허", out["reason"])

    def test_precedence_constant_matches_documented_order(self):
        self.assertEqual(aggregate.PRECEDENCE,
                         ("null-judge", "zero-score", "must-pass-fail", "critical-finding",
                          "must-pass-inconclusive", "harmonic-mean"))


class TestHarmonicMean(unittest.TestCase):
    def test_exact_threshold_boundary_passes(self):
        # 1.0, 1.0, 0.5 → 3/(1+1+2) = 0.75 == 임계. `>=` 이므로 PASS.
        judges = [judge_result("d1", 1.0), judge_result("d2", 1.0), judge_result("d3", 0.5)]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {"threshold": 0.75})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertAlmostEqual(out["score"], 0.75, places=6)

    def test_just_below_threshold_fails_where_arithmetic_would_pass(self):
        scores = [1.0, 1.0, 0.49]
        judges = [judge_result("d%d" % i, s) for i, s in enumerate(scores)]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {"threshold": 0.75})
        self.assertEqual(out["verdict"], aggregate.FAIL)
        self.assertLess(out["score"], 0.75)
        self.assertGreater(sum(scores) / len(scores), 0.75)  # 산술평균이면 통과했을 것

    def test_custom_threshold_is_honored(self):
        judges = [judge_result("d1", 0.6), judge_result("d2", 0.6)]
        self.assertEqual(aggregate.compute_verdict(judges, [ac("AC-01")],
                                                   {"threshold": 0.5})["verdict"],
                         aggregate.PASS)

    def test_harmonic_mean_helper_rejects_nonpositive(self):
        self.assertIsNone(aggregate.harmonic_mean([1.0, 0.0]))
        self.assertIsNone(aggregate.harmonic_mean([]))


class TestFindingsPolicy(unittest.TestCase):
    """A9: find-wide / filter-narrow."""

    def test_all_optional_findings_never_flip_pass_to_fail(self):
        judges = [judge_result("d1", 1.0, [finding("취향", "critical", "optional"),
                                           finding("추측", "major", "optional")]),
                  judge_result("d2", 1.0, [finding("스타일", "minor", "optional")])]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertEqual(out["critical_findings"], [])
        self.assertEqual(len(out["optional_findings"]), 3)

    def test_unknown_class_is_treated_as_blocking(self):
        buckets = aggregate.filter_findings([{"summary": "x", "severity": "minor"}])
        self.assertEqual(buckets["blocking"][0]["class"], aggregate.BLOCKING)

    def test_unknown_severity_is_treated_as_critical(self):
        buckets = aggregate.filter_findings([{"summary": "x", "class": "blocking"}])
        self.assertEqual(buckets["blocking"][0]["severity"], aggregate.CRITICAL)
        self.assertTrue(buckets["blocking"][0]["malformed"])

    def test_non_object_finding_is_not_silently_dropped(self):
        buckets = aggregate.filter_findings(["문자열 지적"])
        self.assertEqual(len(buckets["critical"]), 1)

    def test_normalization_is_idempotent(self):
        once = aggregate.normalize_findings([{"summary": "x"}])
        twice = aggregate.normalize_findings(once)
        self.assertEqual(once, twice)


class TestIsBinding(unittest.TestCase):
    """A8: 조건을 방어적으로 재검사한다 — 망가진 payload 가 우회하지 못한다."""

    def test_clean_pass_is_binding(self):
        out = aggregate.compute_verdict([judge_result("d1", 0.9), judge_result("d2", 0.9)],
                                        [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertTrue(aggregate.is_binding(out))

    def test_forged_pass_with_zero_score_is_not_binding(self):
        forged = {"verdict": "PASS", "judges": [{"dimension": "d1", "score": 0.0,
                                                 "findings": []}], "acs": []}
        self.assertFalse(aggregate.is_binding(forged))

    def test_forged_pass_with_failing_must_pass_ac_is_not_binding(self):
        forged = {"verdict": "PASS", "judges": [{"dimension": "d1", "score": 1.0,
                                                 "findings": []}],
                  "acs": [{"id": "AC-01", "status": "FAIL", "must_pass": True}]}
        self.assertFalse(aggregate.is_binding(forged))

    def test_forged_pass_with_critical_finding_is_not_binding(self):
        forged = {"verdict": "PASS",
                  "judges": [{"dimension": "d1", "score": 1.0, "findings": [finding()]}],
                  "acs": []}
        self.assertFalse(aggregate.is_binding(forged))

    def test_conflicting_severity_on_same_dimension_is_not_binding(self):
        judges = [judge_result("d1", 0.9, [finding("a", "major", "optional")]),
                  judge_result("d1", 0.9, [])]
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertEqual(out["conflicts"], ["d1"])
        self.assertFalse(aggregate.is_binding(out))

    def test_non_pass_is_never_binding(self):
        self.assertFalse(aggregate.is_binding({"verdict": "INCONCLUSIVE"}))
        self.assertFalse(aggregate.is_binding(None))


class TestAggregatePurity(unittest.TestCase):
    def test_inputs_are_not_mutated(self):
        judges = [judge_result("d1", 1.0, [finding()])]
        acs = [ac("AC-01")]
        before = copy.deepcopy((judges, acs))
        aggregate.compute_verdict(judges, acs, {"threshold": 0.8})
        self.assertEqual(before, (judges, acs))

    def test_module_imports_nothing_from_lib(self):
        source = inspect.getsource(aggregate)
        self.assertNotIn("from lib", source)
        self.assertNotIn("import lib", source)

    def test_gate_blocks_close_unless_pass(self):
        self.assertEqual(aggregate.gate_allows_close({"verdict": "PASS"})[0], True)
        self.assertEqual(aggregate.gate_allows_close({"verdict": "INCONCLUSIVE"})[0], False)
        self.assertEqual(aggregate.gate_allows_close({"verdict": "BYPASSED"})[0], False)
        self.assertEqual(aggregate.gate_allows_close(None)[0], False)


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
        out = aggregate.compute_verdict([judge_result("d1", 1.0)], layer2["results"], {})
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
        verdict = aggregate.compute_verdict([judge_result("d1", 1.0)], [cov], {})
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
        verdict = aggregate.compute_verdict([judge_result("d1", 1.0)], [cov], {})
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


class TestVerdictRender(unittest.TestCase):

    def verdict(self):
        return aggregate.compute_verdict([judge_result("d1", 0.9)], [ac("AC-01")], {})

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


@unittest.skipUnless(HAS_GIT, "git 없음")
class TestFinalPassAttribution(SddTestCase):
    """D-32: 최종 패스 실패는 반드시 누군가에게 귀속된다."""

    def build(self):
        root = make_project(self.tmpdir, "proj")
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                              capture_output=True, text=True).stdout.strip()
        for name, message in (("a.txt", "T001: safe change"), ("bad.txt", "T042: break it"),
                              ("c.txt", "T003: later change")):
            with open(os.path.join(root, name), "w", encoding="utf-8") as handle:
                handle.write("x\n")
            git(root, "add", "-A")
            git(root, "commit", "-qm", message)
        return root, base

    def test_bisect_attributes_the_breaking_task(self):
        root, base = self.build()
        out = verify.attribute_failure(root, base, "test ! -f bad.txt",
                                       tasks=["T001", "T042", "T003"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["tid"], "T042")

    def test_unattributed_failure_lists_candidates(self):
        root, base = self.build()
        out = verify.attribute_failure(root, "", "test ! -f bad.txt", tasks=["T001", "T042"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["candidates"], ["T001", "T042"])

    def test_final_pass_is_always_fresh_and_attributes_on_failure(self):
        root, base = self.build()
        cmd = "test ! -f bad.txt"
        out = verify.final_pass(cmd, root=root, base_sha=base, tasks=["T042"])
        self.assertFalse(out["ok"])
        self.assertIsNotNone(out["attribution"])
        self.assertEqual(out["attribution"]["tid"], "T042")


if __name__ == "__main__":
    unittest.main()
