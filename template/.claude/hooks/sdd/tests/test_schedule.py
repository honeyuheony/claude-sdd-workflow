"""lib/schedule.py — DAG 스케줄러 + 직렬 통합.

**자식 `claude -p` 는 이 파일에서 단 한 번도 뜨지 않는다.** spawn 은 전부 fake 로 갈아끼운다.
반대로 git 은 진짜다 — 통합 경로(관측 write-set / merge / revert / 충돌)의 값어치는
실제 git 이 무엇을 보고하는지에 전부 걸려 있어서 fake 로 대체하면 아무것도 증명하지 못한다.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import conftest  # noqa: E402
from conftest import SddTestCase, git  # noqa: E402

from lib import gitq, io, leases, project, schedule, state  # noqa: E402

FEATURE = "007-demo"
SCHEDULE_SRC = os.path.join(conftest.HOOKS_DIR, "lib", "schedule.py")


def task(tid: str, **over):
    base = {"tid": tid, "title": "%s 제목" % tid, "phase_label": "Phase 1",
            "needs": [], "writes": ["src/%s/**" % tid.lower()], "verify": "",
            "tdd": False, "isolation": "L1", "isolation_source": "declared", "ac": [],
            "status": "pending", "attempts": 0, "escalated": False, "lease": None,
            "slot": None, "task_branch": None, "result_ref": None, "merged_sha": None,
            "skipped_reason": None, "adopted": False, "last_error": None}
    base.update(over)
    return base


def mkstate(tasks, **over):
    st = state.new_state(FEATURE, "demo", "데모")
    st["tasks"] = list(tasks)
    st["phase"] = "implementing"
    st["integration_branch"] = "feat/%s" % FEATURE
    st.update(over)
    return st


def tids(tasks):
    return [t["tid"] for t in tasks]


def _dag(*edges) -> list:
    """`("T002", "T001")` = T002 가 T001 을 needs 한다."""
    tasks, order = {}, []
    for tid, *needs in edges:
        if tid not in tasks:
            tasks[tid] = {"tid": tid, "needs": [], "status": "pending"}
            order.append(tid)
        for need in needs:
            if need not in tasks:
                tasks[need] = {"tid": need, "needs": [], "status": "pending"}
                order.append(need)
            tasks[tid]["needs"].append(need)
    return [tasks[t] for t in order]


class TestDagWidth(unittest.TestCase):
    """풀 크기는 CEILING 이 아니라 **DAG 가 실제로 동시에 쓸 수 있는 수**로 잡는다.

    실측 회귀: 003 은 4태스크가 완전 직렬인데 CEILING 4 라서 워크트리 4개를 만들고
    `bootstrap`(`uv sync`, timeout 900s)을 4번 돌렸다. pool-2·3·4 는 **0회** 쓰였다.
    002 도 같았다(실제 사용 pool-1 하나 + L3 둘).
    """

    def test_serial_chain_needs_one_slot(self) -> None:
        self.assertEqual(1, schedule.dag_width(_dag(("T001",), ("T002", "T001"),
                                                    ("T003", "T002"), ("T004", "T003"))))

    def test_independent_tasks_need_all_slots(self) -> None:
        self.assertEqual(4, schedule.dag_width(_dag(("T001",), ("T002",),
                                                    ("T003",), ("T004",))))

    def test_real_runs_match_the_slots_actually_used(self) -> None:
        """001 은 pool-1·pool-2 를 썼고 003 은 pool-1 만 썼다 — 계산이 그것과 맞아야 한다."""
        self.assertEqual(2, schedule.dag_width(_dag(   # 001: T002·T003 이 T001 뒤에서 갈라진다
            ("T001",), ("T002", "T001"), ("T003", "T001"),
            ("T004", "T002", "T003"), ("T005", "T002"))))
        self.assertEqual(1, schedule.dag_width(_dag(   # 003: 완전 직렬
            ("T001",), ("T002", "T001"), ("T003", "T002"), ("T004", "T003"))))

    def test_cross_level_concurrency_is_not_undercounted(self) -> None:
        """깊이별 개수의 최댓값을 쓰는 흔한 근사가 **틀리는** 모양이다.

        A → B → C 와 독립 D. 깊이별로 세면 max=1(A·D 가 같은 깊이라 2)… 이 아니라,
        중요한 것은 **서로 다른 깊이의 태스크도 동시에 돈다**는 점이다. C 가 도는 동안
        D 도 돌 수 있으므로 폭은 2다. 과소 추정하면 슬롯이 모자라 스케줄러가 기다린다 —
        즉 과소 추정은 곧 느려짐이고, 이 테스트가 그것을 막는다.
        """
        self.assertEqual(2, schedule.dag_width(
            _dag(("A",), ("B", "A"), ("C", "B"), ("D",))))

    def test_settled_tasks_do_not_reserve_slots(self) -> None:
        """재개할 때 이미 끝난 태스크가 슬롯을 잡아 두면 안 된다."""
        tasks = _dag(("T001",), ("T002",), ("T003",))
        for task, status in zip(tasks, ("done", "skipped", "pending")):
            task["status"] = status
        self.assertEqual(1, schedule.dag_width(tasks))

    def test_degenerate_inputs(self) -> None:
        self.assertEqual(0, schedule.dag_width([]))
        self.assertEqual(1, schedule.dag_width(_dag(("T001",))))
        # 존재하지 않는 needs 는 무시한다 — 계획이 깨졌다고 폭 계산이 터지면 안 된다
        self.assertEqual(1, schedule.dag_width([{"tid": "T001", "needs": ["없음"]}]))


class FakeProc:
    """spawn.Proc 흉내. failed/result/record 만 있으면 스케줄러는 만족한다."""

    def __init__(self, key, result=None, failed=False, kind="ok", summary="ok"):
        self.key = key
        self.result = result
        self.kind = kind
        self.summary = summary
        self._failed = failed

    @property
    def failed(self):
        return self._failed

    def record(self):
        return {"key": self.key, "kind": self.kind, "failed": self._failed}


class FakeSpawn:
    """`claude` 를 절대 부르지 않는다. 호출 인자만 기록한다."""

    def __init__(self, results=None, failed=()):
        self.calls = []
        self.results = dict(results or {})
        self.failed = set(failed)

    def agent(self, **kwargs):
        self.calls.append(kwargs)
        tid = kwargs.get("tid") or kwargs.get("key")
        return FakeProc(tid, result=self.results.get(tid),
                        failed=tid in self.failed, kind="ok" if tid not in self.failed
                        else "nonzero-exit")

    def wait_first(self, active):
        key = sorted(active)[0]
        return key, active[key]


class FakePool:
    """슬롯 고정을 관측하기 위한 최소 풀. claim 인자를 통째로 기록한다."""

    def __init__(self, root):
        self.root = root
        self.claims = []
        self.frees = []
        self.PoolError = schedule.pool.PoolError

    def ensure(self, root, k, base=None, **kw):
        return {"slots": [os.path.join(root, ".sdd/worktrees/pool-%d" % i)
                          for i in range(1, k + 1)], "created": [], "degradations": []}

    def claim(self, root, task_dict, base_sha, **kw):
        self.claims.append({"tid": task_dict.get("tid"), "slot": task_dict.get("slot"),
                            "base_sha": base_sha})
        index = 1 + (sum(1 for c in self.claims if c["tid"] != task_dict.get("tid")) % 2)
        return os.path.join(root, ".sdd/worktrees/pool-%d" % index)

    def free(self, root, tid, **kw):
        self.frees.append(tid)
        return None

    def gc(self, root, **kw):
        return {}


class FakeGit:
    """스케줄링 루프 전용. 통합 경로 테스트는 진짜 git 을 쓴다."""

    GitError = gitq.GitError

    def __init__(self, merge_exit=0, ancestor=False, observed=None):
        self.merge_exit = merge_exit
        self.ancestor = ancestor
        self.observed = observed
        self.calls = []
        self._head = "0" * 40

    def _res(self, exit_code=0, out=""):
        return gitq.GitResult(("git",), exit_code, out.encode(), b"", "/")

    def is_clean(self, root, untracked=False):
        return True

    def head(self, root, ref="HEAD"):
        return self._head

    def changed_paths(self, root, base=None, branch=None):
        return self.observed if self.observed is not None else gitq.ChangeSet(("src/t001/a.py",))

    def commit_all(self, root, message):
        return self._res()

    def is_ancestor(self, root, a, b):
        return self.ancestor

    def merge_no_ff(self, root, branch, message=None):
        self.calls.append(("merge", branch))
        self._head = "%040d" % (len(self.calls) + 1)
        return self._res(self.merge_exit)

    def merge_abort(self, root):
        self.calls.append(("abort", None))
        return self._res()

    def revert_merge(self, root, sha, mainline=1):
        self.calls.append(("revert", sha))
        return self._res()

    def run(self, args, cwd=None, **kw):
        self.calls.append(("run", tuple(args)))
        return self._res()

    def bisect_run(self, root, good, bad, cmd, timeout_s=0):
        return {"ok": False, "sha": None, "reason": "fake"}


# ── admission (D-37) ────────────────────────────────────────────────────────
class TestAdmission(unittest.TestCase):
    def test_order_is_deterministic_round_then_tid(self):
        st = mkstate([task("T003"), task("T001"), task("T002")])
        for _ in range(5):
            self.assertEqual(tids(schedule.plan_admissions(st, ceiling=9)),
                             ["T001", "T002", "T003"])

    def test_round_beats_tid(self):
        st = mkstate([task("T001", attempts=2, status="needs-rebase"), task("T009")])
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=9)), ["T009", "T001"])

    def test_ceiling_caps_admissions(self):
        st = mkstate([task("T00%d" % i) for i in range(1, 6)])
        self.assertEqual(len(schedule.plan_admissions(st, ceiling=2)), 2)
        self.assertEqual(len(schedule.plan_admissions(st, ceiling=2,
                                                      active_iso={"T009": "L1"})), 1)

    def test_overlapping_writes_are_serialized(self):
        st = mkstate([task("T001", writes=["src/auth/**"]),
                      task("T002", writes=["src/auth/token.py"])])
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=4)), ["T001"])

    def test_held_globs_block_admission(self):
        st = mkstate([task("T001", writes=["src/auth/**"])])
        self.assertEqual(schedule.plan_admissions(st, ceiling=4, held=["src/auth/token.py"]), [])
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=4, held=["docs/**"])), ["T001"])

    def test_l3_requires_empty_field(self):
        st = mkstate([task("T001", isolation="L3")])
        self.assertEqual(schedule.plan_admissions(st, ceiling=4, active_iso={"T009": "L1"}), [])
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=4)), ["T001"])

    def test_l3_admitted_alone_and_blocks_the_rest(self):
        st = mkstate([task("T001", isolation="L3"), task("T002"), task("T003")])
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=4)), ["T001"])

    def test_nothing_joins_a_running_l3(self):
        st = mkstate([task("T002"), task("T003")])
        self.assertEqual(schedule.plan_admissions(st, ceiling=4,
                                                  active_iso={"T001": "L3"}), [])

    def test_unmet_deps_are_not_ready(self):
        st = mkstate([task("T001", status="running"), task("T002", needs=["T001"])])
        self.assertEqual(schedule.plan_admissions(st, ceiling=4), [])
        st["tasks"][0]["status"] = "done"
        self.assertEqual(tids(schedule.plan_admissions(st, ceiling=4)), ["T002"])

    def test_malformed_glob_is_reported_not_admitted(self):
        bad = task("T001", writes=["src/[abc]/x.py"])
        self.assertIsNotNone(schedule.glob_error(bad))
        self.assertIsNone(schedule.glob_error(task("T002")))
        self.assertEqual(schedule.plan_admissions(mkstate([bad]), ceiling=4), [])


# ── requeue 예산 / L3 승격 / 슬롯 고정 ──────────────────────────────────────
class TestRequeue(unittest.TestCase):
    def setUp(self):
        self.st = mkstate([task("T001", slot=".sdd/worktrees/pool-2", status="running")],
                          integration_sha="beef" * 10)

    def test_budget_then_escalation_then_failure(self):
        seen = []
        for _ in range(6):
            out = schedule.requeue(self.st, "T001", "conflict")
            seen.append((out["status"], out["attempts"], out["isolation"], out["escalated"]))
        self.assertEqual([s[0] for s in seen],
                         ["needs-rebase"] * 2 + ["needs-rebase"] + ["needs-rebase"] * 2 + ["failed"])
        self.assertEqual(seen[2][1:], (0, "L3", True))    # 3회차 = L3 승격 + 카운터 리셋
        self.assertEqual(seen[5][2], "L3")

    def test_escalation_happens_exactly_once(self):
        outs = [schedule.requeue(self.st, "T001", "conflict") for _ in range(6)]
        self.assertEqual(sum(1 for o in outs if o["escalated_now"]), 1)

    def test_slot_is_pinned_across_every_retry(self):
        for _ in range(6):
            out = schedule.requeue(self.st, "T001", "conflict")
            self.assertEqual(out["slot"], ".sdd/worktrees/pool-2")
        self.assertEqual(state.get_task(self.st, "T001")["slot"], ".sdd/worktrees/pool-2")

    def test_base_sha_advances_to_integration_head(self):
        out = schedule.requeue(self.st, "T001", "conflict")
        self.assertEqual(out["base_sha"], "beef" * 10)

    def test_unknown_tid_raises(self):
        with self.assertRaises(schedule.ScheduleError):
            schedule.requeue(self.st, "T404", "conflict")


# ── CEILING (D-36) ──────────────────────────────────────────────────────────
class TestCeiling(SddTestCase):
    def test_clamp_is_reported(self):
        root = self.project()
        out = schedule.ceiling(root, project.load_config(root), requested=8, cpu_count=6)
        self.assertEqual(out["value"], 4)
        self.assertTrue(out["clamped"])
        self.assertIn("nproc-2", out["binding"])

    def test_never_below_one(self):
        root = self.project()
        out = schedule.ceiling(root, project.load_config(root), requested=4, cpu_count=2)
        self.assertEqual(out["value"], 1)
        self.assertTrue(out["floored"])

    def test_pool_size_binds(self):
        root = self.project()
        out = schedule.ceiling(root, project.load_config(root), requested=4,
                               cpu_count=32, pool_size=2)
        self.assertEqual(out["value"], 2)
        self.assertIn("pool.size", out["binding"])


# ── 무장 / 해제 ─────────────────────────────────────────────────────────────
class TestArm(SddTestCase):
    def test_arm_then_disarm(self):
        root = self.project()
        schedule.arm(root, "r_1", os.getpid(), ttl_s=60)
        self.assertIsNotNone(project.armed(root))
        self.assertTrue(schedule.disarm(root, "r_1"))
        self.assertIsNone(project.armed(root))

    def test_disarm_refuses_other_runs(self):
        root = self.project()
        schedule.arm(root, "r_other", os.getpid(), ttl_s=60)
        self.assertFalse(schedule.disarm(root, "r_mine"))
        self.assertIsNotNone(project.armed(root))


# ── verify 실행 ─────────────────────────────────────────────────────────────
class TestRunVerify(SddTestCase):
    def tearDown(self):
        schedule.VERIFY_RUNNER = None
        super().tearDown()

    def test_exit_code_is_propagated(self):
        root = self.project()
        self.assertEqual(schedule.run_verify(root, "exit 0")["exit"], 0)
        self.assertEqual(schedule.run_verify(root, "exit 3")["exit"], 3)

    def test_timeout_is_a_failure_not_a_pass(self):
        root = self.project()
        out = schedule.run_verify(root, "sleep 5", timeout_s=0.3)
        self.assertEqual(out["exit"], 124)

    def test_injected_runner_exception_fails_closed(self):
        root = self.project()

        def boom(*a, **kw):
            raise RuntimeError("터졌다")

        schedule.VERIFY_RUNNER = boom
        out = schedule.run_verify(root, "exit 0")
        self.assertNotEqual(out["exit"], 0)
        self.assertEqual(out["exit"], 125)

    def test_l2_runs_behind_the_single_test_lease(self):
        root = self.project()
        cfg = project.load_config(root)
        cfg["test_lease"] = {"enabled": True, "wait_s": 5, "ttl_s": 60,
                             "compose_project": "sdd_${feature}",
                             "teardown_cmd": "touch teardown-${feature}.marker"}
        out = schedule.run_verify(root, "test -f " + project.test_lease_path(root),
                                  test_lease=True, feature=FEATURE, config=cfg)
        self.assertEqual(out["exit"], 0)          # 명령 실행 중에는 리스가 잡혀 있었다
        self.assertEqual(out["via"], "test-lease")
        self.assertFalse(os.path.exists(project.test_lease_path(root)))   # finally 해제
        self.assertTrue(os.path.exists(os.path.join(root, "teardown-%s.marker" % FEATURE)))


# ── 통합 (진짜 git) ─────────────────────────────────────────────────────────
class IntegrateBase(SddTestCase):
    def setUp(self):
        super().setUp()
        if not conftest.shutil.which("git"):
            self.skipTest("git 이 없다")
        self.root = self.project()
        self.slot = conftest.make_worktree(self.root, "pool-1")
        self.branch = "task/%s/T001" % FEATURE
        git(self.slot, "checkout", "-B", self.branch, "HEAD")
        self.base = gitq.head(self.root)
        self.cfg = project.load_config(self.root)
        self.st = mkstate([task("T001", writes=["src/t001/**"],
                                slot=os.path.relpath(self.slot, self.root),
                                task_branch=self.branch, base_sha=self.base,
                                status="running")],
                          integration_sha=self.base, base_sha=self.base)
        state.save(self.root, self.st, "test")
        self.sch = schedule.Scheduler(self.root, FEATURE, config=self.cfg,
                                      run_id="r_test", st=self.st)
        self.sch.ceiling = 2

    def touch(self, rel, body="x\n", where=None):
        path = os.path.join(where or self.slot, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        return path

    def lease(self, writes=("src/t001/**",), owner=None):
        path = conftest.make_lease(self.root, FEATURE, "T001", list(writes),
                                   owner_root=owner or self.slot)
        state.set_task(self.st, "T001", lease=path)
        return path


class TestSessionLog(IntegrateBase):
    """빌드가 사람이 읽을 서사를 남기는가 (D-37 의 핸드오프 쪽).

    `state.json` 은 `.sdd/` 안이라 git 비추적이고 이 체크아웃에만 있다. 추적되는 산출물은
    close 때의 state-snapshot 뿐이라, **빌드가 중간에 끊기면 아무 서사도 남지 않았다.**
    """

    def logfile(self):
        return os.path.join(self.root, "specs", FEATURE, "session-log.md")

    def test_finish_appends_a_line(self):
        self.sch._finish("T001", status="done", merged_sha="abc123def4567")
        body = open(self.logfile(), encoding="utf-8").read()
        self.assertIn("`T001`", body)
        self.assertIn("done", body)
        self.assertIn("abc123def456", body, "merged_sha 앞자리가 있어야 추적이 된다")

    def test_fail_appends_the_reason(self):
        self.sch._fail("T001", "verify-fail", "pytest 가 3건 실패했다")
        body = open(self.logfile(), encoding="utf-8").read()
        self.assertIn("failed", body)
        self.assertIn("pytest 가 3건 실패했다", body)

    def test_appends_never_overwrites(self):
        self.sch._log_line("T001", "done")
        self.sch._log_line("T002", "failed", "이유")
        body = open(self.logfile(), encoding="utf-8").read()
        self.assertIn("`T001`", body)
        self.assertIn("`T002`", body)
        self.assertEqual(1, body.count("# %s — 세션 로그" % FEATURE), "머리말은 한 번만")

    def test_write_failure_degrades_not_fails(self):
        """로그를 못 써서 태스크를 죽이면 안 된다 — 로그는 부수 산출물이다."""
        path = os.path.join(self.root, "specs", FEATURE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:   # 디렉토리 자리에 파일 → mkdir 실패
            handle.write("blocker")
        self.sch._log_line("T001", "done")
        kinds = [d.get("kind") for d in self.sch.degradations]
        self.assertIn("session-log", kinds, "실패가 강등으로 드러나야 한다 (침묵 금지)")


class TestIntegrate(IntegrateBase):
    def test_clean_task_merges_and_advances_integration_sha(self):
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", verify="exit 0")
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "done")
        self.assertEqual(state.get_task(self.st, "T001")["status"], "done")
        self.assertNotEqual(self.st["integration_sha"], self.base)
        self.assertEqual(self.st["counters"]["merges"], 1)
        self.assertTrue(gitq.is_ancestor(self.root, self.branch, "HEAD"))

    def test_lease_violation_is_caught_by_observation_not_self_report(self):
        self.lease(["src/t001/**"])
        self.touch("src/t001/a.py")
        self.touch("secrets/leak.txt")            # 신고에는 없지만 git 은 본다 (D-31)
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["kind"], "lease-violation")
        self.assertIn("secrets/leak.txt", out["detail"])
        self.assertEqual(gitq.head(self.root), self.base)      # 머지하지 않았다
        self.assertTrue(self.sch.residue)

    def test_harness_own_session_log_is_not_a_lease_violation(self):
        """실주행 결함: 하네스가 **자기가 쓴 파일** 때문에 태스크를 죽였다.

        `_log_line()` 이 태스크 결말마다 `specs/<feature>/session-log.md` 에 한 줄을
        덧붙인다. 그 파일은 추적되므로 관측 write-set(커밋 diff ∪ 워킹트리 status)에
        들어오는데, **어떤 태스크도 그것을 선언하지 않았고 선언할 수도 없다** —
        `writes:` 는 태스크의 산출물이지 하네스의 기록이 아니다.

        실측(002 빌드): T003·T004 가 이것 하나로 전부 lease-violation 이 됐다.
        태스크가 많을수록 로그가 길어지므로 **뒤에 오는 태스크일수록 확실히 죽는다.**
        """
        self.lease(["src/t001/**"])
        state.set_task(self.st, "T001", verify="exit 0")
        self.touch("src/t001/a.py")
        self.touch("specs/%s/session-log.md" % FEATURE)     # 러너가 쓴 것과 같은 경로
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "done", out.get("detail"))
        self.assertEqual(state.get_task(self.st, "T001")["status"], "done")

    def test_touching_the_session_log_is_exempt_but_never_silent(self):
        """면제는 **침묵이 아니다** (D-04).

        `write_guard` 의 무조건 deny 목록에 `specs/*/session-log.md` 는 없다. 즉 자식이
        그 파일을 쓸 수 있고, 면제가 생긴 뒤로는 그 쓰기가 머지까지 간다. 고치기 전에는
        (틀린 이유로나마) 시끄럽게 실패했으니, 면제가 그것을 **조용하게** 만들면
        게이트를 약화시킨 것이다. 그래서 면제가 발동하면 finding 과 강등에 남긴다.
        """
        self.lease(["src/t001/**"])
        state.set_task(self.st, "T001", verify="exit 0")
        self.touch("src/t001/a.py")
        self.touch("specs/%s/session-log.md" % FEATURE)
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "done", out.get("detail"))
        kinds = [f.get("kind") for f in self.sch.findings]
        self.assertIn("harness-owned-path-written", kinds)
        self.assertIn("harness-owned-path-written",
                      [d.get("kind") for d in self.sch.degradations])

    def test_untouched_session_log_produces_no_finding(self):
        """면제가 **발동하지 않았을 때** 잡음을 만들지 않는다. 매번 나오는 경고는 신호가 아니다."""
        self.lease(["src/t001/**"])
        state.set_task(self.st, "T001", verify="exit 0")
        self.touch("src/t001/a.py")
        self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual([], [f for f in self.sch.findings
                              if f.get("kind") == "harness-owned-path-written"])

    def test_other_specs_paths_are_still_violations(self):
        """면제는 session-log 한 경로뿐이다. `specs/**` 를 통째로 열면 태스크가
        승인 레코드와 verdict 를 덮어쓸 수 있다 (D-12)."""
        self.lease(["src/t001/**"])
        self.touch("src/t001/a.py")
        self.touch("specs/%s/review/gate-A.json" % FEATURE)
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["kind"], "lease-violation")

    def test_other_features_session_log_is_still_a_violation(self):
        """면제는 **이 feature 의** session-log 다. 남의 feature 기록을 건드리면 위반이다."""
        self.lease(["src/t001/**"])
        self.touch("src/t001/a.py")
        self.touch("specs/999-other/session-log.md")
        out = self.sch.integrate("T001", {"files_written": ["src/t001/a.py"]})
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["kind"], "lease-violation")

    def test_readonly_task_with_empty_writes_can_integrate(self):
        # 회귀: `writes:` 가 빈 태스크(읽기 전용)를 통합에서 하드 실패로 접으면
        # plan.py(경고만) / write_guard(match(rel,[])=False 로 이미 전면 거부) 와
        # 계약이 어긋나 그 태스크는 영구히 통합 불가가 된다. 실증에서 예제 plan 이
        # T001 에서 교착했다.
        self.lease([])
        state.set_task(self.st, "T001", writes=[], verify="exit 0")
        out = self.sch.integrate("T001", {"files_written": []})
        self.assertEqual(out["outcome"], "done")
        self.assertEqual(state.get_task(self.st, "T001")["status"], "done")

    def test_readonly_task_that_wrote_anything_still_fails_closed(self):
        # 위 완화가 게이트를 열어주지 않는다는 반대편 단언.
        self.lease([])
        state.set_task(self.st, "T001", writes=[], verify="exit 0")
        self.touch("src/t001/a.py")
        out = self.sch.integrate("T001", {"files_written": []})
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["kind"], "lease-violation")
        self.assertEqual(gitq.head(self.root), self.base)

    def test_unbounded_observation_fails_closed(self):
        self.lease(["**"])
        observed = gitq.ChangeSet(("src/t001/a.py",), True, ("열거 불가",))
        self.assertFalse(leases.subset(observed, ["**"]))       # 센티널이 subset 을 깬다

    def test_missing_lease_blocks_the_merge(self):
        self.touch("src/t001/a.py")
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(gitq.head(self.root), self.base)

    def test_files_written_mismatch_is_a_finding_not_a_block(self):
        self.lease()
        self.touch("src/t001/a.py")
        out = self.sch.integrate("T001", {"files_written": []})
        self.assertEqual(out["outcome"], "done-unverified")
        self.assertEqual(len(self.sch.findings), 1)
        self.assertEqual(self.sch.findings[0]["kind"], "files_written-mismatch")

    def test_task_without_verify_lands_as_done_unverified(self):
        """검증 명령이 없으면 `done` 이 아니라 `done-unverified` 다 — 표기를 흐리지 않는다."""
        self.lease()
        self.touch("src/t001/a.py")
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["outcome"], "done-unverified")
        self.assertEqual(state.get_task(self.st, "T001")["status"], "done-unverified")

    def _land(self):
        """T001 의 커밋을 통합 브랜치에 미리 랜딩시킨다 (앞선 런이 머지해 둔 상태)."""
        self.lease()
        self.touch("src/t001/a.py")
        git(self.slot, "add", "-A")
        git(self.slot, "commit", "-qm", "T001")
        git(self.root, "merge", "--no-ff", "--no-edit", "-m", "pre", self.branch)
        return gitq.head(self.root)

    def test_already_landed_is_observed_before_merging(self):
        head = self._land()
        state.set_task(self.st, "T001", verify="exit 0")
        out = self.sch.integrate("T001", None)
        self.assertTrue(out["already"])
        self.assertEqual(out["outcome"], "done")
        self.assertEqual(gitq.head(self.root), head)           # 다시 머지하지 않았다

    def test_already_landed_without_a_verify_command_is_not_a_full_done(self):
        """already 경로도 검증을 건너뛰지 않는다 — 명령이 없으면 done-unverified 로 낮춘다."""
        head = self._land()
        out = self.sch.integrate("T001", None)
        self.assertTrue(out["already"])
        self.assertEqual(out["outcome"], "done-unverified")
        self.assertEqual(gitq.head(self.root), head)

    def test_already_landed_with_a_failing_verify_is_not_done(self):
        self._land()
        state.set_task(self.st, "T001", verify="exit 7")
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(state.get_task(self.st, "T001")["status"], "failed")

    def test_conflict_aborts_and_requeues_without_llm_merge(self):
        self.lease()
        self.touch("src/t001/a.py", "브랜치 쪽\n")
        self.touch("src/t001/a.py", "메인 쪽\n", where=self.root)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "main-side")
        self.st["integration_sha"] = gitq.head(self.root)
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["status"], "needs-rebase")
        self.assertEqual(self.st["counters"]["conflicts"], 1)
        self.assertTrue(gitq.is_clean(self.root))              # merge --abort 로 복구됐다
        self.assertEqual(state.get_task(self.st, "T001")["base_sha"], self.st["integration_sha"])

    def test_verify_failure_after_merge_is_reverted_never_reset(self):
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", verify="exit 1")
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["status"], "needs-rebase")
        self.assertFalse(os.path.exists(os.path.join(self.root, "src/t001/a.py")))
        log = subprocess.run(("git", "-C", self.root, "log", "--oneline"),
                             capture_output=True, text=True).stdout
        self.assertIn("Revert", log)                           # revert 커밋이 실제로 남는다
        self.assertEqual(self.st["counters"]["retries"], 1)

    def test_l3_lands_by_committing_on_the_integration_branch(self):
        """L3 는 메인 체크아웃에서 단독으로 돈다 — 머지할 태스크 브랜치가 애초에 없다."""
        self.lease(owner=self.root)
        state.set_task(self.st, "T001", isolation="L3", slot=None, verify="exit 0")
        self.touch("src/t001/l3.py", where=self.root)
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["outcome"], "done")
        self.assertNotEqual(self.st["integration_sha"], self.base)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "src/t001/l3.py")))

    def test_l3_child_that_commits_itself_is_still_reverted_on_verify_failure(self):
        """코드 리뷰 critical #3 — `head == before` 는 "자식이 커밋을 안 했다" 가 아니다.

        `before` 는 자식이 **끝난 뒤에** 샘플링된다. 자식이 스스로 커밋한 정상 경로에서는
        `before` 가 이미 그 커밋을 포함하므로 `head == before` 가 참이 되고, 예전에는
        그 분기가 검증 실패를 revert 없이 `_fail` 로 접었다 —
        **검증 실패한 커밋이 통합 브랜치에 영구히 남는다.**

        형제 분기(하네스가 커밋한 경우)는 정확히 이것을 revert 로 막고 있었고,
        기존 테스트는 그 dirty-tree 경로만 덮고 있었다.
        """
        self.lease(owner=self.root)
        state.set_task(self.st, "T001", isolation="L3", slot=None, verify="exit 1")
        self.touch("src/t001/l3.py", where=self.root)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "자식이 스스로 커밋했다")   # ← 정상 경로
        bad = gitq.head(self.root)

        out = self.sch.integrate("T001", None)

        self.assertEqual(out["status"], "needs-rebase")     # 실패가 아니라 재시도 대상이다
        self.assertFalse(os.path.exists(os.path.join(self.root, "src/t001/l3.py")),
                         "검증 실패한 L3 커밋이 통합 브랜치에 남았다")
        log = subprocess.run(("git", "-C", self.root, "log", "--oneline"),
                             capture_output=True, text=True).stdout
        self.assertIn("Revert", log)          # reset 이 아니라 revert 다 (D-33)
        self.assertNotEqual(gitq.head(self.root), bad)

    def test_l3_verify_failure_is_reverted_not_reset(self):
        self.lease(owner=self.root)
        state.set_task(self.st, "T001", isolation="L3", slot=None, verify="exit 1")
        self.touch("src/t001/l3.py", where=self.root)
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["status"], "needs-rebase")
        self.assertFalse(os.path.exists(os.path.join(self.root, "src/t001/l3.py")))
        log = subprocess.run(("git", "-C", self.root, "log", "--oneline"),
                             capture_output=True, text=True).stdout
        self.assertIn("Revert", log)

    def test_l3_lease_violation_never_commits(self):
        self.lease(["src/t001/**"], owner=self.root)
        state.set_task(self.st, "T001", isolation="L3", slot=None)
        self.touch("src/t001/l3.py", where=self.root)
        self.touch("secrets/leak.txt", where=self.root)
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["kind"], "lease-violation")
        self.assertEqual(gitq.head(self.root), self.base)

    def test_l2_verify_goes_through_the_test_lease(self):
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", isolation="L2",
                       verify="test -f " + project.test_lease_path(self.root))
        self.sch.cfg["test_lease"] = {"enabled": True, "wait_s": 5, "ttl_s": 60,
                                      "compose_project": "sdd_${feature}", "teardown_cmd": ""}
        out = self.sch.integrate("T001", None)
        self.assertEqual(out["outcome"], "done")


# ── 루프 / 교착 / 슬롯 고정 ─────────────────────────────────────────────────
class LoopBase(SddTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)
        self.saved = (schedule.spawn, schedule.pool, schedule.gitq)
        self.spawn = FakeSpawn()
        self.pool = FakePool(self.root)
        self.git = FakeGit()
        schedule.spawn, schedule.pool, schedule.gitq = self.spawn, self.pool, self.git

    def tearDown(self):
        schedule.spawn, schedule.pool, schedule.gitq = self.saved
        super().tearDown()

    def scheduler(self, tasks, **over):
        st = mkstate(tasks, integration_sha="a" * 40, base_sha="a" * 40, **over)
        state.save(self.root, st, "test")
        sch = schedule.Scheduler(self.root, FEATURE, config=project.load_config(self.root),
                                 run_id="r_loop", st=st)
        sch.ceiling = 2
        return sch


class TestRunningReclaim(LoopBase):
    """앞선 런의 `running` 잔재가 영구 교착을 만들면 안 된다.

    실측: `sdd build --abort` 직후 재실행이 즉시
    "스케줄러 교착: T001 (running) 실행 가능 상태가 아님 (running)" 으로 끝났다.
    `running` 은 `RUNNABLE_STATES` 에 없고 이것을 되돌리는 코드가 없었다.
    """

    def test_orphaned_running_is_reclaimed_to_pending(self):
        sch = self.scheduler([task("T001", status="running", lease=".sdd/leases/gone.json"),
                              task("T002", status="running")])
        sch._reclaim_running()
        self.assertEqual([state.get_task(sch.st, t)["status"] for t in ("T001", "T002")],
                         ["pending", "pending"])
        self.assertEqual(sorted(d["kind"] for d in sch.degradations),
                         ["running-reclaimed", "running-reclaimed"])

    def test_a_live_foreign_lease_is_left_alone(self):
        path = conftest.make_lease(self.root, FEATURE, "T001", ["src/t001/**"],
                                   run_id="r_other", expires_at="2099-01-01T00:00:00Z")
        sch = self.scheduler([task("T001", status="running", lease=path)])
        sch._reclaim_running()
        self.assertEqual(state.get_task(sch.st, "T001")["status"], "running")
        self.assertEqual([d["kind"] for d in sch.degradations], ["running-lease-live"])

    def test_expired_lease_is_residue_not_contention(self):
        path = conftest.make_lease(self.root, FEATURE, "T001", ["src/t001/**"],
                                   run_id="r_other", expires_at="2000-01-01T00:00:00Z")
        sch = self.scheduler([task("T001", status="running", lease=path)])
        sch._reclaim_running()
        self.assertEqual(state.get_task(sch.st, "T001")["status"], "pending")

    def test_reclaimed_task_becomes_admissible_again(self):
        sch = self.scheduler([task("T001", status="running")])
        self.assertEqual(state.ready_tasks(sch.st), [])
        sch._reclaim_running()
        self.assertEqual([t["tid"] for t in state.ready_tasks(sch.st)], ["T001"])

    def test_my_own_run_id_lease_is_also_reclaimed(self):
        path = conftest.make_lease(self.root, FEATURE, "T001", ["src/t001/**"],
                                   run_id="r_loop", expires_at="2099-01-01T00:00:00Z")
        sch = self.scheduler([task("T001", status="running", lease=path)])
        sch._reclaim_running()
        self.assertEqual(state.get_task(sch.st, "T001")["status"], "pending")


class TestLoop(LoopBase):
    def test_deadlock_raises_instead_of_silently_succeeding(self):
        sch = self.scheduler([task("T001", status="blocked"),
                              task("T002", needs=["T001"])])
        with self.assertRaises(schedule.SchedulerDeadlock) as ctx:
            sch.loop()
        self.assertIn("T001", ctx.exception.blocking)
        self.assertIn("T002", ctx.exception.blocking)
        self.assertTrue(sch.residue)

    def test_happy_path_runs_every_task_and_never_calls_claude(self):
        sch = self.scheduler([task("T001"), task("T002", writes=["src/t002/**"])])
        self.git.observed = gitq.ChangeSet(())
        sch.loop()
        self.assertEqual(sorted(sch.succeeded), ["T001", "T002"])
        self.assertEqual(len(self.spawn.calls), 2)
        for call in self.spawn.calls:
            self.assertEqual(call["type"], "implementer")     # spawn 은 fake — 실제 CLI 없음
            self.assertIn("prompt", call)

    def test_child_failure_is_not_counted_as_success(self):
        sch = self.scheduler([task("T001")])
        self.spawn.failed = {"T001"}
        sch.loop()
        self.assertEqual(sch.failed, ["T001"])
        self.assertEqual(state.get_task(sch.st, "T001")["status"], "failed")
        self.assertTrue(os.path.isfile(os.path.join(
            project.run_dir(self.root, "r_loop"), "results", "T001.json")))

    def test_retry_returns_to_the_same_slot(self):
        sch = self.scheduler([task("T001")])
        self.git.merge_exit = 1                                # 항상 충돌 → requeue 반복
        self.git.observed = gitq.ChangeSet(())
        sch.loop()
        claimed = [c for c in self.pool.claims if c["tid"] == "T001"]
        self.assertGreaterEqual(len(claimed), 2)
        self.assertIsNone(claimed[0]["slot"])
        pinned = {c["slot"] for c in claimed[1:]}
        self.assertEqual(len(pinned), 1)                       # 2회차 이후는 늘 같은 슬롯
        record = state.get_task(sch.st, "T001")
        self.assertTrue(record["escalated"])                   # 예산 소진 → L3 승격
        self.assertEqual(record["isolation"], "L3")
        self.assertEqual(sch.st["counters"]["conflicts"], 3)   # L1 3회 충돌 뒤 승격

    def test_l3_escalation_releases_the_slot_and_runs_in_project_root(self):
        sch = self.scheduler([task("T001")])
        self.git.merge_exit = 1
        self.git.observed = gitq.ChangeSet(())
        sch.loop()
        self.assertIn("T001", self.pool.frees)
        l3_calls = [c for c in self.spawn.calls if c["cwd"] == self.root]
        self.assertTrue(l3_calls)                              # 승격 후에는 메인 체크아웃
        self.assertEqual(sch.st["counters"]["l3_escalations"], 1)

    def test_only_filter_leaves_the_rest_pending(self):
        sch = self.scheduler([task("T001"), task("T002", writes=["src/t002/**"])])
        sch.only = ("T001",)
        self.git.observed = gitq.ChangeSet(())
        sch.loop()
        self.assertEqual(sch.succeeded, ["T001"])
        self.assertEqual(state.get_task(sch.st, "T002")["status"], "pending")


# ── 부팅부터 보고서까지 (진짜 git + 가짜 자식) ──────────────────────────────
class WritingSpawn(FakeSpawn):
    """자식이 '했을 법한 일'만 흉내낸다 — 파일 1개를 슬롯에 쓴다. CLI 는 뜨지 않는다."""

    def __init__(self, files):
        super().__init__()
        self.files = dict(files)

    def agent(self, **kwargs):
        rel = self.files.get(kwargs.get("tid"))
        if rel:
            path = os.path.join(kwargs["cwd"], rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("# %s\n" % kwargs.get("tid"))
        return super().agent(**kwargs)


class RealSlotPool(FakePool):
    """슬롯만 진짜 워크트리로 만든다(부트스트랩·시크릿 복사는 이 테스트의 관심사가 아니다)."""

    def claim(self, root, task_dict, base_sha, **kw):
        self.claims.append({"tid": task_dict.get("tid"), "slot": task_dict.get("slot"),
                            "base_sha": base_sha})
        slot = conftest.make_worktree(root, "pool-%s" % task_dict["tid"][-1])
        git(slot, "checkout", "-B", task_dict["task_branch"], base_sha)
        return slot


class TestEndToEnd(SddTestCase):
    def setUp(self):
        super().setUp()
        if not conftest.shutil.which("git"):
            self.skipTest("git 이 없다")
        self.root = self.project()
        self.base = gitq.head(self.root)
        self.saved = (schedule.spawn, schedule.pool)
        self.spawn = WritingSpawn({"T001": "src/t001/a.py", "T002": "src/t002/b.py"})
        self.pool = RealSlotPool(self.root)
        schedule.spawn, schedule.pool = self.spawn, self.pool

    def tearDown(self):
        schedule.spawn, schedule.pool = self.saved
        super().tearDown()

    def _state(self, tasks):
        st = mkstate(tasks, integration_sha=self.base, base_sha=self.base)
        state.save(self.root, st, "test")
        return st

    def _config(self, final="exit 0"):
        """기본 config 는 `verify.final` 을 **가지고 있다**(project.DEFAULT_CONFIG). 그 값은
        `uv run pytest -q` 라 이 테스트 환경에서 돌릴 수 없으므로 결정적 명령으로 바꾼다.
        `final=None` 이면 키를 지워 '최종 패스 명령이 없는' 배치를 재현한다."""
        cfg = project.load_config(self.root)
        if final is None:
            cfg.setdefault("verify", {}).pop("final", None)
        else:
            cfg.setdefault("verify", {})["final"] = final
        return cfg

    def test_default_config_carries_a_final_verify_command(self):
        """기본 설정에서 최종 독립 패스가 조용히 건너뛰어지면 안 된다 (A2/D-32)."""
        self.assertTrue(str((project.DEFAULT_CONFIG["verify"] or {}).get("final") or "").strip())
        self.assertTrue(str((project.load_config(self.root).get("verify") or {})
                            .get("final") or "").strip())

    def test_dag_runs_end_to_end_and_disarms_afterwards(self):
        st = self._state([task("T001", verify="exit 0"),
                          task("T002", needs=["T001"], writes=["src/t002/**"],
                               verify="exit 0")])
        report = schedule.run(self.root, FEATURE, config=self._config(),
                              run_id="r_e2e", st=st)
        self.assertTrue(report["ok"], report.get("error"))
        self.assertEqual(sorted(report["succeeded"]), ["T001", "T002"])
        self.assertEqual(report["counters"]["merges"], 2)
        self.assertNotEqual(report["integration_sha"], self.base)
        for rel in ("src/t001/a.py", "src/t002/b.py"):
            self.assertTrue(os.path.isfile(os.path.join(self.root, rel)), rel)
        self.assertIsNone(project.armed(self.root))            # finally 에서 무장 해제
        self.assertFalse(leases._lease_files(self.root))       # 리스도 남지 않는다

    def test_successful_build_advances_phase_to_implementing(self):
        """실측 결함: `implementing` 으로 가는 유일한 전이가 `final_verify` 의 **실패 분기**
        안에 있어서 성공한 빌드는 phase 를 `planned` 에 둔 채 끝났다. 그러면 `cmd_verify` 가
        `verifying` 으로 못 가고(전이 조건이 phase == implementing 이다) `cmd_close` 도
        `closed` 로 못 간다 — 해피패스에서 phase 머신 전체가 죽어 있었다."""
        st = self._state([task("T001", verify="exit 0")])
        st["phase"] = "planned"
        state.save(self.root, st, "test")
        report = schedule.run(self.root, FEATURE, config=self._config(),
                              run_id="r_phase", st=st)
        self.assertTrue(report["ok"], report.get("error"))
        self.assertEqual(state.load(self.root, FEATURE)["phase"], "implementing")

    def test_missing_final_verify_is_a_reported_degradation(self):
        st = self._state([task("T001", verify="exit 0")])
        report = schedule.run(self.root, FEATURE, config=self._config(final=None),
                              run_id="r_fv", st=st)
        kinds = [d["kind"] for d in report["degradations"]]
        self.assertIn("final-verify-skipped", kinds)           # 침묵 강등 금지 (D-04)

    def test_dirty_main_checkout_refuses_to_start(self):
        with open(os.path.join(self.root, ".gitignore"), "a", encoding="utf-8") as handle:
            handle.write("# 추적 파일을 더럽힌다\n")
        st = self._state([task("T001")])
        report = schedule.run(self.root, FEATURE, config=project.load_config(self.root),
                              run_id="r_dirty", st=st)
        self.assertFalse(report["ok"])
        self.assertIn("clean", report["error"])
        self.assertIsNone(project.armed(self.root))

    def test_deadlock_is_reported_not_swallowed(self):
        st = self._state([task("T001", status="blocked"), task("T002", needs=["T001"])])
        report = schedule.run(self.root, FEATURE, config=project.load_config(self.root),
                              run_id="r_dead", st=st)
        self.assertFalse(report["ok"])
        self.assertIn("T001", report["deadlock"])
        self.assertTrue(report["residue"])


# ── typed residue 처분 ──────────────────────────────────────────────────────
class TestResidueConsumption(SddTestCase):
    """실주행 결함: residue 는 **쓰기 전용**이었다.

    `write_residue` 가 `consumed_at: None` 을 쓰는 것이 전부였고 그것을 채우는 코드가
    레포 어디에도 없었다. 축소판에는 이것을 소비할 goal 루프가 없으므로(`pending_residue`
    독스트링이 말하는 그 루프다) 잔여물은 원인이 해소된 뒤에도 영구히 미소비로 남았고,
    SessionStart 브리핑이 매 세션 "미소비 residue N건" 을 반복했다.
    **매번 나오는 경고는 신호가 아니라 소음이다.**
    """

    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)

    def _write(self, run_id, exit_kind="verify_fail"):
        return schedule.write_residue(self.root, FEATURE, run_id, exit_kind,
                                      remaining=[schedule.issue("무엇이 남았나", "무엇을 하라")],
                                      next_actions=["처분하라"])

    def _pending_ids(self):
        return [entry["goal_id"] for entry in schedule.pending_residue(self.root)]

    def test_consumed_entry_drops_out_of_pending(self):
        path = self._write("r_one")
        self.assertEqual(["r_one"], self._pending_ids())
        out = schedule.consume_residue(self.root, "r_one", "T003 이 done 이라 해소됐다")
        self.assertTrue(out["ok"])
        self.assertEqual(1, len(out["consumed"]))
        self.assertEqual([], self._pending_ids())
        data = io.read_json(path, default={})
        self.assertTrue(data["consumed_at"])
        self.assertIn("해소", data["consumed_reason"])
        # 소비는 종료 사유를 **지우지 않는다** — 파일은 남고 근거만 덧붙는다.
        self.assertTrue(data["remaining_issues"])
        self.assertEqual("verify_fail", data["exit_kind"])
        # `pending_residue` 가 조회용으로 붙이는 `path` 가 파일에 새지 않는다.
        self.assertNotIn("path", data)

    def test_selector_only_touches_matching_entries(self):
        self._write("r_one")
        self._write("r_two")
        out = schedule.consume_residue(self.root, "r_two", "정리")
        self.assertTrue(out["ok"])
        self.assertEqual(["r_one"], self._pending_ids())
        self.assertEqual(1, out["remaining"])

    def test_all_consumes_every_pending_entry(self):
        self._write("r_one")
        self._write("r_two")
        out = schedule.consume_residue(self.root, "all", "빌드 재실행으로 전부 해소")
        self.assertEqual(2, len(out["consumed"]))
        self.assertEqual([], self._pending_ids())

    def test_file_name_selects_a_single_entry(self):
        path = self._write("r_one")
        self._write("r_two")
        out = schedule.consume_residue(self.root, os.path.basename(path), "정리")
        self.assertTrue(out["ok"])
        self.assertEqual(["r_two"], self._pending_ids())

    def test_unmatched_selector_is_not_a_silent_success(self):
        self._write("r_one")
        out = schedule.consume_residue(self.root, "r_없음", "정리")
        self.assertFalse(out["ok"])
        self.assertEqual([], out["consumed"])
        self.assertEqual(["r_one"], self._pending_ids())

    def test_reason_is_required(self):
        """사유 없는 소비는 종료 사유의 은폐다 — `--skip` 과 같은 규칙이다 (D-16)."""
        self._write("r_one")
        with self.assertRaises(ValueError):
            schedule.consume_residue(self.root, "all", "   ")
        self.assertEqual(["r_one"], self._pending_ids())

    def test_consuming_twice_does_not_double_count(self):
        self._write("r_one")
        schedule.consume_residue(self.root, "all", "정리")
        again = schedule.consume_residue(self.root, "all", "또 정리")
        self.assertFalse(again["ok"])
        self.assertEqual([], again["consumed"])


# ── D-16 / D-17 처분 ────────────────────────────────────────────────────────
class TestDisposition(SddTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)
        self.st = mkstate([task("T001", status="failed", ac=["AC-01"])])
        self.st["acs"] = [{"id": "AC-01", "title": "무엇", "must_pass": True, "status": "PASS"},
                          {"id": "AC-02", "title": "남", "must_pass": False, "status": "PASS"}]
        state.save(self.root, self.st, "test")

    def test_skip_requires_a_reason(self):
        with self.assertRaises(ValueError):
            schedule.skip(self.root, self.st, "T001", "   ")

    def test_skip_downgrades_bound_acs_to_unverified(self):
        out = schedule.skip(self.root, self.st, "T001", "외부 API 미배포")
        self.assertTrue(out["ok"])
        self.assertEqual(out["acs_unverified"], ["AC-01"])
        self.assertEqual(self.st["acs"][0]["status"], "UNVERIFIED")
        self.assertEqual(self.st["acs"][1]["status"], "PASS")
        self.assertEqual(state.get_task(self.st, "T001")["skipped_reason"], "외부 API 미배포")
        self.assertEqual(self.st["counters"]["tasks_skipped"], 1)
        self.assertIn("PR", out["pr_note"])

    def test_skip_refuses_already_done_tasks(self):
        state.set_task(self.st, "T001", status="done")
        self.assertFalse(schedule.skip(self.root, self.st, "T001", "그냥")["ok"])

    def test_adopt_requires_evidence(self):
        with self.assertRaises(ValueError):
            schedule.adopt(self.root, self.st, "T001", "")

    def test_adopt_rejects_nonzero_evidence(self):
        out = schedule.adopt(self.root, self.st, "T001", "exit 7")
        self.assertFalse(out["ok"])
        self.assertEqual(out["exit"], 7)
        self.assertEqual(state.get_task(self.st, "T001")["status"], "failed")

    def test_adopt_accepts_only_exit_zero(self):
        out = schedule.adopt(self.root, self.st, "T001", "echo 초록 && exit 0")
        self.assertTrue(out["ok"])
        record = state.get_task(self.st, "T001")
        self.assertEqual(record["status"], "adopted")
        self.assertTrue(record["adopted"])
        self.assertTrue(record["tdd_exempt"])
        self.assertEqual(record["adopted_evidence"]["exit"], 0)
        self.assertIn("PR", out["pr_note"])

    def test_unknown_tid_raises(self):
        with self.assertRaises(schedule.ScheduleError):
            schedule.skip(self.root, self.st, "T404", "사유")


# ── residue / 강등 ──────────────────────────────────────────────────────────
class TestResidueAndDegradation(SddTestCase):
    def test_residue_matches_the_schema(self):
        root = self.project(git_init=False)
        path = schedule.write_residue(root, FEATURE, "r_1", "deadlock",
                                      remaining=[schedule.issue("막힘", "고쳐라")],
                                      next_actions=["뭔가"])
        data = io.read_json(path)
        self.assertEqual(data["exit_kind"], "deadlock")
        self.assertEqual(data["goal_id"], "r_1")
        self.assertIsNone(data["consumed_at"])
        self.assertEqual(data["remaining_issues"][0]["severity"], "blocking")

    def test_degradations_are_never_silent(self):
        root = self.project(git_init=False)
        st = mkstate([task("T001")])
        state.save(root, st, "test")
        sch = schedule.Scheduler(root, FEATURE, config=project.load_config(root),
                                 run_id="r_d", st=st)
        sch._degrade("test", "무언가 강등됐다")
        self.assertEqual(len(sch.degradations), 1)
        on_disk = io.read_json(os.path.join(project.run_dir(root, "r_d"), "degradations.json"))
        self.assertEqual(on_disk[0]["message"], "무언가 강등됐다")


# ── H1: 아무것도 쓰지 않은 자식 ─────────────────────────────────────────────
class TestNoOpChild(IntegrateBase):
    """`checkout -B branch base` 때문에 게으른 자식의 브랜치는 base 그 자체다.

    base 는 언제나 HEAD 의 조상이라 A15 "이미 랜딩했는가" 검사가 **항상 참**이 되고,
    실측(수정 전)에서 아무 파일도 만들지 않은 자식이 verify 한 번 없이 `done` 이 되어
    `tasks_done` 를 올렸다. 관측 write-set 도 비어 있어 리스 게이트조차 통과했다.
    """

    def marker(self):
        return os.path.join(self.tmpdir, "verify-ran.marker")

    def test_a_child_that_wrote_nothing_fails_and_never_reaches_verify(self):
        self.lease()
        state.set_task(self.st, "T001", verify="touch %s; exit 0" % self.marker())
        out = self.sch.integrate("T001", {"files_written": []})
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["kind"], "no-op")
        self.assertEqual(state.get_task(self.st, "T001")["status"], "failed")
        self.assertEqual(self.st["counters"].get("tasks_done", 0), 0)
        self.assertNotIn("T001", self.sch.succeeded)
        self.assertFalse(os.path.exists(self.marker()), "no-op 인데 verify 를 돌렸다")
        self.assertTrue(self.sch.residue)

    def test_a_readonly_task_may_legitimately_write_nothing(self):
        """`writes:` 가 빈 태스크는 아무것도 안 남기는 것이 정상이다 — verify 가 판정한다."""
        self.lease([])
        state.set_task(self.st, "T001", writes=[], verify="exit 0")
        self.assertEqual(self.sch.integrate("T001", None)["outcome"], "done")

    def test_a_child_that_committed_something_is_unaffected(self):
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", verify="exit 0")
        self.assertEqual(self.sch.integrate("T001", None)["outcome"], "done")


# ── H3: 종료 순서 ───────────────────────────────────────────────────────────
class KillRecorder(FakeSpawn):
    """`kill_stray` 시점에 무장이 아직 살아 있었는지를 기록한다."""

    def __init__(self, root, survivors=()):
        super().__init__()
        self.root = root
        self.order = []
        self.survivors = list(survivors)

    def kill_stray(self, project_root, run_id):
        self.order.append(("kill_stray", project.armed(project_root) is not None))
        return ([{"file": "T001.pid.json", "key": "T001", "pid": 1, "action": "sigterm"}]
                + self.survivors)


class TestShutdownOrder(LoopBase):
    def scheduler_with(self, survivors=()):
        sch = self.scheduler([task("T001")])
        self.spawn = KillRecorder(self.root, survivors)
        schedule.spawn = self.spawn
        sch.armed_path = schedule.arm(self.root, "r_loop", os.getpid(), ttl_s=60)
        return sch

    def test_children_are_killed_before_the_guard_is_disarmed(self):
        """실측(수정 전): shutdown 이 disarm → release_all → gc 만 했다. `kill_stray` 는
        아예 호출되지 않았고, 무장이 먼저 사라져 살아남은 고아 자식이 훅의 fail-open
        경로로 들어가 **무제한 쓰기 권한**을 얻었다."""
        sch = self.scheduler_with()
        sch.shutdown()
        self.assertEqual([("kill_stray", True)], self.spawn.order,
                         "자식을 끊기 전에 무장이 이미 해제되어 있었다")
        self.assertIsNone(project.armed(self.root))            # 자식 확인 후에는 해제한다
        self.assertIn("child-killed", [d["kind"] for d in sch.degradations])

    def test_a_surviving_child_keeps_the_guard_armed(self):
        sch = self.scheduler_with(survivors=[{"key": "T002", "pid": 2, "action": "survived"}])
        sch.shutdown()
        self.assertIsNotNone(project.armed(self.root), "고아가 살아 있는데 무장을 풀었다")
        kinds = [d["kind"] for d in sch.degradations]
        self.assertIn("child-survived", kinds)
        self.assertIn("armed-kept", kinds)

    def test_shutdown_is_idempotent(self):
        sch = self.scheduler_with()
        sch.shutdown()
        sch.shutdown()
        self.assertEqual(1, len(self.spawn.order))

    def test_context_manager_cleans_up_on_keyboard_interrupt(self):
        sch = self.scheduler_with()
        with self.assertRaises(KeyboardInterrupt):
            with sch:
                raise KeyboardInterrupt()
        self.assertEqual([("kill_stray", True)], self.spawn.order)
        self.assertIsNone(project.armed(self.root))

    def test_execute_cleans_up_when_the_loop_explodes(self):
        sch = self.scheduler_with()

        def boom():
            raise KeyboardInterrupt()

        sch.boot = lambda: None
        sch.loop = boom
        with self.assertRaises(KeyboardInterrupt):
            sch.execute()
        self.assertEqual([("kill_stray", True)], self.spawn.order)


# ── H4: 디스패치 시점 베이스 ────────────────────────────────────────────────
class TestDispatchBase(LoopBase):
    def test_base_is_reinterpreted_at_dispatch_not_at_requeue(self):
        """실측(수정 전): requeue 가 못박아 둔 옛 base 로 재실행하면 그 사이 머지된 남의
        경로가 `diff base..HEAD` 에 섞여 재시도가 **언제나** lease-violation 이 됐다."""
        sch = self.scheduler([task("T001", base_sha="0" * 40, status="needs-rebase")])
        sch.st["integration_sha"] = "b" * 40
        sch._admit()
        self.assertEqual("b" * 40, self.pool.claims[-1]["base_sha"])
        self.assertEqual("b" * 40, state.get_task(sch.st, "T001")["base_sha"])

    def test_l3_pins_its_base_to_the_real_head(self):
        sch = self.scheduler([task("T001", isolation="L3", base_sha="0" * 40)])
        sch.st["integration_sha"] = "b" * 40
        self.git._head = "c" * 40
        sch._admit()
        self.assertEqual("c" * 40, state.get_task(sch.st, "T001")["base_sha"])


# ── H6: 되돌림 실패가 태스크를 가두지 않는다 ────────────────────────────────
class TestIntegrationStuck(IntegrateBase):
    def setUp(self):
        super().setUp()
        self.saved_revert = gitq.revert_merge
        gitq.revert_merge = lambda root, sha, mainline=1: gitq.GitResult(
            ("git", "revert"), 1, b"", b"simulated revert failure", root)
        self.addCleanup(lambda: setattr(gitq, "revert_merge", self.saved_revert))

    def test_a_failed_revert_leaves_the_task_runnable_and_records_the_observed_head(self):
        """`integrating` 인 채로 끝나면 그 태스크는 runnable 도 terminal 도 아니라
        다음 런이 SchedulerDeadlock 으로 즉사한다 (회복 경로가 손편집뿐이다)."""
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", verify="exit 1")
        with self.assertRaises(schedule.IntegrationError):
            self.sch.integrate("T001", None)
        record = state.get_task(self.st, "T001")
        self.assertIn(record["status"], state.RUNNABLE_STATES)
        self.assertEqual(self.st["integration_sha"], gitq.head(self.root),
                         "되돌리지 못한 머지 이전을 가리키면 재개가 미검증 머지 위에서 돈다")
        self.assertEqual(record["base_sha"], gitq.head(self.root))
        self.assertTrue(self.sch.keep_armed)
        self.assertIn("integration-stuck", [d["kind"] for d in self.sch.degradations])
        kinds = [io.read_json(p)["exit_kind"] for p in self.sch.residue]
        self.assertIn("integration_stuck", kinds)

    def test_the_guard_stays_armed_after_such_a_run(self):
        self.lease()
        self.touch("src/t001/a.py")
        state.set_task(self.st, "T001", verify="exit 1")
        self.sch.armed_path = schedule.arm(self.root, "r_test", os.getpid(), ttl_s=60)
        with self.assertRaises(schedule.IntegrationError):
            self.sch.integrate("T001", None)
        self.sch.shutdown()
        self.assertIsNotNone(project.armed(self.root),
                             "미검증 머지가 남았는데 무장을 풀면 다음 세션이 그 위에서 일한다")


class TestIntegratingReclaim(LoopBase):
    def test_an_integrating_leftover_is_reclaimed_like_running(self):
        sch = self.scheduler([task("T001", status="integrating")])
        sch._reclaim_running()
        self.assertEqual("pending", state.get_task(sch.st, "T001")["status"])
        self.assertIn("running-reclaimed", [d["kind"] for d in sch.degradations])


# ── M11 / M13 ───────────────────────────────────────────────────────────────
class TestStateSanity(LoopBase):
    def test_duplicate_tids_are_refused_at_boot(self):
        """중복 TID 는 `set_task` 가 첫 항목만 갱신하므로 두 번째가 영원히 pending 으로
        남아 **무한 스폰 루프**가 된다 (실측: 120초 타임아웃까지 계속 돌았다)."""
        sch = self.scheduler([task("T001"), task("T001", writes=["src/x/**"])])
        with self.assertRaises(schedule.ScheduleError) as caught:
            sch._assert_unique_tids()
        self.assertIn("T001", str(caught.exception))

    def test_empty_tid_is_refused(self):
        sch = self.scheduler([task("")])
        with self.assertRaises(schedule.ScheduleError):
            sch._assert_unique_tids()

    def test_the_loop_has_a_hard_round_limit(self):
        sch = self.scheduler([task("T001")])
        sch._round_limit = lambda: 2
        sch._admit = lambda: 1                    # 진행하지 않는 admission 을 흉내낸다
        with self.assertRaises(schedule.ScheduleError) as caught:
            sch.loop()
        self.assertIn("라운드", str(caught.exception))

    def test_a_lease_held_by_a_live_process_is_not_reclaimed_even_with_our_run_id(self):
        """같은 `SDD_RUN_ID` 를 가진 두 러너가 서로의 running 태스크를 뺏으면 살아 있는
        자식의 작업이 통째로 사라진다. 소유의 근거는 run_id 가 아니라 **프로세스 생존**이다.

        (리스에 `pid` 를 싣는 것은 `lib/leases.py` 몫이다 — 여기서는 그 필드가 있을 때의
         판정만 고정한다.)
        """
        child = conftest.subprocess.Popen([conftest.sys.executable, "-c",
                                           "import time;time.sleep(30)"])
        self.addCleanup(child.kill)
        path = conftest.make_lease(self.root, FEATURE, "T001", ["src/t001/**"],
                                   run_id="r_loop", pid=child.pid)
        sch = self.scheduler([task("T001", status="running", lease=path)])
        sch._reclaim_running()
        self.assertEqual("running", state.get_task(sch.st, "T001")["status"])
        self.assertIn("running-lease-live", [d["kind"] for d in sch.degradations])

    def test_a_lease_of_a_dead_process_is_still_reclaimed(self):
        path = conftest.make_lease(self.root, FEATURE, "T001", ["src/t001/**"],
                                   run_id="r_loop", pid=conftest.dead_pid())
        sch = self.scheduler([task("T001", status="running", lease=path)])
        sch._reclaim_running()
        self.assertEqual("pending", state.get_task(sch.st, "T001")["status"])


# ── 소스 규율 (D-33) ────────────────────────────────────────────────────────
class TestSourceDiscipline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(SCHEDULE_SRC, "r", encoding="utf-8") as handle:
            cls.src = handle.read()
        cls.tree = ast.parse(cls.src)

    def _string_constants(self):
        return [n.value for n in ast.walk(self.tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]

    def _called_names(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute):
                    names.add(func.attr)
                elif isinstance(func, ast.Name):
                    names.add(func.id)
        return names

    def test_no_git_reset_argv_anywhere(self):
        """산문의 '금지' 언급이 아니라 **실제 argv 토큰**이 없음을 단언한다 (D-33)."""
        offenders = [s for s in self._string_constants()
                     if s == "reset" or s.startswith("reset ") or s.startswith("--hard")]
        self.assertEqual(offenders, [], "git reset argv 가 소스에 있다: %r" % offenders)

    def test_revert_is_the_only_undo(self):
        called = self._called_names()
        self.assertIn("revert_merge", called)
        self.assertIn("merge_abort", called)

    def test_gitq_exposes_no_hard_reset_helper(self):
        self.assertFalse([n for n in dir(gitq) if "reset" in n.lower()])

    def test_observation_drives_the_gate_not_self_report(self):
        called = self._called_names()
        self.assertIn("changed_paths", called)
        self.assertIn("subset", called)

    def test_scheduler_never_spawns_a_wave_barrier(self):
        self.assertIn("wait_first", self._called_names())


if __name__ == "__main__":
    unittest.main()


class TestRetry(SddTestCase):
    """실패한 태스크를 다시 실행 대상으로 되돌린다.

    실측으로 드러난 구멍: 하네스 버그로 태스크가 실패하면 되살릴 방법이 **없었다.**
    `failed` 는 종료 상태라 `ready_tasks` 가 잡지 않고, 재컴파일은 `_merge_tasks` 가
    `status` 를 보존하므로 풀리지 않는다. 남은 것은 `--skip`("안 한다" — 사실과 다름)과
    `--adopt`("이미 됐다" — 거짓)뿐이었다. 둘 다 기록을 틀리게 만든다.
    """

    def setUp(self):
        super().setUp()
        self.root = self.project()
        self.st = mkstate([task("T001", writes=["a.py"], status="failed")])
        state.set_task(self.st, "T001", last_error="스키마 위반", attempts=1)
        state.save(self.root, self.st, "test")

    def test_failed_task_becomes_runnable_again(self):
        out = schedule.retry(self.root, self.st, "T001")
        self.assertTrue(out["ok"])
        self.assertEqual(("failed", "pending"), (out["from"], out["to"]))
        self.assertIn("T001", [t["tid"] for t in state.ready_tasks(self.st)])

    def test_attempts_survive_so_the_history_is_not_laundered(self):
        """몇 번 만에 됐는지가 남아야 한다. 재시도는 실패를 지우는 것이 아니다."""
        schedule.retry(self.root, self.st, "T001")
        self.assertEqual(1, state.get_task(self.st, "T001")["attempts"])
        self.assertIsNone(state.get_task(self.st, "T001")["last_error"])

    def test_done_tasks_are_refused(self):
        st = mkstate([task("T002", writes=["b.py"], status="done")])
        out = schedule.retry(self.root, st, "T002", save=False)
        self.assertFalse(out["ok"])
        self.assertIn("이미 종결", out["reason"])

    def test_unknown_tid_raises(self):
        with self.assertRaises(schedule.ScheduleError):
            schedule.retry(self.root, self.st, "T999", save=False)
