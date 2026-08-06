"""G6 — 검증 3레이어 / tree_key 스냅샷 / 순수 집계 테스트.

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

from lib import aggregate, snapshot, verify  # noqa: E402

HAS_GIT = shutil.which("git") is not None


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
        out = aggregate.compute_verdict([], [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "null-judge")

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
# lib/snapshot.py — tree_key (실제 git 저장소)
# ════════════════════════════════════════════════════════════════════════════
@unittest.skipUnless(HAS_GIT, "git 없음")
class TestTreeKey(SddTestCase):

    def repo(self, ignore_sdd: bool = False) -> str:
        """`.sdd/` 를 **추적 가능**하게 둔 저장소 — 제외 pathspec 을 실제로 시험한다."""
        root = make_project(self.tmpdir, "proj")
        if not ignore_sdd:
            self.write(root, ".gitignore", "")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "clear ignore")
        return root

    def write(self, root: str, rel: str, text: str) -> str:
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path) or root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_harness_paths_do_not_move_the_key(self):
        """B5 회귀: `.sdd/` 와 specs 하네스 경로만 바뀌면 tree_key 는 불변이다."""
        root = self.repo()
        base = snapshot.tree_key(root)
        self.assertFalse(snapshot.is_unbounded(base), base)
        self.write(root, ".sdd/features/007/state.json", json.dumps({"phase": "implementing"}))
        self.write(root, ".sdd/run/hook-events.jsonl", '{"type":"phase"}\n')
        self.write(root, "specs/007/verify/r_1.json", "{}")
        self.write(root, "specs/007/review/part-1.json", "{}")
        self.write(root, "specs/007/state-snapshot.json", "{}")
        self.assertEqual(snapshot.tree_key(root), base)

    def test_normal_file_moves_the_key(self):
        root = self.repo()
        base = snapshot.tree_key(root)
        self.write(root, "src/app.py", "x = 1\n")
        self.assertNotEqual(snapshot.tree_key(root), base)

    def test_consecutive_edits_to_an_already_dirty_file_change_the_key(self):
        """D-38: porcelain 은 두 편집에 바이트 동일하다. `git diff HEAD` 레그가 필수다."""
        root = self.repo()
        self.write(root, "f.txt", "one\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "add f")
        clean = snapshot.tree_key(root)
        self.write(root, "f.txt", "two\n")
        first = snapshot.tree_key(root)
        self.write(root, "f.txt", "three\n")   # 여전히 ' M f.txt' — porcelain 은 동일
        second = snapshot.tree_key(root)
        porcelain = subprocess.run(["git", "status", "--porcelain=v2", "-uall"], cwd=root,
                                   capture_output=True).stdout
        self.assertIn(b"f.txt", porcelain)
        self.assertNotEqual(clean, first)
        self.assertNotEqual(first, second)

    def test_untracked_directory_entry_forces_unbounded(self):
        """F-19: 중첩 저장소는 디렉토리 1건으로만 보고된다 → 열거 불가 → 캐시 히트 금지."""
        root = self.repo()
        nested = os.path.join(root, "nested")
        os.makedirs(nested)
        git(nested, "init", "-q")
        self.write(root, "nested/inner.txt", "x\n")
        key = snapshot.tree_key(root)
        self.assertTrue(snapshot.is_unbounded(key), key)

    def test_untracked_file_content_is_hashed(self):
        root = self.repo()
        self.write(root, "note.txt", "a\n")
        first = snapshot.tree_key(root)
        self.write(root, "note.txt", "b\n")     # porcelain 은 여전히 '? note.txt'
        self.assertNotEqual(snapshot.tree_key(root), first)

    def test_unbounded_key_is_never_recorded_nor_reused(self):
        root = self.repo()
        os.makedirs(os.path.join(root, "nested"))
        git(os.path.join(root, "nested"), "init", "-q")
        self.write(root, "nested/inner.txt", "x\n")
        path, why = snapshot.record(root, "uv run pytest -q", 0)
        self.assertIsNone(path)
        self.assertIn("UNBOUNDED", why)
        self.assertIsNone(snapshot.lookup(root, "uv run pytest -q"))

    def test_excl_version_changes_when_the_list_changes(self):
        original = snapshot.EXCL
        first = snapshot.excl_version()
        try:
            snapshot.EXCL = original + (":(exclude)tmp",)
            self.assertNotEqual(snapshot.excl_version(), first)
        finally:
            snapshot.EXCL = original
        self.assertEqual(snapshot.excl_version(), first)


@unittest.skipUnless(HAS_GIT, "git 없음")
class TestSnapshotRecords(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj")
        self.cmd = "uv run pytest -q"

    def test_record_then_lookup_hits_with_citation(self):
        path, why = snapshot.record(self.root, self.cmd, 0, tail="1 passed", log_path="/x.log")
        self.assertIsNotNone(path)
        self.assertEqual(why, "기록")
        rec, hit = snapshot.lookup_detail(self.root, self.cmd)
        self.assertIsNotNone(rec)
        self.assertEqual(hit, "재사용")
        cite = snapshot.citation(rec)
        for token in ("snapshot=", "tree_key=", "cmd=", "exit="):
            self.assertIn(token, cite)

    def test_lookup_requires_exact_command_bytes(self):
        snapshot.record(self.root, self.cmd, 0)
        self.assertIsNone(snapshot.lookup(self.root, self.cmd + " "))
        self.assertIsNone(snapshot.lookup(self.root, "uv  run pytest -q"))

    def test_ttl_and_key_must_both_hold(self):
        """신선도는 키 일치 **AND** age ≤ TTL 이다. grace 는 없다."""
        snapshot.record(self.root, self.cmd, 0)
        rec, why = snapshot.lookup_detail(self.root, self.cmd, ttl_s=10,
                                          now=time.time() + 3600)
        self.assertIsNone(rec)
        self.assertIn("TTL", why)
        self.assertIsNotNone(snapshot.lookup(self.root, self.cmd))   # 키는 그대로 맞는다

    def test_key_change_invalidates(self):
        snapshot.record(self.root, self.cmd, 0)
        with open(os.path.join(self.root, "new.py"), "w", encoding="utf-8") as handle:
            handle.write("x\n")
        self.assertIsNone(snapshot.lookup(self.root, self.cmd))

    def test_fresh_disables_consumption_only(self):
        snapshot.record(self.root, self.cmd, 0)
        self.assertIsNone(snapshot.lookup(self.root, self.cmd, fresh=True))
        os.environ["SDD_FRESH"] = "1"
        try:
            rec, why = snapshot.lookup_detail(self.root, self.cmd)
            self.assertIsNone(rec)
            self.assertIn("--fresh", why)
            path, _ = snapshot.record(self.root, self.cmd, 0)
            self.assertIsNotNone(path)     # 기록은 계속한다
        finally:
            os.environ.pop("SDD_FRESH", None)

    def test_excl_version_mismatch_invalidates_record(self):
        path, _ = snapshot.record(self.root, self.cmd, 0)
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        data["excl_version"] = "e1-deadbeef"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        rec, why = snapshot.lookup_detail(self.root, self.cmd)
        self.assertIsNone(rec)
        self.assertIn("제외 목록", why)

    def test_malformed_record_is_a_miss_not_a_crash(self):
        path, _ = snapshot.record(self.root, self.cmd, 0)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        rec, why = snapshot.lookup_detail(self.root, self.cmd)
        self.assertIsNone(rec)
        self.assertIn("파싱 실패", why)


class TestScopeDetection(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj")

    def test_scope_markers_are_detected(self):
        for cmd in ("uv run pytest -k auth", "uv run pytest --lf", "git diff --staged",
                    "uv run pytest tests/test_a.py::test_x", "uv run pytest --ff"):
            self.assertIsNotNone(snapshot.is_scoped(cmd), cmd)

    def test_path_argument_is_scope_reduction(self):
        self.assertIsNotNone(snapshot.is_scoped("uv run pytest tests/unit"))
        os.makedirs(os.path.join(self.root, "src"), exist_ok=True)
        self.assertIsNotNone(snapshot.is_scoped("uv run mypy src", root=self.root))

    def test_full_scope_commands_are_not_scoped(self):
        for cmd in ("uv run pytest -q", "uv run ruff check .", "make test"):
            self.assertIsNone(snapshot.is_scoped(cmd, root=self.root), cmd)

    @unittest.skipUnless(HAS_GIT, "git 없음")
    def test_scoped_runs_are_never_recorded(self):
        path, why = snapshot.record(self.root, "uv run pytest -k auth", 0)
        self.assertIsNone(path)
        self.assertIn("스코프 축소", why)
        self.assertFalse(os.path.isdir(snapshot.verify_dir(self.root))
                         and os.listdir(snapshot.verify_dir(self.root)))


# ════════════════════════════════════════════════════════════════════════════
# lib/verify.py — 3레이어
# ════════════════════════════════════════════════════════════════════════════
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

    def test_run_records_then_reuses_with_citation(self):
        cmd = "printf hello"
        first = verify.run(cmd, root=self.root, name="t1")
        self.assertFalse(first["reused"])
        self.assertEqual(first["exit"], 0)
        self.assertTrue(os.path.isfile(first["log_path"]))
        self.assertIsNotNone(first["recorded"])
        second = verify.run(cmd, root=self.root, name="t1")
        self.assertTrue(second["reused"])
        self.assertIn("tree_key=", second["citation"])

    def test_fresh_forbids_consumption_but_still_records(self):
        cmd = "printf hello"
        verify.run(cmd, root=self.root, name="t1")
        again = verify.run(cmd, root=self.root, name="t1", fresh=True)
        self.assertFalse(again["reused"])
        self.assertIn("--fresh", again["lookup"])
        self.assertIsNotNone(again["recorded"])

    def test_timeout_is_not_recorded_as_evidence(self):
        res = verify.run("sleep 5", root=self.root, name="slow", timeout_s=0.3)
        self.assertEqual(res["exit"], verify.EXIT_TIMEOUT)
        self.assertIsNone(res["recorded"])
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


class TestJudgePanel(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)
        self.diff = os.path.join(self.root, ".sdd", "run", "merged.diff")
        os.makedirs(os.path.dirname(self.diff), exist_ok=True)
        with open(self.diff, "w", encoding="utf-8") as handle:
            handle.write("diff --git a/x b/x\n")

    def test_context_isolation_is_enforced_by_capability_removal(self):
        """저지에게 작성자 서술을 넘길 **인자 자체가 없다** (A10/A12)."""
        params = set(inspect.signature(verify.judge_panel).parameters)
        for forbidden in ("narrative", "author", "implementer", "context", "transcript",
                          "rationale", "result"):
            self.assertNotIn(forbidden, params)

    def test_prompts_carry_only_paths_and_rubric(self):
        captured = {}

        def fake(specs, ceiling):
            captured["specs"] = specs
            return [FakeProc(s["key"], judge_result("d", 1.0)) for s in specs]

        verify.judge_panel(["correctness"], self.diff, root=self.root, spawn_fn=fake)
        prompt = captured["specs"][0]["prompt"]
        self.assertIn("merged.diff", prompt)
        self.assertNotIn(self.root, prompt)             # 절대경로 누출 금지
        self.assertIsNone(captured["specs"][0]["lease"])  # L0 — 리스 없음 = 쓰기 불가

    def test_child_failure_becomes_a_null_judge_not_an_approval(self):
        def fake(specs, ceiling):
            return [FakeProc(specs[0]["key"], None, failed=True, kind="timeout",
                             summary="타임아웃"),
                    FakeProc(specs[1]["key"], judge_result("d2", 1.0))]

        judges = verify.judge_panel(["d1", "d2"], self.diff, root=self.root, spawn_fn=fake)
        self.assertIsNone(judges[0]["score"])
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.INCONCLUSIVE)
        self.assertEqual(out["step"], "null-judge")

    def test_malformed_payload_becomes_a_null_judge(self):
        def fake(specs, ceiling):
            return [FakeProc(specs[0]["key"], "그냥 문자열")]

        judges = verify.judge_panel(["d1"], self.diff, root=self.root, spawn_fn=fake)
        self.assertIsNone(judges[0]["score"])
        self.assertIn("JUDGE_RESULT", judges[0]["error"])

    def test_results_are_matched_by_key_not_by_position(self):
        """spawn.parallel 은 **완료 순서**로 돌려준다. 위치로 짝지으면 점수가 뒤바뀐다."""
        def fake(specs, ceiling):
            procs = [FakeProc("judge-d1", judge_result("d1", 0.2)),
                     FakeProc("judge-d2", judge_result("d2", 1.0))]
            return list(reversed(procs))         # d2 가 먼저 끝났다

        judges = verify.judge_panel(["d1", "d2"], self.diff, root=self.root, spawn_fn=fake)
        self.assertEqual([j["dimension"] for j in judges], ["d1", "d2"])
        self.assertEqual([j["score"] for j in judges], [0.2, 1.0])

    def test_missing_child_result_is_a_null_judge(self):
        judges = verify.judge_panel(["d1"], self.diff, root=self.root,
                                    spawn_fn=lambda specs, ceiling: [])
        self.assertIsNone(judges[0]["score"])
        self.assertIn("회신되지 않았다", judges[0]["error"])

    def test_healthy_panel_aggregates_to_pass(self):
        def fake(specs, ceiling):
            return [FakeProc(s["key"], judge_result(s["key"][6:], 0.9)) for s in specs]

        judges = verify.judge_panel(["d1", "d2", "d3"], self.diff, root=self.root, spawn_fn=fake)
        out = aggregate.compute_verdict(judges, [ac("AC-01")], {})
        self.assertEqual(out["verdict"], aggregate.PASS)
        self.assertTrue(aggregate.is_binding(out))


class TestVerdictRender(unittest.TestCase):

    def verdict(self):
        return aggregate.compute_verdict([judge_result("d1", 0.9)], [ac("AC-01")], {})

    def evidence(self):
        return [{"cmd": "uv run pytest -q", "exit": 0, "path": "/p/pytest.log",
                 "tail": "12 passed in 1.20s", "reused": False, "citation": ""}]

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
        snapshot.record(root, cmd, 0, tail="예전 성공")     # 오염된 캐시
        out = verify.final_pass(cmd, root=root, base_sha=base, tasks=["T042"])
        self.assertFalse(out["reused"])                    # 자기 증거로 자기를 통과시킬 수 없다
        self.assertFalse(out["ok"])
        self.assertIsNotNone(out["attribution"])
        self.assertEqual(out["attribution"]["tid"], "T042")


if __name__ == "__main__":
    unittest.main()
