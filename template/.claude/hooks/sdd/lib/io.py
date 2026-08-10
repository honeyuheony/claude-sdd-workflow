"""SDD 공유 I/O 유틸 (훅·러너 공용). python3 표준 라이브러리만 사용한다."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional, Union

SCHEMA = 2
LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_CONTEXT_CAP = 2000


class MalformedEvent(ValueError):
    """훅 stdin 이 JSON 객체가 아니다. 게이팅 훅에서는 DENY 로 귀결된다."""


# ── 시간 ────────────────────────────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Optional[str]) -> Optional[float]:
    """ISO8601 → epoch 초. 파싱 불가면 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def expired(value: Optional[str], now: Optional[float] = None) -> bool:
    """부재·파싱실패는 만료로 간주한다 (fail-closed)."""
    ts = parse_iso(value)
    if ts is None:
        return True
    return (time.time() if now is None else now) > ts


def iso_after(seconds: float, now: Optional[float] = None) -> str:
    base = time.time() if now is None else now
    return datetime.fromtimestamp(base + seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── 훅 stdin / stdout ───────────────────────────────────────────────────────
def read_event(stream: Any = None) -> dict:
    raw = (stream if stream is not None else sys.stdin).read()
    try:
        event = json.loads(raw)
    except Exception as exc:
        raise MalformedEvent("hook payload JSON 파싱 실패: %s" % exc) from exc
    if not isinstance(event, dict):
        raise MalformedEvent("hook payload 가 JSON 객체가 아니다")
    return event


def _emit(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()
    return 0


def truncate(text: str, cap: int) -> str:
    data = (text or "").encode("utf-8")
    if len(data) <= cap:
        return text or ""
    return data[:cap].decode("utf-8", "ignore")


def deny(reason: str, hook_event_name: str = "PreToolUse") -> int:
    """PreToolUse deny. 항상 exit 0 과 함께 쓴다 (exit 2 는 stdout 을 버린다)."""
    return _emit({"hookSpecificOutput": {"hookEventName": hook_event_name,
                                         "permissionDecision": "deny",
                                         "permissionDecisionReason": reason}})


def block(reason: str) -> int:
    return _emit({"decision": "block", "reason": reason})


def context(text: str, cap: int = DEFAULT_CONTEXT_CAP,
            hook_event_name: str = "SessionStart") -> int:
    return _emit({"hookSpecificOutput": {"hookEventName": hook_event_name,
                                         "additionalContext": truncate(text, cap)}})


# ── 파일 ────────────────────────────────────────────────────────────────────
def atomic_write(path: str, data: Union[str, bytes], mode: int = 0o644) -> str:
    """같은 디렉토리에 tmp 를 만들고 fsync 후 rename (A24)."""
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    fd, tmp = tempfile.mkstemp(prefix=".sdd-tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def write_json(path: str, obj: Any, mode: int = 0o644) -> str:
    return atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n", mode)


def claim_path(path: str, retries: int = 1000) -> str:
    """비어 있는 경로를 `O_EXCL` 로 **선점**한다. 이미 있으면 `-01`, `-02` … 를 붙인다.

    typed residue 파일명은 초 단위 타임스탬프라 한 초에 두 건이 생기면 뒤엣것이 앞엣것을
    덮어썼다 — 종료 사유가 조용히 사라지는 경로였다. 여기서 막는다.
    """
    base, ext = os.path.splitext(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    for index in range(max(1, retries)):
        candidate = path if index == 0 else "%s-%02d%s" % (base, index, ext)
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        except OSError:
            return candidate          # 쓸 수 없으면 호출자의 write 가 같은 이유로 실패한다
        os.close(fd)
        return candidate
    raise OSError("빈 residue 경로를 찾지 못했다: %s" % path)


def read_json(path: str, default: Any = None) -> Any:
    """부재는 default. 파싱 실패는 raise (게이팅 경로에서 조용히 넘어가면 안 된다)."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except IsADirectoryError:
        return default


def append_event(path: str, obj: dict) -> None:
    """O_APPEND 한 줄 쓰기. 락 불필요 (D-07)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


@contextmanager
def with_flock(lock_path: str, shared: bool = False, timeout_s: float = 10.0,
               poll_s: float = 0.05) -> Iterator[int]:
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)) or ".", exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    op = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    deadline = time.time() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, op)
                break
            except OSError:
                if time.time() >= deadline:
                    raise TimeoutError("flock timeout: %s" % lock_path)
                time.sleep(poll_s)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def log(message: str, root: Optional[str] = None, name: str = "hook.log") -> None:
    line = "%s %s\n" % (now_iso(), message)
    try:
        sys.stderr.write(line)
    except Exception:
        pass
    if not root:
        return
    try:
        path = os.path.join(root, ".sdd", "logs", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")  # 1단 로테이션
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except Exception:
        pass  # 로깅 실패가 게이트 판정을 바꾸면 안 된다
