"""러너 서브커맨드 구현 (control plane, D-02).

`.claude/hooks/sdd/sdd` 는 **인자 파싱과 디스패치만** 한다. 실제 조립은 여기 있고,
결정 로직은 그보다 아래 `lib/*` 에 있다. 이 파일은 lib 호출을 엮는 접착층이다.

계약:
- 모든 `cmd_*` 는 `(ctx) -> dict` 다. 반환 dict 가 그대로 JSON 1개로 stdout 에 나간다.
- 강등은 전부 반환 dict 의 `degradations[]` 에 실린다 (D-04). **침묵 강등 금지.**
- `state.json` 을 쓰는 유일한 주체가 이 모듈이다 (D-07). 저장 전에 반드시
  `state.absorb_hook_events()` 로 훅 이벤트를 tail-consume 한다.
- 게이팅 성격의 판정(verify/close)은 fail-closed 다. 예외·부재·파싱 실패는 통과가 아니다.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib import (aggregate, budget, doctor, gitq, io, leases, plan, pool,
                 preflight, project, prompts, schedule, spawn, state, verify)

SCHEMA = 2

# 저지 차원 기본값. `--dims` 로 덮어쓸 수 있고 개수는 config.review.judges 가 자른다.
DIMENSIONS: Tuple[str, ...] = ("correctness", "completeness", "regression-risk")

# `sdd doctor` / `sdd doctor --update` 는 `lib/doctor.py` 에 있다. 디스패처가
# `getattr(runner, "cmd_<name>")` 로 찾으므로 이름만 여기서 다시 내보낸다.
cmd_doctor = doctor.cmd_doctor
cmd_update = doctor.cmd_update

FIX_SCANS = {"ruff": "uv run ruff check .", "mypy": "uv run mypy src",
             "pytest": "uv run pytest -q"}
FIX_QUEUE_MAX = 50
_DIAG_RE = re.compile(r"(?P<path>[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9]+):(?P<line>\d+)")
_PYTEST_RE = re.compile(r"^(?:FAILED|ERROR)\s+(?P<path>[A-Za-z0-9_./\\-]+\.py)")
_FEATURE_RE = re.compile(r"^\d{3,}-")

WATCH_POLL_S = 1.0
WATCH_TIMEOUT_S = 90.0
WATCH_RUNNING, WATCH_DONE, WATCH_FAILED = 0, 10, 20


class RunnerError(Exception):
    """러너가 사용자에게 보여줄 실패. `sdd` 가 JSON 으로 접어 exit_code 로 나간다."""

    def __init__(self, message: str, exit_code: int = 1, **detail: Any) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.detail = detail


# ── 컨텍스트 ────────────────────────────────────────────────────────────────
class Ctx:
    def __init__(self, root: str, args: Dict[str, Any], rest: Sequence[str],
                 argv: Sequence[str]) -> None:
        self.root = os.path.realpath(root)
        self.args = dict(args)
        self.rest = list(rest)
        self.argv = list(argv)
        self.degradations: List[Dict[str, Any]] = []
        self._feature: Optional[str] = None
        try:
            self.cfg = project.load_config(self.root)
        except Exception as exc:                       # 설정 불가 → 기본값 + 강등 (침묵 금지)
            self.cfg = project.default_config()
            self.degrade("config-unreadable",
                         ".sdd/config.json 을 읽을 수 없어 기본값으로 진행한다: %s" % exc)
        self.run_id = str(self.args.get("run") or os.environ.get("SDD_RUN_ID")
                          or "r%s-%x" % (time.strftime("%Y%m%d-%H%M%S"), os.getpid()))

    # 옵션 접근
    def opt(self, name: str, default: Any = None) -> Any:
        value = self.args.get(name)
        return default if value in (None, "") else value

    def flag(self, name: str) -> bool:
        return bool(self.args.get(name))

    def csv(self, name: str) -> Optional[List[str]]:
        raw = self.opt(name)
        if raw is None:
            return None
        return [item.strip() for item in str(raw).replace(" ", ",").split(",") if item.strip()]

    def num(self, name: str, default: Optional[float] = None) -> Optional[float]:
        raw = self.opt(name)
        if raw is None:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise RunnerError("--%s 는 수여야 한다: %r" % (name, raw), 2) from exc

    def degrade(self, kind: str, message: str, **detail: Any) -> None:
        record = {"kind": kind, "message": message, "at": io.now_iso(), "detail": detail}
        self.degradations.append(record)
        io.log("[runner] 강등 %s: %s" % (kind, message), getattr(self, "root", None))

    def rundir(self) -> str:
        path = project.run_dir(self.root, self.run_id)
        os.makedirs(path, exist_ok=True)
        return path

    def feature(self) -> str:
        """`--feature` → `$SDD_FEATURE` → 세션 active-feature → 유일 후보. 모호하면 실패."""
        if self._feature:
            return self._feature
        explicit = self.opt("feature") or os.environ.get("SDD_FEATURE")
        if not explicit:
            sid = os.environ.get("SDD_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
            explicit = project.active_feature(self.root, sid)
        candidates: List[str] = []
        if not explicit:
            for base in (os.path.join(project.sdd_dir(self.root), "features"),
                         os.path.join(self.root, "specs")):
                names = _subdirs(base, _FEATURE_RE if base.endswith("specs") else None)
                candidates = sorted(set(candidates) | set(names))
            if len(candidates) == 1:
                explicit = candidates[0]
        if not explicit:
            raise RunnerError("feature 를 해석할 수 없다 — `--feature NNN-slug` 를 넘겨라", 2,
                              candidates=candidates)
        self._feature = str(explicit)
        return self._feature


def _subdirs(base: str, pattern: Optional["re.Pattern[str]"] = None) -> List[str]:
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    return [n for n in names if os.path.isdir(os.path.join(base, n))
            and (pattern is None or pattern.match(n))]


def load_state(ctx: Ctx, feature: Optional[str] = None,
               create: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """state 를 읽고 훅 이벤트를 접합한다. 저장은 호출자가 `save_state` 로 한다."""
    feat = feature or ctx.feature()
    st = state.load_or_none(ctx.root, feat)
    if st is None:
        if not create:
            raise RunnerError("feature 상태가 없다: %s — 먼저 `sdd plan-compile` 을 실행한다"
                              % feat, 1)
        st = state.new_state(feat, autonomy=project.autonomy())
    absorbed = state.absorb_hook_events(ctx.root, st, ctx.run_id)
    if absorbed.get("skipped"):
        ctx.degrade("hook-events-skipped", "해석하지 못한 훅 이벤트 %d건" % absorbed["skipped"],
                    **{"applied": absorbed.get("applied")})
    return st, absorbed


def save_state(ctx: Ctx, st: Dict[str, Any], by: str) -> str:
    return state.save(ctx.root, st, by)


# ── init detect ─────────────────────────────────────────────────────────────
def _default_branch(ctx: Ctx) -> str:
    res = gitq.run(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], ctx.root)
    if res.ok and res.stdout.strip():
        return res.stdout.strip().rsplit("/", 1)[-1]
    for cand in ("main", "master", "develop"):
        if gitq.branch_exists(ctx.root, cand):
            return cand
    current = gitq.current_branch(ctx.root)
    ctx.degrade("default-branch-guess",
                "origin/HEAD 가 없어 기본 브랜치를 현재 브랜치로 추정했다: %s" % current)
    return current or "main"


def _stack(root: str) -> Tuple[str, str, str]:
    has = lambda name: os.path.exists(os.path.join(root, name))  # noqa: E731
    if has("uv.lock") or has("pyproject.toml"):
        return "python", "uv sync", "uv run pytest -q"
    if has("package.json"):
        return "node", "npm ci", "npm test"
    if has("go.mod"):
        return "go", "go mod download", "go test ./..."
    if has("Cargo.toml"):
        return "rust", "cargo fetch", "cargo test"
    return "unknown", "", ""


def _docker_fixture_scan(ctx: Ctx, limit: int = 600, per_name: int = 5) -> Dict[str, Any]:
    """픽스처 스캔으로 docker 스위트를 판정한다 (경로 정규식이 아니라 실측 이름).

    `per_name` 은 이름당 보관할 경로 수다. `init detect` 는 사람이 눈으로 볼 표본이면
    충분해서 5개로 잘랐지만, 격리 티어 규칙 3은 **태스크가 소유한 파일과 교차**해야 하므로
    잘린 경로만큼 조용한 미탐이 된다. 그래서 `_isolation_evidence` 는 더 크게 잡는다.
    """
    names = list(((ctx.cfg.get("isolation") or {}).get("docker_fixture_names")) or [])
    hits: Dict[str, List[str]] = {}
    scanned = 0
    truncated = False
    for base in ("tests", "test", "src"):
        top = os.path.join(ctx.root, base)
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "__"))]
            for name in filenames:
                if not name.endswith((".py", ".ts", ".js", ".tsx")):
                    continue
                if scanned >= limit:
                    truncated = True
                    break
                scanned += 1
                path = os.path.join(dirpath, name)
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as handle:
                        body = handle.read(200_000)
                except OSError:
                    continue
                for fixture in names:
                    if re.search(r"\b%s\b" % re.escape(str(fixture)), body):
                        hits.setdefault(str(fixture), []).append(project.rel(ctx.root, path))
            if truncated:
                break
        if truncated:
            break
    if truncated:
        ctx.degrade("fixture-scan-truncated",
                    "픽스처 스캔이 %d 파일에서 잘렸다 — docker 판정이 불완전할 수 있다" % limit)
    return {"fixtures": {k: v[:per_name] for k, v in sorted(hits.items())}, "scanned": scanned,
            "truncated": truncated, "docker_suite": bool(hits)}


# ── init (레포 준비) ────────────────────────────────────────────────────────
#: `install.sh` 가 유저 레벨에 배치해 둔 레포용 원본. 설치기는 레포를 모르므로
#: 원본을 여기 보관하고, 레포에 푸는 것은 이 커맨드의 몫이다.
REPO_TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "repo-template")
GITIGNORE_BEGIN = "# >>> sdd v2 >>>"
GITIGNORE_END = "# <<< sdd v2 <<<"
def _init_permissions() -> Dict[str, Any]:
    """레포에 넣을 `permissions` 절. **단일 소스는 `settings.json.tmpl` 하나다.**

    여기에 목록을 복제하면 템플릿과 갈라진다 — 그 드리프트는 doctor 가 잡지 못한다.
    유저 전역에는 넣지 않는다: `uv`/`pytest` 허용은 프로젝트 사정이지 사용자 사정이 아니다.
    """
    path = os.path.join(REPO_TEMPLATE, "settings.json")
    data = io.read_json(path, default=None)
    if not isinstance(data, dict) or not isinstance(data.get("permissions"), dict):
        raise RunnerError("레포용 settings 템플릿에서 permissions 를 읽을 수 없다: %s\n"
                          "install.sh 를 다시 실행하라." % path, 1)
    return json.loads(json.dumps(data["permissions"]))


def _merge_gitignore(root: str) -> str:
    """마커 블록을 멱등 병합한다. 반환: `created` / `updated` / `current` / `manual`."""
    frag_path = os.path.join(REPO_TEMPLATE, "gitignore.fragment")
    try:
        with open(frag_path, "r", encoding="utf-8") as handle:
            frag = handle.read().rstrip("\n") + "\n"
    except OSError as exc:
        raise RunnerError("레포용 템플릿을 찾을 수 없다: %s (%s)\n"
                          "install.sh 를 다시 실행하라." % (frag_path, exc), 1) from exc
    target = os.path.join(root, ".gitignore")
    old = ""
    if os.path.exists(target):
        with open(target, "r", encoding="utf-8") as handle:
            old = handle.read()
    lines = old.splitlines(keepends=True)
    begin = end = -1
    for index, line in enumerate(lines):
        stripped = line.rstrip("\n")
        if stripped == GITIGNORE_BEGIN and begin < 0:
            begin = index
        elif stripped == GITIGNORE_END and begin >= 0:
            end = index
            break
    if begin >= 0 and end > begin:
        new = "".join(lines[:begin]) + frag + "".join(lines[end + 1:])
    elif begin >= 0:
        return "manual"        # 시작 마커만 있다 — 조용히 고치지 않는다
    else:
        sep = "" if (not old or old.endswith("\n")) else "\n"
        new = old + sep + ("\n" if old else "") + frag
    if new == old:
        return "current"
    io.atomic_write(target, new)
    return "created" if not old else "updated"


def _place_repo_file(root: str, template_name: str, dest_rel: str,
                     written: List[str], kept: List[str]) -> None:
    """사용자 소유 파일은 **있으면 절대 덮지 않는다**(manifest.repo_user_zones)."""
    dest = os.path.join(root, dest_rel)
    if os.path.exists(dest):
        kept.append(dest_rel)
        return
    src = os.path.join(REPO_TEMPLATE, template_name)
    try:
        with open(src, "r", encoding="utf-8") as handle:
            body = handle.read()
    except OSError as exc:
        raise RunnerError("레포용 템플릿을 찾을 수 없다: %s (%s)\n"
                          "install.sh 를 다시 실행하라." % (src, exc), 1) from exc
    io.atomic_write(dest, body)
    written.append(dest_rel)


def _merge_repo_settings(root: str, written: List[str], kept: List[str]) -> None:
    """레포 `.claude/settings.json` 에 permissions 만 넣는다. 훅은 유저 레벨에 있다."""
    path = os.path.join(root, ".claude", "settings.json")
    current: Dict[str, Any] = {}
    if os.path.exists(path):
        current = io.read_json(path, default=None)
        if not isinstance(current, dict):
            raise RunnerError(".claude/settings.json 이 JSON 객체가 아니다: %s" % path, 1)
        if current.get("permissions"):
            kept.append(".claude/settings.json")
            return
    current["permissions"] = _init_permissions()
    io.write_json(path, current)
    written.append(".claude/settings.json")


def cmd_init(ctx: Ctx) -> Dict[str, Any]:
    """`sdd init` — 이 레포를 SDD 프로젝트로 준비한다 (D-18 의 PROJECT 마커 생성).

    `install.sh` 는 `~/.claude/` 만 건드리므로 레포 쪽 준비는 전부 여기서 한다.
    **멱등이고, 사용자 소유 파일은 이미 있으면 손대지 않는다.**
    """
    probe = gitq.run(["rev-parse", "--show-toplevel"], ctx.root)
    if not probe.ok:
        raise RunnerError("git 레포가 아니다: %s  (먼저 `git init` 을 실행하라)" % ctx.root, 1)
    top = os.path.realpath(probe.stdout.strip())
    if top != os.path.realpath(ctx.root):
        raise RunnerError("레포 최상위에서 실행하라. 최상위=%s, 현재=%s" % (top, ctx.root), 2)
    root = top

    for rel in (".sdd/run", ".sdd/logs", ".sdd/leases", ".sdd/features", ".sdd/evidence",
                ".sdd/verify", ".sdd/worktrees", "specs/_memory"):
        os.makedirs(os.path.join(root, rel), exist_ok=True)

    marker = os.path.join(root, project.ROOT_MARKER)
    io.atomic_write(marker, root + "\n")

    written: List[str] = []
    kept: List[str] = []
    _place_repo_file(root, "config.json", ".sdd/config.json", written, kept)
    _place_repo_file(root, "glossary.md", ".sdd/glossary.md", written, kept)
    _place_repo_file(root, "sdd-README.md", ".sdd/README.md", written, kept)
    _place_repo_file(root, "CLAUDE.md", "CLAUDE.md", written, kept)
    _merge_repo_settings(root, written, kept)
    gitignore = _merge_gitignore(root)
    if gitignore == "manual":
        ctx.degrade("gitignore-manual",
                    ".gitignore 에 시작 마커만 있고 종료 마커가 없다 — 손으로 고쳐라")

    return {"ok": True, "root": root, "marker": project.rel(root, marker),
            "written": written, "kept": kept, "gitignore": gitignore,
            "next": "claude 를 이 레포에서 열고 `/sdd:doctor` 로 검증한 뒤 `/sdd:plan` 을 시작한다",
            "degradations": ctx.degradations}


# ── config get/set ──────────────────────────────────────────────────────────
# `.sdd/**` 는 모델 도구가 읽지도 쓰지도 못한다(write-guard/bash-guard). 그 규칙은 옳다 —
# 모델이 **자기 실행 조건을 조용히 바꾸는 것**을 막는 것이 요점이기 때문이다.
#
# 그런데 그 탓에 구멍이 하나 생겨 있었다: `sdd init` 은 uv+`src/` 를 전제한 기본값을 쓰고,
# `sdd init detect` 는 올바른 값을 알아내지만 **제안만** 한다. 적용할 주체가 아무도 없어서
# 사용자가 JSON 을 손으로 고쳐야 했다. 탐지는 되는데 적용 경로가 없는 상태였다.
#
# 러너는 `.sdd/**` 의 정당한 소유자이므로 여기서 닫는다. 가드를 약화시키지 않는 근거 넷:
#   1. **러너 경유** — 단일 writer 를 지나므로 변경이 감사 가능하다
#   2. **허용목록** — 아래 키만 쓸 수 있다. 나머지는 거부하고 사람에게 넘긴다
#   3. **약화 거부** — 검증을 공허하게 만드는 값(빈 배치, 빈 final)은 받지 않는다
#   4. **기록** — 모든 변경이 hook.log 와 반환 JSON 의 `changed` 에 남는다. 조용하지 않다
CONFIG_SETTABLE: Tuple[str, ...] = (
    "project.default_branch", "project.pr_base", "project.language",
    "bootstrap.command", "bootstrap.timeout_s",
    "worktree.copy_files",
    "concurrency.max", "concurrency.l0_max", "concurrency.rate_headroom",
    "verify.batch", "verify.final", "verify.default_for", "verify.ttl_s",
    "review.backend", "review.cycles",
    "test_lease.enabled",
)
#: 값이 셸에서 **그대로 실행되는** 키. `schedule.run_verify` 가 `subprocess.run(..., shell=True)`
#: 로 넘긴다. 모델이 고칠 수 있어야 하는 키이기도 하다(`sdd init` 이 쓴 config 를 모델이
#: 고치지 못하던 결함의 해법이 `sdd config` 였다) — 그래서 **뺏지 않고 무장 중에만 얼린다**.
CONFIG_EXEC_KEYS = frozenset(("bootstrap.command", "verify.batch", "verify.final"))
#: 사람만 바꾼다. 전부 **안전 바닥**이거나 그 판정 입력이다.
CONFIG_HUMAN_ONLY_HINT = (
    "budget.* 는 무인 실행의 비용 바닥이고, isolation.* 는 격리 티어 판정 입력이며, "
    "defaults.budget.* 는 리스 예산이다. 모델이 자기 상한을 올릴 수 있으면 상한이 아니다."
)


def _config_path(root: str) -> str:
    return os.path.join(project.sdd_dir(root), "config.json")


def _dig(node: Any, parts: Sequence[str]) -> Any:
    for key in parts:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _assert_not_weakening(path: str, value: Any) -> None:
    """검증을 공허하게 만드는 값을 거부한다. 이것이 없으면 허용목록은 형식뿐이다."""
    if path == "verify.batch":
        if not isinstance(value, list) or not value:
            raise RunnerError("verify.batch 를 비울 수 없다 — 배치가 0건이면 검증이 공허하다", 2)
        for item in value:
            if not isinstance(item, dict) or not str(item.get("cmd") or "").strip():
                raise RunnerError("verify.batch 의 각 항목은 비어 있지 않은 `cmd` 를 가져야 한다", 2)
    if path == "verify.final" and not str(value or "").strip():
        raise RunnerError("verify.final 을 비울 수 없다 — 최종 패스가 페이즈 종료의 증명이다(D-32)", 2)
    if path.startswith("concurrency.") and (not isinstance(value, (int, float)) or value < 1):
        raise RunnerError("%s 는 1 이상의 수여야 한다" % path, 2)


def _assert_not_armed_for_exec_key(ctx: Ctx, key: str) -> None:
    """무장 중에는 실행형 키를 얼린다 — 강제 구간 탈출로를 막는다.

    `/sdd:build` 가 도는 동안이 이 하네스의 **유일한 실제 경계**다(CLAUDE.md). 그런데
    자식이 `sdd config set verify.final <임의 셸>` 한 줄이면 그 경계를 넘을 수 있었다:

      - `bash_guard` 는 이것을 리다이렉션으로도 인라인 스크립트로도 보지 않는다.
      - 파일을 쓰는 것은 러너 프로세스라 `write_guard` 도 보지 못한다 (Write/Edit 만 후킹한다).
      - 그 값을 잠시 뒤 **부모가** `shell=True` 로, 리스 없이, 레포 루트에서, 전체 환경과
        함께 실행한다 (`schedule.run_verify`).

    결과적으로 리스 범위·리다이렉션 금지·인라인 스크립트 금지가 한 홉에 무의미해졌다.
    무장 여부는 `.sdd/enforce.json` 이 근거라 자식이 지울 수 없다(`.sdd/**` 쓰기가 막힌다).
    읽지 못하면 **거부한다** — 모르는 것을 통과로 접지 않는다 (fail-closed).
    """
    if key not in CONFIG_EXEC_KEYS:
        return
    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        raise RunnerError(
            "`%s` 는 셸에서 그대로 실행되는 값인데 무장 여부를 확인할 수 없다: %s\n"
            "  확인되지 않으면 바꾸지 않는다." % (key, exc), 2) from exc
    if armed:
        raise RunnerError(
            "`%s` 는 셸에서 그대로 실행되는 값이라 **무장 중에는 바꿀 수 없다** "
            "(run_id=%s).\n"
            "  빌드가 끝난 뒤에 바꾼다. 무장 중 변경을 허용하면 리스 범위·리다이렉션 금지·\n"
            "  인라인 스크립트 금지가 한 홉으로 우회된다 — 자식이 값을 심고 부모가 실행한다."
            % (key, armed.get("run_id")), 2)


def cmd_config(ctx: Ctx) -> Dict[str, Any]:
    """`sdd config get [경로]` / `sdd config set <경로> <값>`.

    값은 JSON 으로 먼저 해석하고(그래야 배열·객체·불리언·수를 넣을 수 있다) 실패하면
    문자열로 본다. `.sdd/config.json` 은 사용자 소유이므로 **없는 키를 만들지 않고**
    기존 트리에 병합한다.
    """
    argv = list(ctx.rest)
    action = (argv[0] if argv else "get").lower()
    if action not in ("get", "set"):
        raise RunnerError("`sdd config get [경로]` 또는 `sdd config set <경로> <값>`", 2)

    path = _config_path(ctx.root)
    current = io.read_json(path, default=None)
    if not isinstance(current, dict):
        raise RunnerError(".sdd/config.json 을 읽을 수 없다 — `sdd init` 을 먼저 실행하라", 1)

    if action == "get":
        key = argv[1] if len(argv) > 1 else ""
        value = _dig(current, key.split(".")) if key else current
        return {"ok": True, "path": key or "(전체)", "value": value,
                "settable": list(CONFIG_SETTABLE), "degradations": ctx.degradations}

    if len(argv) < 3:
        raise RunnerError("`sdd config set <경로> <값>` — 경로와 값이 모두 필요하다", 2)
    key, raw = argv[1], " ".join(argv[2:])
    if key not in CONFIG_SETTABLE:
        raise RunnerError(
            "`%s` 는 러너가 쓸 수 없는 키다. 사람이 `.sdd/config.json` 을 직접 고친다.\n"
            "  이유: %s\n  쓸 수 있는 키: %s"
            % (key, CONFIG_HUMAN_ONLY_HINT, ", ".join(CONFIG_SETTABLE)), 2)
    parts = key.split(".")
    before = _dig(current, parts)
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw          # JSON 이 아니면 문자열 그대로
    # **기존 값의 타입을 존중한다.** `config set bootstrap.command true` 는 셸 명령 `true` 를
    # 뜻하지 불리언이 아니다. JSON 을 먼저 시도하는 것은 배열·객체를 넣기 위해서인데,
    # 그 편의가 문자열 자리에 불리언/수를 밀어 넣는 사고로 돌아왔다(실측).
    if isinstance(before, str) and not isinstance(value, str):
        value = raw
    _assert_not_weakening(key, value)
    _assert_not_armed_for_exec_key(ctx, key)
    node = current
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[parts[-1]] = value

    io.write_json(path, current)
    io.log("config set %s: %r → %r" % (key, before, value), ctx.root)
    return {"ok": True, "path": key, "before": before, "after": value,
            "changed": before != value, "config": project.rel(ctx.root, path),
            "degradations": ctx.degradations}


def cmd_detect(ctx: Ctx) -> Dict[str, Any]:
    """`sdd init detect` — 값을 **제안**만 한다. config 를 쓰는 것은 커맨드의 몫이다."""
    if not gitq.run(["rev-parse", "--git-dir"], ctx.root).ok:
        raise RunnerError("git 레포가 아니다: %s" % ctx.root, 1)
    branch = _default_branch(ctx)
    language, bootstrap, test_cmd = _stack(ctx.root)
    if language == "unknown":
        ctx.degrade("stack-unknown",
                    "언어/부트스트랩을 탐지하지 못했다 — config.bootstrap.command 를 손으로 채워라")
    docker = _docker_fixture_scan(ctx)
    caps = {name: bool(shutil.which(name))
            for name in ("git", "claude", "gh", "docker", "uv", "rg", "plannotator")}
    for name in ("claude", "gh", "docker"):
        if not caps[name]:
            ctx.degrade("cap-missing", "%s 실행파일이 없다 — 관련 기능이 강등된다" % name, cap=name)
    try:
        envs = sorted(n for n in os.listdir(ctx.root) if n.startswith(".env"))
    except OSError:
        envs = []
    nproc = os.cpu_count() or 1
    ceil = schedule.ceiling(ctx.root, ctx.cfg, cpu_count=nproc)
    batch = [{"cmd": test_cmd, "test_lease": bool(docker["docker_suite"])}] if test_cmd else []
    return {"ok": True, "root": ctx.root,
            "detected": {"default_branch": branch, "language": language,
                         "bootstrap": bootstrap, "test_command": test_cmd,
                         "docker_suite": docker["docker_suite"], "fixtures": docker["fixtures"],
                         "env_files": envs, "nproc": nproc, "caps": caps,
                         "ceiling": ceil},
            "config_suggestion": {
                "project": {"default_branch": branch, "language": language},
                "bootstrap": {"command": bootstrap},
                "worktree": {"copy_files": envs},
                "isolation": {"docker_test_default": "L2" if docker["docker_suite"] else "L1"},
                "test_lease": {"enabled": bool(docker["docker_suite"])},
                "verify": {"batch": batch},
                "concurrency": {"max": ceil["value"]}},
            "degradations": ctx.degradations}


# ── plan-compile ────────────────────────────────────────────────────────────
def _merge_tasks(old: Sequence[Dict[str, Any]],
                 new: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """재컴파일이 진행 상태를 지우지 않게 한다. plan 이 진실, 실행 이력은 보존."""
    keep = ("status", "attempts", "lease", "slot", "task_branch", "merged_sha", "base_sha",
            "last_error", "started_at", "finished_at", "adopted", "tdd_exempt",
            "adopted_evidence", "skipped_reason")
    by_tid = {str(t.get("tid")): t for t in old or []}
    out: List[Dict[str, Any]] = []
    for task in new:
        merged = dict(task)
        merged.setdefault("status", "pending")
        prev = by_tid.get(str(task.get("tid")))
        if prev:
            for field in keep:
                if field in prev:
                    merged[field] = prev[field]
        out.append(merged)
    return out


def _merge_acs(old: Sequence[Dict[str, Any]],
               new: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {str(a.get("id")): a for a in old or []}
    out: List[Dict[str, Any]] = []
    for ac in new:
        merged = dict(ac)
        merged.setdefault("status", aggregate.AC_UNVERIFIED)
        prev = by_id.get(str(ac.get("id")))
        for field in ("status", "unverified_reason", "evidence"):
            if prev and field in prev:
                merged[field] = prev[field]
        out.append(merged)
    return out


#: 증거로 실어 보낼 이름당 경로 수. `init detect` 의 표본(5)과 달리 규칙 3 은 이 경로들을
#: 태스크 `writes` 와 **교차**하므로, 잘린 경로는 그대로 조용한 미탐(L2 여야 할 태스크가 L1)이다.
_ISOLATION_EVIDENCE_PER_NAME = 200


def _isolation_evidence(ctx: Ctx) -> Dict[str, Any]:
    """격리 티어 규칙 3·4 가 요구하는 파일시스템 증거를 모은다 → `plan.compile(evidence=…)`.

    판정은 `plan.isolation_for` 의 **순수 함수**가 하고, 파일시스템을 보는 것은 여기뿐이다.
    형태: `{"scanned": bool, "docker_fixtures": {이름: [rel 경로]}, "truncated": bool,
    "error": str|None}`.

    세 결과를 **구분한다** — 뭉개면 판정이 통째로 거짓이 된다:

    | 상황 | 반환 | 판정 결과 |
    |---|---|---|
    | `fixture_scan: false` (규칙 3·4 를 끔) | `scanned: False` | `computed:fixture-scan-off` |
    | 스캔 성공, 히트 없음 | `docker_fixtures: {}` | `computed:default` — 이것은 **사실**이다 |
    | 스캔 예외·truncated | `error`/`truncated` | L2 보수적 강등 + degradations |

    스캔 실패로 컴파일을 죽이지 않는다. 티어를 모르는 것과 계획을 못 읽는 것은 다른 사고다.
    """
    iso = ctx.cfg.get("isolation") or {}
    flag = iso.get("fixture_scan")
    if flag is None:        # `_isolation_cfg` 와 같은 규칙: None 은 미설정이지 끈 것이 아니다
        flag = True
    if not flag:
        return {"scanned": False, "docker_fixtures": {}, "truncated": False, "error": None}
    try:
        scan = _docker_fixture_scan(ctx, per_name=_ISOLATION_EVIDENCE_PER_NAME)
    except Exception as exc:  # noqa: BLE001 — 어떤 이유로 죽든 침묵하지 않고 강등으로 남긴다
        ctx.degrade("fixture-scan-failed",
                    "픽스처 스캔이 실패했다 — 격리 티어를 보수적으로 강등한다: %s" % exc)
        return {"scanned": True, "docker_fixtures": {}, "truncated": False, "error": str(exc)}
    return {"scanned": True, "docker_fixtures": dict(scan.get("fixtures") or {}),
            "truncated": bool(scan.get("truncated")), "error": None}


def cmd_plan_compile(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    path = ctx.opt("file")
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                md = handle.read()
        except OSError as exc:
            raise RunnerError("plan 파일을 읽을 수 없다: %s" % exc, 1) from exc
    else:
        try:
            md = plan.read_plan(ctx.root, feat)
        except plan.PlanError as exc:
            raise RunnerError(str(exc), 1) from exc
    # `--no-write` 미리보기는 트리를 걷지 않는다 (Part 2: 증거 부재 ≠ 증거 실패). 미리보기가
    # 매번 레포 전체를 걸으면 그 비용이 승인 절차에 상시로 붙고, 부재는 경고로 드러난다.
    evidence = None if ctx.flag("no-write") else _isolation_evidence(ctx)
    result = plan.compile(md, ctx.cfg, evidence=evidence)
    ev = evidence or {}
    out: Dict[str, Any] = {"ok": bool(result["ok"]), "feature": feat,
                           "isolation_evidence": {
                               "scanned": bool(ev.get("scanned")),
                               "fixtures": sorted(ev.get("docker_fixtures") or {}),
                               "truncated": bool(ev.get("truncated")),
                               "error": ev.get("error")},
                           "tasks": result["tasks"], "acs": result["acs"],
                           "exec_ac": result["exec_ac"], "errors": result["errors"],
                           "warnings": result["warnings"],
                           "ignored_lines": result["ignored_lines"],
                           "suggestions": result["suggestions"],
                           "summary": result["summary"],
                           "report": plan.format_summary(result), "written": False}
    if result["ok"] and not ctx.flag("no-write"):
        st, _ = load_state(ctx, feat, create=True)
        st["plan_path"] = project.rel(ctx.root, plan.plan_path(ctx.root, feat))
        st["plan_sha256"] = plan.sha256_normalized(md)
        st["tasks"] = _merge_tasks(st.get("tasks") or [], result["tasks"])
        st["acs"] = _merge_acs(st.get("acs") or [], result["acs"])
        st["exec_ac"] = result["exec_ac"]
        save_state(ctx, st, "runner:plan-compile")
        out["written"] = True
        out["state_path"] = project.rel(ctx.root, project.state_path(ctx.root, feat))
    elif not result["ok"]:
        out["error"] = "plan.md 하드 룰 위반 %d건 — 전이하지 않는다" % len(result["errors"])
    # 컴파일러가 낸 강등(증거 없이 보수적으로 정해진 티어)도 함께 내보낸다. 여기서 떨어뜨리면
    # 강등이 기록만 되고 아무도 보지 않는다.
    out["degradations"] = list(ctx.degradations) + list(result.get("degradations") or [])
    return out


# ── build ───────────────────────────────────────────────────────────────────
def _final_cmd(ctx: Ctx) -> Optional[str]:
    """최종 독립 패스(D-32)의 명령. `config.verify.final` 이 정본이고, 없으면 배치 첫 항목."""
    explicit = str((ctx.cfg.get("verify") or {}).get("final") or "").strip()
    if explicit:
        return explicit
    for item in ((ctx.cfg.get("verify") or {}).get("batch") or []):
        cmd = item.get("cmd") if isinstance(item, dict) else item
        if cmd:
            return str(cmd)
    return None


def cmd_build(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    if ctx.flag("abort"):
        return cmd_abort(ctx)      # 복구 경로는 예산을 요구하지 않는다
    # 안전 바닥: 무인 등급에서 비용 상한 없이 자식을 띄우지 않는다.
    # build 는 자식을 **여러 개 동시에** 띄우므로 상한이 없으면 소진 지점이 없다.
    # assist 등급은 사람이 지켜보고 있으므로 요구하지 않는다.
    if project.autonomy() == "auto" and not budget.configured(ctx.cfg):
        raise RunnerError(
            "무인 등급(SDD_AUTONOMY=auto)에서는 budget.run_usd 없이 build 할 수 없다.\n"
            "  자식을 동시에 여러 개 띄우므로 상한이 없으면 멈출 지점이 없다.\n"
            "  `.sdd/config.json` 의 budget.run_usd 를 정하거나 SDD_AUTONOMY 를 지운다.", 1)
    st, _ = load_state(ctx, feat)
    skip, adopt = ctx.args.get("skip"), ctx.args.get("adopt")
    if skip or adopt:                      # 처분은 스케줄러를 돌리지 않는다 (D-16 / D-17)
        tid = (skip if isinstance(skip, str) else None) \
            or (adopt if isinstance(adopt, str) else None) \
            or (ctx.rest[0] if ctx.rest else "")
        if not tid:
            raise RunnerError("--skip/--adopt 에는 TID 가 필요하다", 2)
        out = (schedule.skip(ctx.root, st, str(tid), str(ctx.opt("reason") or ""),
                             config=ctx.cfg) if skip
               else schedule.adopt(ctx.root, st, str(tid), str(ctx.opt("evidence") or ""),
                                   config=ctx.cfg))
        out["degradations"] = ctx.degradations
        return out
    # G5 의 주입 슬롯에 G6 의 3레이어 검증을 배선한다 (fallback subprocess 를 대체).
    schedule.VERIFY_RUNNER = verify.runner_for(ctx.root, run_id=ctx.run_id, config=ctx.cfg)
    ceil = ctx.num("ceiling")               # `if ceil` 이면 `--ceiling 0` 이 조용히 사라진다
    report = schedule.run(ctx.root, feat, only=ctx.csv("only"),
                          requested_ceiling=None if ceil is None else int(ceil),
                          config=ctx.cfg, run_id=ctx.run_id, st=st,
                          final_cmd=_final_cmd(ctx), force=ctx.flag("force"))
    report["degradations"] = list(report.get("degradations") or []) + ctx.degradations
    return report


# ── verify ──────────────────────────────────────────────────────────────────
def _diff_path(ctx: Ctx, st: Dict[str, Any]) -> Optional[str]:
    base = st.get("base_sha") or ""
    args = ["diff", "--no-color"] + ([base, "HEAD"] if base else ["HEAD~1", "HEAD"])
    res = gitq.run(args, ctx.root)
    if not res.ok:
        ctx.degrade("diff-failed", "저지에게 줄 diff 를 만들지 못했다: %s"
                    % res.stderr.strip()[:200])
        return None
    path = os.path.join(ctx.rundir(), "diff.patch")
    io.atomic_write(path, res.stdout_bytes)
    return path


def _evidence(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for res in results:
        entry = verify.evidence_entry(res)
        if not entry.get("tail"):
            entry["tail"] = "(출력 없음, exit %s)" % entry.get("exit")
        if not entry.get("path"):
            entry["path"] = "(로그 없음)"
        out.append(entry)
    return out


def cmd_verify(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    st, _ = load_state(ctx, feat)
    fresh = ctx.flag("fresh")
    only_ac = ctx.csv("only-ac")
    batch_items = (ctx.cfg.get("verify") or {}).get("batch") or []
    ceil = schedule.ceiling(ctx.root, ctx.cfg)["value"]
    batch = verify.batch(batch_items, root=ctx.root, feature=feat, fresh=fresh,
                         run_id=ctx.run_id, config=ctx.cfg, ceiling=ceil)
    acs = verify.run_acs(st.get("acs") or [], root=ctx.root, feature=feat, only=only_ac,
                         fresh=fresh, run_id=ctx.run_id, config=ctx.cfg)

    # ── 저지 패널(레이어 3)은 이 하네스에 **없다**. ─────────────────────────────
    # `a52bfee` 가 L0 팬아웃(리서처·크리틱·저지·드래프터)을 걷어냈는데 이 호출부만 남아
    # `verify.judge_panel` 을 불렀고, 그 함수는 존재하지 않는다 → 정상 경로에서 AttributeError.
    # (`claude` 있음 + 예산 남음 + diff 있음 = 기본 상황이었다.)
    #
    # 호출부를 지우는 것만으로는 부족하다: `compute_verdict` 의 전순서 1번이 저지 0건을
    # INCONCLUSIVE 로 접고, INCONCLUSIVE 는 PASS 가 아니라 `/sdd:close` 가 언제나 거부한다 —
    # 즉 하네스가 어떤 feature 도 끝낼 수 없게 된다. 그래서 **레이어의 구조적 부재**를
    # 집계에 명시적으로 알린다(`judges_expected: False`). 그러면 판정은 AC 와 배치로만
    # 이뤄지고, 그 사실이 verdict 의 `judge_layer`·`step: "ac-only"` 와 아래 강등에 남아
    # PR 본문의 승인 고지로 간다. **조용히 PASS 로 만들지 않는다.**
    dims: List[str] = []
    judges: List[Dict[str, Any]] = []
    ledger = budget.Ledger.load(ctx.root, ctx.run_id, ctx.cfg)
    ctx.degrade("judge-layer-absent",
                "저지 패널이 이 하네스에 없다 — 판정은 AC 와 배치로만 이뤄졌다. "
                "루브릭 기반 품질 점수는 이 판정에 포함되지 않는다")

    # 커버리지 게이트는 배치 레이어가 판정하고 여기서 **must-pass AC 로** 집계에 들어간다.
    # 새 스키마가 아니라 AC 레코드 1건이다 — 임계 미달은 FAIL, 파싱 실패는 INCONCLUSIVE.
    # 배치 결과도 **must-pass AC 레코드로** 집계에 들어간다. 예전에는 `batch["ok"]` 를
    # 아무도 소비하지 않아, `verify.batch` 의 pytest 가 exit 1 이어도 AC 만 통과하면
    # PASS 가 났다 — 바로 위 주석이 "AC 와 배치로만 이뤄졌다" 고 말하는데 코드가 배신했다.
    coverage = batch.get("coverage") or {}
    ac_records = (list(acs["results"]) + verify.batch_ac_records(batch)
                  + ([coverage] if coverage.get("enabled") else []))
    verdict = aggregate.compute_verdict(judges, ac_records,
                                        {"required_dimensions": dims,
                                         "judges_expected": False})
    results = list(batch["results"]) + [r for r in acs["results"] if r.get("cmd")]
    report: Dict[str, Any] = {
        "schema": SCHEMA, "ok": verdict["verdict"] == aggregate.PASS, "run_id": ctx.run_id,
        "feature": feat, "at": io.now_iso(), "fresh": fresh, "only_ac": only_ac,
        "verdict": verdict, "batch": batch, "acs": acs, "dimensions": dims,
        "coverage": coverage, "tree_key": batch.get("tree_key"),
        "budget": ledger.snapshot(),
        "degradations": ctx.degradations + [{"kind": "verify", "message": str(d),
                                             "at": io.now_iso(), "detail": {}}
                                            for d in (batch.get("degradations") or [])
                                            + (acs.get("degradations") or [])]}
    claim = "%s 의 Acceptance Criteria 와 배치 검증 결과에 대한 판정" % feat
    try:
        report["rendered"] = verify.render_verdict(
            verdict, claim=claim, evidence=_evidence(results),
            baseline={"tree_key": batch.get("tree_key"), "base_sha": st.get("base_sha")},
            gaps=list(acs.get("gaps") or []),
            residual=[f.get("summary") for f in verdict.get("optional_findings") or []])
    except verify.EvidenceSchemaViolation as exc:
        # 증거 스키마 위반은 삼키지 않는다 — 렌더 실패가 곧 판정 실패다.
        report["ok"] = False
        report["render_error"] = str(exc)
        report["degradations"].append({"kind": "evidence-schema", "message": str(exc),
                                       "at": io.now_iso(), "detail": {}})
    report["report_path"] = verify.write_report(ctx.root, feat, ctx.run_id, report)
    st.setdefault("verify", {})["last_run"] = {
        "run_id": ctx.run_id, "at": report["at"], "verdict": verdict,
        "report": project.rel(ctx.root, report["report_path"]), "tree_key": batch.get("tree_key")}
    for entry in acs["results"]:
        for ac in st.get("acs") or []:
            if str(ac.get("id")) == str(entry.get("id")) and entry.get("status") != "SKIPPED":
                ac["status"] = entry["status"]
                ac["evidence"] = entry.get("log_path") or entry.get("citation") or ""
    if st.get("phase") == "implementing":
        try:
            state.transition(st, "verifying", "runner:verify")
        except state.IllegalTransition as exc:
            ctx.degrade("phase", "phase 전이 실패: %s" % exc)
    save_state(ctx, st, "runner:verify")
    report["report_path"] = project.rel(ctx.root, report["report_path"])
    return report


# ── close ───────────────────────────────────────────────────────────────────
def _debt_scan(ctx: Ctx, limit: int = 400) -> List[Dict[str, Any]]:
    res = gitq.run(["grep", "-n", "-I", "--", "@DEBT"], ctx.root)
    if not res.ok:
        return []
    out = []
    for line in res.lines()[:limit]:
        path, _, rest = line.partition(":")
        num, _, text = rest.partition(":")
        out.append({"file": path, "line": num, "text": text.strip()[:200]})
    return out


def cmd_close(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    st, _ = load_state(ctx, feat)
    last = (st.get("verify") or {}).get("last_run") or {}
    allowed, reason = aggregate.gate_allows_close(last.get("verdict"))
    tasks = state.tasks(st)
    skipped = [{"tid": t.get("tid"), "reason": t.get("skipped_reason")}
               for t in tasks if t.get("status") == "skipped"]
    adopted = [{"tid": t.get("tid"), "evidence": t.get("adopted_evidence")}
               for t in tasks if t.get("status") == "adopted"]
    unverified = [{"id": a.get("id"), "reason": a.get("unverified_reason")}
                  for a in (st.get("acs") or [])
                  if str(a.get("status")) != aggregate.AC_PASS]
    backend = (st.get("review") or {}).get("backend") or (ctx.cfg.get("review") or {}).get(
        "backend")
    pr_body = _pr_body(feat, st, last, skipped, adopted, unverified, backend, _debt_scan(ctx))
    out: Dict[str, Any] = {"ok": allowed, "feature": feat, "gate": reason,
                           "verdict": last.get("verdict"), "skipped": skipped,
                           "adopted": adopted, "unverified_acs": unverified,
                           "pr_body": pr_body, "snapshot": None,
                           "branch": st.get("integration_branch") or gitq.current_branch(ctx.root),
                           "degradations": ctx.degradations}
    if not allowed:
        out["error"] = "verify 판정이 PASS 가 아니라 close 하지 않는다: %s" % reason
        return out
    snapshot_path = os.path.join(ctx.root, "specs", feat, "state-snapshot.json")
    io.write_json(snapshot_path, dict(st, snapshot_at=io.now_iso()))
    out["snapshot"] = project.rel(ctx.root, snapshot_path)
    if st.get("phase") in ("verifying", "closing"):
        try:
            if st.get("phase") == "verifying":
                state.transition(st, "closing", "runner:close")
            state.transition(st, "closed", "runner:close")
        except state.IllegalTransition as exc:
            ctx.degrade("phase", "phase 전이 실패: %s" % exc)
    else:
        ctx.degrade("phase", "phase 가 %s 라 closed 로 전이하지 않았다" % st.get("phase"))
    save_state(ctx, st, "runner:close")
    return out


def _pr_body(feat: str, st: Dict[str, Any], last: Dict[str, Any],
             skipped: Sequence[Dict[str, Any]], adopted: Sequence[Dict[str, Any]],
             unverified: Sequence[Dict[str, Any]], backend: Any,
             debt: Sequence[Dict[str, Any]]) -> str:
    verdict = last.get("verdict") or {}
    lines = ["## 요약", "feature: `%s` — %s" % (feat, st.get("title") or ""), "",
             "## 판정", aggregate.summarize(verdict) if verdict else "판정 레코드 없음",
             "증거: `%s`" % (last.get("report") or "(없음)"), "",
             "## 스킵된 태스크 (D-16)"]
    lines += ["- `%s`: %s" % (s["tid"], s["reason"]) for s in skipped] or ["- 없음"]
    lines += ["", "## adopted 태스크 (D-17)"]
    lines += ["- `%s`: 증거 `%s` (exit 0)"
              % (a["tid"], (a.get("evidence") or {}).get("cmd")) for a in adopted] or ["- 없음"]
    lines += ["", "## 미검증 AC"]
    lines += ["- `%s`: %s" % (u["id"], u.get("reason") or "") for u in unverified] or ["- 없음"]
    lines += ["", "## 승인 고지 (D-12)",
              "계획 승인은 `%s` 백엔드의 ExitPlanMode 레코드로 기록되었다 "
              "(`specs/%s/review/part-N.json`)." % (backend, feat),
              "", "## @DEBT"]
    lines += ["- `%s:%s` %s" % (d["file"], d["line"], d["text"]) for d in debt[:20]] or ["- 없음"]
    if len(debt) > 20:
        lines.append("- … 외 %d건" % (len(debt) - 20))
    return "\n".join(lines)


def _feature_or_none(ctx: Ctx) -> Optional[str]:
    """feature 가 있으면 좋고 없어도 되는 경로용. 모호함을 실패로 올리지 않는다."""
    try:
        return ctx.feature()
    except RunnerError:
        return None


def _readable_rel(ctx: Ctx, path: str) -> str:
    """크리틱에게 줄 경로. PROJECT 안의 **실존 파일**만 통과한다 (부재는 조용히 넘기지 않는다)."""
    candidate = os.path.realpath(os.path.join(ctx.root, os.path.expanduser(str(path))))
    if candidate != ctx.root and not candidate.startswith(ctx.root + os.sep):
        raise RunnerError("PROJECT 밖 경로는 크리틱에게 줄 수 없다: %s" % path, 2)
    if not os.path.exists(candidate):
        raise RunnerError("없는 경로는 크리틱 대상이 아니다: %s" % path, 1)
    return project.rel(ctx.root, candidate)


def _part_body_path(ctx: Ctx, feat: str, part: int, body: str) -> str:
    """크리틱이 읽을 Part 본문 파일. run_id 를 넣지 않는다 — 같은 입력은 같은 프롬프트다."""
    path = os.path.join(project.run_dir(ctx.root), "critique", feat, "part-%d.md" % part)
    io.atomic_write(path, body if body.endswith("\n") else body + "\n")
    return path


# ── review ticket (D-15) ────────────────────────────────────────────────────
def _session_id(ctx: Ctx) -> str:
    for source in (ctx.opt("session"), os.environ.get("SDD_SESSION_ID"),
                   os.environ.get("CLAUDE_SESSION_ID")):
        if source:
            return str(source)
    raise RunnerError("session_id 를 해석할 수 없다 — `--session <id>` 를 넘겨라", 2)


def cmd_review(ctx: Ctx) -> Dict[str, Any]:
    """Part N 제출 티켓을 발급한다. **verdict 는 만들지 않는다** (D-12).

    승인 레코드의 유일한 writer 는 PostToolUse `plan-record` 훅이고, 이 커맨드는 그 훅이
    소비할 1회용 통과권만 만든다. 티켓이 있어도 사람이 ESC 로 거부하면 PostToolUse 가
    발화하지 않아 레코드는 생기지 않는다.
    """
    feat = ctx.feature()
    raw = ctx.opt("part") or (ctx.rest[0] if ctx.rest else None)
    try:
        part = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise RunnerError("`sdd review --part <1-4>` — 파트 번호가 필요하다", 2) from exc
    try:
        md = plan.read_plan(ctx.root, feat)
    except plan.PlanError as exc:
        raise RunnerError(str(exc), 1) from exc
    body = plan.parse_parts(md).get(part)
    if body is None:
        raise RunnerError("plan.md 에 Part %d 본문이 없다 — 없는 파트를 제출하지 않는다" % part, 1)
    sid = _session_id(ctx)
    try:
        minted = plan.mint_ticket(ctx.root, sid, part, feat, ttl_s=ctx.num("ttl", plan.TICKET_TTL_S))
    except plan.PlanError as exc:
        raise RunnerError(str(exc), 2) from exc
    # 티켓과 **같은 자리에서** 세션 활성 feature 를 고정한다. 이것이 없으면 `plan_gate` 와
    # `plan_record` 는 "비-SDD plan" 으로 보고 아무것도 검사·기록하지 않는다 —
    # 즉 승인 레코드가 영원히 생기지 않고 phase 는 `planned` 로 갈 수 없다.
    # 여기서 쓰는 이유는 `--feature` 로 값이 **이미 확정**돼 있어 추측이 없기 때문이다.
    active = project.set_active_feature(ctx.root, sid, feat)
    statuses = plan.part_status(ctx.root, feat, md)
    return {"ok": True, "feature": feat, "part": part, "session_id": sid,
            "ticket": project.rel(ctx.root, minted["path"]), "round": minted["ticket"]["round"],
            "active_feature": project.rel(ctx.root, active),
            "expires_at": minted["ticket"]["expires_at"],
            "body_sha256": plan.sha256_normalized(body),
            "parts": {str(p): statuses[p]["status"] for p in plan.PARTS},
            "parts_table": plan.format_part_table(statuses),
            "next": "ExitPlanMode 로 Part %d 본문 그대로를 제출한다" % part,
            "degradations": ctx.degradations}


# ── status ──────────────────────────────────────────────────────────────────
def _lease_summary(root: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    base = os.path.join(project.sdd_dir(root), "leases")
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not name.endswith(".json"):
            continue
        try:
            data = leases.load(os.path.join(base, name))
        except leases.LeaseError:
            out.append({"file": name, "malformed": True})
            continue
        lease_budget = data.get("budget") or {}   # 리스 도구호출 예산 ≠ lib.budget 달러 예산
        used = int(lease_budget.get("tool_calls_used") or 0)
        cap = max(1, int(lease_budget.get("tool_calls") or 1))
        out.append({"file": name, "tid": data.get("tid"), "feature": data.get("feature"),
                    "writes": data.get("writes"), "expires_at": data.get("expires_at"),
                    "expired": io.expired(data.get("expires_at")),
                    "budget_pct": int(round(100.0 * used / cap))})
    return out


def cmd_status(ctx: Ctx) -> Dict[str, Any]:
    try:
        feat: Optional[str] = ctx.feature()
    except RunnerError:
        feat = None
    st = state.load_or_none(ctx.root, feat) if feat else None
    if st is not None:
        absorbed = state.absorb_hook_events(ctx.root, st, ctx.run_id)
        if absorbed.get("applied"):
            save_state(ctx, st, "runner:status")
    tasks = state.tasks(st or {})
    done = [t for t in tasks if t.get("status") in state.DONE_STATES]
    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        armed = {"unreadable": str(exc)}
        ctx.degrade("enforce-unreadable", str(exc))
    lease_list = _lease_summary(ctx.root)
    residue = schedule.pending_residue(ctx.root)
    spend = budget.status(ctx.root, ctx.opt("run"), ctx.cfg)
    parts = plan.part_status(ctx.root, feat) if feat else {}
    out: Dict[str, Any] = {
        "ok": True, "root": ctx.root, "feature": feat,
        "phase": (st or {}).get("phase"),
        "parts": {str(k): v for k, v in parts.items()},
        "parts_table": plan.format_part_table(parts) if parts else "",
        "tasks": {"total": len(tasks), "done": len(done),
                  "blocked": state.blocking_set(st or {}) if st else {},
                  "list": [{"tid": t.get("tid"), "status": t.get("status"),
                            "title": t.get("title"), "attempts": t.get("attempts"),
                            "last_error": t.get("last_error")} for t in tasks]},
        "leases": lease_list, "armed": armed,
        "verify": (st or {}).get("verify", {}).get("last_run"),
        "residue": {"pending": len(residue), "list": residue},
        "counters": (st or {}).get("counters") or {},
        "budget": spend,
        "degradations": ctx.degradations}
    if not ctx.flag("line"):
        # pre-flight **미리보기**. statusline(`--line`)은 매 렌더마다 불리므로 여기서 뺀다 —
        # 진단 한 줄을 위해 git 을 4번 더 부르면 안 된다. fetch 는 어느 쪽이든 하지 않는다.
        out["preflight"] = preflight.run(ctx.root, config=ctx.cfg, run_id=ctx.run_id,
                                         fetch=False)
    target = ctx.opt("target") or (ctx.rest[0] if ctx.rest else None)
    if ctx.flag("why") or target:
        out["why"] = _why(ctx, st, str(target or ""))
    out["line"] = _status_line(ctx, st, lease_list, len(residue), spend)
    return out


def _status_line(ctx: Ctx, st: Optional[Dict[str, Any]], lease_list: Sequence[Dict[str, Any]],
                 residue_n: int = 0, spend: Optional[Dict[str, Any]] = None) -> str:
    tasks = state.tasks(st or {})
    done = len([t for t in tasks if t.get("status") in state.DONE_STATES])
    lease_pct = max([int(item.get("budget_pct") or 0) for item in lease_list] or [0])
    branch = gitq.current_branch(ctx.root) or "-"
    feat = (st or {}).get("feature") or "-"
    phase = (st or {}).get("phase") or "-"
    parts = [branch, "%s/%s" % (feat, phase), "tasks %d/%d" % (done, len(tasks)),
             "leases %d" % len(lease_list), "budget %d%%" % lease_pct,
             "residue %d" % int(residue_n)]
    # 달러 절은 **상한이 설정됐거나 실제로 돈을 쓴 런에만** 붙는다 — 기본 설치의 한 줄
    # 형식(G8 계약)을 바꾸지 않으면서 무인 실행에서는 소비/상한이 반드시 보이게 한다.
    usd = budget.line_segment(spend or {})
    if usd:
        parts.append(usd)
    return " │ ".join(parts)


def _why(ctx: Ctx, st: Optional[Dict[str, Any]], target: str) -> Dict[str, Any]:
    """대상의 전체 이력을 시간순 한 화면으로. 상태가 흩어져 있다는 사실을 사용자에게 넘기지 않는다."""
    timeline: List[Dict[str, Any]] = []
    task = state.get_task(st or {}, target) if st else None
    if task:
        for field, kind in (("started_at", "task-start"), ("finished_at", "task-end")):
            if task.get(field):
                timeline.append({"at": task[field], "kind": kind, "detail": dict(task)})
        if not task.get("started_at"):
            timeline.append({"at": "", "kind": "task", "detail": dict(task)})
    for ac in (st or {}).get("acs") or []:
        if str(ac.get("id")) == target:
            timeline.append({"at": "", "kind": "ac", "detail": dict(ac)})
    for item in _lease_summary(ctx.root):
        if item.get("tid") == target:
            timeline.append({"at": item.get("expires_at") or "", "kind": "lease",
                             "detail": item})
    events = project.hook_events_path(ctx.root, None)
    for path in (events, project.hook_events_path(ctx.root, ctx.run_id)):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle.readlines()[-2000:]:
                    if target and target in line:
                        try:
                            timeline.append({"at": json.loads(line).get("at") or "",
                                             "kind": "hook-event", "detail": json.loads(line)})
                        except ValueError:
                            continue
        except OSError:
            continue
    for entry in schedule.pending_residue(ctx.root):
        if not target or target in json.dumps(entry, ensure_ascii=False):
            timeline.append({"at": entry.get("created_at") or "", "kind": "residue",
                             "detail": entry})
    timeline.sort(key=lambda item: str(item.get("at") or ""))
    return {"target": target, "found": bool(timeline), "timeline": timeline}


# ── task ────────────────────────────────────────────────────────────────────
def cmd_task(ctx: Ctx) -> Dict[str, Any]:
    """`--skip`/`--adopt` 는 TID 를 값으로 받거나, TID 를 위치 인자로 두고 단독 플래그로 쓴다."""
    skip, adopt = ctx.args.get("skip"), ctx.args.get("adopt")
    retry = ctx.args.get("retry")
    tid = (skip if isinstance(skip, str) else None) or (adopt if isinstance(adopt, str) else None)
    tid = tid or (retry if isinstance(retry, str) else None)
    tid = tid or ctx.opt("tid") or (ctx.rest[0] if ctx.rest else None)
    if not tid:
        raise RunnerError(
            "`sdd task <TID> [--skip --reason R|--adopt --evidence CMD|--retry]`", 2)
    st, _ = load_state(ctx)
    if retry:
        out = schedule.retry(ctx.root, st, str(tid), str(ctx.opt("reason") or ""),
                             config=ctx.cfg)
    elif skip:
        out = schedule.skip(ctx.root, st, str(tid), str(ctx.opt("reason") or ""), config=ctx.cfg)
    elif adopt:
        out = schedule.adopt(ctx.root, st, str(tid), str(ctx.opt("evidence") or ""),
                             config=ctx.cfg)
    else:
        task = state.get_task(st, str(tid))
        if task is None:
            raise RunnerError("알 수 없는 TID: %s" % tid, 1)
        out = {"ok": True, "tid": tid, "task": task,
               "blocked": state.blocking_set(st).get(str(tid))}
    out["degradations"] = ctx.degradations
    return out


# ── residue ─────────────────────────────────────────────────────────────────
def cmd_residue(ctx: Ctx) -> Dict[str, Any]:
    """`sdd residue [--consume <goal_id|파일명|all> --reason R]`

    인자 없이 부르면 미소비 목록만 낸다(읽기 전용). `--consume` 은 `--skip` 과 같은
    형태를 쓴다 — 값을 받거나, 대상을 위치 인자로 두고 단독 플래그로 쓴다.
    """
    consume = ctx.args.get("consume")
    if not consume:
        pending = schedule.pending_residue(ctx.root)
        return {"ok": True, "pending": len(pending), "list": pending,
                "degradations": ctx.degradations}
    sel = consume if isinstance(consume, str) else (ctx.rest[0] if ctx.rest else "")
    if not sel:
        raise RunnerError("`sdd residue --consume <goal_id|파일명|all> --reason R`", 2)
    try:
        out = schedule.consume_residue(ctx.root, str(sel), str(ctx.opt("reason") or ""),
                                       by="runner:residue/%s" % ctx.run_id)
    except ValueError as exc:
        raise RunnerError(str(exc), 2) from exc
    except schedule.ScheduleError as exc:
        raise RunnerError(str(exc), 2) from exc
    out["degradations"] = ctx.degradations
    return out


# ── testlease ───────────────────────────────────────────────────────────────
def cmd_testlease(ctx: Ctx) -> Dict[str, Any]:
    action = (ctx.rest[0] if ctx.rest else "").strip()
    rest = ctx.rest[1:]
    feat = ctx.opt("feature") or (state.load_or_none(ctx.root, ctx.opt("feature") or "") or {}
                                  ).get("feature") or "adhoc"
    if action == "acquire":
        held = leases.testlease_acquire(ctx.root, str(feat), run_id=ctx.run_id, config=ctx.cfg,
                                        wait_s=ctx.num("wait"))
        return {"ok": held is not None, "path": held, "feature": feat,
                "reason": None if held else "test_lease.enabled=false — 리스를 잡지 않았다",
                "degradations": ctx.degradations}
    if action == "release":
        return {"ok": leases.testlease_release(ctx.root, str(feat), config=ctx.cfg),
                "feature": feat, "degradations": ctx.degradations}
    if action == "run":
        # 토큰이 여러 개면 **리스트 그대로** 넘긴다. " ".join 하면 인용이 사라져
        # `python3 -c "print(1)"` 이 셸 문법 오류가 된다(실측). 1개면 셸 문자열로 본다.
        cmd: Any = rest[0] if len(rest) == 1 else list(rest)
        if not rest:
            raise RunnerError("`sdd testlease run -- <명령>` 형태로 명령을 넘겨라", 2)
        try:
            proc = leases.testlease_run(ctx.root, str(feat), cmd, config=ctx.cfg,
                                        timeout=ctx.num("timeout", 1800.0))
        except leases.TestLeaseBusy as exc:
            raise RunnerError("test-lease 를 잡지 못했다: %s" % exc, 1) from exc
        tail = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
        return {"ok": proc.returncode == 0, "exit": proc.returncode,
                "cmd": cmd if isinstance(cmd, str) else shlex.join(cmd), "tail": tail,
                "feature": feat, "degradations": ctx.degradations}
    raise RunnerError("`sdd testlease acquire|release|run -- <명령>`", 2)


# ── abort ───────────────────────────────────────────────────────────────────
def cmd_abort(ctx: Ctx) -> Dict[str, Any]:
    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        armed = None
        ctx.degrade("enforce-unreadable", str(exc))
    run_id = str(ctx.opt("run") or (armed or {}).get("run_id") or ctx.run_id)
    killed: List[int] = []
    pid = (armed or {}).get("pid")
    progress = _read_progress(ctx.root, run_id)
    for candidate in (pid, (progress or {}).get("pid")):
        if candidate and project.pid_alive(candidate) and int(candidate) != os.getpid():
            try:
                os.kill(int(candidate), signal.SIGTERM)
                killed.append(int(candidate))
            except OSError as exc:
                ctx.degrade("kill-failed", "pid %s 를 종료하지 못했다: %s" % (candidate, exc))
    # ★ 러너 pid 만 죽이면 자식은 살아남는다. 자식은 start_new_session=True 로 뜨므로
    #   러너의 프로세스 그룹에 SIGTERM 을 보내도 닿지 않는다 — 실측으로 `--abort` 뒤에도
    #   자식 2개가 리스 없이 계속 돌았다. pid 파일을 근거로 명시적으로 끊는다.
    try:
        strays = spawn.kill_stray(ctx.root, run_id)
    except OSError as exc:
        strays = []
        ctx.degrade("stray-kill-failed", "자식 pid 파일을 훑지 못했다: %s" % exc)
    survivors = [item for item in strays if item.get("action") in ("survived", "unreadable",
                                                                  "skipped-fingerprint-mismatch")]
    if survivors:
        ctx.degrade("stray-children",
                    "중단 후에도 정리되지 않은 자식이 %d건 있다 — 직접 확인하라" % len(survivors),
                    survivors=survivors)
    disarmed = schedule.disarm(ctx.root, run_id)
    if not disarmed and armed:
        ctx.degrade("disarm-refused",
                    "다른 런의 enforce.json 이라 해제하지 않았다 (run_id=%s)"
                    % (armed or {}).get("run_id"))
    try:
        feat: Optional[str] = ctx.feature()
    except RunnerError:
        feat = None
    released = leases.release_all(ctx.root, feat)
    gc = pool.gc(ctx.root, config=ctx.cfg)
    residue = schedule.write_residue(
        ctx.root, feat or "", run_id, "abort",
        remaining=[schedule.issue("사용자가 런을 중단했다", "원인을 확인하고 재개하라", "runner")],
        next_actions=["`sdd status --why <TID>` 로 막힌 지점을 확인한다"])
    if progress:
        _write_progress(ctx.root, run_id, dict(progress, state="failed",
                                               error="abort", updated_at=io.now_iso()))
    return {"ok": True, "run_id": run_id, "disarmed": disarmed,
            "killed": sorted(set(killed)), "children": strays,
            "released_leases": released, "pool_gc": gc,
            "residue": project.rel(ctx.root, residue), "degradations": ctx.degradations}


# ── telemetry ───────────────────────────────────────────────────────────────
def cmd_telemetry(ctx: Ctx) -> Dict[str, Any]:
    tel = ctx.cfg.get("telemetry") or {}
    if not tel.get("enabled", True):
        return {"ok": True, "enabled": False, "degradations": ctx.degradations}
    base = tel.get("dir") or ".sdd/telemetry"
    path = os.path.join(ctx.root, base, "events.jsonl")
    event = ctx.opt("event")
    if event:
        payload = {"at": io.now_iso(), "run_id": ctx.run_id, "event": str(event)}
        for pair in ctx.rest:
            key, _, value = str(pair).partition("=")
            if key:
                payload[key] = value
        io.append_event(path, payload)
        return {"ok": True, "enabled": True, "recorded": project.rel(ctx.root, path),
                "event": payload, "degradations": ctx.degradations}
    features: Dict[str, Any] = {}
    fbase = os.path.join(project.sdd_dir(ctx.root), "features")
    for name in _subdirs(fbase):
        st = state.load_or_none(ctx.root, name) or {}
        tasks = state.tasks(st)
        features[name] = {"phase": st.get("phase"), "tasks": len(tasks),
                          "done": len([t for t in tasks if t.get("status")
                                       in state.DONE_STATES]),
                          "counters": st.get("counters") or {},
                          "verdict": ((st.get("verify") or {}).get("last_run") or {}
                                      ).get("verdict", {}).get("verdict")}
    runs = _subdirs(project.run_dir(ctx.root))
    events = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            events = sum(1 for _ in handle)
    except OSError:
        events = 0
    return {"ok": True, "enabled": True, "features": features, "runs": len(runs),
            "events": events, "residue": len(schedule.pending_residue(ctx.root)),
            "path": project.rel(ctx.root, path), "degradations": ctx.degradations}


# ── detach / watch (D-02 폴링 프로토콜) ─────────────────────────────────────
def progress_path(root: str, run_id: str) -> str:
    return os.path.join(project.run_dir(root, run_id), "progress.json")


def report_path(root: str, run_id: str) -> str:
    return os.path.join(project.run_dir(root, run_id), "report.json")


def _read_progress(root: str, run_id: str) -> Optional[Dict[str, Any]]:
    data = io.read_json(progress_path(root, run_id), default=None)
    return data if isinstance(data, dict) else None


def _write_progress(root: str, run_id: str, payload: Dict[str, Any]) -> str:
    return io.write_json(progress_path(root, run_id), payload)


def start_detached(ctx: Ctx, name: str, script: str) -> Dict[str, Any]:
    """`--detach` 를 뺀 같은 argv 를 자식으로 띄우고 즉시 run_id 를 돌려준다."""
    rundir = ctx.rundir()
    argv = [a for a in ctx.argv if a not in ("--detach", "--detach=true")]
    argv += ["--run", ctx.run_id]
    _write_progress(ctx.root, ctx.run_id,
                    {"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name, "state": "starting",
                     "pid": None, "started_at": io.now_iso(), "updated_at": io.now_iso()})
    log = os.path.join(rundir, "runner.out")
    env = dict(os.environ, SDD_RUN_ID=ctx.run_id, SDD_PROJECT_DIR=ctx.root, SDD_DETACHED="1")
    try:
        handle = open(log, "ab", buffering=0)
    except OSError as exc:
        raise RunnerError("detach 로그를 열 수 없다: %s" % exc, 1) from exc
    try:
        proc = subprocess.Popen([sys.executable, script] + argv, cwd=ctx.root, env=env,
                                stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                                start_new_session=True)
    except OSError as exc:
        handle.close()
        raise RunnerError("백그라운드 러너를 띄우지 못했다: %s" % exc, 1) from exc
    handle.close()
    _write_progress(ctx.root, ctx.run_id,
                    {"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name, "state": "running",
                     "pid": proc.pid, "started_at": io.now_iso(), "updated_at": io.now_iso()})
    return {"ok": True, "detached": True, "run_id": ctx.run_id, "pid": proc.pid, "cmd": name,
            "progress": project.rel(ctx.root, progress_path(ctx.root, ctx.run_id)),
            "log": project.rel(ctx.root, log),
            "poll": "sdd watch --run %s --timeout 90" % ctx.run_id,
            "protocol": {"exit_running": WATCH_RUNNING, "exit_done": WATCH_DONE,
                         "exit_failed": WATCH_FAILED},
            "degradations": ctx.degradations}


def finish_detached(ctx: Ctx, name: str, result: Dict[str, Any], failed: bool) -> None:
    """자식이 끝나며 남기는 완료 신호. watch 는 오직 이 파일들만 본다."""
    io.write_json(report_path(ctx.root, ctx.run_id), result)
    progress = _read_progress(ctx.root, ctx.run_id) or {}
    progress.update({"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name,
                     "state": "failed" if failed else "done", "pid": os.getpid(),
                     "updated_at": io.now_iso(), "finished_at": io.now_iso(),
                     "report": project.rel(ctx.root, report_path(ctx.root, ctx.run_id))})
    _write_progress(ctx.root, ctx.run_id, progress)


def cmd_watch(ctx: Ctx) -> Tuple[Dict[str, Any], int]:
    """폴링 프로토콜: `progress.json` 의 state 만 본다.

    - `done`/`failed` → `report.json` 을 실어 exit 10 / 20
    - `running`/`starting` 인데 pid 가 죽었다 → **실패**(exit 20). 침묵 성공 금지.
    - 타임아웃까지 진행 중 → exit 0. 호출자가 다시 부르면 된다.
    """
    run_id = str(ctx.opt("run") or "")
    if not run_id:
        raise RunnerError("`sdd watch --run <run_id>` 가 필요하다", 2)
    # `or 기본값` 을 쓰면 `--timeout 0` 이 기본 90s 로 되살아난다 (0 은 falsy).
    timeout = ctx.num("timeout", WATCH_TIMEOUT_S)
    poll = ctx.num("poll", WATCH_POLL_S)
    timeout = WATCH_TIMEOUT_S if timeout is None else float(timeout)
    poll = WATCH_POLL_S if poll is None else max(0.01, float(poll))
    deadline = time.time() + max(0.0, timeout)
    while True:
        progress = _read_progress(ctx.root, run_id)
        if progress is None:
            if time.time() >= deadline:
                return ({"ok": False, "run_id": run_id, "state": "unknown",
                         "error": "progress.json 이 없다 — 그런 런이 없거나 기동에 실패했다",
                         "degradations": ctx.degradations}, WATCH_FAILED)
        else:
            stage = str(progress.get("state") or "")
            if stage in ("done", "failed"):
                report = io.read_json(report_path(ctx.root, run_id), default=None)
                ok = stage == "done" and (report or {}).get("ok") is not False
                return ({"ok": ok, "run_id": run_id, "state": stage, "progress": progress,
                         "report": report, "degradations": ctx.degradations},
                        WATCH_DONE if ok else WATCH_FAILED)
            pid = progress.get("pid")
            if pid and not project.pid_alive(pid):
                return ({"ok": False, "run_id": run_id, "state": "crashed", "progress": progress,
                         "error": "러너 프로세스(pid %s)가 완료 신호 없이 사라졌다" % pid,
                         "log": project.rel(ctx.root, os.path.join(
                             project.run_dir(ctx.root, run_id), "runner.out")),
                         "degradations": ctx.degradations}, WATCH_FAILED)
        if time.time() >= deadline:
            return ({"ok": True, "run_id": run_id, "state": "running",
                     "progress": progress, "timeout_s": timeout,
                     "next": "sdd watch --run %s --timeout %d" % (run_id, int(timeout)),
                     "degradations": ctx.degradations}, WATCH_RUNNING)
        time.sleep(min(poll, max(0.0, deadline - time.time())))
