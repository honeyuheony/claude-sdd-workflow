"""워크트리 풀(D-29) / 관측 write-set(D-31) / 자식 드라이버의 회귀.

여기서도 `claude` 는 단 한 번도 뜨지 않는다 — 자식이 필요한 곳은 전부 `sys.executable`
이나 스폰 이전 단계다. 반대로 **git 은 진짜다**: 슬롯 오염·typechange·비-UTF8 파일명은
git 이 실제로 무엇을 보고하는지에 값어치가 전부 걸려 있어서 fake 로는 아무것도 증명하지 못한다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import conftest  # noqa: E402
from conftest import SddTestCase, git  # noqa: E402

from lib import gitq, io, leases, pool, project, spawn, state  # noqa: E402

FEATURE = "007-demo"
CONFIG = {"schema": 2, "worktree": {"root": ".sdd/worktrees", "copy_files": [],
                                    "preserve": [".venv", ".env"]},
          "bootstrap": {"command": ""}, "concurrency": {"max": 2, "rate_headroom": 8}}


class PoolCase(SddTestCase):
    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git 이 없다")
        self.root = self.project(config=CONFIG)
        self.cfg = project.load_config(self.root)
        self.write("src/a.py", "원본 A\n")
        self.write("src/b.py", "원본 B\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "seed")
        self.head = gitq.head(self.root)

    def write(self, rel, body, where=None):
        path = os.path.join(where or self.root, rel)
        os.makedirs(os.path.dirname(path) or (where or self.root), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        return path

    def read(self, rel, where=None):
        with open(os.path.join(where or self.root, rel), "r", encoding="utf-8") as handle:
            return handle.read()

    def claim(self, tid, **over):
        task = {"tid": tid, "feature": FEATURE, "writes": ["src/**"]}
        task.update(over)
        return pool.claim(self.root, task, self.head, config=self.cfg, feature=FEATURE)


# ── H2: 슬롯 오염 ───────────────────────────────────────────────────────────
class TestSlotContamination(PoolCase):
    def test_free_and_claim_discard_tracked_edits_of_a_failed_task(self):
        """실패한 태스크의 **미커밋 편집**이 다음 태스크의 커밋으로 랜딩하면 안 된다.

        실측(수정 전): T001 이 죽으며 남긴 `src/a.py` 편집이 슬롯에 살아남아 T002 의
        `git add -A` 커밋에 실려 통합 브랜치로 들어갔다. `_clean` 은 미추적만 지운다.
        """
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        slot = self.claim("T001")
        self.write("src/a.py", "T001 의 미완성 편집\n", where=slot)
        self.write("junk.txt", "미추적\n", where=slot)

        pool.free(self.root, "T001", config=self.cfg)
        self.assertEqual("원본 A\n", self.read("src/a.py", where=slot),
                         "free 가 추적 파일 수정분을 되돌리지 않았다")

        slot2 = self.claim("T002")
        self.assertEqual(slot, slot2)
        self.assertEqual("원본 A\n", self.read("src/a.py", where=slot2))
        self.assertFalse(os.path.exists(os.path.join(slot2, "junk.txt")))
        self.assertTrue(gitq.is_clean(slot2, untracked=True), "claim 이 더러운 슬롯을 넘겼다")

    def test_claim_refuses_a_slot_it_could_not_clean(self):
        """정리에 실패한 슬롯을 조용히 넘기면 오염이 그대로 랜딩한다 — 하드 에러다."""
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        slot = self.claim("T001")
        pool.free(self.root, "T001", config=self.cfg)
        self.write("src/a.py", "지워지지 않는 오염\n", where=slot)
        saved = (pool.reset_slot, pool._clean)
        pool.reset_slot = lambda *a, **kw: None      # 정리가 실패한 상황을 만든다
        pool._clean = lambda *a, **kw: None
        try:
            with self.assertRaises(pool.PoolError):
                self.claim("T002")
        finally:
            pool.reset_slot, pool._clean = saved

    def test_hard_reset_is_refused_outside_the_pool(self):
        """D-33 은 메인 체크아웃 규칙이다 — 슬롯 밖에서는 여전히 금지다."""
        with self.assertRaises(pool.PoolError):
            pool.reset_slot(self.root, self.root, "HEAD", self.cfg)


# ── M12: 슬롯 힌트 ──────────────────────────────────────────────────────────
class TestSlotHint(PoolCase):
    def test_slot_hint_never_steals_an_occupied_slot(self):
        pool.ensure(self.root, 2, self.head, config=self.cfg)
        first = self.claim("T001")
        second = self.claim("T002", slot=os.path.relpath(first, self.root))
        self.assertNotEqual(first, second, "점유 중인 슬롯을 힌트만 보고 뺏었다")

    def test_slot_hint_is_honoured_when_the_slot_is_free(self):
        pool.ensure(self.root, 2, self.head, config=self.cfg)
        first = self.claim("T001")
        pool.free(self.root, "T001", config=self.cfg)
        again = self.claim("T001", slot=os.path.relpath(first, self.root))
        self.assertEqual(first, again, "슬롯 고정(D-29)이 깨졌다")


# ── M7: 크래시가 남긴 stale tid ─────────────────────────────────────────────
class TestStaleRegistry(PoolCase):
    def _state(self, statuses):
        st = state.new_state(FEATURE)
        st["tasks"] = [{"tid": tid, "status": status, "needs": [], "writes": []}
                       for tid, status in statuses.items()]
        state.save(self.root, st, "test")
        return st

    def test_crashed_run_tid_is_reclaimed_so_new_tids_can_claim(self):
        """실측(수정 전): 등록부의 잔재 tid 를 아무도 지우지 않아 새 TID 가 전부
        `PoolExhausted` 로 죽었다. 회복 경로가 손편집뿐이었다."""
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.claim("T001")                      # 크래시로 남은 점유
        self._state({"T101": "pending"})        # 새 계획에는 T001 이 아예 없다
        out = pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.assertEqual([i["tid"] for i in out["reclaimed_slots"]], ["T001"])
        self.assertTrue(out["degradations"], "침묵 회수 — 강등으로 남지 않았다")
        self.assertTrue(self.claim("T101"))     # 수정 전에는 여기서 PoolExhausted

    def test_a_task_still_alive_in_state_keeps_its_slot(self):
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.claim("T001")
        self._state({"T001": "running"})
        out = pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.assertEqual([], out["reclaimed_slots"], "살아 있는 태스크의 슬롯을 뺏었다")

    def test_an_unexpired_lease_keeps_its_slot(self):
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.claim("T001")
        self._state({})
        conftest.make_lease(self.root, FEATURE, "T001", ["src/**"])
        self.assertEqual([], pool.gc(self.root, config=self.cfg)["reclaimed_slots"])

    def test_pool_exhausted_names_the_holders_and_the_way_out(self):
        pool.ensure(self.root, 1, self.head, config=self.cfg)
        self.claim("T001")
        self._state({"T001": "running", "T002": "pending"})
        with self.assertRaises(pool.PoolExhausted) as caught:
            self.claim("T002")
        message = str(caught.exception)
        self.assertIn("T001", message)
        self.assertIn("--abort", message)


# ── L14 / M8: 관측 write-set 의 fail-open ───────────────────────────────────
class TestObservedWriteSet(PoolCase):
    def test_leading_space_filenames_are_not_rewritten(self):
        """`entry[3:].strip()` 은 ' spaced.py' 를 'spaced.py' 로 바꿨다 — 리스에 없는
        파일이 리스 안의 파일로 둔갑하는 fail-open 이다."""
        self.write(" spaced.py", "x\n")
        observed = gitq.changed_paths(self.root)
        self.assertIn(" spaced.py", observed.as_list())

    def test_typechange_to_a_symlink_is_observed(self):
        """`--diff-filter=ACMRD` 는 T(typechange)를 빠뜨린다 — 파일을 /etc/passwd
        심링크로 바꾼 커밋이 관측 집합에서 사라졌다."""
        base = gitq.head(self.root)
        git(self.root, "checkout", "-q", "-B", "task/x", base)
        os.unlink(os.path.join(self.root, "src/a.py"))
        os.symlink("/etc/passwd", os.path.join(self.root, "src/a.py"))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "typechange")
        observed = gitq.changed_paths(self.root, base, "task/x")
        self.assertIn("src/a.py", observed.as_list())
        self.assertFalse(leases.subset(observed, ["docs/**"]), "게이트가 fail-open 했다")

    def test_non_utf8_filename_folds_into_unbounded_instead_of_crashing(self):
        """실측(수정 전): 비-UTF8 파일명 1개가 `io.write_json` 에서 UnicodeEncodeError 로
        스케줄러를 통째로 죽였다. 이제는 열거 불가 사유가 되어 fail-closed 로 접힌다."""
        raw = os.path.join(self.root.encode(), b"weird-\xff\xfe.py")
        with open(raw, "wb") as handle:
            handle.write(b"x\n")
        try:
            observed = gitq.changed_paths(self.root)
        finally:
            os.unlink(raw)
        self.assertTrue(observed.unbounded)
        self.assertTrue(any("비-UTF8" in r for r in observed.reasons))
        self.assertFalse(leases.subset(observed, ["**"]), "열거 불가인데 게이트를 통과했다")
        json.dumps({"reasons": list(observed.reasons), "paths": list(observed.paths)})

    def test_gitignored_writes_are_observed_but_do_not_break_the_gate(self):
        """gitignore 된 경로는 관측하되 **별도 사유**로 보고한다. 게이트에 넣으면
        `.venv/` 같은 정상 잔재까지 위반이 되어 아무 태스크도 통합되지 않는다."""
        with open(os.path.join(self.root, ".gitignore"), "a", encoding="utf-8") as handle:
            handle.write("secrets.env\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "ignore")
        self.write("secrets.env", "TOKEN=1\n")
        observed = gitq.changed_paths(self.root)
        self.assertIn("secrets.env", observed.ignored)
        self.assertNotIn("secrets.env", observed.paths)
        self.assertFalse(observed.unbounded, "무시된 경로가 게이트를 fail-closed 로 만들었다")

    def test_ignored_scan_can_be_switched_off(self):
        self.write("x.py", "x\n")
        self.assertEqual((), gitq.changed_paths(self.root, ignored=False).ignored)


# ── M9 / pid 잔재: 자식 드라이버 ────────────────────────────────────────────
class TestSpawnDriver(SddTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)

    def test_timeout_clears_the_pidfile(self):
        """타임아웃은 `reap` 을 타지 않는다 — 여기서 지우지 않으면 pid 파일이 남아
        다음 `--abort` 가 **재사용된 pid** 를 우리 자식으로 오인한다."""
        directory = spawn.pidfile_dir(self.root, "r_t")
        os.makedirs(directory, exist_ok=True)
        child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"],
                                 start_new_session=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        proc = spawn.Proc(key="slow", agent_type="implementer", argv=("x",), cwd=self.root,
                          out_path=os.path.join(directory, "slow.out.json"),
                          err_path=os.path.join(directory, "slow.err.log"))
        proc.popen = child
        path = os.path.join(directory, "slow%s" % spawn.PID_SUFFIX)
        proc.meta["pidfile"] = path
        spawn._write_pidfile(path, proc)
        self.assertTrue(os.path.isfile(path))
        proc.deadline = 1.0                       # 이미 지난 마감 → 타임아웃 분기
        _key, done = spawn.wait_first({"slow": proc})
        self.assertEqual("timeout", done.kind)
        self.assertFalse(os.path.exists(path), "타임아웃 자식의 pid 파일이 남았다")

    def _await_cmdline(self, pid: int, needle: str, timeout_s: float = 5.0) -> None:
        """자식이 `exec` 를 끝내 `/proc/<pid>/cmdline` 에 지문이 보일 때까지 기다린다.

        실측 회귀(flaky): `Popen` 직후에는 cmdline 이 아직 비어 있을 수 있고, 그러면
        `_fingerprint_reason` 이 `already-gone` 을 돌려준다 — 테스트가 기대한
        `skipped-*` 대신. 전체 스위트에서 간헐적으로 두 번 관측됐다.
        기다리는 대상은 **프로덕션이 실제로 읽는 것과 같은 값**이므로 이 대기는 시험을
        느슨하게 만들지 않는다.
        """
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if needle in spawn._cmdline(pid):
                return
            time.sleep(0.02)
        self.fail("자식이 %.1fs 안에 exec 를 끝내지 못했다 (pid=%d)" % (timeout_s, pid))

    def _pidfile(self, key, pid):
        directory = spawn.pidfile_dir(self.root, "r_test")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "%s%s" % (key, spawn.PID_SUFFIX))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"pid": pid, "key": key, "agent": "implementer"}, handle)
        return path

    def test_fingerprint_requires_our_own_agent_token(self):
        """`--agent` 만으로는 사용자의 `claude --agent foo` 까지 매치했다."""
        other = subprocess.Popen([sys.executable, "-c",
                                  "import time;time.sleep(30)  # --agent my-own-thing"],
                                 start_new_session=True)
        self.addCleanup(other.kill)
        self._await_cmdline(other.pid, "my-own-thing")
        self._pidfile("T001", other.pid)
        actions = [i["action"] for i in spawn.kill_stray(self.root, "r_test")]
        self.assertEqual(["skipped-fingerprint-mismatch"], actions)
        self.assertIsNone(other.poll(), "남의 프로세스를 죽였다")

    def test_a_child_of_another_run_is_not_killed(self):
        env = dict(os.environ, SDD_RUN_ID="r_other")
        other = subprocess.Popen([sys.executable, "-c",
                                  "import time;time.sleep(30)  # --agent sdd-implementer"],
                                 start_new_session=True, env=env)
        self.addCleanup(other.kill)
        self._await_cmdline(other.pid, spawn.PID_FINGERPRINT)
        self._pidfile("T002", other.pid)
        actions = [i["action"] for i in spawn.kill_stray(self.root, "r_test")]
        self.assertEqual(["skipped-other-run"], actions)
        self.assertIsNone(other.poll(), "다른 런의 자식을 죽였다")


if __name__ == "__main__":
    unittest.main()
