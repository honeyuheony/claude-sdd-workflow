"""테스트 공용 픽스처: 임시 프로젝트/워크트리, 훅 stdin 주입, 환경 격리.

pytest 와 `python3 -m unittest` 양쪽에서 쓰인다. unittest 는 conftest 를 자동 로딩하지
않으므로 각 테스트 파일이 이 모듈을 명시적으로 import 한다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from io import StringIO
from typing import Any, Dict, Iterator, Optional

HOOKS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

TESTDATA_DIR = os.path.join(HOOKS_DIR, "testdata")

SDD_ENV_KEYS = ("SDD_PROJECT_DIR", "SDD_LEASE", "SDD_ROOT", "SDD_RUN_ID", "SDD_TID",
                "SDD_EVIDENCE_DIR", "SDD_AUTONOMY", "CLAUDE_PROJECT_DIR")


def testdata(name: str) -> Any:
    with open(os.path.join(TESTDATA_DIR, name), "r", encoding="utf-8") as handle:
        return json.load(handle)


# 이름이 `test` 로 시작하므로 pytest 가 테스트 함수로 오인해 수집한다(인자 `name` 을
# 픽스처로 찾다 ERROR). 헬퍼임을 명시해 수집에서 제외한다. unittest 에는 영향이 없다.
testdata.__test__ = False


@contextmanager
def isolated_env(**overrides: Optional[str]) -> Iterator[Dict[str, str]]:
    saved = {k: os.environ.get(k) for k in set(SDD_ENV_KEYS) | set(overrides)}
    for key in SDD_ENV_KEYS:
        os.environ.pop(key, None)
    for key, value in overrides.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield os.environ
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(("git", "-C", root) + args, capture_output=True, text=True)


def make_project(base: str, name: str = "proj", *, git_init: bool = True,
                 config: Optional[dict] = None) -> str:
    """`.sdd/.root` 마커를 가진 프로젝트 루트를 만든다 (D-18)."""
    root = os.path.realpath(os.path.join(base, name))
    os.makedirs(os.path.join(root, ".sdd", "run"), exist_ok=True)
    os.makedirs(os.path.join(root, ".sdd", "leases"), exist_ok=True)
    with open(os.path.join(root, ".sdd", ".root"), "w", encoding="utf-8") as handle:
        handle.write(root + "\n")
    if config is not None:
        with open(os.path.join(root, ".sdd", "config.json"), "w", encoding="utf-8") as handle:
            json.dump(config, handle)
    if git_init and shutil.which("git"):
        git(root, "init", "-q")
        git(root, "config", "user.email", "sdd@example.com")
        git(root, "config", "user.name", "sdd")
        with open(os.path.join(root, ".gitignore"), "w", encoding="utf-8") as handle:
            handle.write(".sdd/\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "init")
    return root


def make_worktree(root: str, name: str = "pool-1") -> str:
    """워크트리 슬롯 경로. git 이 있으면 실제 워크트리를 만든다."""
    slot = os.path.join(root, ".sdd", "worktrees", name)
    if shutil.which("git") and os.path.isdir(os.path.join(root, ".git")):
        git(root, "worktree", "add", "-f", "-B", "sdd/%s" % name, slot, "HEAD")
    os.makedirs(slot, exist_ok=True)
    return os.path.realpath(slot)


def make_lease(root: str, feature: str, tid: str, writes, *, owner_root: Optional[str] = None,
               **overrides: Any) -> str:
    data = {"schema": 2, "tid": tid, "feature": feature, "run_id": "r_test",
            "root": owner_root or root, "kind": "task",
            "branch": "task/%s/%s" % (feature, tid), "base_sha": "0" * 40,
            "writes": list(writes), "isolation": "L1",
            "budget": {"tool_calls": 120, "edits_per_file": 6,
                       "tool_calls_used": 0, "edits": {}},
            "forbidden_bash": [], "started_at": "2026-08-06T00:00:00Z",
            "heartbeat_at": "2026-08-06T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}
    data.update(overrides)
    path = os.path.join(root, ".sdd", "leases", "%s__%s.json" % (feature, tid))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    return path


@contextmanager
def hook_stdin(payload: Any) -> Iterator[StringIO]:
    stream = StringIO(payload if isinstance(payload, str) else json.dumps(payload))
    saved = sys.stdin
    sys.stdin = stream
    try:
        yield stream
    finally:
        sys.stdin = saved


def await_cmdline(pid: int, needle: str, timeout_s: float = 5.0) -> bool:
    """자식이 `exec` 를 끝내 `/proc/<pid>/cmdline` 에 지문이 보일 때까지 기다린다.

    실측 회귀(flaky): `Popen` 직후에는 cmdline 이 아직 비어 있을 수 있고, 그러면
    `spawn._fingerprint_reason` 이 `already-gone` 을 돌려준다 — 테스트가 기대한
    `sigterm`/`skipped-*` 대신. 전체 스위트에서 간헐 실패로 두 번 관측됐다.
    기다리는 대상이 **프로덕션이 실제로 읽는 값과 같으므로** 시험이 느슨해지지 않는다.
    """
    import time
    from lib import spawn
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if needle in spawn._cmdline(pid):
            return True
        time.sleep(0.02)
    return False


def write_pidfile(root: str, run_id: str, key: str, pid: int) -> str:
    """`kill_stray` 가 읽는 pid 파일. 두 테스트 파일이 각자 사본을 갖고 있었다."""
    from lib import spawn
    directory = spawn.pidfile_dir(root, run_id)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "%s%s" % (key, spawn.PID_SUFFIX))
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"pid": pid, "key": key, "agent": "implementer"}, handle)
    return path


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class SddTestCase(unittest.TestCase):
    """임시 디렉토리 + 환경 격리를 세팅하는 베이스."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="sdd-test-")
        self.tmpdir = os.path.realpath(self._tmp)
        # `doctor.config_dir` 는 레포에 벤더링본이 없으면 유저 레벨 설치를 본다. 개발자 홈의
        # 실제 설치를 테스트가 읽으면 결과가 머신마다 달라지므로 없는 경로로 못박는다.
        self._env = isolated_env(
            CLAUDE_CONFIG_DIR=os.path.join(self.tmpdir, "no-such-config"))
        self._env.__enter__()

    def tearDown(self) -> None:
        self._env.__exit__(None, None, None)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def project(self, name: str = "proj", **kwargs: Any) -> str:
        return make_project(self.tmpdir, name, **kwargs)


try:  # pytest 가 있으면 같은 헬퍼를 픽스처로도 노출한다
    import pytest

    @pytest.fixture()
    def clean_env():
        with isolated_env() as env:
            yield env

    @pytest.fixture()
    def project_root(tmp_path, clean_env):
        return make_project(str(tmp_path))
except ImportError:  # pytest 미설치 환경(이 머신)에서는 unittest 로만 돈다
    pytest = None  # type: ignore[assignment]
