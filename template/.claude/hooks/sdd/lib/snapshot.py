"""검증 스냅샷 (A1) — 트리 내용으로 키를 만들고 명령 결과를 재사용한다.

키는 시계가 아니라 **트리 상태**다. 3레그(HEAD sha + `status --porcelain=v2` +
`git diff HEAD`) + 미추적 파일 내용 해시로 만든다. `git diff HEAD` 레그는 선택이
아니다 — 이미 dirty 한 파일을 연속 편집하면 porcelain 출력이 바이트 동일해진다(D-38).

하네스 자기 상태(`.sdd/**`, `specs/*/verify`, `specs/*/review`,
`specs/*/state-snapshot.json`)는 pathspec 으로 제외한다. 제외 목록이 바뀌면
`excl_version()` 이 바뀌고 **기존 레코드는 전부 무효**가 된다.

신선도 = 키 일치 **AND** age ≤ TTL. 둘 다이며 grace 는 없다. 조회는 명령 바이트
정확 일치다. 스코프 축소 실행(`--staged`, `-k `, `--lf`, `::`, 경로 인자)은 절대
기록하지 않는다 — 부분 스코프 결과가 전체 스코프인 척할 수 없어야 한다.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from lib import gitq, io, project

SCHEMA = 2

# D-38: 이 목록은 lib/snapshot.py 의 상수다. 바꾸면 excl_version() 이 바뀌어
# 기존 레코드가 전부 무효가 된다(의도된 동작).
#
# ★ `specs/*/verify` 만으로는 그 **하위 파일**이 제외되지 않는다 — 와일드카드가 있는
# pathspec 은 디렉토리 접두사 규칙을 쓰지 않고 전체 경로 wildmatch 로만 판정하기 때문이다
# (실측 확인). 그래서 `/​*` 심층형을 함께 넣는다. `.sdd` 는 와일드카드가 없어 접두사
# 규칙이 적용되므로 한 줄로 충분하다.
EXCL: Tuple[str, ...] = (":(exclude).sdd",
                         ":(exclude)specs/*/verify",
                         ":(exclude)specs/*/verify/*",
                         ":(exclude)specs/*/review",
                         ":(exclude)specs/*/review/*",
                         ":(exclude)specs/*/state-snapshot.json")

UNBOUNDED = ":UNBOUNDED"          # 이 접미사가 붙은 키는 절대 매치되지 않고 기록도 안 된다
MAX_UNTRACKED = 500
MAX_UNTRACKED_BYTES = 1 << 20
DEFAULT_TTL_S = 3600
DEFAULT_SCOPE_MARKERS: Tuple[str, ...] = ("--staged", "-k ", "--lf", "--ff", "::")

SCOPE_FULL = "full"
SCOPE_SCOPED = "scoped"

# 경로 인자로 보지 않는 토큰. `ruff check .` 는 전체 스코프다.
_PATH_EXEMPT = frozenset((".", "./", "-", "--", "..", "*"))


def excl_version() -> str:
    """제외 목록의 버전. 목록이 바뀌면 값이 바뀌고 기존 레코드가 전부 무효가 된다."""
    return "e1-" + hashlib.sha256("\0".join(EXCL).encode("utf-8")).hexdigest()[:8]


def verify_dir(root: str) -> str:
    return os.path.join(project.sdd_dir(os.path.abspath(root)), "verify")


def cmd_key(cmd: str) -> str:
    """명령 **바이트** 키. 공백 하나만 달라도 다른 레코드다."""
    return hashlib.sha256(cmd.encode("utf-8")).hexdigest()[:16]


def record_path(root: str, tree: str, cmd: str) -> str:
    return os.path.join(verify_dir(root), tree, cmd_key(cmd) + ".json")


def is_unbounded(tree: Optional[str]) -> bool:
    return not tree or str(tree).endswith(UNBOUNDED)


# ── tree_key (§10.1) ────────────────────────────────────────────────────────
def _scan_porcelain_v2(data: bytes) -> List[str]:
    """`--porcelain=v2 -z` 에서 미추적(`?`) 경로만 뽑는다.

    `-z` 에서 rename 레코드(`2 ...`)는 원본 경로를 **별도 NUL 필드**로 흘리므로
    한 칸 더 소비해야 뒤 레코드가 밀리지 않는다.
    """
    fields = data.split(b"\0")
    untracked: List[str] = []
    index = 0
    while index < len(fields):
        raw = fields[index]
        index += 1
        if not raw:
            continue
        text = raw.decode("utf-8", "surrogateescape")
        tag = text[:1]
        if tag == "2":
            index += 1
        elif tag == "?":
            untracked.append(text[2:])
    return untracked


def tree_key(root: str) -> str:
    """3레그 + 미추적 내용 해시. 열거 불가 상황은 전부 `<sha>:UNBOUNDED` 로 접는다."""
    where = os.path.abspath(root)
    head = gitq.run(["rev-parse", "HEAD"], where)
    if not head.ok:
        return "nohead" + UNBOUNDED
    sha = (head.stdout.strip() or "nohead")[:12]
    excl = list(EXCL)
    porc = gitq.run(["status", "--porcelain=v2", "-uall", "-z", "--", "."] + excl, where)
    diff = gitq.run(["diff", "HEAD", "--", "."] + excl, where)
    if not porc.ok or not diff.ok:
        return sha + UNBOUNDED
    untracked = _scan_porcelain_v2(porc.stdout_bytes)
    if len(untracked) > MAX_UNTRACKED:
        return sha + UNBOUNDED
    chunks: List[bytes] = []
    for rel in sorted(untracked):
        target = os.path.join(where, rel)
        # F-19: 중첩 워크트리·비-git 하위트리는 디렉토리 1건으로만 보고된다.
        # 심링크는 내용을 유계로 만들 수 없다. 둘 다 캐시 히트를 막는다.
        if os.path.islink(target) or not os.path.isfile(target):
            return sha + UNBOUNDED
        try:
            if os.path.getsize(target) > MAX_UNTRACKED_BYTES:
                return sha + UNBOUNDED
            with open(target, "rb") as handle:
                blob = handle.read()
        except OSError:
            return sha + UNBOUNDED
        chunks.append(rel.encode("utf-8", "surrogateescape") + b"\0"
                      + hashlib.sha256(blob).digest())
    digest = hashlib.sha256(porc.stdout_bytes + b"\0" + diff.stdout_bytes + b"\0"
                            + b"".join(chunks)).hexdigest()[:16]
    return sha + ":" + digest


# ── 스코프 판정 (§10.2) ─────────────────────────────────────────────────────
def is_scoped(cmd: Union[str, Sequence[str]], *, root: Optional[str] = None,
              markers: Optional[Sequence[str]] = None) -> Optional[str]:
    """스코프 축소면 사유 문자열, 전체 스코프면 None."""
    text = cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)
    for marker in (DEFAULT_SCOPE_MARKERS if markers is None else markers):
        if marker and marker in text:
            return "스코프 축소 마커 %r" % marker
    try:
        tokens = shlex.split(text)
    except ValueError:
        return "명령을 토큰화할 수 없다"
    for token in tokens[1:]:
        if token.startswith("-") or token in _PATH_EXEMPT:
            continue
        if "::" in token or "/" in token or "\\" in token:
            return "경로 인자 %r" % token
        if root and os.path.exists(os.path.join(root, token)):
            return "경로 인자 %r" % token
    return None


def scope_of(cmd: Union[str, Sequence[str]], *, root: Optional[str] = None,
             markers: Optional[Sequence[str]] = None) -> str:
    return SCOPE_SCOPED if is_scoped(cmd, root=root, markers=markers) else SCOPE_FULL


def ttl_for(config: Optional[dict] = None) -> int:
    try:
        return int(((config or {}).get("verify") or {}).get("ttl_s", DEFAULT_TTL_S))
    except (TypeError, ValueError):
        return DEFAULT_TTL_S


def markers_for(config: Optional[dict] = None) -> Tuple[str, ...]:
    value = ((config or {}).get("verify") or {}).get("scope_markers")
    if isinstance(value, (list, tuple)) and value:
        return tuple(str(v) for v in value)
    return DEFAULT_SCOPE_MARKERS


# ── 조회 / 기록 ─────────────────────────────────────────────────────────────
def lookup_detail(root: str, cmd: str, *, tree: Optional[str] = None,
                  ttl_s: Optional[float] = None, fresh: bool = False,
                  now: Optional[float] = None,
                  markers: Optional[Sequence[str]] = None) -> Tuple[Optional[dict], str]:
    """(레코드|None, 사유). 사유는 히트/미스 양쪽 모두 사람이 읽을 한국어다."""
    if fresh or os.environ.get("SDD_FRESH") == "1":
        return None, "--fresh: 스냅샷 소비 금지 (A2)"
    key = tree if tree is not None else tree_key(root)
    if is_unbounded(key):
        return None, "tree_key 가 UNBOUNDED — 캐시 히트 불가"
    scoped = is_scoped(cmd, root=root, markers=markers)
    if scoped:
        return None, "스코프 축소 실행은 조회하지 않는다 (%s)" % scoped
    path = record_path(root, key, cmd)
    try:
        rec = io.read_json(path, default=None)
    except (ValueError, OSError):
        return None, "레코드 파싱 실패: %s" % path
    if not isinstance(rec, dict):
        return None, "레코드 없음: %s" % path
    if rec.get("cmd") != cmd:
        return None, "명령 바이트 불일치"
    if rec.get("tree_key") != key:
        return None, "tree_key 불일치"
    if rec.get("scope") != SCOPE_FULL:
        return None, "레코드가 full 스코프가 아니다"
    if rec.get("excl_version") != excl_version():
        return None, "제외 목록 버전 불일치 — 기존 레코드 무효"
    age = _age_s(rec.get("at"), now)
    limit = float(DEFAULT_TTL_S if ttl_s is None else ttl_s)
    if age is None:
        return None, "레코드 시각을 읽을 수 없다"
    if age > limit:  # 키 일치 AND age ≤ TTL. grace 없음.
        return None, "TTL 초과 (%.0fs > %.0fs)" % (age, limit)
    rec = dict(rec)
    rec["path"] = path
    return rec, "재사용"


def _age_s(at: Any, now: Optional[float]) -> Optional[float]:
    stamp = io.parse_iso(at if isinstance(at, str) else None)
    if stamp is None:
        return None
    return max(0.0, (time.time() if now is None else now) - stamp)


def lookup(root: str, cmd: str, **kwargs: Any) -> Optional[dict]:
    return lookup_detail(root, cmd, **kwargs)[0]


def record(root: str, cmd: str, exit_code: int, *, tree: Optional[str] = None,
           log_path: str = "", tail: str = "", duration_s: float = 0.0,
           ttl_s: Optional[float] = None, markers: Optional[Sequence[str]] = None,
           extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], str]:
    """(기록 경로|None, 사유). 스코프 축소·UNBOUNDED 는 **기록하지 않는다**."""
    key = tree if tree is not None else tree_key(root)
    if is_unbounded(key):
        return None, "tree_key 가 UNBOUNDED — 기록 금지"
    scoped = is_scoped(cmd, root=root, markers=markers)
    if scoped:
        return None, "스코프 축소 실행은 기록 금지 (%s)" % scoped
    payload = {"schema": SCHEMA, "cmd": cmd, "cmd_key": cmd_key(cmd), "tree_key": key,
               "exit": int(exit_code), "scope": SCOPE_FULL,
               "excl_version": excl_version(), "at": io.now_iso(),
               "ttl_s": int(DEFAULT_TTL_S if ttl_s is None else ttl_s),
               "log_path": log_path, "tail": tail,
               "duration_s": round(float(duration_s), 3)}
    if extra:
        payload.update(extra)
    path = record_path(root, key, cmd)
    try:
        io.write_json(path, payload)
    except OSError as exc:
        return None, "레코드를 쓸 수 없다: %s" % exc
    return path, "기록"


def citation(rec: Optional[dict]) -> str:
    """재사용 시 인용 의무 (A1): snapshot 경로 / tree_key / cmd / exit."""
    if not isinstance(rec, dict):
        return "(스냅샷 인용 없음 — 새로 실행함)"
    return ("snapshot=%s tree_key=%s cmd=%r exit=%s at=%s"
            % (rec.get("path") or "?", rec.get("tree_key") or "?",
               rec.get("cmd") or "?", rec.get("exit"), rec.get("at") or "?"))


def purge(root: str, keep: Optional[str] = None) -> int:
    """현재 트리 키가 아닌 디렉토리를 지운다. 실패는 삼키고 개수만 돌려준다."""
    base = verify_dir(root)
    removed = 0
    try:
        names = os.listdir(base)
    except OSError:
        return 0
    for name in names:
        if keep and name == keep:
            continue
        target = os.path.join(base, name)
        try:
            for child in os.listdir(target):
                os.unlink(os.path.join(target, child))
            os.rmdir(target)
            removed += 1
        except OSError:
            continue
    return removed
