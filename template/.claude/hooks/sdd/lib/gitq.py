"""git subprocess 래퍼 (러너 전용). python3 표준 라이브러리만 사용한다.

되돌림은 `revert` 뿐이다 (D-33). 이 모듈은 하드 리셋 함수를 **제공하지 않는다** —
추적 파일의 워킹트리 수정분을 정의상 폐기하기 때문이다(F-16).
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from lib import io

DEFAULT_TIMEOUT_S = 300.0

# 관측 집합이 열거 불가일 때 끼워 넣는 센티널. 절대경로라 어떤 glob 에도 매치하지 않으므로
# `leases.subset(observed, writes)` 가 자동으로 False 가 된다 (fail-closed, D-31).
UNBOUNDED = "/!UNBOUNDED"


class GitError(Exception):
    """git 이 0 이 아닌 코드로 끝났고 호출자가 check=True 를 요구했다."""

    def __init__(self, result: "GitResult") -> None:
        super().__init__("git %s → exit %s: %s"
                         % (" ".join(result.argv[1:]), result.exit, result.stderr.strip()[:400]))
        self.result = result
        self.exit = result.exit


@dataclass(frozen=True)
class GitResult:
    argv: Tuple[str, ...]
    exit: int
    stdout_bytes: bytes
    stderr_bytes: bytes
    cwd: str

    @property
    def ok(self) -> bool:
        return self.exit == 0

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode("utf-8", "replace")

    @property
    def stderr(self) -> str:
        return self.stderr_bytes.decode("utf-8", "replace")

    def lines(self) -> List[str]:
        return [ln for ln in self.stdout.splitlines() if ln.strip()]

    def nul_fields(self) -> List[str]:
        return [f for f in self.stdout.split("\0") if f]


def _argv(args: Union[str, Sequence[str]]) -> List[str]:
    return shlex.split(args) if isinstance(args, str) else [str(a) for a in args]


def run(args: Union[str, Sequence[str]], cwd: Optional[str] = None, *,
        check: bool = False, timeout_s: float = DEFAULT_TIMEOUT_S,
        env: Optional[Dict[str, str]] = None,
        input_bytes: Optional[bytes] = None) -> GitResult:
    """git 을 1회 실행한다. 타임아웃과 git 부재는 exit≠0 인 GitResult 로 정규화한다."""
    argv = ["git"] + _argv(args)
    where = os.path.abspath(cwd or os.getcwd())
    environ = dict(os.environ if env is None else env)
    environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    environ.setdefault("GIT_PAGER", "cat")
    environ.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        proc = subprocess.run(argv, cwd=where, env=environ, input=input_bytes,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout_s)
        result = GitResult(tuple(argv), proc.returncode, proc.stdout or b"",
                           proc.stderr or b"", where)
    except subprocess.TimeoutExpired:
        result = GitResult(tuple(argv), 124, b"",
                           ("git 타임아웃 %.0fs 초과" % timeout_s).encode("utf-8"), where)
    except FileNotFoundError:
        result = GitResult(tuple(argv), 127, b"",
                           "git 실행 파일을 찾을 수 없다".encode("utf-8"), where)
    except OSError as exc:
        result = GitResult(tuple(argv), 126, b"", str(exc).encode("utf-8"), where)
    if check and not result.ok:
        raise GitError(result)
    return result


# ── 단발 조회 ───────────────────────────────────────────────────────────────
def head(root: str, ref: str = "HEAD") -> str:
    return run(["rev-parse", ref], root, check=True).stdout.strip()


def rev_parse(root: str, ref: str) -> Optional[str]:
    res = run(["rev-parse", "--verify", "--quiet", ref], root)
    return res.stdout.strip() or None


def toplevel(root: str) -> Optional[str]:
    res = run(["rev-parse", "--show-toplevel"], root)
    return res.stdout.strip() or None


def current_branch(root: str) -> Optional[str]:
    """detached HEAD 면 None."""
    res = run(["symbolic-ref", "--quiet", "--short", "HEAD"], root)
    return res.stdout.strip() or None


def branch_exists(root: str, branch: str) -> bool:
    return rev_parse(root, "refs/heads/" + branch) is not None


def is_ancestor(root: str, ancestor: str, descendant: str) -> bool:
    res = run(["merge-base", "--is-ancestor", ancestor, descendant], root)
    if res.exit in (0, 1):
        return res.exit == 0
    raise GitError(res)


def is_clean(root: str, untracked: bool = False) -> bool:
    """추적 파일 수정 0 이면 clean (D-33 의 Boot 하드 요구). untracked=True 면 미추적도 본다."""
    res = run(["status", "--porcelain", "-uall" if untracked else "-uno", "-z"], root, check=True)
    return not res.nul_fields()


# ── 머지 / 되돌림 ───────────────────────────────────────────────────────────
def merge_no_ff(root: str, branch: str, message: Optional[str] = None) -> GitResult:
    msg = message or ("merge %s" % branch)
    return run(["merge", "--no-ff", "--no-edit", "-m", msg, branch], root)


def merge_abort(root: str) -> GitResult:
    return run(["merge", "--abort"], root)


def revert_merge(root: str, merge_sha: str, mainline: int = 1) -> GitResult:
    """머지 커밋을 되돌리는 **유일한** 방법 (D-33)."""
    return run(["revert", "-m", str(mainline), merge_sha, "--no-edit"], root)


# ── 관측 write-set (D-31) ───────────────────────────────────────────────────
@dataclass(frozen=True)
class ChangeSet:
    """git 이 관측한 변경 경로 집합. 에이전트 자기 신고가 아니다."""

    paths: Tuple[str, ...] = ()
    unbounded: bool = False
    reasons: Tuple[str, ...] = ()

    def __iter__(self) -> Iterator[str]:
        for path in self.paths:
            yield path
        if self.unbounded:
            yield UNBOUNDED  # 어떤 glob 에도 매치하지 않는다 → subset() 이 False

    def __len__(self) -> int:
        return len(self.paths) + (1 if self.unbounded else 0)

    def __contains__(self, item: Any) -> bool:
        return item in self.paths

    def as_list(self) -> List[str]:
        return list(self)


def _porcelain_paths(root: str) -> Tuple[List[str], List[str]]:
    """`status --porcelain -uall -z` 를 파싱한다. 디렉토리 엔트리는 열거 불가 사유로 돌려준다."""
    res = run(["status", "--porcelain", "-uall", "-z"], root, check=True)
    fields = res.stdout_bytes.decode("utf-8", "surrogateescape").split("\0")
    paths: List[str] = []
    reasons: List[str] = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        # porcelain v1 은 `XY<space>path` 고정 폭이다. ' M f' 처럼 X 가 공백일 수 있으므로
        # partition(" ") 로 쪼개면 안 된다.
        code, path = entry[:2], entry[3:].strip()
        if code[:1] in ("R", "C") or code[1:2] in ("R", "C"):
            if index < len(fields) and fields[index]:
                paths.append(fields[index].strip())  # 원본 경로도 관측 집합이다
                index += 1
        if not path:
            continue
        if path.endswith("/"):
            # F-19: 중첩 워크트리·비-git 하위트리는 디렉토리 1건으로만 보고된다 → 열거 불가
            reasons.append("열거 불가한 디렉토리 엔트리: %s" % path)
            continue
        paths.append(path)
    return paths, reasons


def changed_paths(root: str, base: Optional[str] = None,
                  branch: Optional[str] = None) -> ChangeSet:
    """관측 write-set = 커밋된 diff ∪ 워킹트리 status (D-31).

    자기 신고(`TASK_RESULT.files_written`)를 **대체**한다. 열거 불가 엔트리가 하나라도
    있으면 unbounded 로 표시되어 리스 부분집합 검사가 자동으로 실패한다.
    """
    paths: List[str] = []
    reasons: List[str] = []
    if base and branch:
        diff = run(["diff", "--name-only", "--diff-filter=ACMRD", "-z", base, branch], root)
        if not diff.ok:
            return ChangeSet((), True, ("diff 실패: " + diff.stderr.strip()[:200],))
        paths.extend(f.strip() for f in diff.nul_fields())
    porc, porc_reasons = _porcelain_paths(root)
    paths.extend(porc)
    reasons.extend(porc_reasons)
    unique = tuple(sorted({p.replace("\\", "/") for p in paths if p}))
    return ChangeSet(unique, bool(reasons), tuple(reasons))


# ── 워크트리 ────────────────────────────────────────────────────────────────
def worktree_list(root: str) -> List[Dict[str, Any]]:
    """`worktree list --porcelain` 파싱. claim 이 브랜치 중복을 확인하는 근거 (D-29)."""
    res = run(["worktree", "list", "--porcelain"], root, check=True)
    entries: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {}
    for line in res.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            if current:
                entries.append(current)
            current = {"path": value, "head": None, "branch": None,
                       "detached": False, "bare": False, "locked": False, "prunable": False}
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") \
                else value
        elif key in ("detached", "bare", "locked", "prunable"):
            current[key] = True
    if current:
        entries.append(current)
    return entries


def worktree_holder(root: str, branch: str) -> Optional[str]:
    """branch 를 이미 체크아웃한 워크트리 경로. 없으면 None."""
    for entry in worktree_list(root):
        if entry.get("branch") == branch:
            return entry.get("path")
    return None


def worktree_prune(root: str) -> GitResult:
    return run(["worktree", "prune"], root)


# ── bisect (D-32 최종 검증 실패 귀속) ───────────────────────────────────────
def bisect_run(root: str, good: str, bad: str, cmd: Union[str, Sequence[str]],
               timeout_s: float = 3600.0) -> Dict[str, Any]:
    """`base..HEAD` 범위에서 verify 명령을 bisect 한다. 특정 실패는 예외가 아니라 결과다."""
    start = run(["bisect", "start", bad, good], root)
    if not start.ok:
        return {"ok": False, "sha": None, "reason": "bisect start 실패: %s"
                % start.stderr.strip()[:200]}
    try:
        res = run(["bisect", "run"] + _argv(cmd), root, timeout_s=timeout_s)
        sha = None
        for line in res.stdout.splitlines():
            if "is the first bad commit" in line:
                sha = line.split()[0]
                break
        return {"ok": sha is not None, "sha": sha, "exit": res.exit,
                "reason": None if sha else "bisect 가 커밋을 특정하지 못했다",
                "output": res.stdout[-4000:]}
    finally:
        run(["bisect", "reset"], root)


def log_line(root: str, sha: str) -> str:
    return run(["log", "-1", "--pretty=%h %s", sha], root).stdout.strip()


def commit_all(root: str, message: str) -> GitResult:
    """슬롯에서 태스크 결과를 커밋한다 (러너 전용 — 모델은 이 경로를 쓰지 않는다)."""
    add = run(["add", "-A"], root)
    if not add.ok:
        return add
    return run(["commit", "--no-verify", "-m", message], root)


def log(message: str, root: Optional[str] = None) -> None:
    io.log("[gitq] " + message, root)
