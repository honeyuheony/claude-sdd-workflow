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
        self._branch = False
        self._branch_value = None

    @property
    def in_main_checkout(self) -> bool:
        import os
        real = os.path.realpath(self.cwd)
        return (real == self.root or real.startswith(self.root + os.sep)) and not _slot(real)

    @property
    def branch(self):
        """현재 브랜치. 알 수 없으면 None (호출자가 fail-closed 로 접는다)."""
        import subprocess
        if self._branch:
            return self._branch_value
        self._branch = True
        try:
            proc = subprocess.run(["git", "-C", self.cwd, "rev-parse", "--abbrev-ref", "HEAD"],
                                  capture_output=True, text=True, timeout=3)
            self._branch_value = proc.stdout.strip() if proc.returncode == 0 else None
        except Exception:
            self._branch_value = None
        return self._branch_value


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


def _slot(path: str) -> str:
    import os
    parts = os.path.abspath(path).split(os.sep)
    for i in range(len(parts) - 2):
        if parts[i] == ".sdd" and parts[i + 1] == "worktrees":
            return os.sep.join(parts[:i + 3])
    return ""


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


# ── 쓰기 대상 수집 (④ 와 안전 바닥 5·6 이 공유한다) ───────────────────────
def _write_targets(info, seg, shparse):
    tool = info["tool"]
    pos = list(info["positional"])
    flags = info["flags"]
    out = [target for _op, target in shparse.redirects(seg) if target]
    if tool == "tee":
        out += pos
    elif tool in ("cp", "mv", "install", "ln") and len(pos) >= 2:
        out.append(pos[-1])
    elif tool == "sed" and (shparse.has_short_flag(flags, "i")
                            or any(f.startswith("--in-place") for f in flags)):
        out += pos[1:]
    elif tool == "dd":
        out += [a.split("=", 1)[1] for a in pos if a.startswith("of=")]
    elif tool in ("truncate", "rm", "chmod", "chown", "touch", "mkdir", "rmdir", "shred"):
        out += pos
    return [t for t in out if t and not t.startswith("-")]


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
        recursive = shparse.has_short_flag(flags, "r") or shparse.has_short_flag(flags, "R") \
            or "--recursive" in flags
        for arg in pos:
            if arg.strip() in DANGEROUS_RM:
                return "파괴적 명령 금지: `rm` 대상이 %s 다" % arg
            if recursive and _resolve(ctx, arg) in (ctx.root, "/"):
                return "파괴적 명령 금지: `rm -r` 대상이 PROJECT 루트다 (%s)" % arg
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
    shells = [c for c in cmds if c["tool"] in shparse.SHELLS and not c["positional"]]
    fetchers = [c for c in cmds if c["tool"] in ("curl", "wget")]
    if shells and fetchers:
        return "검사 불가한 래퍼: `curl|sh` 는 내용을 검사할 수 없다. 파일로 받아 읽은 뒤 실행한다."
    return None


def _floor_branch(info, ctx, shparse):
    if info["tool"] != "git":
        return None
    sub = info["subcmd"]
    if sub == "push":
        target = shparse.git_push_targets(info)
        if target["force"]:
            return "force push 금지: `-f`/`--force`/`--force-with-lease`/`+refspec`. 되돌림은 `git revert`."
        if ctx.default_branch in target["dsts"]:
            return ("기본 브랜치 보호: %s 로의 push 는 어떤 등급에서도 열리지 않는다\n"
                    "  feature 브랜치로 push 하고 PR 을 연다." % ctx.default_branch)
        if not target["dsts"] and ctx.branch == ctx.default_branch:
            return "기본 브랜치 보호: 현재 브랜치가 %s 다 (refspec 없는 push)" % ctx.default_branch
    if sub in ("commit", "merge"):
        if ctx.branch == ctx.default_branch:
            return ("기본 브랜치 보호: %s 에서 `git %s` 는 거부된다\n"
                    "  feature 브랜치에서 작업한다." % (ctx.default_branch, sub))
        if ctx.branch is None and ctx.in_main_checkout:
            return ("기본 브랜치 보호: 현재 브랜치를 확인할 수 없다 — 검사 불가 = 거부다\n"
                    "  `git rev-parse --abbrev-ref HEAD` 가 되는 상태에서 다시 시도한다.")
    if sub == "branch" and (shparse.has_short_flag(info["flags"], "D")
                            or shparse.has_short_flag(info["flags"], "M")):
        if ctx.default_branch in info["args"]:
            return "기본 브랜치 보호: %s 브랜치 삭제/이동은 거부된다" % ctx.default_branch
    if sub == "reset" and "--hard" in info["flags"] and ctx.in_main_checkout:
        return "git reset --hard 금지: 메인 체크아웃에서는 거부된다. `git revert -m 1 <sha>` 를 쓴다."
    if sub in REF_SUBCMDS:
        return "ref 직접 조작 금지: `git %s`. 필요하면 사람이 하네스 밖에서 한다." % sub
    return None


def _floor_gh(info, ctx, shparse):
    if info["tool"] == "gh" and info["subcmd"] == "pr" and "merge" in info["args"]:
        return "PR 자동 머지 금지: `gh pr merge`. 머지는 사람이 한다. 하네스는 PR 생성까지다."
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
    if info["tool"] not in READERS:
        return None
    for arg in info["positional"]:
        if _is_secret(arg):
            return ("시크릿 경로 접근: `%s` 로 %s 를 읽을 수 없다. 값이 필요하면 사용자에게 요청한다."
                    % (info["tool"], arg))
    return None


def _floor_protected(info, ctx, seg, shparse, write_guard, leases):
    for target in _write_targets(info, seg, shparse):
        resolved = _resolve(ctx, target)
        if _is_evidence(ctx, resolved):
            continue  # `.sdd/evidence/**` 는 증거 사다리의 유일한 예외다
        reason = write_guard.forbidden_reason(ctx.root, resolved, leases)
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
        if info["tool"] in INTERPRETERS and ("-c" in info["flags"] or "-e" in info["flags"]):
            return ("쓰기형 셸 구문 금지: `%s -c`. 인라인 스크립트는 검사할 수 없다."
                    % info["tool"])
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
        root = project.find_root(cwd)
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
        return _deny("lease 파일을 읽을 수 없음 / 만료됨 — %s\n"
                     "  복구: `sdd status <TID> --why` → `sdd build --resume`" % res.reason)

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
