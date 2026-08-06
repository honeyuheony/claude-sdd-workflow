"""D-24 bash 토큰화·판정. 리터럴 denylist 가 아니라 **파싱 후 판정**한다.

`git push -f origin HEAD:main` / `git push origin +feat:main` / `git -C . push` /
`PAGER=cat git push` 가 전부 같은 `(tool=git, subcmd=push, dst=main)` 으로 접히는 것이
이 모듈의 존재 이유다. 토큰화 불가는 예외이며 호출자는 그것을 DENY 로 접어야 한다.
python3 표준 라이브러리만 쓴다.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from typing import Any, Dict, List, Optional, Sequence, Tuple


class TokenizeError(ValueError):
    """따옴표 불균형·닫히지 않은 치환 등. 검사 불가 = 거부다."""


# `&` 는 `>&2` / `&>` 와 구분이 필요하므로 SEPARATORS 에 넣지 않고 따로 다룬다.
SEPARATORS = ";\n|()"
WRAPPERS = ("eval", "exec", "base64", "source", "xargs")
SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "busybox")
UNWRAP = ("command", "builtin", "nohup", "nice", "stdbuf", "setsid", "sudo", "doas", "time")
SYNTAX_TOKENS = frozenset(("{", "}", "(", ")", "!", "then", "do", "else", "elif", "fi", "done"))
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*=")
DURATION_RE = re.compile(r"^[0-9]+(\.[0-9]+)?[smhd]?$")

GIT_GLOBAL_VALUE_FLAGS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path")
GIT_GLOBAL_BOOL_FLAGS = ("-p", "-P", "--paginate", "--no-pager", "--bare", "--literal-pathspecs",
                         "--no-replace-objects", "--no-optional-locks", "--no-lazy-fetch")
FORCE_FLAGS = ("-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror")


# ── 1) 세그먼트 분할 ────────────────────────────────────────────────────────
def _find_close_paren(text: str, start: int) -> int:
    """text[start] 가 `(` 일 때 짝이 되는 `)` 의 인덱스. 따옴표·중첩을 존중한다."""
    depth, i, quote, n = 1, start + 1, None, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            i += 2
            continue
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise TokenizeError("닫히지 않은 명령 치환 `$(`")


def _walk(text: str) -> Tuple[List[str], List[str]]:
    """한 번의 스캔으로 (세그먼트들, 명령치환 내부들) 을 만든다.

    큰따옴표 **안에서도** `$(...)` 와 백틱은 실행되므로 따옴표 상태만으로 건너뛰면 안 된다
    (`echo "$(git push origin main)"` 우회를 막는 지점이다). 반대로 작은따옴표 안은 전부
    리터럴이다.
    """
    segs: List[str] = []
    inner: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            buf.append(ch); buf.append(text[i + 1]); i += 2; continue
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1; continue
        if ch in "$<>" and i + 1 < n and text[i + 1] == "(":
            close = _find_close_paren(text, i + 1)
            inner.append(text[i + 2:close]); buf.append(" "); i = close + 1; continue
        if ch == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise TokenizeError("닫히지 않은 백틱")
            inner.append(text[i + 1:j]); buf.append(" "); i = j + 1; continue
        if ch in "'\"":
            quote = None if quote == ch else (quote or ch)
            buf.append(ch); i += 1; continue
        if quote:                       # 큰따옴표 안에서는 분리자가 그냥 문자다
            buf.append(ch); i += 1; continue
        if ch == "&":
            prev = buf[-1] if buf else ""
            nxt = text[i + 1] if i + 1 < n else ""
            # `2>&1` / `&>out` 은 리다이렉션이지 분리자가 아니다. prev 가 빈 문자열일 때
            # `prev in "><"` 가 참이 되는 함정을 피하려고 prev 를 먼저 검사한다.
            if (prev and prev in "><") or nxt == ">":
                buf.append(ch); i += 1; continue
            segs.append("".join(buf)); buf = []; i += 1; continue
        if ch in SEPARATORS:
            segs.append("".join(buf)); buf = []; i += 1; continue
        buf.append(ch); i += 1
    if quote:
        raise TokenizeError("따옴표 불균형: %s" % quote)
    segs.append("".join(buf))
    return segs, inner


def segments(cmd: str, _depth: int = 0) -> List[str]:
    """`;` `&&` `||` `|` 개행 `$(` 백틱 으로 나눈 실행 단위. `A && B` 은닉을 편다."""
    if _depth > 8:
        raise TokenizeError("명령 치환 중첩이 너무 깊다")
    raw, inner = _walk(cmd or "")
    out = [s.strip() for s in raw if s.strip()]
    for piece in inner:
        out.extend(segments(piece, _depth + 1))
    return out


def tokens(seg: str) -> List[str]:
    """실패 시 TokenizeError. 호출자는 이것을 DENY 로 접어야 한다 (D-24 2단계)."""
    try:
        return shlex.split(seg, comments=True, posix=True)
    except ValueError as exc:
        raise TokenizeError("토큰화 실패: %s" % exc) from exc


# ── 2) 분류 ────────────────────────────────────────────────────────────────
def _consume_git_globals(rest: List[str]) -> List[str]:
    out = list(rest)
    while out:
        head = out[0]
        if head in GIT_GLOBAL_VALUE_FLAGS:
            del out[0:2]
            continue
        if any(head.startswith(flag + "=") for flag in GIT_GLOBAL_VALUE_FLAGS):
            del out[0]
            continue
        if head in GIT_GLOBAL_BOOL_FLAGS:
            del out[0]
            continue
        break
    return out


def classify(toks: Sequence[str]) -> Dict[str, Any]:
    """→ `{tool, subcmd, flags, args, positional, argv, assigns, wrapped}`.

    앞쪽 `VAR=value` 와 `env`/`sudo`/`timeout` 같은 래퍼를 소비한 뒤의 실제 도구를 돌려준다.
    """
    argv = [str(t) for t in toks]
    assigns: Dict[str, str] = {}
    idx = 0
    for _ in range(64):
        while idx < len(argv) and argv[idx] in SYNTAX_TOKENS:
            idx += 1
        if idx >= len(argv):
            break
        head = argv[idx]
        if ASSIGN_RE.match(head):
            key, _sep, val = head.partition("=")
            assigns[key] = val
            idx += 1
            continue
        base = posixpath.basename(head)
        if base == "env":
            idx += 1
            while idx < len(argv) and (ASSIGN_RE.match(argv[idx]) or argv[idx].startswith("-")):
                if ASSIGN_RE.match(argv[idx]):
                    key, _sep, val = argv[idx].partition("=")
                    assigns[key] = val
                idx += 1
            continue
        if base == "timeout":
            idx += 1
            while idx < len(argv) and (argv[idx].startswith("-") or DURATION_RE.match(argv[idx])):
                idx += 1
            continue
        if base in UNWRAP:
            idx += 1
            continue
        break
    if idx >= len(argv):
        return {"tool": "", "subcmd": "", "flags": [], "args": [], "positional": [],
                "argv": argv, "assigns": assigns, "wrapped": False}
    tool = posixpath.basename(argv[idx])
    rest = list(argv[idx + 1:])
    if tool == "git":
        rest = _consume_git_globals(rest)
    flags = [t for t in rest if t.startswith("-")]
    positional = [t for t in rest if not t.startswith("-")]
    wrapped = tool in WRAPPERS or (tool in SHELLS and "-c" in flags)
    return {"tool": tool, "subcmd": positional[0] if positional else "",
            "flags": flags, "args": positional[1:], "positional": positional,
            "argv": argv, "assigns": assigns, "wrapped": wrapped}


def parse(cmd: str) -> List[Dict[str, Any]]:
    """세그먼트 분할 → 토큰화 → 분류를 한 번에. 실패는 TokenizeError."""
    return [classify(tokens(seg)) for seg in segments(cmd)]


def has_short_flag(flags: Sequence[str], letter: str) -> bool:
    """`-rf` 처럼 뭉친 단문자 플래그를 푼다. 장문자 플래그는 건드리지 않는다."""
    for flag in flags:
        if flag.startswith("--") or not flag.startswith("-"):
            continue
        if letter in flag[1:].split("=", 1)[0]:
            return True
    return False


# ── 3) git push refspec ────────────────────────────────────────────────────
def git_push_targets(info: Dict[str, Any]) -> Dict[str, Any]:
    """`git push` 의 목적지 브랜치와 force 여부. `+refspec` 도 force 로 친다."""
    flags = list(info.get("flags") or [])
    force = any(f in FORCE_FLAGS or f.startswith("--force-with-lease=") for f in flags)
    force = force or has_short_flag(flags, "f")
    remote: Optional[str] = None
    refspecs: List[str] = []
    for pos, token in enumerate(info.get("args") or []):
        if pos == 0 and ":" not in token and not token.startswith("+"):
            remote = token
            continue
        refspecs.append(token)
    dsts: List[str] = []
    for spec in refspecs:
        text = spec
        if text.startswith("+"):
            force = True
            text = text[1:]
        dst = text.split(":", 1)[1] if ":" in text else text
        for prefix in ("refs/heads/", "refs/remotes/", "refs/"):
            if dst.startswith(prefix):
                dst = dst[len(prefix):]
                break
        dst = dst.strip()
        if dst:
            dsts.append(dst)
    return {"remote": remote, "refspecs": refspecs, "dsts": dsts, "force": force,
            "delete": ("--delete" in flags or has_short_flag(flags, "d"))}


# ── 4) 리다이렉션 ──────────────────────────────────────────────────────────
def _read_word(text: str, start: int) -> Tuple[str, int]:
    out: List[str] = []
    quote = None
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if quote:
            quote = None if ch == quote else quote
            if quote:
                out.append(ch)
            i += 1; continue
        if ch in "'\"":
            quote = ch; i += 1; continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i + 1]); i += 2; continue
        if ch in " \t\n;|&<>()":
            break
        out.append(ch); i += 1
    return "".join(out), i


def redirects(seg: str) -> List[Tuple[str, str]]:
    """`(op, target)` 목록. 따옴표 안의 `>` 와 fd 복제(`2>&1`)는 제외한다."""
    out: List[Tuple[str, str]] = []
    quote = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            i += 2; continue
        if quote:
            quote = None if ch == quote else quote
            i += 1; continue
        if ch in "'\"":
            quote = ch; i += 1; continue
        if ch != ">":
            i += 1; continue
        op, j = ">", i + 1
        if j < n and seg[j] == ">":
            op, j = ">>", j + 1
        elif j < n and seg[j] == "|":
            op, j = ">|", j + 1
        elif j < n and seg[j] == "&":       # `2>&1` 은 fd 복제라 파일 쓰기가 아니다
            j += 1
            while j < n and seg[j].isdigit():
                j += 1
            i = j; continue
        while j < n and seg[j] in " \t":
            j += 1
        target, j = _read_word(seg, j)
        if target:
            out.append((op, target))
        i = j
    return out


def is_write_redirect(seg: str) -> bool:
    """세그먼트가 파일을 쓰는 리다이렉션을 포함하는가 (D-25)."""
    return bool(redirects(seg))
