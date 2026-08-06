"""lib/preflight.py — `sdd build` 다중 세션 pre-flight (SAFETY).

fetch/behind 는 **로컬 bare 원격을 실제로 만들어 실측**한다. git 을 페이크로 두면 이 검사가
증명하는 것은 우리가 짠 스텁의 동작뿐이고, 정작 알고 싶은 것(원격보다 뒤졌을 때 git 이
무엇을 보고하는가)은 하나도 확인되지 않는다.
"""

from __future__ import annotations

import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import conftest  # noqa: E402
import test_schedule as ts  # noqa: E402
from conftest import SddTestCase, git  # noqa: E402

from lib import io, leases, preflight, project, schedule, state  # noqa: E402

FEATURE = ts.FEATURE


def find(result, ident):
    return next(c for c in result["checks"] if c["id"] == ident)


class PreflightBase(SddTestCase):
    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git 이 없다")
        self.root = self.project()

    def with_remote(self, *, track: bool = True) -> str:
        """로컬 bare 원격을 만들고 현재 브랜치를 push + upstream 설정한다."""
        bare = os.path.join(self.tmpdir, "origin.git")
        conftest.subprocess.run(["git", "init", "-q", "--bare", bare],
                                capture_output=True, text=True)
        git(self.root, "remote", "add", "origin", bare)
        branch = (git(self.root, "symbolic-ref", "--short", "HEAD").stdout or "main").strip()
        git(self.root, "push", "-q", *(["-u"] if track else []), "origin", branch)
        return bare

    def advance_remote(self, bare: str) -> None:
        """원격에만 커밋을 하나 더 얹는다 → 우리가 behind 가 된다."""
        clone = os.path.join(self.tmpdir, "other")
        conftest.subprocess.run(["git", "clone", "-q", bare, clone],
                                capture_output=True, text=True)
        git(clone, "config", "user.email", "sdd@example.com")
        git(clone, "config", "user.name", "sdd")
        with open(os.path.join(clone, "REMOTE.md"), "w", encoding="utf-8") as handle:
            handle.write("남의 세션이 올린 커밋\n")
        git(clone, "add", "-A")
        git(clone, "commit", "-qm", "remote work")
        git(clone, "push", "-q", "origin", "HEAD")


# ── 워킹트리 ────────────────────────────────────────────────────────────────
class TestWorktree(PreflightBase):
    def test_clean_tree_passes(self):
        self.assertTrue(preflight.run(self.root)["ok"])

    def test_dirty_tracked_file_blocks(self):
        with open(os.path.join(self.root, ".gitignore"), "a", encoding="utf-8") as handle:
            handle.write("# 추적 파일을 더럽힌다\n")
        result = preflight.run(self.root)
        self.assertFalse(result["ok"])
        check = find(result, "worktree-dirty")
        self.assertEqual("block", check["level"])
        self.assertIn("clean", check["message"])
        self.assertIn(".gitignore", " ".join(check["detail"]["paths"]))

    def test_unknown_tree_state_blocks_rather_than_passing(self):
        """git 이 없는 디렉토리 = '깨끗한지 모른다'. 모르면 통과가 아니다 (fail-closed)."""
        plain = os.path.join(self.tmpdir, "not-a-repo")
        os.makedirs(plain, exist_ok=True)
        result = preflight.run(plain)
        self.assertFalse(result["ok"])
        self.assertEqual("block", find(result, "worktree-dirty")["level"])


# ── fetch / behind (로컬 bare 원격으로 실측) ────────────────────────────────
class TestRemote(PreflightBase):
    def test_no_remote_is_skipped_not_degraded(self):
        """원격이 없는 레포는 강등된 것이 아니다 — 매 빌드마다 가짜 강등을 내면 신호가 죽는다."""
        result = preflight.run(self.root)
        self.assertEqual("skip", find(result, "fetch")["level"])
        self.assertEqual("skip", find(result, "behind")["level"])
        self.assertEqual([], result["degradations"])

    def test_up_to_date_branch_passes_and_fetch_really_runs(self):
        self.with_remote()
        result = preflight.run(self.root)
        self.assertTrue(result["ok"], result["blocking"])
        self.assertEqual("ok", find(result, "fetch")["level"])
        self.assertEqual("ok", find(result, "behind")["level"])
        self.assertEqual(0, find(result, "behind")["detail"]["behind"])

    def test_behind_the_remote_blocks_and_says_what_to_do(self):
        bare = self.with_remote()
        self.advance_remote(bare)
        result = preflight.run(self.root)
        self.assertFalse(result["ok"])
        check = find(result, "behind")
        self.assertEqual("block", check["level"])
        self.assertEqual(1, check["detail"]["behind"])
        self.assertIn("git pull --rebase", check["message"])

    def test_fetch_is_what_discovers_behind(self):
        """fetch 를 끄면 같은 상황에서 behind 를 놓친다 — fetch 가 장식이 아님을 고정한다."""
        bare = self.with_remote()
        self.advance_remote(bare)
        stale = preflight.run(self.root, fetch=False)
        self.assertTrue(stale["ok"], "원격 참조가 낡았는데 behind 를 알아냈다면 이 테스트가 거짓이다")
        self.assertEqual("degrade", find(stale, "fetch")["level"])
        self.assertFalse(preflight.run(self.root, fetch=True)["ok"])

    def test_ahead_only_is_not_behind(self):
        self.with_remote()
        with open(os.path.join(self.root, "LOCAL.md"), "w", encoding="utf-8") as handle:
            handle.write("내 커밋\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "local work")
        result = preflight.run(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(1, find(result, "behind")["detail"]["ahead"])

    def test_unreachable_remote_degrades_instead_of_blocking(self):
        """네트워크 실패는 강등이지 중단이 아니다 — 오프라인이 빌드를 막으면 안 된다."""
        git(self.root, "remote", "add", "origin",
            os.path.join(self.tmpdir, "does-not-exist.git"))
        result = preflight.run(self.root, config={"preflight": {"fetch_timeout_s": 10}})
        self.assertTrue(result["ok"], result["blocking"])
        self.assertEqual("degrade", find(result, "fetch")["level"])
        self.assertIn("preflight:fetch", [d["kind"] for d in result["degradations"]])

    def test_missing_upstream_degrades(self):
        self.with_remote(track=False)
        result = preflight.run(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual("degrade", find(result, "behind")["level"])
        self.assertIn("upstream", find(result, "behind")["message"])


# ── 외래 리스 ───────────────────────────────────────────────────────────────
class TestForeignLeases(PreflightBase):
    def test_own_run_lease_is_not_foreign(self):
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_mine")
        self.assertTrue(preflight.run(self.root, run_id="r_mine")["ok"])
        self.assertEqual([], leases.foreign(self.root, "r_mine"))

    def test_another_runs_active_lease_blocks(self):
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_other")
        result = preflight.run(self.root, run_id="r_mine")
        self.assertFalse(result["ok"])
        check = find(result, "foreign-lease")
        self.assertIn("sdd abort", check["message"])
        self.assertEqual("r_other", check["detail"]["leases"][0]["run_id"])

    def test_expired_foreign_lease_is_not_a_conflict(self):
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_other",
                            expires_at="2000-01-01T00:00:00Z")
        self.assertTrue(preflight.run(self.root, run_id="r_mine")["ok"])

    def test_a_twin_runner_with_the_same_run_id_is_blocked(self):
        """`SDD_RUN_ID` 를 손으로 고정한 두 러너는 run_id 비교만으로는 서로를 못 본다 —
        그러면 서로의 `running` 태스크를 회수해 살아 있는 자식의 작업이 사라진다.
        소유의 근거는 run_id 가 아니라 **보유 프로세스의 생존**이다."""
        child = conftest.subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
        self.addCleanup(child.kill)
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_mine",
                            pid=child.pid)
        result = preflight.run(self.root, run_id="r_mine")
        self.assertFalse(result["ok"])
        self.assertIn("run_id", find(result, "foreign-lease")["message"])

    def test_my_own_pid_is_not_a_twin(self):
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_mine",
                            pid=os.getpid())
        self.assertTrue(preflight.run(self.root, run_id="r_mine")["ok"])

    def test_a_dead_pid_of_my_run_id_is_not_a_twin(self):
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_mine",
                            pid=conftest.dead_pid())
        self.assertTrue(preflight.run(self.root, run_id="r_mine")["ok"])

    def test_unreadable_lease_counts_as_foreign(self):
        """'내 것인지 모른다' 는 '내 것' 이 아니다 (fail-closed)."""
        path = os.path.join(self.root, ".sdd", "leases", "%s__T009.json" % FEATURE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ 깨진 JSON")
        result = preflight.run(self.root, run_id="r_mine")
        self.assertFalse(result["ok"])
        self.assertTrue(find(result, "foreign-lease")["detail"]["leases"][0]["malformed"])


# ── --force ─────────────────────────────────────────────────────────────────
class TestForce(PreflightBase):
    def _dirty(self):
        with open(os.path.join(self.root, ".gitignore"), "a", encoding="utf-8") as handle:
            handle.write("# dirty\n")

    def test_force_downgrades_blocking_to_degradation(self):
        self._dirty()
        result = preflight.run(self.root, force=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["forced"])
        self.assertTrue(result["blocking"], "우회했다고 사유가 사라지면 안 된다")
        forced = [d for d in result["degradations"] if d["kind"] == preflight.FORCED_KIND]
        self.assertEqual(1, len(forced))
        self.assertIn("--force", forced[0]["message"])

    def test_force_without_findings_is_not_marked_forced(self):
        self.assertFalse(preflight.run(self.root, force=True)["forced"])

    def test_every_blocking_finding_is_reported_at_once(self):
        """하나씩 실패시키며 사용자를 왕복시키지 않는다."""
        self._dirty()
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"], run_id="r_other")
        result = preflight.run(self.root, run_id="r_mine")
        self.assertEqual({"worktree-dirty", "foreign-lease"},
                         {c["id"] for c in result["blocking"]})
        text = preflight.summary(result)
        self.assertIn("worktree-dirty", text)
        self.assertIn("foreign-lease", text)
        self.assertIn("--force", text)


# ── 러너 강제 (산문이 아니다) ───────────────────────────────────────────────
class TestRunnerEnforcement(SddTestCase):
    """★ 이 절이 요점이다. 검사는 build.md 가 아니라 `Scheduler.boot()` 안에서 돈다."""

    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git 이 없다")
        self.root = self.project()
        self.saved = (schedule.spawn, schedule.pool)
        schedule.spawn = ts.FakeSpawn()
        schedule.pool = ts.FakePool(self.root)

    def tearDown(self):
        schedule.spawn, schedule.pool = self.saved
        super().tearDown()

    def _run(self, **kw):
        st = ts.mkstate([ts.task("T001")], integration_sha="a" * 40, base_sha="a" * 40)
        state.save(self.root, st, "test")
        return schedule.run(self.root, FEATURE, config=project.load_config(self.root),
                            run_id="r_pf", st=st, **kw)

    def test_foreign_lease_stops_the_build_without_touching_the_command_prose(self):
        conftest.make_lease(self.root, FEATURE, "T009", ["src/**"], run_id="r_someone_else")
        report = self._run()
        self.assertFalse(report["ok"])
        self.assertIn("sdd abort", report["error"])
        self.assertEqual(0, len(schedule.spawn.calls), "중단했는데 자식이 떴다")
        self.assertIsNone(project.armed(self.root), "중단했는데 가드가 무장된 채 남았다")

    def test_force_records_the_bypass_in_degradations_and_residue(self):
        conftest.make_lease(self.root, FEATURE, "T009", ["src/**"], run_id="r_someone_else")
        report = self._run(force=True)
        kinds = [d["kind"] for d in report["degradations"]]
        self.assertIn(preflight.FORCED_KIND, kinds, "우회가 degradations 에 없다")
        residues = [io.read_json(os.path.join(self.root, p)) for p in report["residue"]]
        forced = [r for r in residues if r["exit_kind"] == preflight.FORCED_KIND]
        self.assertEqual(1, len(forced), "우회가 typed residue 로 남지 않았다")
        self.assertIn("foreign-lease", forced[0]["remaining_issues"][0]["summary"])

    def test_preflight_result_is_carried_in_the_report(self):
        report = self._run()
        self.assertTrue(report["preflight"]["ok"])
        self.assertEqual({"worktree-dirty", "fetch", "behind", "foreign-lease"},
                         {c["id"] for c in report["preflight"]["checks"]})


# ── residue 파일명 충돌 (이 그룹이 잡은 기존 버그) ──────────────────────────
class TestResidueIsNeverOverwritten(SddTestCase):
    """`--force` 흔적이 사라지는 것을 쫓다 나온 회귀.

    typed residue 파일명은 `<run_id>-<초단위 타임스탬프>.json` 이라 한 초 안에 두 건이
    생기면 뒤엣것이 앞엣것을 **조용히 덮어썼다**. 한 런에서 residue 가 3건 나는 것은
    드문 일이 아니다(우회 흔적 → 태스크 실패 → 교착). 종료 사유가 사라지면 residue 를
    쓰는 의미 자체가 없다.
    """

    def test_same_second_residues_all_survive(self):
        root = self.project(git_init=False)
        kinds = ["preflight-forced", "verify_fail", "deadlock"]
        paths = [schedule.write_residue(root, FEATURE, "r_x", kind) for kind in kinds]
        self.assertEqual(3, len(set(paths)), "같은 초의 residue 가 같은 경로에 겹쳤다")
        self.assertEqual(kinds, [io.read_json(p)["exit_kind"] for p in paths])

    def test_goal_residue_is_also_protected(self):
        from lib import goal  # noqa: PLC0415
        root = self.project(git_init=False)
        paths = [goal.write_residue(root, FEATURE, "g_x", k)
                 for k in ("stagnation", "inconclusive")]
        self.assertEqual(2, len(set(paths)))

    def test_partial_still_overwrites_its_fixed_path(self):
        """`partial` 은 고정 경로를 덮어쓰는 것이 계약이다 — 매 턴 쌓이면 안 된다."""
        from lib import goal  # noqa: PLC0415
        root = self.project(git_init=False)
        first = goal.write_partial(root, FEATURE, "g_p")
        self.assertEqual(first, goal.write_partial(root, FEATURE, "g_p"))
        self.assertEqual([os.path.basename(first)],
                         os.listdir(goal.residue_dir(root)))


if __name__ == "__main__":
    unittest.main()
