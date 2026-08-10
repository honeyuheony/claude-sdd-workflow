"""러너 CLI(`sdd`) + `lib/runner.py` 계약 테스트.

고정하는 것:
- 인자 파서: 불리언 플래그가 뒤 토큰을 삼키지 않는다(`--from-plan "cond"` 회귀).
- watch 폴링 프로토콜의 exit code 3종(0 진행 중 / 10 완료 / 20 실패)과 **crash 감지**.
- 출력은 JSON 1개. 루트 미해석은 exit 3.
- D-43 업데이트 판정: 사용자 수정본은 덮어쓰지 않는다.
- doctor 합성 자기시험이 실제로 write-guard 를 때려 deny 를 받아온다
  (검사 본체는 `lib/doctor.py` 이고 러너는 `cmd_doctor`/`cmd_update` 만 재노출한다).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from importlib.machinery import SourceFileLoader

from tests.conftest import (HOOKS_DIR, SddTestCase, await_cmdline, dead_pid,  # noqa: E402
                            isolated_env, make_project)

from lib import doctor, io, project, runner, schedule, spawn, state  # noqa: E402

CLI_PATH = os.path.join(HOOKS_DIR, "sdd")
#: `<repo>/template` — `install.sh` 가 읽는 템플릿 트리 루트 (`.claude/` 의 두 단계 위).
TEMPLATE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HOOKS_DIR)))


def load_cli():
    loader = SourceFileLoader("sdd_cli_under_test", CLI_PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestArgParser(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = load_cli()

    def test_bool_flag_does_not_swallow_next_token(self) -> None:
        """`--from-plan "cond"` 에서 조건이 플래그 값으로 먹히면 조건이 통째로 사라진다."""
        args, positional, _rest = self.cli.parse(["--from-plan", "python3 -c 'x'"])
        self.assertIs(True, args["from-plan"])
        self.assertEqual(["python3 -c 'x'"], positional)

    def test_value_flag_and_equals_form(self) -> None:
        args, _pos, _rest = self.cli.parse(["--feature", "001-a", "--ceiling=3"])
        self.assertEqual("001-a", args["feature"])
        self.assertEqual("3", args["ceiling"])

    def test_double_dash_passthrough_keeps_tokens(self) -> None:
        _args, _pos, rest = self.cli.parse(["run", "--", "python3", "-c", "print(1)"])
        self.assertEqual(["python3", "-c", "print(1)"], rest)

    def test_skip_takes_tid_or_stands_alone(self) -> None:
        args, _pos, _rest = self.cli.parse(["--skip", "T002", "--reason", "왜"])
        self.assertEqual("T002", args["skip"])
        args2, pos2, _r = self.cli.parse(["T002", "--skip", "--reason", "왜"])
        self.assertIs(True, args2["skip"])
        self.assertEqual(["T002"], pos2)

    def test_every_manifest_subcommand_is_dispatchable(self) -> None:
        expected = {"init", "plan-compile", "review", "build", "watch",
                    "verify", "close", "status", "doctor", "task",
                    "testlease", "abort", "config", "residue"}
        self.assertEqual(expected, set(self.cli.COMMANDS))
        for name, (handler, _detach) in self.cli.COMMANDS.items():
            target = "detect" if name == "init" else handler
            self.assertTrue(hasattr(runner, "cmd_%s" % target),
                            "runner.cmd_%s 가 없다 (%s)" % (target, name))
        # doctor 는 `lib/doctor.py` 로 떼어냈다. 디스패처는 `getattr(runner, "cmd_doctor")`
        # 로 찾으므로 재노출이 끊기면 `sdd doctor` 가 통째로 사라진다.
        self.assertIs(doctor.cmd_doctor, runner.cmd_doctor)
        self.assertIs(doctor.cmd_update, runner.cmd_update)


class TestUnknownFlagsAreRejected(SddTestCase):
    """알 수 없는 플래그는 침묵 무동작이 아니라 거부다.

    회귀 원형: `sdd build --retry T003`. `--retry` 는 `cmd_task` 만 읽는데 `cmd_build` 는
    쳐다보지도 않아, **아무 오류 없이 그냥 빌드가 돌았다**. 사용자는 재시도를 요청했다고
    믿는다. 오타(`--reson`)도 같은 경로로 전부 통과했다.
    """

    def setUp(self) -> None:
        super().setUp()
        self.cli = load_cli()
        self.reads, self.calls = self.cli.flag_tables()

    def allowed(self, name: str) -> set:
        handler, detachable = self.cli.COMMANDS[name]
        return self.cli.allowed_flags(self.reads, self.calls, handler, name, detachable)

    def run_cli(self, root, *argv):
        environ = dict(os.environ)
        environ.pop("SDD_PROJECT_DIR", None)
        environ["SDD_AUTONOMY"] = "assist"
        return subprocess.run([sys.executable, CLI_PATH] + list(argv), cwd=root, env=environ,
                              capture_output=True, text=True, timeout=120)

    def test_foreign_flag_from_another_command_is_rejected(self) -> None:
        proc = self.run_cli(self.project(), "build", "--retry", "T003")
        self.assertEqual(3, proc.returncode, proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(["retry"], payload["detail"]["unknown"])
        # 사용자가 바로 고칠 수 있어야 한다: 어디로 가야 하는지까지 말한다.
        self.assertEqual({"retry": ["task"]}, payload["detail"]["elsewhere"])
        self.assertIn("--ceiling", payload["error"])

    def test_flag_table_cache_is_keyed_by_source_content(self) -> None:
        """캐시는 **내용 해시**로 키를 잡는다 — 갈라질 수 없어야 한다.

        `flag_tables()` 는 CLI 호출마다 돌고 파싱이 29ms 다. `sdd status --line` 은
        **statusline 이 화면 갱신마다** 부르므로 그대로 두면 매 갱신에 그 값이 붙는다.
        캐시가 갈라지면 이 검사가 "허용된다" 고 거짓말하는데, 그것이 이 검사의 존재
        이유와 정면으로 어긋난다. 그래서 키를 소스 바이트 해시로 잡는다(`.pyc` 와 같은 원리).
        """
        blob, key = self.cli._source_blob()
        self.assertEqual(len(self.cli.FLAG_SOURCES), len(blob))

        # **추적 소스를 건드리지 않는다.** 임시 트리에 사본을 두고 `HERE` 만 갈아 끼운다 —
        # 이 레포는 자기 하네스를 dogfooding 하므로, 테스트가 중단되면(Ctrl-C·타임아웃·OOM)
        # 손상된 `runner.py` 를 **가드 훅이 그대로 실행한다.** 병렬 실행에서도 안전하지 않다.
        fake = os.path.join(self.tmpdir, "flagsrc")
        os.makedirs(os.path.join(fake, "lib"), exist_ok=True)
        for name in self.cli.FLAG_SOURCES:
            shutil.copyfile(os.path.join(HOOKS_DIR, "lib", name),
                            os.path.join(fake, "lib", name))
        saved = self.cli.HERE
        try:
            self.cli.HERE = fake
            _, base = self.cli._source_blob()
            probe = os.path.join(fake, "lib", self.cli.FLAG_SOURCES[0])
            with open(probe, "ab") as handle:
                handle.write(b"\n# cache key probe\n")
            _, changed = self.cli._source_blob()
            self.assertNotEqual(base, changed, "소스가 바뀌었는데 캐시 키가 같다")
        finally:
            self.cli.HERE = saved
        _, restored = self.cli._source_blob()
        self.assertEqual(key, restored, "추적 소스가 그대로여야 한다")

    def test_flag_table_cache_round_trips(self) -> None:
        """캐시에서 읽은 표가 파싱 결과와 같아야 한다 — 다르면 거부 판정이 갈린다."""
        reads, calls = self.cli.flag_tables()      # 캐시를 채운다
        again_reads, again_calls = self.cli.flag_tables()
        self.assertEqual(reads, again_reads)
        self.assertEqual(calls, again_calls)
        self.assertIn("cmd_build", reads)

    def test_unreadable_cache_falls_back_to_parsing(self) -> None:
        """캐시는 **최적화이지 권위가 아니다.** 깨져 있으면 조용히 파싱으로 떨어진다."""
        _, key = self.cli._source_blob()
        path = self.cli._cache_path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        reads, _calls = self.cli.flag_tables()     # 예외 없이 돌아야 한다
        self.assertIn("cmd_build", reads)

    def test_broken_install_still_emits_json_not_a_traceback(self) -> None:
        """`lib/` 이 없으면 `--help` 도 JSON 으로 실패해야 한다.

        실측 회귀: `--help` 분기만 `flag_tables()` 를 맨몸으로 불러 `FileNotFoundError`
        트레이스백이 stdout 을 비운 채 exit 1 로 끝났다. 이 파일은 docstring 첫 줄에서
        **stdout 에는 JSON 객체 1개만** 낸다고 못박고 있고, 호출부는 그것을 파싱한다.
        `check_flags` 에는 방어가 있었으므로 **한 쪽만 뚫린** 형태였다.
        """
        root = self.project()
        lone = os.path.join(root, "sdd")           # lib/ 이 곁에 없는 사본
        shutil.copyfile(CLI_PATH, lone)
        for argv in (["build", "--help"], ["build", "--retry", "T003"]):
            with self.subTest(argv=argv):
                proc = subprocess.run([sys.executable, lone] + argv, cwd=root,
                                      capture_output=True, text=True, timeout=120)
                self.assertNotIn("Traceback", proc.stderr, proc.stderr)
                payload = json.loads(proc.stdout)  # 파싱 실패하면 그 자체가 계약 위반이다
                self.assertFalse(payload["ok"])
                self.assertIn("허용 플래그를 소스에서 읽을 수 없다", payload["error"])

    def test_typo_flag_is_rejected(self) -> None:
        proc = self.run_cli(self.project(), "build", "--reson", "왜")
        self.assertEqual(3, proc.returncode, proc.stdout)
        self.assertEqual(["reson"], json.loads(proc.stdout)["detail"]["unknown"])

    def test_valid_invocation_still_passes(self) -> None:
        """거부가 정상 명령까지 끊으면 그건 고친 게 아니라 부순 것이다."""
        root = self.project()
        proc = self.run_cli(root, "status", "--line", "--json")
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])
        aborted = self.run_cli(root, "build", "--abort")
        self.assertEqual(0, aborted.returncode, aborted.stdout + aborted.stderr)

    def test_passthrough_after_double_dash_is_never_inspected(self) -> None:
        """`--` 뒤는 남의 명령줄이다. 거기 있는 `--retry` 를 우리 플래그로 읽지 않는다."""
        args, _pos, rest = self.cli.parse(["run", "--", "pytest", "--retry", "3"])
        self.assertEqual({}, args)
        self.assertEqual(["pytest", "--retry", "3"], rest)

    def test_documented_invocations_are_all_allowed(self) -> None:
        """README·커맨드 마크다운·훅 복구 문구가 인쇄하는 조합이 거부되면 안 된다."""
        for name, flags in (("build", ("feature", "detach", "resume", "abort", "skip", "reason")),
                            ("watch", ("run", "timeout")),
                            ("status", ("json", "line", "why", "feature")),
                            ("review", ("feature", "gate", "session")),
                            ("verify", ("feature", "detach", "fresh")),
                            ("plan-compile", ("feature", "no-write")),
                            ("doctor", ("repair", "update", "from")),
                            ("residue", ("consume", "reason")),
                            ("task", ("skip", "adopt", "retry", "evidence", "reason"))):
            allowed = self.allowed(name)
            for flag in flags:
                self.assertIn(flag, allowed, "sdd %s --%s 가 거부된다" % (name, flag))

    def test_only_the_scanned_modules_consume_ctx_flags(self) -> None:
        """허용 표는 `FLAG_SOURCES` 만 훑는다. 다른 모듈이 ctx 를 읽기 시작하면 표가 좁아진다.

        좁아진 표는 멀쩡한 플래그를 거부한다 — 이 전제가 깨지는 순간을 여기서 잡는다.
        """
        lib_dir = os.path.join(HOOKS_DIR, "lib")
        offenders = []
        for name in sorted(os.listdir(lib_dir)):
            if not name.endswith(".py") or name in self.cli.FLAG_SOURCES:
                continue
            with open(os.path.join(lib_dir, name), encoding="utf-8") as handle:
                text = handle.read()
            if re.search(r"\bctx\.(?:flag|opt|csv|num|args)\b", text):
                offenders.append(name)
        self.assertEqual([], offenders,
                         "ctx 소비처가 늘었다 — sdd 의 FLAG_SOURCES 에 추가하라")


class TestSpawnArgvIsUnambiguous(unittest.TestCase):
    """`--add-dir` 는 가변 인자다(claude 2.1.222 실측). 두 토큰으로 쓰면 프롬프트를 삼킨다.

    실측: `claude -p --add-dir <dir> "1+1은?"` → 빈 stdout + exit 1
          `Error: Input must be provided either through stdin or as a prompt argument`
          `claude -p --add-dir=<dir> "1+1은?"` → 정상 응답.
    이 회귀가 돌아오면 풀 빌드의 모든 구현자 자식이 즉사한다(증거 디렉토리는 항상 슬롯 밖이다).
    """

    def test_add_dir_cannot_swallow_the_prompt(self) -> None:
        from lib import spawn
        argv = spawn.build_argv("implementer", "프롬프트", add_dirs=["/abs/evidence"])
        self.assertEqual("프롬프트", argv[-1])
        self.assertNotIn("--add-dir", argv, "두 토큰 형태는 뒤 위치 인자를 삼킨다")
        self.assertIn("--add-dir=/abs/evidence", argv)


class TestNoBytecodeInTheTrackedTree(SddTestCase):
    """훅과 러너가 추적 트리 안에 `__pycache__` 를 만들면 안 된다.

    실측: 훅은 자식의 워크트리 슬롯 안에서 실행되므로 기본 동작이면 슬롯에
    `.claude/hooks/sdd/**/__pycache__/*.pyc` 가 생긴다. 통합 단계의 관측 write-set 검사가
    그것을 "선언되지 않은 경로" 로 잡아 **T001·T002 둘 다 lease-violation 으로 실패**했다.
    캐시를 끄는 것이 아니라 `PYTHONPYCACHEPREFIX` 로 자리를 옮긴다.
    """

    def _tree(self) -> str:
        dest = os.path.join(self.tmpdir, "hooks")
        shutil.copytree(HOOKS_DIR, dest,
                        ignore=shutil.ignore_patterns("__pycache__", "tests", ".pytest_cache"))
        return dest

    def _pyc(self, tree: str) -> list:
        return [os.path.join(base, name)
                for base, _dirs, files in os.walk(tree)
                for name in files if name.endswith(".pyc")]

    def test_dispatcher_leaves_no_pyc_behind(self) -> None:
        tree = self._tree()
        dispatcher = os.path.join(tree, "sdd-hook.sh")
        if not os.path.isfile(dispatcher) or not shutil.which("bash"):
            self.skipTest("sdd-hook.sh / bash 가 없다")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPYCACHEPREFIX"}
        proc = subprocess.run(["bash", dispatcher, "write-guard"], input="{}",
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._pyc(tree), [], "추적 트리 안에 .pyc 가 생겼다")

    def test_cli_leaves_no_pyc_behind(self) -> None:
        tree = self._tree()
        cli = os.path.join(tree, "sdd")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPYCACHEPREFIX"}
        env["SDD_PROJECT_DIR"] = self.project(git_init=False)
        subprocess.run([sys.executable, cli, "status"], capture_output=True, text=True, env=env)
        self.assertEqual(self._pyc(tree), [], "추적 트리 안에 .pyc 가 생겼다")


class TestStrayChildrenAreKillable(SddTestCase):
    """자식은 `start_new_session=True` 로 뜨므로 러너 pid 를 죽여도 살아남는다.

    실측: `sdd build --abort` 가 `killed:[<runner>,<runner>]` 를 내고 exit 한 뒤에도
    `claude -p --agent sdd-implementer` 자식 2개가 리스 없이 12초 넘게 계속 돌았다.
    pid 파일이 그 자식을 다시 찾을 유일한 단서다.
    """

    def setUp(self) -> None:
        super().setUp()
        from lib import spawn

        self.spawn = spawn
        self.root = self.project(git_init=False)
        self.dir = spawn.pidfile_dir(self.root, "r_test")
        os.makedirs(self.dir, exist_ok=True)

    def _pidfile(self, key: str, pid: int) -> str:
        path = os.path.join(self.dir, "%s%s" % (key, self.spawn.PID_SUFFIX))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"pid": pid, "key": key, "agent": "implementer"}, handle)
        return path

    def test_agent_records_a_pidfile_and_reap_clears_it(self) -> None:
        proc = self.spawn.agent(type="implementer", cwd=self.root, prompt="x",
                                project_root=self.root, run_id="r_test", key="T001",
                                cli=sys.executable)   # 인터프리터를 CLI 자리에 둔다(즉시 종료)
        path = proc.meta.get("pidfile")
        self.assertTrue(path and os.path.isfile(path), "자식 pid 파일이 없다")
        proc.popen.wait()
        self.spawn.reap(proc, proc.popen.returncode or 0)
        self.assertFalse(os.path.exists(path), "끝난 자식의 pid 파일은 잔재다")

    def test_kill_stray_reaps_a_live_child_process_group(self) -> None:
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time;time.sleep(120)  # --agent sdd-implementer"],
                                 start_new_session=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertTrue(await_cmdline(child.pid, spawn.PID_FINGERPRINT),
                        "자식이 exec 를 끝내지 못했다")
        self._pidfile("T001", child.pid)
        out = self.spawn.kill_stray(self.root, "r_test")
        self.assertEqual([item["action"] for item in out], ["sigterm"])
        # kill_stray 는 /proc 로 소멸을 확인한다. Popen 쪽 좀비 수확은 여기서 한다 —
        # poll() 만 보면 아직 wait 되지 않은 좀비를 "살아 있다" 로 오독한다.
        self.assertIsNotNone(child.wait(timeout=5), "자식이 살아남았다")

    def test_pid_reuse_does_not_kill_an_unrelated_process(self) -> None:
        other = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"],
                                 start_new_session=True)
        self.addCleanup(other.kill)
        self.assertTrue(await_cmdline(other.pid, "time.sleep(30)"),
                        "자식이 exec 를 끝내지 못했다")
        self._pidfile("T002", other.pid)
        out = self.spawn.kill_stray(self.root, "r_test")
        self.assertEqual([item["action"] for item in out], ["skipped-fingerprint-mismatch"])
        self.assertIsNone(other.poll(), "지문이 다른 프로세스를 죽였다")

    def test_dead_pid_is_reported_not_silently_dropped(self) -> None:
        self._pidfile("T003", dead_pid())
        self.assertEqual([item["action"] for item in self.spawn.kill_stray(self.root, "r_test")],
                         ["already-gone"])

    def test_missing_dir_is_empty_not_an_exception(self) -> None:
        self.assertEqual(self.spawn.kill_stray(self.root, "r_absent"), [])


class TestCtx(SddTestCase):
    def ctx(self, root: str, **args) -> runner.Ctx:
        return runner.Ctx(root, args, [], [])

    def test_feature_from_single_candidate(self) -> None:
        root = self.project()
        os.makedirs(os.path.join(root, ".sdd", "features", "001-only"))
        self.assertEqual("001-only", self.ctx(root).feature())

    def test_ambiguous_feature_is_an_error_not_a_guess(self) -> None:
        root = self.project()
        for name in ("001-a", "002-b"):
            os.makedirs(os.path.join(root, ".sdd", "features", name))
        with self.assertRaises(runner.RunnerError) as caught:
            self.ctx(root).feature()
        self.assertEqual(2, caught.exception.exit_code)

    def test_explicit_feature_wins(self) -> None:
        root = self.project()
        os.makedirs(os.path.join(root, ".sdd", "features", "001-only"))
        self.assertEqual("009-x", self.ctx(root, feature="009-x").feature())

    def test_degradation_is_recorded_not_swallowed(self) -> None:
        root = self.project()
        ctx = self.ctx(root)
        ctx.degrade("kind", "메시지", extra=1)
        self.assertEqual(["kind"], [d["kind"] for d in ctx.degradations])
        self.assertEqual({"extra": 1}, ctx.degradations[0]["detail"])


class TestWatchProtocol(SddTestCase):
    def ctx(self, root: str, run_id: str) -> runner.Ctx:
        return runner.Ctx(root, {"run": run_id, "timeout": "0", "poll": "0.01"}, [], [])

    def test_missing_progress_is_failure(self) -> None:
        root = self.project()
        payload, code = runner.cmd_watch(self.ctx(root, "nope"))
        self.assertEqual(runner.WATCH_FAILED, code)
        self.assertFalse(payload["ok"])

    def test_done_report_returns_10(self) -> None:
        root = self.project()
        runner._write_progress(root, "r1", {"state": "done", "pid": os.getpid()})
        with open(runner.report_path(root, "r1"), "w", encoding="utf-8") as handle:
            json.dump({"ok": True, "x": 1}, handle)
        payload, code = runner.cmd_watch(self.ctx(root, "r1"))
        self.assertEqual(runner.WATCH_DONE, code)
        self.assertEqual({"ok": True, "x": 1}, payload["report"])

    def test_done_but_report_not_ok_returns_20(self) -> None:
        """완료 신호만으로 성공이라고 접지 않는다 — 리포트의 ok 가 판정이다."""
        root = self.project()
        runner._write_progress(root, "r2", {"state": "done", "pid": os.getpid()})
        with open(runner.report_path(root, "r2"), "w", encoding="utf-8") as handle:
            json.dump({"ok": False}, handle)
        _payload, code = runner.cmd_watch(self.ctx(root, "r2"))
        self.assertEqual(runner.WATCH_FAILED, code)

    def test_running_with_live_pid_returns_0(self) -> None:
        root = self.project()
        runner._write_progress(root, "r3", {"state": "running", "pid": os.getpid()})
        payload, code = runner.cmd_watch(self.ctx(root, "r3"))
        self.assertEqual(runner.WATCH_RUNNING, code)
        self.assertEqual("running", payload["state"])
        self.assertIn("sdd watch --run r3", payload["next"])

    def test_dead_pid_without_completion_is_failure(self) -> None:
        """자식이 완료 신호 없이 사라지면 실패다. 침묵 성공 금지."""
        root = self.project()
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        runner._write_progress(root, "r4", {"state": "running", "pid": proc.pid})
        payload, code = runner.cmd_watch(self.ctx(root, "r4"))
        self.assertEqual(runner.WATCH_FAILED, code)
        self.assertEqual("crashed", payload["state"])

    def test_watch_requires_run_id(self) -> None:
        root = self.project()
        with self.assertRaises(runner.RunnerError):
            runner.cmd_watch(runner.Ctx(root, {}, [], []))


class TestPlanCompileMerge(unittest.TestCase):
    def test_recompile_preserves_execution_history(self) -> None:
        old = [{"tid": "T001", "status": "done", "attempts": 2, "merged_sha": "abc"}]
        new = [{"tid": "T001", "title": "새 제목", "writes": ["src/**"]},
               {"tid": "T002", "title": "신규"}]
        merged = runner._merge_tasks(old, new)
        self.assertEqual("done", merged[0]["status"])
        self.assertEqual(2, merged[0]["attempts"])
        self.assertEqual("새 제목", merged[0]["title"])       # plan 이 진실
        self.assertEqual("pending", merged[1]["status"])

    def test_recompile_preserves_the_pointer_to_child_results(self) -> None:
        """`result_ref` 는 자식 회신 원본으로 가는 **유일한** 포인터다.

        `_ledger` 가 `.sdd/run/<run_id>/results/<TID>.json` 에 자식 회신을 통째로 쓰고
        state 에는 이 상대 경로만 남는다. 보존 키에서 빠져 있는 동안은 재컴파일 한 번으로
        길이 사라졌다 — 파일은 디스크에 그대로 있는데 어느 태스크의 것인지 알 수 없게 된다.
        """
        ref = ".sdd/run/r20260808-221019-217055/results/T001.json"
        merged = runner._merge_tasks(
            [{"tid": "T001", "status": "done", "result_ref": ref}],
            [{"tid": "T001", "title": "새 제목"}])
        self.assertEqual(ref, merged[0].get("result_ref"))

    def test_acs_default_to_unverified(self) -> None:
        merged = runner._merge_acs([], [{"id": "AC-01"}])
        self.assertEqual("UNVERIFIED", merged[0]["status"])


class TestUpdateRules(SddTestCase):
    """D-43: `current_sha != deployed_sha` 는 사용자 수정본 — 절대 덮어쓰지 않는다.

    매니페스트는 `install.sh` 가 쓰는 자리(`<CFG>/hooks/sdd/manifest.json`)에 두고
    `files[].path` 도 설치기와 같은 **config 디렉토리 상대**로 적는다. 예전 픽스처는
    `<repo>/.sdd/manifest.json` + 루트 상대 경로였는데 그 조합을 만드는 코드는 없었다 —
    실측 회귀: 그래서 깨끗한 설치에서도 manifest 검사가 늘 FAIL 했고 `--update` 가 죽어 있었다.
    """

    REL = "hooks/sdd/lib/io.py"          # config 디렉토리 상대

    def _template_tree(self, path: str) -> str:
        """템플릿 트리의 표식은 `.claude/hooks/sdd/sdd-hook.sh` 다 (`cmd_update` 의 판정)."""
        hook = os.path.join(path, ".claude", "hooks", "sdd", "sdd-hook.sh")
        os.makedirs(os.path.dirname(os.path.join(path, ".claude", self.REL)), exist_ok=True)
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w", encoding="utf-8") as handle:
            handle.write("#!/usr/bin/env bash\n")
        return path

    def _install(self) -> str:
        root = self.project()
        dest = os.path.join(root, ".claude", self.REL)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"), dest)
        sha = doctor._sha256(dest)
        mpath = os.path.join(root, ".claude", "hooks", "sdd", "manifest.json")
        with open(mpath, "w", encoding="utf-8") as handle:
            json.dump({"schema": 3, "files": [{"path": self.REL, "template_sha": sha,
                                               "deployed_sha": sha, "mode": "644",
                                               "zone": "managed"}],
                       "user_zones": ["CLAUDE.md"]}, handle)
        return root

    def test_manifest_is_read_where_the_installer_writes_it(self) -> None:
        root = self._install()
        info = doctor._manifest_drift(runner.Ctx(root, {}, [], []))
        self.assertEqual(os.path.join(root, ".claude"), info["base"])
        self.assertEqual([], info["missing"], "경로 기준선이 어긋나면 전부 missing 으로 센다")

    def test_clean_file_is_not_reported_as_modified(self) -> None:
        root = self._install()
        info = doctor._manifest_drift(runner.Ctx(root, {}, [], []))
        self.assertTrue(info["ok"])
        self.assertEqual([], info["modified"])

    def test_user_edit_is_detected(self) -> None:
        root = self._install()
        with open(os.path.join(root, ".claude", self.REL), "a", encoding="utf-8") as handle:
            handle.write("\n# 사용자 수정\n")
        info = doctor._manifest_drift(runner.Ctx(root, {}, [], []))
        self.assertEqual([self.REL], info["modified"])

    def test_update_without_source_refuses_instead_of_no_op(self) -> None:
        root = self._install()
        with isolated_env(SDD_TEMPLATE_DIR=None):
            out = doctor.cmd_update(runner.Ctx(root, {}, [], []))
        self.assertFalse(out["ok"])
        self.assertIn("템플릿 소스", out["error"])

    def test_modified_file_gets_sidecar_and_survives(self) -> None:
        root = self._install()
        dest = os.path.join(root, ".claude", self.REL)
        with open(dest, "a", encoding="utf-8") as handle:
            handle.write("\n# 사용자 수정\n")
        # 템플릿 트리에서 config 상대 `hooks/…` 의 원본은 `.claude/hooks/…` 다.
        src = os.path.join(self.tmpdir, "src", "template")
        self._template_tree(src)
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"),
                        os.path.join(src, ".claude", self.REL))
        out = doctor.cmd_update(runner.Ctx(root, {"from": os.path.dirname(src)}, [], []))
        self.assertTrue(out["ok"], out)
        self.assertEqual([self.REL], out["sidecars"])
        self.assertTrue(os.path.isfile(dest + ".sdd-new"))
        with open(dest, encoding="utf-8") as handle:
            self.assertIn("# 사용자 수정", handle.read())

    def test_harness_repo_with_its_own_dotclaude_resolves_to_template_tree(self) -> None:
        """`--from <하네스 레포>` — 그 레포도 자기 개발용 `.claude/` 를 갖고 있다.

        실측 회귀: ".claude 가 있으면 그것이 템플릿 트리" 라는 어림짐작이 이 레포에서
        틀려서 `doctor --update --from <하네스 레포>` 가 설치본 62개를 지웠다.
        """
        src = os.path.join(self.tmpdir, "harness")
        os.makedirs(os.path.join(src, ".claude"), exist_ok=True)      # 레포 자신의 설정
        with open(os.path.join(src, ".claude", "settings.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        self._template_tree(os.path.join(src, "template"))
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"),
                        os.path.join(src, "template", ".claude", self.REL))
        root = self._install()
        out = doctor.cmd_update(runner.Ctx(root, {"from": src}, [], []))
        self.assertTrue(out["ok"], out)
        self.assertEqual(os.path.join(src, "template"), out["template"])
        self.assertEqual([], out["removed"])
        self.assertTrue(os.path.isfile(os.path.join(root, ".claude", self.REL)))

    def test_mass_orphan_refuses_instead_of_wiping_the_install(self) -> None:
        """원본을 과반 잃었으면 '은퇴' 가 아니라 '트리를 잘못 잡았다' 다 — 지우지 않는다."""
        root = self._install()
        extras = ("hooks/sdd/lib/plan.py", "hooks/sdd/lib/state.py")
        mpath = os.path.join(root, ".claude", "hooks", "sdd", "manifest.json")
        with open(mpath, encoding="utf-8") as handle:
            doc = json.load(handle)
        for extra in extras:
            path = os.path.join(root, ".claude", extra)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            doc["files"].append({"path": extra, "deployed_sha": doctor._sha256(path),
                                 "mode": "644", "zone": "managed"})
        with open(mpath, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        # 원본이 하나뿐인 트리 → 관리 파일 3개 중 2개가 고아다
        src = self._template_tree(os.path.join(self.tmpdir, "thin"))
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"),
                        os.path.join(src, ".claude", self.REL))
        out = doctor.cmd_update(runner.Ctx(root, {"from": src}, [], []))
        self.assertFalse(out["ok"], out)
        self.assertIn("아무것도 지우지 않았다", out["error"])
        for extra in extras:
            self.assertTrue(os.path.isfile(os.path.join(root, ".claude", extra)), extra)

    def test_renamed_files_are_reinstalled_not_just_deleted(self) -> None:
        """**이름이 바뀐 파일은 삭제만 되고 다시 생기지 않았다.**

        실측 회귀(코드 리뷰가 잡았다): 스킬을 `skills/sdd/<name>/` → `skills/sdd-<name>/`
        로 평탄화하자, 기존 설치본이 `doctor --update` 를 돌리면 옛 경로 8개가 "템플릿에서
        은퇴했다" 로 지워지고 새 경로는 매니페스트에 없어 설치되지 않아 **스킬이 0개**가
        됐다. 과반 바닥도 8/62 라 발동하지 않는다. F-37 이 고치려던 것의 정반대다.

        일반화하면 `cmd_update` 가 기존 매니페스트만 순회해서 **신규 파일을 영원히 배포하지
        못하는** 결함이다.
        """
        root = self._install()
        old_rel = "skills/sdd/terminology/SKILL.md"
        old_path = os.path.join(root, ".claude", old_rel)
        os.makedirs(os.path.dirname(old_path), exist_ok=True)
        with open(old_path, "w", encoding="utf-8") as handle:
            handle.write("---\nname: terminology\n---\n옛 스킬\n")
        mpath = os.path.join(root, ".claude", "hooks", "sdd", "manifest.json")
        with open(mpath, encoding="utf-8") as handle:
            doc = json.load(handle)
        doc["files"].append({"path": old_rel, "deployed_sha": doctor._sha256(old_path),
                             "mode": "644", "zone": "managed"})
        with open(mpath, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)

        # 템플릿에는 **새 경로만** 있다 (이름이 바뀐 상태)
        src = self._template_tree(os.path.join(self.tmpdir, "renamed"))
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"),
                        os.path.join(src, ".claude", self.REL))
        new_rel = "skills/sdd-terminology/SKILL.md"
        new_src = os.path.join(src, ".claude", new_rel)
        os.makedirs(os.path.dirname(new_src), exist_ok=True)
        with open(new_src, "w", encoding="utf-8") as handle:
            handle.write("---\nname: sdd-terminology\n---\n새 스킬\n")

        out = doctor.cmd_update(runner.Ctx(root, {"from": src}, [], []))
        self.assertTrue(out["ok"], out)
        self.assertIn(old_rel, out["removed"], "옛 경로가 정리되지 않았다")
        self.assertIn(new_rel, out.get("added") or [],
                      "이름이 바뀐 파일이 다시 설치되지 않았다 — 기능이 통째로 사라진다")
        self.assertTrue(os.path.isfile(os.path.join(root, ".claude", new_rel)))
        # 매니페스트에도 들어가야 다음 `--update` 가 그것을 관리한다
        with open(mpath, encoding="utf-8") as handle:
            paths = {e["path"] for e in json.load(handle)["files"]}
        self.assertIn(new_rel, paths)

    def test_user_placed_file_outside_manifest_is_not_overwritten(self) -> None:
        """신규 설치 가지가 사용자가 놓아 둔 파일을 덮으면 안 된다 — `.sdd-new` 로 병기한다."""
        root = self._install()
        src = self._template_tree(os.path.join(self.tmpdir, "newfile"))
        shutil.copyfile(os.path.join(HOOKS_DIR, "lib", "io.py"),
                        os.path.join(src, ".claude", self.REL))
        rel = "skills/sdd-terminology/SKILL.md"
        new_src = os.path.join(src, ".claude", rel)
        os.makedirs(os.path.dirname(new_src), exist_ok=True)
        with open(new_src, "w", encoding="utf-8") as handle:
            handle.write("템플릿 본문\n")
        mine = os.path.join(root, ".claude", rel)
        os.makedirs(os.path.dirname(mine), exist_ok=True)
        with open(mine, "w", encoding="utf-8") as handle:
            handle.write("내가 쓴 본문\n")

        out = doctor.cmd_update(runner.Ctx(root, {"from": src}, [], []))
        self.assertTrue(out["ok"], out)
        self.assertIn(rel, out["sidecars"])
        with open(mine, encoding="utf-8") as handle:
            self.assertEqual("내가 쓴 본문\n", handle.read())

    def test_repo_template_files_are_not_mistaken_for_deletions(self) -> None:
        """`hooks/sdd/repo-template/*` 는 템플릿에서 이름이 바뀐다.

        원본을 못 찾으면 `--update` 가 "템플릿에서 사라졌다" 로 읽고 지운다.
        """
        for rel, mapped in doctor.REPO_TEMPLATE_SOURCES.items():
            self.assertTrue(os.path.isfile(os.path.join(TEMPLATE_ROOT, mapped)),
                            "템플릿 원본이 없다: %s" % mapped)
            self.assertEqual(os.path.join(TEMPLATE_ROOT, mapped),
                             doctor._find_template_file(TEMPLATE_ROOT, rel))


class TestDoctorSelfTest(SddTestCase):
    """합성 자기시험은 진짜로 훅을 때린다 — 통과 여부를 훅의 stdout 으로만 판정한다."""

    def _installed(self) -> str:
        root = make_project(self.tmpdir, "installed")
        dest = os.path.join(root, ".claude", "hooks", "sdd")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copytree(HOOKS_DIR, dest,
                        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "tests"))
        os.chmod(os.path.join(dest, "sdd-hook.sh"), 0o755)
        return root

    @unittest.skipUnless(shutil.which("bash"), "bash 없음")
    def test_write_guard_denies_harness_self_modification(self) -> None:
        root = self._installed()
        result = doctor._self_test(runner.Ctx(root, {}, [], []))
        self.assertTrue(result["ok"], result)
        self.assertEqual("deny", result["decision"])
        self.assertEqual(0, result["exit"])

    def test_missing_dispatcher_is_a_failure(self) -> None:
        root = self.project()
        result = doctor._self_test(runner.Ctx(root, {}, [], []))
        self.assertFalse(result["ok"])


class TestDoctorNativeReview(SddTestCase):
    """네이티브 리뷰 커맨드 검사는 **정보성**이다 — 없다고 게이트를 닫지 않는다."""

    def test_level_is_never_warn_or_fail(self) -> None:
        root = self.project()
        checks = doctor.cmd_doctor(runner.Ctx(root, {}, [], []))["checks"]
        found = [c for c in checks if c["id"] == "native-review"]
        self.assertEqual(1, len(found), "native-review 검사가 없다")
        self.assertIn(found[0]["level"], ("ok", "info"))
        self.assertEqual(["code-review", "security-review"], found[0]["detail"]["commands"])

    def test_project_command_override_is_detected(self) -> None:
        root = self.project()
        cmds = os.path.join(root, ".claude", "commands")
        os.makedirs(cmds, exist_ok=True)
        for name in doctor.NATIVE_REVIEW_COMMANDS:
            with open(os.path.join(cmds, "%s.md" % name), "w", encoding="utf-8") as handle:
                handle.write("---\ndescription: x\n---\n")
        info = doctor._native_reviews(runner.Ctx(root, {}, [], []))
        self.assertTrue(info["ok"])
        self.assertEqual(sorted(doctor.NATIVE_REVIEW_COMMANDS), sorted(info["overrides"]))

    def test_info_is_counted_separately_from_ok(self) -> None:
        """info 를 ok 로 세면 '확인했다'는 거짓 주장이 된다."""
        out = doctor.cmd_doctor(runner.Ctx(self.project(), {}, [], []))
        summary = out["summary"]
        self.assertEqual(len(out["checks"]),
                         summary["ok"] + summary["warn"] + summary["fail"] + summary["info"])
        self.assertEqual(summary["info"], len(out["infos"]))


class TestDoctorCountsTheInstalledConfigDir(SddTestCase):
    """예산·이름충돌 검사는 **설치된 config 디렉토리**를 세야 한다.

    실측 회귀: 세 검사가 `ctx.root` 기준이라 유저 레벨 설치에서는 `<repo>/.claude/skills`
    가 없어 스킬·커맨드·에이전트가 전부 0 이 됐다. 프로젝트 스코프에서 6,312 B 로 세던 것이
    유저 레벨에서는 4,664 B 였다 — 가벼워진 것이 아니라 **세지 못한 것**이고, 그 상태로
    상한을 넘어도 `ok` 가 나온다. 그래서 이 테스트는 절대값이 아니라 **두 스코프가 같은
    숫자를 내는지**를 못박는다. 그것이 이 결함의 정의다.
    """

    #: description 바이트가 0 이면 "옮겼다" 와 "원래 비어 있었다" 를 구분할 수 없다.
    FILES = (("skills/sdd-engineering-discipline", "SKILL.md", "규율"),
             ("commands/sdd", "plan.md", "계획을 쓴다"),
             ("commands/sdd", "build.md", "빌드한다"),
             ("agents/sdd", "implementer.md", "구현자"))

    def _install_into(self, cfg: str) -> None:
        """config 디렉토리 하나에 하네스 모양을 만든다 — `hooks/sdd` 가 `config_dir` 의 표식."""
        os.makedirs(os.path.join(cfg, "hooks", "sdd"), exist_ok=True)
        for subdir, name, desc in self.FILES:
            path = os.path.join(cfg, subdir, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("---\ndescription: %s\n---\n본문\n" % desc)

    def _measure(self, root: str) -> dict:
        checks = {c["id"]: c for c in doctor.cmd_doctor(runner.Ctx(root, {}, [], []))["checks"]}
        budget, adoption = checks["budget:always-loaded"], checks["budget:adoption"]
        return {"skills": budget["detail"]["skills"], "commands": budget["detail"]["commands"],
                "agents": budget["detail"]["agents"], "cmd_files": adoption["detail"]["commands"]}

    def test_user_level_and_project_scope_count_the_same(self) -> None:
        project_root = self.project("scoped")
        self._install_into(os.path.join(project_root, ".claude"))
        scoped = self._measure(project_root)

        user_root = self.project("userlevel")
        user_cfg = os.path.join(self.tmpdir, "user-config")
        self._install_into(user_cfg)
        with isolated_env(CLAUDE_CONFIG_DIR=user_cfg):
            # `<repo>/.claude/hooks/sdd` 가 없으므로 `config_dir` 는 유저 레벨을 고른다.
            self.assertEqual(user_cfg, doctor.config_dir(user_root))
            user_level = self._measure(user_root)

        self.assertEqual(scoped, user_level,
                         "설치 스코프에 따라 예산 수치가 달라진다 — 같은 하네스인데 "
                         "한쪽은 세지 못하고 있다")
        for key in ("skills", "commands", "agents"):
            self.assertGreater(scoped[key], 0, "%s 를 하나도 세지 못했다 — 픽스처가 무의미하다" % key)
        self.assertEqual(2, scoped["cmd_files"])

    def test_name_conflict_looks_at_the_installed_config_dir(self) -> None:
        root = self.project()
        cfg = os.path.join(self.tmpdir, "user-config")
        self._install_into(cfg)
        with open(os.path.join(cfg, "commands", "sdd.md"), "w", encoding="utf-8") as handle:
            handle.write("---\ndescription: 남의 것\n---\n")
        with isolated_env(CLAUDE_CONFIG_DIR=cfg):
            conflicts = doctor._name_conflicts(runner.Ctx(root, {}, [], []))
        self.assertTrue([c for c in conflicts if c.startswith("이름 충돌")],
                        "유저 레벨 config 의 `sdd.md` 충돌을 놓쳤다: %s" % conflicts)


class TestRetiredConfigKeysAreNotSilent(SddTestCase):
    """제거된 기능의 config 키가 사용자 파일에 남으면 **경고한다.**

    `project._merge` 는 미지 키를 거부하지 않고 **보존만** 한다. 그래서 기능을 걷어내도
    사용자의 `.sdd/config.json` 에는 키가 그대로 남고, 사용자는 그것이 여전히 동작한다고
    믿는다 — 켜 두었던 강제가 경고 한 줄 없이 사라지는 것이다. 커버리지 게이트를 제거하면서
    실제로 생긴 상황이고, 이 하네스가 금지하는 침묵 강등이라 검사를 붙였다.

    **fail 이 아니라 warn 이다.** 아무 동작도 하지 않을 뿐 하네스를 깨뜨리지는 않는다.
    """

    def ctx(self, cfg):
        c = runner.Ctx(self.project(), {}, [], [])
        c.cfg = cfg
        return c

    def test_leftover_coverage_key_is_reported_with_a_migration_path(self) -> None:
        info = doctor._retired_config(self.ctx({"verify": {"coverage": {"enabled": True}}}))
        self.assertEqual(["verify.coverage"], info["found"])
        # 경고만 하고 어디로 가라고 말하지 않으면 사용자는 그대로 방치한다.
        self.assertIn("--cov-fail-under", info["hints"][0])

    def test_clean_config_is_ok(self) -> None:
        self.assertEqual([], doctor._retired_config(self.ctx({"verify": {"batch": []}}))["found"])

    def test_doctor_surfaces_it_as_warn_never_fail(self) -> None:
        root = self.project()
        io.write_json(os.path.join(root, ".sdd", "config.json"),
                      {"verify": {"coverage": {"enabled": True, "min": 80}}})
        checks = {c["id"]: c for c in doctor.cmd_doctor(runner.Ctx(root, {}, [], []))["checks"]}
        self.assertIn("config:retired", checks)
        self.assertEqual("warn", checks["config:retired"]["level"])
        self.assertEqual(["verify.coverage"], checks["config:retired"]["detail"]["found"])

    def test_every_retired_key_names_where_to_go(self) -> None:
        """목록에 새 키를 넣을 때 안내 없이 넣는 것을 막는다."""
        for key, hint in doctor.RETIRED_CONFIG_KEYS.items():
            with self.subTest(key=key):
                self.assertGreater(len(hint), 30, "%s 의 안내가 너무 짧다" % key)


class TestConfigExecKeysAreFrozenWhileArmed(SddTestCase):
    """시큐리티 리뷰에서 나온 강제 구간 탈출 경로를 닫는다.

    `verify.final`·`verify.batch`·`bootstrap.command` 의 값은 `subprocess.run(..., shell=True)`
    로 **그대로 실행된다**(`schedule.run_verify`). 그리고 이 셋은 모델이 고칠 수 있는 키다
    (결함 ⑥ — `sdd init` 이 쓴 config 를 모델이 못 고치던 문제를 그렇게 풀었다).

    문제는 무장 구간이다. `/sdd:build` 가 도는 동안이 이 하네스의 **유일한 실제 경계**인데,
    자식이 `sdd config set verify.final <임의 셸>` 한 줄이면 그 경계를 넘는다:
    `bash_guard` 는 이것을 리다이렉션으로도 인라인 스크립트로도 보지 않고, 파일을 쓰는 것은
    러너 프로세스라 `write_guard` 도 보지 못한다. 그 값을 잠시 뒤 **부모가** 리스 없이
    레포 루트에서 실행한다. 리스 범위·리다이렉션·인라인 스크립트 금지가 한 홉에 무의미해진다.

    그래서 키를 뺏는 대신 **무장 중에만 얼린다** — ⑥ 의 해법은 살리고 탈출로만 막는다.
    """

    def setUp(self) -> None:
        super().setUp()
        self.root = self.project()
        with open(os.path.join(self.root, ".sdd", "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": 2, "project": {"pr_base": "develop"},
                       "bootstrap": {"command": "true"},
                       "verify": {"final": "uv run pytest -q",
                                  "batch": [{"cmd": "uv run pytest -q", "test_lease": False}]}}, fh)

    def _set(self, key, value):
        return runner.cmd_config(runner.Ctx(self.root, {}, ["set", key, value], []))

    def test_exec_keys_are_settable_while_disarmed(self):
        """평시에는 그대로 고칠 수 있어야 한다 — ⑥ 의 해법을 되돌리지 않는다."""
        self.assertIsNone(project.armed(self.root))
        out = self._set("verify.final", "bash tests/run-all.sh")
        self.assertTrue(out["ok"])
        self.assertEqual("bash tests/run-all.sh", out["after"])

    def test_exec_keys_are_refused_while_armed(self):
        schedule.arm(self.root, "r_armed", os.getpid())
        for key, value in (("verify.final", "echo pwned"),
                           ("bootstrap.command", "echo pwned"),
                           ("verify.batch", '[{"cmd": "echo pwned"}]')):
            with self.assertRaises(runner.RunnerError, msg=key) as caught:
                self._set(key, value)
            self.assertEqual(2, caught.exception.exit_code)
        # 거부는 파일에 아무것도 남기지 않는다 — 일부만 반영되면 그게 더 나쁘다.
        cfg = project.load_config(self.root)
        self.assertNotIn("pwned", json.dumps(cfg, ensure_ascii=False))

    def test_non_exec_keys_still_work_while_armed(self):
        """무장 중이라고 전부 잠그지 않는다. 실행되지 않는 값은 그대로 둔다."""
        schedule.arm(self.root, "r_armed", os.getpid())
        out = self._set("project.pr_base", "main")
        self.assertTrue(out["ok"])
        self.assertEqual("main", out["after"])

    def test_unreadable_enforce_record_refuses_fail_closed(self):
        """무장 여부를 **알 수 없으면** 거부한다. 모르는 것을 통과로 접지 않는다."""
        with open(project.enforce_path(self.root), "w", encoding="utf-8") as handle:
            handle.write("{ 이건 JSON 이 아니다")
        with self.assertRaises(runner.RunnerError):
            self._set("verify.final", "echo pwned")


class TestCliProcess(SddTestCase):
    """실제 프로세스로 돌려 출력 계약(JSON 1개)과 exit code 를 확인한다."""

    def run_cli(self, root, *argv, **env):
        environ = dict(os.environ)
        environ.pop("SDD_PROJECT_DIR", None)
        environ["SDD_AUTONOMY"] = env.pop("SDD_AUTONOMY", "assist")
        environ.update({k: v for k, v in env.items() if v is not None})
        return subprocess.run([sys.executable, CLI_PATH] + list(argv), cwd=root, env=environ,
                              capture_output=True, text=True, timeout=120)

    def test_status_emits_exactly_one_json_object(self) -> None:
        root = self.project()
        proc = self.run_cli(root, "status")
        self.assertEqual(0, proc.returncode, proc.stderr)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(1, len(lines), proc.stdout)
        payload = json.loads(lines[0])
        self.assertTrue(payload["ok"])
        self.assertEqual(os.path.realpath(root), payload["root"])

    def test_residue_lists_pending_without_arguments(self) -> None:
        root = self.project()
        proc = self.run_cli(root, "residue")
        self.assertEqual(0, proc.returncode, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(0, payload["pending"])
        self.assertEqual([], payload["list"])

    def test_residue_consume_without_reason_exits_2(self) -> None:
        """사유 없는 소비는 종료 사유의 은폐다 — 조용히 성공시키지 않는다 (D-16)."""
        root = self.project()
        proc = self.run_cli(root, "residue", "--consume", "all")
        self.assertEqual(2, proc.returncode, proc.stdout)
        self.assertIn("reason", json.loads(proc.stdout)["error"])

    def test_residue_consume_marks_the_file(self) -> None:
        root = self.project()
        path = schedule.write_residue(root, "001-x", "r_cli", "verify_fail",
                                      remaining=[schedule.issue("무엇", "어떻게")])
        proc = self.run_cli(root, "residue", "--consume", "r_cli", "--reason", "재실행으로 해소")
        self.assertEqual(0, proc.returncode, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(0, payload["remaining"])
        self.assertTrue(json.loads(open(path, encoding="utf-8").read())["consumed_at"])

    def test_build_abort_runs_before_feature_resolution(self) -> None:
        """`sdd build --abort` 는 feature 가 모호해도 정리한다.

        정리가 가장 필요한 상황이 정확히 **진행 중인 feature 두 개 + 새 세션**이다.
        예전에는 `cmd_build` 가 `ctx.feature()` 를 먼저 불러 그 상황에서만 exit 2 로
        죽었다 — 복구 경로가 복구가 필요한 순간에 실패했다. `cmd_abort` 는 feature 를
        optional 로 다루므로 순서만 뒤집으면 된다.
        """
        root = self.project()
        for name in ("001-a", "002-b"):
            os.makedirs(os.path.join(root, "specs", name), exist_ok=True)
        # 대조군: 같은 모호함에서 `build` 자체는 여전히 exit 2 로 끊긴다.
        plain = self.run_cli(root, "build")
        self.assertEqual(2, plain.returncode, plain.stdout)
        proc = self.run_cli(root, "build", "--abort")
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("run_id", payload)

    def test_unresolvable_root_exits_3_with_json(self) -> None:
        proc = self.run_cli(self.tmpdir, "status")
        self.assertEqual(3, proc.returncode)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_unknown_subcommand_exits_2(self) -> None:
        root = self.project()
        proc = self.run_cli(root, "frobnicate")
        self.assertEqual(2, proc.returncode)
        self.assertIn("frobnicate", json.loads(proc.stdout)["error"])

    def test_status_line_is_the_documented_non_json_output(self) -> None:
        root = self.project()
        proc = self.run_cli(root, "status", "--line")
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("│", proc.stdout)
        with self.assertRaises(ValueError):
            json.loads(proc.stdout)

    def test_state_json_writer_is_the_runner(self) -> None:
        """plan-compile 이 state 를 만든다 = 러너가 유일한 writer (D-07)."""
        root = self.project()
        feature = "001-x"
        spec = os.path.join(root, "specs", feature)
        os.makedirs(spec, exist_ok=True)
        shutil.copyfile(os.path.join(os.path.dirname(__file__), "..", "testdata", "globs.json"),
                        os.path.join(spec, "unused.json"))
        with open(os.path.join(spec, "plan.md"), "w", encoding="utf-8") as handle:
            handle.write(_MINIMAL_PLAN)
        proc = self.run_cli(root, "plan-compile", "--feature", feature)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"], payload.get("errors"))
        st = state.load(root, feature)
        self.assertEqual("runner:plan-compile", st["updated_by"])
        self.assertEqual(["T001"], [t["tid"] for t in st["tasks"]])
        self.assertEqual("pending", st["tasks"][0]["status"])


_MINIMAL_PLAN = """---
feature: 001-x
title: 최소 계획
---

# X

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 최소 동작 | 테스트 픽스처 |
| **안 한다** | 그 외 전부 | 최소 계획이다 |

### Acceptance Criteria

#### AC-01: 동작한다
- **WHEN** 돌리면
- **THE SYSTEM SHALL** 통과한다
- `verify:` python3 -c "print(1)"
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

## Part 2: Technical Design

| 파일 | 변경 유형 | 설명 |
|---|---|---|
| src/x.py | Modify | . |

## Part 3: Tasks

### Phase 1: 하나
- [ ] [T001] 무언가 한다
  - writes: src/x.py
  - verify: python3 -c "print(1)"
  - ac: AC-01
  - isolation: L1

## Part 4: Risks & Verification
- 없음
"""


_ISOLATION_PLAN = """---
feature: 001-x
title: 격리 티어 픽스처
---

# X

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 티어 계산의 입력을 준다 | 테스트 픽스처 |
| **안 한다** | 그 외 전부 | 최소 계획이다 |

### Acceptance Criteria

#### AC-01: 동작한다
- **WHEN** 돌리면
- **THE SYSTEM SHALL** 통과한다
- `verify:` python3 -c "print(1)"
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

## Part 2: Technical Design

| 파일 | 변경 유형 | 설명 |
|---|---|---|
| tests/conftest.py | Modify | . |

## Part 3: Tasks

### Phase 1: 하나
- [ ] [T001] 픽스처를 쓰는 테스트를 고친다
  - writes: tests/**
  - verify: python3 -c "print(1)"
  - ac: AC-01

- [ ] [T002] 순수 파이썬만 고친다
  - writes: src/pure.py
  - verify: python3 -c "print(1)"
  - ac: AC-01

## Part 4: Risks & Verification
- 없음
"""


class TestIsolationEvidenceReachesTheCompiler(SddTestCase):
    """T003/AC-04: 러너가 픽스처 증거를 모아 `plan.compile()` 에 넘긴다.

    `plan.isolation_for` 는 순수 함수라 파일시스템을 보지 못한다. 증거 수집은 러너의 몫이고,
    그 배선이 끊기면 규칙 3·4 가 **항상 거짓**이 되어 모든 태스크가 조용히
    `computed:no-evidence` L1 로 접힌다 — 티어를 계산한 척하면서 효과는 없는 상태다.
    이 클래스는 그 배선이 실제로 살아 있는지를 컴파일 산출물로 실측한다.
    """

    def _write(self, root: str, rel: str, body: str) -> None:
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)

    def _plan(self, root: str, feature: str = "001-x") -> None:
        self._write(root, "specs/%s/plan.md" % feature, _ISOLATION_PLAN)

    def _docker_project(self, **kwargs) -> str:
        root = self.project(**kwargs)
        self._write(root, "tests/conftest.py",
                    "import pytest\n\n\n@pytest.fixture()\ndef db_session():\n    yield None\n")
        self._plan(root)
        return root

    def _compile(self, root: str, **args):
        ctx = runner.Ctx(root, dict({"feature": "001-x"}, **args), [], [])
        return ctx, runner.cmd_plan_compile(ctx)

    def _tasks(self, out) -> dict:
        return {t["tid"]: t for t in out["tasks"]}

    def test_plan_compile_passes_fixture_evidence_to_the_compiler(self) -> None:
        root = self._docker_project()
        _ctx, out = self._compile(root)
        self.assertTrue(out["ok"], out["errors"])
        task = self._tasks(out)["T001"]
        self.assertEqual("L2", task["isolation"])
        self.assertEqual("computed:docker-fixture:db_session", task["isolation_source"])

    def test_root_conftest_net_catches_tasks_without_a_fixture_hit(self) -> None:
        # Part 4 의 미탐 위험을 막는 그물이 규칙 4 다. "실제로 작동하는지 T003 에서 실측한다".
        root = self._docker_project()
        _ctx, out = self._compile(root)
        task = self._tasks(out)["T002"]
        self.assertEqual("L2", task["isolation"])
        self.assertEqual("computed:docker-default", task["isolation_source"])

    def test_scanned_project_without_fixtures_is_default_not_no_evidence(self) -> None:
        # 증거를 모았는데 히트가 없는 것과 증거가 아예 없는 것은 다른 사실이다.
        root = self.project()
        self._write(root, "tests/test_pure.py", "def test_ok():\n    assert True\n")
        self._plan(root)
        _ctx, out = self._compile(root)
        for task in out["tasks"]:
            self.assertEqual("L1", task["isolation"])
            self.assertEqual("computed:default", task["isolation_source"],
                             "증거를 모았으면 no-evidence 가 아니라 default 여야 한다")

    def test_no_task_keeps_computed_pending_in_written_state(self) -> None:
        """AC-04 회귀 가드 — 산출물(state.json)에 `computed:pending` 이 0건이다."""
        root = self._docker_project()
        _ctx, out = self._compile(root)
        self.assertTrue(out["written"])
        for task in state.load(root, "001-x")["tasks"]:
            source = task["isolation_source"]
            self.assertNotEqual("computed:pending", source)
            self.assertTrue(source == "declared" or source.startswith(("computed:", "escalated:")),
                            source)
            self.assertIn(task["isolation"], ("L0", "L1", "L2", "L3"))

    def test_fixture_scan_off_skips_the_walk(self) -> None:
        root = self._docker_project(config={"isolation": {"fixture_scan": False}})
        collect = getattr(runner, "_isolation_evidence", None)
        self.assertIsNotNone(collect, "runner._isolation_evidence 가 없다 — 증거 수집이 미구현이다")
        ctx, out = self._compile(root)
        self.assertFalse(collect(ctx)["scanned"], "스캔을 껐는데 트리를 걸었다")
        for task in out["tasks"]:
            self.assertEqual("computed:fixture-scan-off", task["isolation_source"])

    def test_scan_failure_degrades_conservatively_and_says_so(self) -> None:
        """증거 **실패**는 부재와 다르다 — 문서대로 L2 보수적 강등이고 침묵하지 않는다."""
        root = self._docker_project()

        def boom(*_args, **_kwargs):
            raise OSError("스캔 실패")

        saved = runner._docker_fixture_scan
        runner._docker_fixture_scan = boom
        try:
            _ctx, out = self._compile(root)
        finally:
            runner._docker_fixture_scan = saved
        for task in out["tasks"]:
            self.assertEqual("L2", task["isolation"])
            self.assertEqual("computed:scan-failed", task["isolation_source"])
        self.assertTrue([d for d in out["degradations"] if "fixture-scan" in d["kind"]],
                        out["degradations"])

    def test_preview_does_not_walk_the_tree(self) -> None:
        """`--no-write` 미리보기는 증거를 모으지 않는다 (Part 2: 부재 ≠ 실패).

        미리보기 티어가 기록된 티어와 달라지는 값을 치르지만, 그 사실이 경고로 남는다.
        여기서 스캔을 돌리면 미리보기가 레포 전체를 걷게 되고, Part 4 의 무효화 신호
        ("plan-compile 이 눈에 띄게 느려진다")를 미리보기가 상시로 때린다.
        """
        root = self._docker_project()
        _ctx, out = self._compile(root, **{"no-write": True})
        self.assertFalse(out["written"])
        for task in out["tasks"]:
            self.assertEqual("computed:no-evidence", task["isolation_source"])


class TestManifestDriftExcludesUserZones(SddTestCase):
    """사용자 소유 구역의 편집은 드리프트가 아니다.

    실측 회귀(docparse 설치): `.sdd/config.json` 과 `.sdd/glossary.md` 를 프로젝트에
    맞게 고치자 doctor 가 그것을 manifest 드리프트로 WARN 했다. 사용자에게 고치라고
    준 파일을 고쳤다고 경고하면 그 경고는 상시 켜지고, 상시 켜진 경고는 무시된다.
    """

    def _manifest(self, root, entries, zones):
        from lib import io as _io
        # 설치기와 같은 자리·같은 경로 기준선(config 디렉토리)을 쓴다.
        _io.write_json(os.path.join(root, ".claude", "hooks", "sdd", "manifest.json"),
                       {"schema": 3, "harness_version": "t", "files": entries,
                        "user_zones": zones})

    def test_user_zone_edits_are_reported_separately(self):
        from lib import doctor as _doctor
        root = self.project()
        for rel, body in (("settings.json", "{}"), ("commands/sdd/x.md", "managed")):
            path = os.path.join(root, ".claude", rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w", encoding="utf-8").write(body)
        entries = [{"path": "settings.json", "deployed_sha": "stale", "zone": "user"},
                   {"path": "commands/sdd/x.md", "deployed_sha": "stale", "zone": "managed"}]
        self._manifest(root, entries, ["settings.json"])
        drift = _doctor._manifest_drift(_Ctx(root))
        self.assertEqual(["commands/sdd/x.md"], drift["modified"])
        self.assertEqual(["settings.json"], drift["user_modified"])


class _Ctx:
    def __init__(self, root):
        self.root = root


if __name__ == "__main__":
    unittest.main()


class TestConfigSet(SddTestCase):
    """`sdd config set` — `.sdd/**` 를 못 고치던 구멍을 러너가 닫되 가드를 약화시키지 않는다.

    실측 배경: `sdd init` 은 uv+`src/` 를 전제한 기본값을 쓰고 `sdd init detect` 는 올바른
    값을 알아내지만 **제안만** 한다. 모델은 `.sdd/**` 를 못 쓰므로 적용할 주체가 없었고
    사용자가 JSON 을 손으로 고쳐야 했다. 탐지는 되는데 적용 경로가 없었다.
    """

    def ctx(self, *argv):
        return runner.Ctx(self.root, {}, list(argv), [])

    def setUp(self):
        super().setUp()
        self.root = self.project()
        with open(os.path.join(self.root, ".sdd", "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": 2, "verify": {"final": "uv run pytest -q", "batch": [
                {"cmd": "uv run pytest -q", "test_lease": False}]}}, fh)

    def test_set_writes_and_reports_the_change(self):
        out = runner.cmd_config(self.ctx("set", "verify.final", "bash tests/run-all.sh"))
        self.assertTrue(out["ok"])
        self.assertTrue(out["changed"])
        self.assertEqual("uv run pytest -q", out["before"])
        self.assertEqual("bash tests/run-all.sh", out["after"])
        got = runner.cmd_config(self.ctx("get", "verify.final"))["value"]
        self.assertEqual("bash tests/run-all.sh", got)

    def test_json_values_are_parsed(self):
        runner.cmd_config(self.ctx(
            "set", "verify.batch", '[{"cmd": "bash tests/run-all.sh", "test_lease": false}]'))
        got = runner.cmd_config(self.ctx("get", "verify.batch"))["value"]
        self.assertEqual([{"cmd": "bash tests/run-all.sh", "test_lease": False}], got)

    def test_keys_outside_the_allowlist_are_refused(self):
        """안전 바닥은 사람만 바꾼다. 모델이 자기 상한을 올릴 수 있으면 상한이 아니다."""
        for key, value in (("budget.run_usd", "999"),
                           ("isolation.shared_build_paths", "[]"),
                           ("defaults.budget.tool_calls", "99999")):
            with self.subTest(key=key):
                with self.assertRaises(runner.RunnerError) as caught:
                    runner.cmd_config(self.ctx("set", key, value))
                self.assertIn("사람이", str(caught.exception))

    def test_weakening_verification_is_refused(self):
        """허용목록만으로는 부족하다 — 빈 배치는 검증을 공허하게 만든다."""
        for key, value in (("verify.batch", "[]"),
                           ("verify.batch", '[{"test_lease": false}]'),
                           ("verify.final", '""'),
                           ("concurrency.max", "0")):
            with self.subTest(key=key, value=value):
                with self.assertRaises(runner.RunnerError):
                    runner.cmd_config(self.ctx("set", key, value))
        # 거부됐으면 파일도 그대로여야 한다 (부분 적용 금지)
        self.assertEqual("uv run pytest -q",
                         runner.cmd_config(self.ctx("get", "verify.final"))["value"])

    def test_get_without_path_returns_whole_config(self):
        out = runner.cmd_config(self.ctx("get"))
        self.assertEqual(2, out["value"]["schema"])
        self.assertIn("verify.final", out["settable"])

    def test_existing_string_type_is_respected(self):
        """`config set bootstrap.command true` 는 셸 명령 `true` 다. 불리언이 아니다.

        실측 회귀: JSON 을 먼저 시도하는 편의가 문자열 자리에 불리언을 밀어 넣었다.
        """
        runner.cmd_config(self.ctx("set", "verify.final", "true"))
        self.assertEqual("true", runner.cmd_config(self.ctx("get", "verify.final"))["value"])

    def test_json_still_works_where_the_type_is_not_a_string(self):
        runner.cmd_config(self.ctx("set", "concurrency.max", "3"))
        self.assertEqual(3, runner.cmd_config(self.ctx("get", "concurrency.max"))["value"])


class TestLenientResultParsing(unittest.TestCase):
    """실측(빌드 1회, 자식 4개 중 **2개**): 스키마 제목이 펜스 **안**에 들어와 결과가 폐기됐다.

        ```json
        TASK_RESULT
        {"tid": "T003", "status": "done", …}
        ```

    두 태스크 모두 작업이 완결돼 있었다 — 파일을 썼고 RED 증거도 있었다. 그런데 이 한 줄
    때문에 통째로 버려졌고 각각 $0.75 였다. `--json-schema` 는 CLI 가 강제해 주지 않으므로
    (F-23) 앞뒤 산문을 버리고 바깥 괄호 쌍만 읽는다. **형식이 아니라 내용의 검증은
    러너가 파싱 뒤에 어차피 한다.**
    """

    @staticmethod
    def _envelope(result: str) -> str:
        return json.dumps({"subtype": "success", "is_error": False, "result": result})

    def test_title_line_inside_the_fence_is_tolerated(self):
        body = '```json\nTASK_RESULT\n{"tid": "T003", "status": "done"}\n```'
        result, _env, error = spawn.parse_output(self._envelope(body))
        self.assertIsNone(error)
        self.assertEqual("T003", result["tid"])

    def test_prose_around_the_object_is_tolerated(self):
        body = '아래가 결과다.\n\n{"tid": "T009", "status": "blocked"}\n\n이상.'
        result, _env, error = spawn.parse_output(self._envelope(body))
        self.assertIsNone(error)
        self.assertEqual("blocked", result["status"])

    def test_clean_json_still_works(self):
        result, _env, error = spawn.parse_output(self._envelope('{"tid": "T001"}'))
        self.assertIsNone(error)
        self.assertEqual("T001", result["tid"])

    def test_garbage_is_still_a_schema_violation(self):
        """관대함에는 바닥이 있다. 괄호가 안 맞으면 추측으로 복구하지 않는다."""
        for body in ("결과를 못 냈다", "{여기는 JSON 이 아니다", "```json\n{,,,}\n```"):
            with self.subTest(body=body[:20]):
                result, _env, error = spawn.parse_output(self._envelope(body))
                self.assertIsNone(result)
                self.assertIn("스키마 위반", error)
