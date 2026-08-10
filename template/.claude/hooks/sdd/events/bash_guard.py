"""PreToolUse bash-guard — matcher `Bash`. **순서가 계약이다**(매니페스트 §4.2):

  ① 등급 분기 → ② 등급 무관 안전 바닥 6항(D-23) → ③ 리스 forbidden_bash
  → ④ 쓰기형 셸 구문(D-25) → ⑤ tool_calls 예산

②가 어떤 early return 뒤에도 오면 안 된다. 그래서 `evaluate()` 는 ①의 결과를 **변수에만**
담아두고 ②를 무조건 계산한 뒤 ② 우선으로 판정한다. tests/test_guards.py 가 이 구조를
AST 로 고정한다(`test_safety_floor_runs_after_tier_branch`).

판정은 리터럴 매칭이 아니라 파싱 후 판정이다(D-24). 토큰화 실패 = DENY.
"""

from __future__ import annotations

import sys

WATCHDOG_S = 5
PASS_SENTINEL = '{"sddHookDecision":"pass"}'

SECRET_DIRS = (".ssh", ".aws", ".kube", ".gnupg")
READERS = ("cat", "less", "more", "head", "tail", "cp", "scp", "rsync", "rg", "grep", "egrep",
           "fgrep", "awk", "sed", "strings", "xxd", "od", "base64", "tar", "zip", "curl",
           "printenv", "env", "sort", "uniq", "nl", "bat", "jq")
WRITE_TOOLS = ("tee", "dd", "truncate", "install", "cp", "mv")

#: **쓰기 능력이 전혀 없는** 도구. 이 자리의 인자는 경로 검사에서 면제한다.
#: `READERS` 를 그대로 쓰면 안 된다 — 거기엔 `cp`·`rsync`·`tar`·`curl` 처럼 **쓰기도 하는**
#: 것이 섞여 있어서 `cp evil .claude/settings.json` 이 통과한다.
#:
#: 왜 면제하나: 안전 바닥은 모든 토큰에 `write_guard.forbidden_reason`(=**쓰기 술어**)을
#: 먹였다. 그래서 커맨드 문서가 지시하는 조회 명령들이 전부 거부됐다 —
#: `cat .sdd/.root`(doctor.md) · `tail -40 .sdd/logs/hook.log`(doctor.md) ·
#: `ls .claude/commands/sdd.md`(init.md) · `diff -u <경로> <경로>.sdd-new`(doctor.md).
#: 그런데 **같은 파일을 Read 도구로는 자유롭게 읽는다**(write-guard 의 matcher 는
#: `Write|Edit|MultiEdit|NotebookEdit` 뿐이다). 즉 이 거부는 보안 경계가 아니라 마찰이었다.
#: 리다이렉트 타깃은 아래에서 **따로** 검사하므로 `cat .claude/x > .claude/y` 는 계속 막힌다.
#: 뺀 것들과 이유 — 목록에 넣기 전에 **그 도구가 파일을 쓸 수 있는지** 먼저 확인하라:
#:   `find`  `-exec cp …` 로 임의 명령을 실행한다 (기존 테스트가 실제로 이 구멍을 잡았다)
#:   `sort`  `-o <파일>` 로 쓴다
#:   `uniq`  `uniq <입력> <출력>` 의 두 번째 인자가 출력이다
#:   `cp` `mv` `rsync` `tar` `curl` `sed` `awk`  전부 쓰기 경로가 있다
#:   `xxd`  `xxd -r <덤프> <출력>` 두 번째 위치 인자가 **출력 파일**이다 (실측으로 뚫렸다)
#:   `less` `-o <로그파일>` 로 쓴다
READ_ONLY_TOOLS = ("cat", "more", "head", "tail", "rg", "grep", "egrep", "fgrep",
                   "strings", "od", "nl", "bat", "wc", "file",
                   "stat", "diff", "ls", "basename", "dirname", "realpath", "du")

#: `git` 의 **조회 전용** 서브커맨드. `git` 자체는 쓰기도 하므로 서브커맨드로 가른다.
#: (`add`·`rm`·`mv`·`checkout`·`restore`·`clean`·`apply`·`reset` 등은 여기 없다.)
GIT_READ_SUBCMDS = ("status", "log", "show", "diff", "ls-files", "ls-tree", "rev-parse",
                    "describe", "blame", "cat-file", "shortlog", "rev-list", "grep")
INTERPRETERS = ("python", "python3", "perl", "ruby", "node", "php")
GLOBAL_INSTALLERS = {"npm": ("-g", "--global"), "pnpm": ("-g", "--global"),
                     "yarn": ("-g", "--global"), "pip": ("--user",), "pip3": ("--user",)}
REF_SUBCMDS = ("update-ref", "symbolic-ref", "filter-branch", "filter-repo")
DANGEROUS_RM = ("/", "/*", "~", "~/", "$HOME", "${HOME}", "*", "/.")


class Ctx:
    """판정에 필요한 프로젝트 문맥. 훅 1회 실행 동안 불변이다."""

    def __init__(self, root, cwd, config, res, armed, autonomy):
        import os
        self.root = root
        self.cwd = cwd
        self.config = config or {}
        self.res = res
        self.armed = armed
        self.autonomy = autonomy
        # 정규화된 값(assist)만 보면 오타난 등급을 조용히 삼킨다. 원본도 들고 있는다.
        self.autonomy_raw = os.environ.get("SDD_AUTONOMY")
        self.default_branch = str((self.config.get("project") or {}).get("default_branch")
                                  or "main")
        self.evidence_dir = os.environ.get("SDD_EVIDENCE_DIR") or ""
        self.owner = (res.root if (res is not None and res.ok) else None) or root
        self._branches = {}

    @property
    def in_main_checkout(self) -> bool:
        import os
        real = os.path.realpath(self.cwd)
        return (real == self.root or real.startswith(self.root + os.sep)) \
            and not _slot(real, self.root)

    def branch_at(self, where):
        """`where` 에서 본 현재 브랜치. 알 수 없으면 None (호출자가 fail-closed 로 접는다).

        `git -C <path>` 는 판정 대상 레포를 통째로 바꾼다. cwd 기준으로만 브랜치를 읽으면
        `git -C /other push` 가 엉뚱한 브랜치로 판정된다.
        """
        import subprocess
        key = str(where or self.cwd)
        if key in self._branches:
            return self._branches[key]
        value = None
        try:
            proc = subprocess.run(["git", "-C", key, "rev-parse", "--abbrev-ref", "HEAD"],
                                  capture_output=True, text=True, timeout=3)
            value = proc.stdout.strip() if proc.returncode == 0 else None
        except Exception:
            value = None
        self._branches[key] = value or None
        return self._branches[key]

    @property
    def branch(self):
        return self.branch_at(self.cwd)


# ── 출력 / 워치독 (lib 에 의존하지 않는다) ────────────────────────────────
def _emit(payload: str) -> int:
    try:  # 로케일이 C 면 stdout 이 ascii 라 한국어 deny 사유가 통째로 날아간다
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout.write(payload)
    sys.stdout.flush()
    return 0


def _deny(reason: str) -> int:
    import json
    return _emit(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason}}, ensure_ascii=False))


# 리스 해석 실패는 원인마다 복구 방법이 다르다. 한 문장으로 뭉뚱그리면
# "만료됐다" 는 거짓 원인과 존재하지 않는 복구 명령을 인쇄하게 된다.
def _lease_failure_message(res) -> str:
    import os
    import lib.leases as _lz
    path = res.path or os.environ.get("SDD_LEASE") or "(SDD_LEASE 미설정)"
    if res.status == _lz.STATUS_MISSING:
        cause = "리스 파일이 사라졌다 (빌드가 중단됐거나 잔재가 정리됐다)"
        fix = "`sdd status --json` 으로 런 상태를 확인하고, 무장 잔재면 `sdd build --abort`"
    elif res.status == _lz.STATUS_EXPIRED:
        cause = "리스 TTL 이 지났다"
        fix = "`sdd build --abort` 로 잔재를 정리한 뒤 빌드를 다시 실행한다"
    elif "writes" in (res.reason or ""):
        cause = "이 태스크에 선언된 write-set 이 없다"
        fix = "plan.md Part 3 의 해당 태스크에 `writes:` 를 채우거나 태스크를 지운다"
    else:
        cause = "리스를 해석할 수 없다"
        fix = "`sdd status --json` 으로 확인하고, 복구가 안 되면 `sdd build --abort`"
    return ("리스 해석 실패 — %s.\n  사유: %s\n  SDD_LEASE : %s\n  복구: %s"
            % (cause, res.reason, path, fix))


def _pass() -> int:
    return _emit(PASS_SENTINEL)


def _watchdog(seconds: int) -> None:
    import signal

    def _blow(_signum, _frame):
        raise TimeoutError("bash-guard 내부 워치독 %d초 초과" % seconds)

    try:
        signal.signal(signal.SIGALRM, _blow)
        signal.alarm(seconds)
    except (ValueError, AttributeError, OSError):
        pass


def _hooks_dir() -> str:
    import os
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _slot(path: str, root: str = "") -> str:
    """워크트리 슬롯 판정은 `lib/project.slot_base` 한 곳에만 있다 (M7)."""
    from lib import project
    return project.slot_base(root, path)


def _resolve(ctx: Ctx, raw: str) -> str:
    import os
    # 모델이 쓴 `$SDD_EVIDENCE_DIR` 를 펼친다. 훅은 셸의 자식이 아니므로 여기서 보이는
    # 환경변수는 러너가 주입한 것뿐이고, 모델의 `VAR=x cmd` 접두사는 영향을 주지 못한다.
    path = os.path.expanduser(os.path.expandvars(raw))
    if not os.path.isabs(path):
        path = os.path.join(ctx.cwd, path)
    return os.path.realpath(path)


def _is_evidence(ctx: Ctx, resolved: str) -> bool:
    """증거 사다리 예외 (D-25). SDD_EVIDENCE_DIR 은 러너만 주입한다."""
    import os
    base = ctx.evidence_dir
    if not base:
        return False
    base = os.path.realpath(os.path.expanduser(base))
    return resolved == base or resolved.startswith(base.rstrip(os.sep) + os.sep)


#: 하네스 러너 — **실행 대상**이지 쓰기 대상이 아니다.
HARNESS_RUNNERS = (".claude/hooks/sdd/sdd", ".claude/hooks/sdd/sdd-hook.sh")


def _is_harness_runner(ctx: "Ctx", token: str, write_guard) -> bool:
    """`argv[0]` 이 하네스 러너인가.

    커맨드 문서 8개가 **32곳**에서 `.claude/hooks/sdd/sdd <서브커맨드>` 를 부르라고 지시한다.
    그런데 안전 바닥은 argv 의 모든 토큰을 경로 후보로 훑으므로 `argv[0]` 인 러너 자신이
    하네스 glob 에 걸려 **`sdd status` 조차 deny** 됐다 — 하네스가 자기 러너를 못 부르는
    상태였다. 이 레포에는 훅이 배선된 적이 없어(`.claude/settings.json` 에 hooks 키 없음)
    001~003 개발 내내 드러나지 않았고, 기존 가드 테스트는 write-guard 로 **파일 쓰기만**
    검사해 이 경로를 비워 두었다.

    실행 자리만 예외로 한다. `cat .claude/hooks/sdd/sdd` 는 `argv[0]` 이 `cat` 이므로
    여전히 거부되고, 러너에 넘긴 **인자**도 그대로 검사된다.
    """
    return write_guard.repo_rel(ctx.root, _resolve(ctx, token)) in HARNESS_RUNNERS


# ── 경로 후보 수집 (안전 바닥 6항이 쓴다) ─────────────────────────────────
# 도구 allowlist 로 "쓰기 대상" 을 고르면 목록 밖 도구가 전부 무검사로 통과한다 —
# `python3 -c`, `perl -e`, `node -e`, `awk 'BEGIN{...>file}'`, `find -exec cp`, `rsync`,
# `tar -C`, `patch`, `ed`, `git checkout -- <path>` 가 전부 그렇게 빠져나갔다. 도구를
# 열거하는 방향으로는 이길 수 없으므로 방향을 뒤집는다: **세그먼트의 모든 비플래그 토큰**을
# 경로 후보로 보고 하네스 경로에 걸리면 거부한다. 읽기 전용인데 거부되는 오탐은 허용되는
# 방향이다(거부 사유가 인쇄되므로 모델은 다른 방법을 고른다).
_PATHISH = r"[^\s'\"`;|&<>()]*(?:\.claude|\.sdd|\.mcp)[^\s'\"`;|&<>()]*"


def _path_candidates(token):
    """토큰 자체 + 그 안에 **박혀 있는** 하네스 경로 조각.

    `awk 'BEGIN{print 1 > ".claude/settings.json"}'` 처럼 인용부호로 감싼 프로그램 본문은
    통째로 한 토큰이라 그대로 resolve 하면 아무것도 안 걸린다.
    """
    import re
    out = [token]
    for hit in re.findall(_PATHISH, token or ""):
        if hit and hit not in out:
            out.append(hit)
    return out


# ── ① 등급 분기 ───────────────────────────────────────────────────────────
def _tier_branch(cmds, ctx: Ctx):
    """`SDD_AUTONOMY` 를 읽는 **유일한** 지점. 여기서 무엇을 반환하든 ②는 실행된다.

    assist 에서는 사람 확인이 전제된 명령(패키지 추가·마이그레이션)을 훅 단계에서 막지 않고
    permissions.ask 에 맡긴다. 즉 이 단계가 등급별로 늘리는 제약은 현재 없고, 등급이
    안전 바닥을 **줄이지 못한다**는 것이 요점이다 (D-26 표의 마지막 행).
    """
    raw = (ctx.autonomy_raw or "").strip()
    if raw and raw.lower() not in ("assist", "auto"):
        return ("알 수 없는 SDD_AUTONOMY 등급: %r — 검사 불가 = 거부다\n"
                "  `.claude/settings.json` 의 env.SDD_AUTONOMY 를 assist 또는 auto 로 고친다." % raw)
    return None


# ── ② 안전 바닥 6항 (등급 무관, D-23) ─────────────────────────────────────
def _floor_wrapper(info, ctx, shparse):
    if info.get("wrapped"):
        return ("검사 불가한 래퍼: `%s` 로 감싼 명령은 판정할 수 없다\n"
                "  명령을 그대로 쓴다. eval / base64 / exec / sh -c / bash -c 는 무조건 거부다."
                % info["tool"])
    return None


def _floor_destructive(info, ctx, shparse):
    tool, pos, flags = info["tool"], info["positional"], info["flags"]
    if tool == "rm":
        import os
        home = os.path.realpath(os.path.expanduser("~"))
        for arg in pos:
            if arg.strip() in DANGEROUS_RM:
                return "파괴적 명령 금지: `rm` 대상이 %s 다" % arg
            # 리터럴 목록은 슬래시 하나(`$HOME/`)로 빠져나간다. 판정은 **해석된 경로**로 한다.
            resolved = _resolve(ctx, arg)
            if resolved in ("/", home, ctx.root) or ctx.root.startswith(resolved + os.sep):
                return ("파괴적 명령 금지: `rm` 대상(%s)이 %s 로 해석된다 — 홈/루트/PROJECT "
                        "또는 그 조상이다" % (arg, resolved))
    if tool == "git" and info["subcmd"] == "clean" and shparse.has_short_flag(flags, "x"):
        return "파괴적 명령 금지: `git clean -x` 는 워크트리 풀과 `.env` 를 지운다"
    if tool in GLOBAL_INSTALLERS:
        if any(flag in info["flags"] for flag in GLOBAL_INSTALLERS[tool]):
            return "파괴적 명령 금지: 전역 패키지 설치는 하네스가 허용하지 않는다"
    if tool in ("apt", "apt-get", "yum", "dnf", "brew", "pacman") and info["subcmd"] in (
            "install", "remove", "purge", "upgrade"):
        return "파괴적 명령 금지: 시스템 패키지 조작은 하네스가 허용하지 않는다"
    joined = " ".join(info["argv"]).upper()
    if "DROP DATABASE" in joined or "DROP SCHEMA" in joined:
        return "파괴적 명령 금지: DROP DATABASE / DROP SCHEMA"
    return None


def _floor_pipe_to_shell(cmds, shparse):
    # `curl … | python3` 은 `curl … | sh` 와 완전히 같은 것이다. 우변에 인터프리터를 합친다.
    sinks = tuple(shparse.SHELLS) + INTERPRETERS
    shells = [c for c in cmds if c["tool"] in sinks and not c["positional"]]
    fetchers = [c for c in cmds if c["tool"] in ("curl", "wget")]
    if shells and fetchers:
        return ("검사 불가한 래퍼: `curl|%s` 는 내용을 검사할 수 없다. 파일로 받아 읽은 뒤 "
                "실행한다." % shells[0]["tool"])
    return None


def _floor_git_alias(info, ctx, shparse):
    """`git -c alias.x=<무엇이든> x` 는 서브커맨드 파싱을 통째로 우회한다."""
    if info["tool"] != "git":
        return None
    for name in shparse.git_config_names(info):
        if name.lower().startswith("alias."):
            return ("git alias 주입 금지: `git -c %s=…` 는 서브커맨드 판정을 우회한다\n"
                    "  실행하려는 git 명령을 그대로 쓴다. 검사 불가 = 거부다." % name)
    return None


def _floor_branch(info, ctx, shparse):
    if info["tool"] != "git":
        return None
    sub = info["subcmd"]
    branch_sensitive = sub in ("push", "commit", "merge", "reset", "branch")
    where = ctx.cwd
    if branch_sensitive:
        override, blocked = shparse.git_scope(info)
        if blocked:
            return ("검사 불가한 git 스코프: `%s` 는 판정 대상 레포를 바꾼다\n"
                    "  해당 레포에서 직접 실행한다. 검사 불가 = 거부다." % blocked)
        if override:
            where = _resolve(ctx, override)
    branch = ctx.branch_at(where)
    if sub == "push":
        target = shparse.git_push_targets(info)
        for spec in target["refspecs"]:
            if set(spec) & shparse.UNCHECKABLE_REF_CHARS:
                return ("검사 불가한 refspec: `%s` 에 셸이 나중에 펼칠 것(`{}` `$` 백틱 "
                        "역슬래시 개행)이 남아 있다\n"
                        "  브랜치 이름을 그대로 적는다. 검사 불가 = 거부다." % spec)
        if target["force"]:
            return "force push 금지: `-f`/`--force`/`--force-with-lease`/`+refspec`. 되돌림은 `git revert`."
        if ctx.default_branch in target["dsts"]:
            return ("기본 브랜치 보호: %s 로의 push 는 어떤 등급에서도 열리지 않는다\n"
                    "  feature 브랜치로 push 한다." % ctx.default_branch)
        if not target["dsts"]:
            if branch == ctx.default_branch:
                return ("기본 브랜치 보호: 현재 브랜치가 %s 다 (refspec 없는 push)"
                        % ctx.default_branch)
            # commit/merge 는 브랜치를 못 읽으면 거부하는데 push 만 통과시키는 것은
            # 비대칭이었다. refspec 이 없으면 목적지는 현재 브랜치이므로 판정 불가다.
            if branch is None:
                return ("기본 브랜치 보호: 현재 브랜치를 확인할 수 없다 — 검사 불가 = 거부다 "
                        "(refspec 없는 push)\n"
                        "  refspec 을 명시하거나, `git rev-parse --abbrev-ref HEAD` 가 되는\n"
                        "  상태에서 다시 시도한다.")
    if sub in ("commit", "merge"):
        if branch == ctx.default_branch:
            return ("기본 브랜치 보호: %s 에서 `git %s` 는 거부된다\n"
                    "  feature 브랜치에서 작업한다." % (ctx.default_branch, sub))
        if branch is None and ctx.in_main_checkout:
            return ("기본 브랜치 보호: 현재 브랜치를 확인할 수 없다 — 검사 불가 = 거부다\n"
                    "  `git rev-parse --abbrev-ref HEAD` 가 되는 상태에서 다시 시도한다.")
    if sub == "branch":
        flags = info["flags"]
        # 장문자(`--delete --force`)로 쓰면 단문자 검사만으로는 빠져나간다.
        gone = (shparse.has_short_flag(flags, "D") or shparse.has_short_flag(flags, "d")
                or shparse.has_short_flag(flags, "M") or shparse.has_short_flag(flags, "m")
                or "--delete" in flags or "--move" in flags)
        if gone and ctx.default_branch in info["args"]:
            return "기본 브랜치 보호: %s 브랜치 삭제/이동은 거부된다" % ctx.default_branch
    if sub == "reset" and "--hard" in info["flags"] and ctx.in_main_checkout:
        return "git reset --hard 금지: 메인 체크아웃에서는 거부된다. `git revert -m 1 <sha>` 를 쓴다."
    if sub in REF_SUBCMDS:
        return "ref 직접 조작 금지: `git %s`. 필요하면 사람이 하네스 밖에서 한다." % sub
    return None


def _floor_gh(info, ctx, shparse):
    if info["tool"] != "gh":
        return None
    if info["subcmd"] == "pr" and "merge" in info["args"]:
        return "PR 자동 머지 금지: `gh pr merge`. 머지는 사람이 한다. 하네스는 PR 생성까지다."
    # `gh api -X PUT repos/o/r/pulls/1/merge` 는 서브커맨드가 `api` 라 위 검사를 빠져나간다.
    if info["subcmd"] == "api":
        for arg in info["args"]:
            if arg.split("?", 1)[0].rstrip("/").endswith("/merge"):
                return ("PR 자동 머지 금지: `gh api … %s`. 머지는 사람이 한다.\n"
                        "  하네스는 PR 생성까지다." % arg)
    return None


def _is_secret(path: str) -> bool:
    import posixpath
    text = (path or "").replace("\\", "/")
    name = posixpath.basename(text)
    if name.startswith(".env") or name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    if name.endswith(".pem") or name.endswith(".p12") or name.endswith(".key"):
        return True
    return any(part in SECRET_DIRS for part in text.split("/"))


def _floor_secrets(info, ctx, shparse):
    # READERS allowlist 로는 `openssl rsa -in ~/.ssh/id_rsa` 같은 목록 밖 도구를 놓친다.
    # 도구가 아니라 **경로**로 판정한다 (READERS 는 사유 문구용으로만 남는다).
    for arg in info["positional"]:
        if _is_secret(arg):
            return ("시크릿 경로 접근: `%s` 로 %s 를 읽을 수 없다. 값이 필요하면 사용자에게 요청한다."
                    % (info["tool"], arg))
    return None


def _floor_protected(info, ctx, seg, shparse, write_guard, leases):
    # 인라인 스크립트는 무엇을 쓰는지 판정할 방법이 없다. 무장 여부와 무관하게 접는다
    # (`-c` 는 `-uc`/`-cx` 처럼 뭉쳐 올 수 있으므로 has_short_flag 로 푼다).
    if info["tool"] in INTERPRETERS and (shparse.has_short_flag(info["flags"], "c")
                                         or shparse.has_short_flag(info["flags"], "e")):
        return ("쓰기형 셸 구문 금지: `%s` 의 인라인 스크립트(`-c`/`-e`)는 검사할 수 없다.\n"
                "  스크립트를 파일로 두고 실행하거나, 파일 쓰기는 Write/Edit 도구로 한다."
                % info["tool"])
    argv = list(info["argv"] or [])
    # `argv[0]` 은 **실행 대상**이다. 하네스 러너를 부르는 것은 커맨드 문서가 지시하는
    # 정상 경로이므로 실행 자리에서만 뺀다 (`_is_harness_runner` 의 docstring 참조).
    if argv and _is_harness_runner(ctx, argv[0], write_guard):
        argv = argv[1:]
    # 순수 조회 명령의 인자는 보지 않는다 (`READ_ONLY_TOOLS` 의 docstring 참조).
    # 리다이렉트 타깃은 바로 아래에서 따로 모으므로 `cat .claude/x > .claude/y` 는 계속 막힌다.
    tool = str(info.get("tool") or "")
    if tool in READ_ONLY_TOOLS or (tool == "git"
                                   and str(info.get("subcmd") or "") in GIT_READ_SUBCMDS):
        argv = []
    tokens = [t for t in argv if t and not t.startswith("-")]
    tokens += [t for _op, t in shparse.redirects(seg) if t]
    seen = set()
    for token in tokens:
        for cand in _path_candidates(token):
            if not cand or cand in seen:
                continue
            seen.add(cand)
            resolved = _resolve(ctx, cand)
            if _is_evidence(ctx, resolved):
                continue  # `.sdd/evidence/**` 는 증거 사다리의 유일한 예외다
            reason = (write_guard.forbidden_reason(ctx.root, resolved, leases)
                      or write_guard.harness_area_reason(ctx.root, resolved))
            if reason:
                return reason
    return None


def _safety_floor(cmds, segs, ctx, shparse, write_guard, leases):
    """등급을 읽지 않는다. 6항 전부가 assist / auto 에서 동일하게 적용된다."""
    reason = _floor_pipe_to_shell(cmds, shparse)
    if reason:
        return reason
    for info, seg in zip(cmds, segs):
        reason = (_floor_wrapper(info, ctx, shparse)
                  or _floor_destructive(info, ctx, shparse)
                  or _floor_git_alias(info, ctx, shparse)
                  or _floor_branch(info, ctx, shparse)
                  or _floor_gh(info, ctx, shparse)
                  or _floor_secrets(info, ctx, shparse)
                  or _floor_protected(info, ctx, seg, shparse, write_guard, leases))
        if reason:
            return reason
    return None


# ── ③ forbidden_bash / ④ 쓰기형 셸 구문 ──────────────────────────────────
def _forbidden_bash(cmds, ctx, shparse):
    if ctx.res is None or not ctx.res.ok:
        return None
    for entry in (ctx.res.lease or {}).get("forbidden_bash") or []:
        try:
            wanted = shparse.tokens(str(entry))
        except shparse.TokenizeError:
            continue
        if not wanted:
            continue
        import posixpath
        head = posixpath.basename(wanted[0])
        for info in cmds:
            if info["tool"] != head:
                continue
            if all(any(t == token for t in info["argv"][1:]) for token in wanted[1:]):
                return ("forbidden_bash: 이 태스크의 리스가 `%s` 를 금지한다\n"
                        "  정말 필요하면 plan.md Part 1 의 forbidden_bash: 를 고쳐야 하고\n"
                        "  그것은 재승인 대상이다." % entry)
    return None


def _write_syntax(cmds, segs, ctx, shparse):
    """무장 중 파일 쓰기는 Write/Edit 도구로만. 예외는 $SDD_EVIDENCE_DIR 리다이렉션뿐 (D-25)."""
    if not ctx.armed:
        return None
    for info, seg in zip(cmds, segs):
        for _op, target in shparse.redirects(seg):
            if _is_evidence(ctx, _resolve(ctx, target)):
                continue
            return ("쓰기형 셸 구문 금지: 리다이렉션 `%s`\n"
                    "  파일 쓰기는 Write/Edit 도구로만 한다. 예외는 $SDD_EVIDENCE_DIR 하위뿐이다."
                    % target)
        if info["tool"] in WRITE_TOOLS:
            return "쓰기형 셸 구문 금지: `%s`. 파일 쓰기는 Write/Edit 도구로만 한다." % info["tool"]
        if info["tool"] == "sed" and (shparse.has_short_flag(info["flags"], "i")
                                      or any(f.startswith("--in-place") for f in info["flags"])):
            return "쓰기형 셸 구문 금지: `sed -i`. 파일 쓰기는 Write/Edit 도구로만 한다."
        # 인터프리터 인라인 스크립트(`python3 -c` / `-uc` / `perl -e`)는 무장 여부와 무관하게
        # ②안전 바닥(_floor_protected)이 접는다. 여기서 다시 세면 무장 중에만 막히는 것처럼
        # 보이는 약한 계약이 남는다.
    return None


# ── 판정 (순서가 계약이다) ────────────────────────────────────────────────
def evaluate(cmds, segs, ctx, shparse, write_guard, leases):
    tier = _tier_branch(cmds, ctx)                                   # ① 등급 분기
    floor = _safety_floor(cmds, segs, ctx, shparse, write_guard, leases)  # ② 안전 바닥 (무조건)
    if floor:
        return floor
    if tier:
        return tier
    reason = _forbidden_bash(cmds, ctx, shparse)                     # ③
    if reason:
        return reason
    return _write_syntax(cmds, segs, ctx, shparse)                   # ④


def _command_paths(command):
    """명령문에 박힌 절대경로 후보. 토큰화 이전이므로 파싱 실패와 무관하게 동작해야 한다."""
    import re
    return re.findall(r"/[^\s'\"`;|&<>()]+", command or "")[:32]


def _record(root, event) -> None:
    try:
        import os
        from lib import io, project
        io.append_event(project.hook_events_path(root, os.environ.get("SDD_RUN_ID")),
                        {"type": "denied_bash", "at": io.now_iso(),
                         "session_id": str(event.get("session_id") or "")})
    except Exception:
        pass


def _run() -> int:
    import os
    hooks = _hooks_dir()
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    from lib import io, leases, project, shparse
    from events import write_guard

    try:
        event = io.read_event()
    except Exception as exc:
        return _deny("malformed hook payload: %s" % exc)
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return _deny("malformed hook payload: tool_input 이 JSON 객체가 아니다")
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return _pass()  # 실행할 명령이 없다 (`Bash` 의 다른 모드). 판정할 것이 없다.
    cwd = str(event.get("cwd") or os.getcwd())

    try:
        # 스코프는 cwd 가 아니라 대상이다. cwd 를 프로젝트 밖에 두고 명령 안에서만
        # 프로젝트 절대경로를 겨냥하는 우회를 막으려고 절대경로 토큰으로도 루트를 찾는다.
        root = project.find_root_for(cwd, _command_paths(command))
    except project.ProjectError as exc:
        return _deny("%s\n  복구: `sdd doctor` 로 `.sdd/.root` 를 확인한다." % exc)
    if root is None:
        return _pass()

    try:
        segs = shparse.segments(command)
        cmds = [shparse.classify(shparse.tokens(seg)) for seg in segs]
    except shparse.TokenizeError as exc:
        _record(root, event)
        return _deny("토큰화 실패: %s\n  명령을 다시 쓴다. 검사 불가 = 거부다." % exc)

    try:
        armed = project.armed(root) is not None
    except project.ProjectError as exc:
        return _deny("enforce.json 을 읽을 수 없음 — 무장 여부를 판정할 수 없다: %s\n"
                     "  복구: `sdd build --abort`" % exc)
    res = leases.resolve() if armed else None
    if armed and res is not None and res.status != leases.STATUS_UNSET and not res.ok:
        _record(root, event)
        return _deny(_lease_failure_message(res))

    ctx = Ctx(root, cwd, project.load_config(root), res, armed, project.autonomy())
    reason = evaluate(cmds, segs, ctx, shparse, write_guard, leases)
    if reason:
        _record(root, event)
        return _deny(reason)

    # ⑤ tool_calls 예산 — 판정을 통과한 호출만 소비한다
    if armed and res is not None and res.ok:
        try:
            leases.bump_budget(res.path, None)
        except leases.BudgetExceeded as exc:
            _record(root, event)
            return _deny("tool_calls 예산 초과: %s\n  blockers[] 로 보고한다." % exc.reason)
    return _pass()


def main(_argv=None) -> int:
    try:
        _watchdog(WATCHDOG_S)
        return _run()
    except BaseException as exc:
        return _deny("sdd bash-guard internal error: %s: %s" % (type(exc).__name__, exc))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
