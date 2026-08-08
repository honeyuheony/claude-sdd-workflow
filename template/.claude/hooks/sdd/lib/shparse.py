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


class UnmodelledSyntax(TokenizeError):
    """bash 를 충실히 흉내 낼 수 **없는** 구문. 해석하지 않고 모른다고 말한다.

    `TokenizeError` 의 서브클래스인 것이 핵심이다. 호출자의 기존 `except TokenizeError`
    가 수정 없이 이것을 잡아 DENY 로 접으므로 배선 변경이 0이고 회귀 위험이 없다.

    이 예외의 존재 이유는 개별 흉내 결함을 다 고쳐도 bash 흉내는 끝나지 않는다는 것이다.
    끝낼 수 없다면 **틀리는 방향이라도 안전해야** 한다 — 흉내 낼 수 있는 것은 흉내 내고,
    못 하는 것은 통과시키지 않는다. 다만 backstop 은 **자기가 모른다는 것을 아는** 구문만
    막는다. "모르는 줄도 모르는" 구문은 여전히 통과한다.
    """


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

#: refspec 토큰에 남아 있으면 **셸이 나중에 무엇으로 바꿀지 알 수 없는** 문자들.
#: `HEAD:{m,x}ain` / `HEAD:$BR` / 행 계속(`ma\⏎in`) 은 전부 셸 단계에서 다른 문자열이 된다.
UNCHECKABLE_REF_CHARS = frozenset("{}$`\\\n\r")
_QUOTES = "'\""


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


def _at_word_boundary(buf: List[str], text: str, after: int) -> bool:
    """치환이 **토큰 전체**를 이루는가 (따옴표는 투명하게 건너뛴다).

    치환을 공백 한 칸으로 지우는 것은 실제 셸과 다르다 — 셸은 빈 문자열을 넣는다. 그래서
    `settings$(true).json` 은 셸에서 `settings.json` 이 되는데 우리는 `settings .json` 두
    토큰으로 읽어 보안 인자를 반토막 낸다. 토큰 **경계**에 있는 치환(`echo "$(x)"`,
    `echo hi $(date)`)만 지우고, 토큰 내부(`HEAD:$(echo main)`)는 검사 불가로 접는다.
    """
    k = len(buf) - 1
    while k >= 0 and buf[k] in _QUOTES:
        k -= 1
    if k >= 0 and buf[k] not in " \t":
        return False
    k = after
    while k < len(text) and text[k] in _QUOTES:
        k += 1
    return k >= len(text) or text[k] in " \t\n;|&<>()"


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
    escaped = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        # `prev_escaped` 는 **직전 글자가 역슬래시로 이스케이프됐는가**다. `#` 이 주석인지는
        # 앞 글자가 진짜 단어 경계인지에 달려 있고, `a\ #b` 의 공백은 경계가 아니다.
        prev_escaped, escaped = escaped, False
        if ch == "\\" and quote != "'" and i + 1 < n:
            escaped = True
            buf.append(ch); buf.append(text[i + 1]); i += 2; continue
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1; continue
        if ch == "$" and quote is None and text[i + 1:i + 2] == '"':
            # 로케일 인용. `$"…"` 는 메시지 카탈로그로 **번역**되고, 카탈로그가 없으면
            # 문자열 그대로 펴진다. 어느 쪽이든 파서는 결과를 원리적으로 알 수 없다.
            #
            # 실측(이 브랜치의 시큐리티 리뷰): `echo hi > $".claude/settings.local.json"` 이
            # `$.claude/settings.local.json` 으로 읽혀 §6.3 무조건 deny 를 통째로 비켜갔다.
            # `$'…'` 만 막고 이것을 두면 **같은 모양의 우회가 그대로 남는다.**
            raise UnmodelledSyntax(
                '모델링할 수 없는 구문: 로케일 인용 `$"…"` 는 번역 결과를 알 수 없다\n'
                '  `$` 를 빼고 평문 따옴표로 다시 쓴다. 검사 불가 = 거부다.')
        if ch == "$" and quote is None and text[i + 1:i + 2] == "'":
            # ANSI-C 인용. 셸은 `$'\x2eclaude'` 를 `.claude` 로 펴는데 우리는 `$\x2eclaude`
            # 라는 리터럴로 읽어 **보호 경로 매칭을 통째로 놓친다**. `.claude/settings.local.json`
            # 은 project settings 를 이기므로 그 한 경로가 가드 전체의 해제 수단이 된다.
            #
            # 해석하는 쪽(`\x`·`\u`·`\0` … 전체 구현)을 택하지 않은 이유는 그 구현이 틀리는
            # 순간 **다시 fail-open** 이기 때문이다 — 지금 닫는 결함과 정확히 같은 종류의
            # 위험을 새로 만든다. 거부는 틀릴 여지가 없고, 평문으로 다시 쓰면 즉시 통과한다.
            #
            # `quote is None` 이 조건인 것은 큰따옴표 안의 `$'` 는 ANSI-C 인용이 아니라
            # 리터럴 두 글자이고, 작은따옴표 안(`echo '5$'`)은 위 분기가 이미 처리하기
            # 때문이다. 인용 상태를 보지 않는 문자열 검사로 만들면 거기서 오탐이 난다.
            raise UnmodelledSyntax(
                "모델링할 수 없는 구문: ANSI-C 인용 `$'…'` 은 셸이 무엇으로 펼지 알 수 없다\n"
                "  평문 따옴표로 다시 쓴다 (`$'\\x2econf'` → `.conf`). 검사 불가 = 거부다.")
        if ch in "$<>" and i + 1 < n and text[i + 1] == "(":
            close = _find_close_paren(text, i + 1)
            if ch in "<>":
                # 프로세스 치환은 `/dev/fd/N` 이라는 **실인자**가 되므로 지워 버리면 인자
                # 개수 자체가 달라진다. `bash <(cat evil.sh)` 를 판정할 방법이 없다.
                raise TokenizeError("프로세스 치환 `%s(...)` 은 검사할 수 없다" % ch)
            if not _at_word_boundary(buf, text, close + 1):
                raise TokenizeError("토큰 내부의 명령 치환 `$(...)` 은 검사할 수 없다: %s"
                                    % text[i:close + 1])
            inner.append(text[i + 2:close]); buf.append(" "); i = close + 1; continue
        if ch == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise TokenizeError("닫히지 않은 백틱")
            if not _at_word_boundary(buf, text, j + 1):
                raise TokenizeError("토큰 내부의 명령 치환(백틱)은 검사할 수 없다: %s"
                                    % text[i:j + 1])
            inner.append(text[i + 1:j]); buf.append(" "); i = j + 1; continue
        if ch in "'\"":
            quote = None if quote == ch else (quote or ch)
            buf.append(ch); i += 1; continue
        if quote:                       # 큰따옴표 안에서는 분리자가 그냥 문자다
            buf.append(ch); i += 1; continue
        if ch == "#" and not prev_escaped and _is_comment_start(text, i):
            # 주석은 개행에서 끝난다. 개행 자체는 **분리자로 남겨야** 다음 줄이 별개 명령이
            # 된다 — 여기서 개행까지 먹으면 `# 주석 \⏎git push` 의 다음 줄이 사라진다(AC-04).
            newline = text.find("\n", i)
            i = n if newline < 0 else newline
            continue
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
    # 분할 이전에 두 가지를 편다. 둘 다 "개행을 구분자로 쓴다" 는 이 함수의 전제 때문에 생긴다.
    #   1) 줄 연속 — 펴지 않으면 `foo \` 세그먼트가 생기고 그 홑 역슬래시에서 shlex 가 죽는다
    #      → 토큰화 실패 → DENY. 줄 연속을 쓴 평범한 명령이 전부 막혔다(실측).
    #   2) 인용 heredoc 본문 — 리터럴 데이터인데 본문의 모든 줄이 개별 명령으로 분류됐다.
    #      본문에 백틱이나 `$(...)` 가 있으면 "검사 불가" DENY. 커밋 메시지와 스크립트
    #      heredoc 이 전부 막혔다(실측). 비인용 heredoc 은 확장되므로 그대로 둔다.
    raw, inner = _walk(strip_continuations(strip_quoted_heredocs(cmd or "")))
    out = [s.strip() for s in raw if s.strip()]
    for piece in inner:
        out.extend(segments(piece, _depth + 1))
    return out


_HEREDOC_RE = re.compile(r"<<-?\s*(?:'([^']*)'|\"([^\"]*)\"|\\(\S+)|([A-Za-z_][A-Za-z0-9_]*))")


#: 이 문자 **뒤**의 `#` 은 새 단어의 첫 글자다 — 즉 주석의 시작이다.
_WORD_BREAK = " \t\n;|&()<>"


def _is_comment_start(text: str, index: int) -> bool:
    """따옴표 밖의 `text[index] == '#'` 이 주석의 시작인가. `a#b` 의 `#` 은 리터럴이다.

    틀리는 방향을 고정한다. 주석이 아닌 것을 주석으로 보면 그 줄을 **이어 붙이지 않아**
    다음 줄이 따로 검사된다 — 검사가 늘어날 뿐이다. 반대로 진짜 주석을 놓치면 다음 줄이
    주석 안으로 빨려 들어가 판정자에게 도달조차 하지 못한다 — 그것이 우회다.
    """
    return index == 0 or text[index - 1] in _WORD_BREAK


def _heredoc_ops(line: str,
                 quote: Optional[str] = None) -> Tuple[List[Tuple[str, bool, bool]], Optional[str]]:
    """한 줄에서 heredoc 연산자를 따옴표 상태를 보며 뽑는다.

    `quote` 는 **앞 줄에서 넘어온** 인용 상태이고, 반환값의 둘째 항이 이 줄을 지난 뒤의
    상태다. 줄마다 상태를 초기화하면 여러 줄 문자열 **안의** `<<'EOF'` 를 진짜 heredoc 으로
    읽고, 뒤따르는 실제 명령을 "본문" 으로 삭제한다 (AC-02 우회).

    반환: `((delimiter, quoted, dash) 목록, 줄 끝의 인용 상태)`.
    `<<<`(here-string)은 heredoc 이 아니므로 제외한다.
    """
    out: List[Tuple[str, bool, bool]] = []
    index, length = 0, len(line)
    while index < length:
        char = line[index]
        if char == "\\" and quote != "'" and index + 1 < length:
            index += 2
            continue
        if quote:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "#" and _is_comment_start(line, index):
            break               # 주석 안의 `<<EOF` 는 heredoc 이 아니다. 인용 상태는 그대로다
        if char == "<" and line[index + 1:index + 2] == "<":
            if line[index + 2:index + 3] == "<":      # here-string
                index += 3
                continue
            hit = _HEREDOC_RE.match(line, index)
            if not hit:
                index += 2
                continue
            delim = next(g for g in hit.groups() if g is not None)
            # 따옴표나 역슬래시로 감싼 delimiter → 본문에 **어떤 확장도 일어나지 않는다**.
            quoted = hit.group(4) is None
            out.append((delim, quoted, line[index:index + 3].endswith("-")))
            index = hit.end()
            continue
        index += 1
    return out, quote


def strip_quoted_heredocs(text: str) -> str:
    """인용 delimiter 의 heredoc **본문**을 지운다. 명령줄 자체는 그대로 둔다.

    `<<'EOF'` / `<<"EOF"` / `<<\\EOF` 의 본문은 POSIX 상 **리터럴 데이터**다. 확장도
    명령 치환도 일어나지 않는다. 그런데 파서는 개행으로 세그먼트를 나누므로 본문의 모든 줄이
    **개별 명령으로 분류**됐고, 본문에 백틱이나 `$(...)` 가 있으면 "검사 불가" DENY 가 났다.

    실측: 백틱을 쓰는 이 레포의 커밋 관례가 `git commit -F - <<'EOF'` 경로에서 그대로 막혔다.
    스크립트를 heredoc 으로 쓰는 것도 같은 이유로 전부 막혔다.

    **비인용 heredoc(`<<EOF`)은 건드리지 않는다.** 거기서는 `$(...)` 가 실제로 실행되므로
    계속 검사 대상이어야 한다. 그것이 이 함수가 delimiter 의 인용 여부를 보는 유일한 이유다.

    인용 상태는 **줄을 넘어 이어진다**. 여러 줄 문자열 안의 `<<'EOF'` 를 heredoc 으로 읽으면
    그 뒤의 실제 명령이 본문으로 분류돼 사라지고, 지우는 쪽은 오탐이 아니라 우회다(AC-02).
    heredoc **본문**은 데이터이므로 인용 상태를 갱신하지 않는다 — 명령줄만 갱신한다.
    """
    if "<<" not in text:
        return text
    lines = text.splitlines(keepends=True)
    out: List[str] = []
    index = 0
    quote: Optional[str] = None
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        ops, quote = _heredoc_ops(line, quote)
        for delim, quoted, dash in ops:
            body: List[str] = []
            while index < len(lines):
                candidate = lines[index]
                bare = candidate.rstrip("\n")
                if (bare.lstrip("\t") if dash else bare) == delim:
                    index += 1
                    break
                body.append(candidate)
                index += 1
            if not quoted:
                out.extend(body)      # 확장이 일어나는 본문은 계속 검사한다
    return "".join(out)


def strip_continuations(text: str) -> str:
    """POSIX 줄 연속(`\\` + 개행)을 제거한다. **작은따옴표 안에서는 연속이 아니다.**

    `shlex` 는 줄 연속을 모르고 `No escaped character` 로 죽는다. 그리고 bash-guard 는
    토큰화 실패를 DENY 로 접으므로(D-24), 이걸 처리하지 않으면 **줄 연속을 쓴 모든 명령이
    거부된다**. 실측: 도그푸딩 첫 세션에서 평범한 여러 줄 파이프라인이 그대로 막혔다.

    작은따옴표 안을 건드리지 않는 이유는 거기서 `\\`+개행이 **리터럴 두 글자**이기 때문이다.
    무조건 지우면 인용된 문자열의 내용이 바뀌고, 그 문자열이 경로였다면 가드가 검사하는
    대상이 실제와 달라진다 — 검사 대상을 조용히 바꾸는 것은 가드에서 가장 나쁜 실패다.

    **주석 안에서도 연속이 아니다.** 주석은 개행에서 끝나므로 bash 는 `# 주석 \\` 다음 줄을
    그냥 실행한다. 여기서 이어 붙이면 다음 줄이 주석 안으로 들어가고 `shlex(comments=True)`
    가 통째로 잘라내, 실행되는 명령이 판정자에게 도달하지 않는다 (AC-04 우회).
    """
    out: List[str] = []
    index, length = 0, len(text)
    in_single = in_double = in_comment = False
    escaped = False
    while index < length:
        char = text[index]
        prev_escaped, escaped = escaped, False
        if in_comment:
            # 주석 안은 전부 리터럴이다 — `\\`는 이스케이프도 줄 연속도 아니고, 개행에서 끝난다.
            in_comment = char != "\n"
            out.append(char)
            index += 1
            continue
        if in_single:
            in_single = char != "'"
            out.append(char)
            index += 1
            continue
        if char == "#" and not in_double and not prev_escaped and _is_comment_start(text, index):
            in_comment = True
            out.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt == "\n":
                index += 2          # 줄 연속 — 두 글자 모두 사라진다
                continue
            out.append(char)
            out.append(nxt)         # 이스케이프된 글자는 따옴표 판정에서 제외한다
            escaped = True
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = True
        elif char == '"':
            in_double = not in_double
        out.append(char)
        index += 1
    return "".join(out)


def tokens(seg: str) -> List[str]:
    """실패 시 TokenizeError. 호출자는 이것을 DENY 로 접어야 한다 (D-24 2단계)."""
    try:
        return shlex.split(strip_continuations(seg), comments=True, posix=True)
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


#: `env` 의 옵션 문법. 값을 받는 옵션의 **값**까지 소비하지 않으면 그 값이 도구로 읽힌다.
#: 목록은 GNU coreutils `env(1)` 기준이고, `-S`/`--split-string` 은 아래에서 따로 거부한다.
ENV_VALUE_SHORT = frozenset("uCa")
ENV_BOOL_SHORT = frozenset("i0v")
ENV_VALUE_LONG = frozenset(("--unset", "--chdir", "--argv0"))
ENV_BOOL_LONG = frozenset(("--ignore-environment", "--null", "--debug", "--help", "--version",
                           "--list-signal-handling", "--block-signal", "--default-signal",
                           "--ignore-signal"))


def _consume_env_options(argv: Sequence[str], idx: int, assigns: Dict[str, str]) -> int:
    """`env` 다음의 할당·옵션·**옵션 값**을 소비하고 실제 도구의 인덱스를 돌려준다.

    `-` 로 시작하는 토큰만 소비하면 `env -u GIT_DIR git push origin main` 에서 소비가
    `GIT_DIR` 앞에 멈추고 그 값이 `tool` 이 된다 — push 판정에 도달조차 하지 못한다(AC-01).
    값을 소비하려면 **어떤 옵션이 값을 받는지**를 알아야 하므로 옵션표를 갖는다.

    모르는 옵션은 값을 받는지 알 수 없고, 추측은 **어느 쪽으로 틀려도 fail-open** 이다.
    값을 받는다고 보면 진짜 도구(`env -X git push` 의 `git`)를 값으로 먹어 치우고, 안 받는다고
    보면 값(`env -P /bin git push` 의 `/bin`)이 도구가 된다. 그래서 모르면 거부한다.
    """
    n = len(argv)
    while idx < n:
        tok = argv[idx]
        if ASSIGN_RE.match(tok):
            key, _sep, val = tok.partition("=")
            assigns[key] = val
            idx += 1
            continue
        if tok == "--":                       # 옵션 끝. 다음 토큰이 도구다
            return idx + 1
        if not tok.startswith("-"):
            break
        if tok == "-":                        # `env -` 은 `-i` 와 같다
            idx += 1
            continue
        if tok.startswith("--"):
            _reject_env_split_string(tok)
            name = tok.split("=", 1)[0]
            if name in ENV_VALUE_LONG:
                idx += 1 if "=" in tok else 2   # `--unset=NAME` vs `--unset NAME`
                continue
            if name in ENV_BOOL_LONG:          # 선택 인자(`--block-signal[=SIG]`)는 `=` 로만 온다
                idx += 1
                continue
            raise UnmodelledSyntax(
                "모델링할 수 없는 구문: 모르는 `env` 옵션 `%s` 는 값을 받는지 알 수 없다\n"
                "  `env` 없이 명령을 그대로 쓴다. 검사 불가 = 거부다." % name)
        # 단문자는 `=` 를 값 구분자로 쓰지 않는다 — `-u=FOO` 는 이름이 `=FOO` 인 변수를
        # 지운다. `has_short_flag` 처럼 `=` 앞에서 자르면 값이 사라져 다음 토큰(=진짜 도구)을
        # 값으로 먹는다.
        rest = tok[1:]
        while rest:
            letter, rest = rest[0], rest[1:]
            if letter in ENV_VALUE_SHORT:      # 나머지가 값이다. 비었으면 다음 토큰이 값이다
                if not rest:
                    idx += 1
                break
            _reject_env_split_string("-" + letter)
            if letter not in ENV_BOOL_SHORT:
                raise UnmodelledSyntax(
                    "모델링할 수 없는 구문: 모르는 `env` 옵션 `-%s` 는 값을 받는지 알 수 없다\n"
                    "  `env` 없이 명령을 그대로 쓴다. 검사 불가 = 거부다." % letter)
        idx += 1
    return idx


def _reject_env_split_string(flag: str) -> None:
    """`env -S` / `env --split-string` 은 문자열을 **명령으로 다시 파싱**한다.

    `env -S 'git push origin main'` 은 우리 눈에 인자 한 개짜리 `env` 지만 실제로는 `git`
    실행이다. 충실히 흉내 내려면 파서를 그 문자열에 재귀 호출해야 하고, 그 경계(따옴표
    처리·`\\c` 종료·`${VAR}` 확장)에서 또 틀린다. `bash -c` 를 `wrapped` 로 특별 취급하는
    것과 같은 종류의 구문이므로 같은 방식으로 접는다.

    `-S` 는 `-vS` 처럼 뭉쳐 올 수 있으므로 `has_short_flag` 로 푼다. 값을 받는 옵션의
    **값**(`env -u S ...` 의 `S`)은 `-` 로 시작하지 않아 호출자의 루프가 여기까지 넘기지
    않는다 — 그래서 오탐이 되지 않는다.
    """
    if flag == "--split-string" or flag.startswith("--split-string="):
        pass
    elif flag.startswith("--") or not has_short_flag([flag], "S"):
        return
    raise UnmodelledSyntax(
        "모델링할 수 없는 구문: `env -S`/`--split-string` 은 문자열을 명령으로 다시 파싱한다\n"
        "  `env` 없이 명령을 그대로 쓴다. 검사 불가 = 거부다.")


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
            idx = _consume_env_options(argv, idx + 1, assigns)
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
    # `-c` 를 문자열 동등비교로 찾으면 `bash -cx` / `bash -xc` / `sh -ce` 가 전부 빠져나간다.
    # 뭉친 단문자 플래그를 푸는 has_short_flag 를 쓴다. `-s` 는 스크립트를 stdin 으로 받으므로
    # 마찬가지로 내용을 볼 수 없다.
    wrapped = tool in WRAPPERS or (tool in SHELLS and (has_short_flag(flags, "c")
                                                       or has_short_flag(flags, "s")))
    return {"tool": tool, "subcmd": positional[0] if positional else "",
            "flags": flags, "args": positional[1:], "positional": positional,
            "argv": argv, "assigns": assigns, "wrapped": wrapped}


def parse(cmd: str) -> List[Dict[str, Any]]:
    """세그먼트 분할 → 토큰화 → 분류를 한 번에. 실패는 TokenizeError."""
    return [classify(tokens(seg)) for seg in segments(cmd)]


def git_config_names(info: Dict[str, Any]) -> List[str]:
    """`git -c <name>=<value>` 로 주입된 설정 **이름** 목록.

    `classify()` 는 `-c` 와 그 값을 global flag 로 소비해 버리므로 판정자는 원본 argv 에서
    되찾아야 한다. `git -c alias.yolo="push -f origin main" yolo` 가 서브커맨드 판정을 통째로
    우회하는 지점이다.
    """
    argv = [str(t) for t in (info.get("argv") or [])]
    out: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        value = None
        if tok == "-c" and i + 1 < len(argv):
            value = argv[i + 1]; i += 2
        elif tok.startswith("-c") and not tok.startswith("--") and len(tok) > 2:
            value = tok[2:]; i += 1
        elif tok.startswith("--config-env="):
            value = tok[len("--config-env="):]; i += 1
        else:
            i += 1
        if value:
            out.append(value.split("=", 1)[0])
    return out


def git_scope(info: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """`(-C 경로, 판정불가 플래그)`. `--git-dir`/`--work-tree` 는 브랜치 판정을 무의미하게 만든다."""
    argv = [str(t) for t in (info.get("argv") or [])]
    override: Optional[str] = None
    blocked: Optional[str] = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "-C" and i + 1 < len(argv):
            override = argv[i + 1]; i += 2; continue
        if tok.startswith("-C") and not tok.startswith("--") and len(tok) > 2:
            override = tok[2:]; i += 1; continue
        if tok in ("--git-dir", "--work-tree") or tok.startswith("--git-dir=") \
                or tok.startswith("--work-tree="):
            blocked = tok
        i += 1
    return override, blocked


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
