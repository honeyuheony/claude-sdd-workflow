"""write-lease 프로토콜 (§6) — glob 의미론의 **단일 구현**. 훅과 러너가 같이 import 한다."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence

from lib import io, project

SCHEMA = 2

STATUS_OK = "ok"
STATUS_UNSET = "unset"        # SDD_LEASE 환경변수 자체가 없음
STATUS_MISSING = "missing"    # 경로는 있는데 파일이 없음
STATUS_MALFORMED = "malformed"
STATUS_EXPIRED = "expired"

# 비어 있으면 리스가 성립하지 않는 필드.
# `writes` 는 여기 넣지 않는다 — 빈 배열은 "필드 누락" 이 아니라 **읽기 전용 태스크** 다.
# truthiness 로 검사하면 [] 가 누락으로 접히고, 그러면 resolve() 가 malformed 를 내며
# bash_guard 가 그 태스크의 모든 Bash 를 거부해 태스크가 아무것도 못 한 채 죽는다.
REQUIRED_FIELDS = ("tid", "feature", "root")
# 존재는 해야 하지만 비어 있어도 되는 필드 (타입 검사는 아래에서 따로 한다).
PRESENT_FIELDS = ("writes",)


class LeaseError(Exception):
    pass


class GlobSyntaxError(LeaseError):
    """문자클래스 `[]` 는 미지원이다 (§6.2)."""


class BudgetExceeded(LeaseError):
    def __init__(self, reason: str, kind: str = "budget") -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


class TestLeaseBusy(LeaseError):
    pass


# ── glob 의미론 (구분자 `/`, 대소문자 구분, OWNER_ROOT 상대) ────────────────
def _norm(value: str, *, strip: bool = True) -> str:
    # `\` → `/` 치환은 **윈도우에서만** 옳다. 리눅스에서 `\` 는 파일명에 쓸 수 있는 평범한
    # 문자라 `src/a\b.py` 와 `src/a/b.py` 가 같은 경로로 접히고, 그러면 서로 disjoint 하다고
    # 검증된 두 리스가 같은 파일을 쓰게 된다 (§6 disjoint 불변식의 반례).
    # 패턴은 저작 편의로 공백을 떼지만, **경로는 떼면 안 된다** — 앞뒤 공백은 리눅스에서
    # 합법적인 파일명 문자다. 떼면 `' spaced.py'` 가 `'spaced.py'` 로 둔갑해
    # 리스에 없는 파일이 리스 안에 있는 것으로 매치된다 (관측 write-set fail-open).
    text = (value or "")
    if strip:
        text = text.strip()
    if os.sep == "\\" or os.altsep == "\\":
        text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/{2,}", "/", text)
    return text


def normalize_pattern(pattern: str) -> str:
    text = _norm(pattern)
    if "[" in text or "]" in text:
        raise GlobSyntaxError("문자클래스 [] 는 지원하지 않는다: %s" % pattern)
    if text.endswith("/"):  # `src/auth/` 는 `src/auth/**` 의 축약으로 읽는다
        text = text.rstrip("/") + "/**"
    return text


def normalize_rel(rel: str) -> str:
    text = _norm(rel, strip=False)
    return text.rstrip("/")


@lru_cache(maxsize=2048)
def _seg_re(segment: str) -> "re.Pattern[str]":
    out = ["^"]
    for ch in segment:
        if ch == "*":
            out.append("[^/]*")      # 세그먼트 내부의 `**` 도 한 세그먼트로만 본다
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
    out.append("$")
    return re.compile("".join(out))


def _seg_match(segment: str, part: str) -> bool:
    return bool(_seg_re(segment).match(part))


def _match_segs(psegs: Sequence[str], tsegs: Sequence[str]) -> bool:
    if not psegs:
        return not tsegs
    head = psegs[0]
    if head == "**":
        if len(psegs) == 1:
            return len(tsegs) >= 1   # 말미 `**` 는 "그 하위 전부" = 최소 1 세그먼트
        for i in range(len(tsegs) + 1):
            if _match_segs(psegs[1:], tsegs[i:]):
                return True
        return False
    if not tsegs:
        return False
    if not _seg_match(head, tsegs[0]):
        return False
    return _match_segs(psegs[1:], tsegs[1:])


def match_one(rel: str, pattern: str) -> bool:
    pat = normalize_pattern(pattern)
    path = normalize_rel(rel)
    if not pat or not path:
        return False
    if path.startswith("/") or path == ".." or path.startswith("../"):
        return False  # OWNER_ROOT 밖은 어떤 glob 에도 매치하지 않는다
    return _match_segs(pat.split("/"), path.split("/"))


def match(rel: str, globs: Sequence[str]) -> bool:
    for pattern in globs or ():
        if match_one(rel, pattern):
            return True
    return False


def not_covered(paths: Iterable[str], globs: Sequence[str]) -> List[str]:
    return [p for p in paths if not match(p, globs)]


def subset(paths: Iterable[str], globs: Sequence[str]) -> bool:
    return not not_covered(paths, globs)


def _seg_overlap(a: str, b: str) -> bool:
    a_wild = ("*" in a) or ("?" in a)
    b_wild = ("*" in b) or ("?" in b)
    if not a_wild and not b_wild:
        return a == b
    if not a_wild:
        return _seg_match(b, a)
    if not b_wild:
        return _seg_match(a, b)
    return True  # 양쪽 다 와일드카드면 겹친다고 본다 (안전한 방향 = 더 직렬화)


def _ov(a: Sequence[str], b: Sequence[str]) -> bool:
    if not a or not b:
        return (not a) and (not b)
    if a[0] == "**":
        if len(a) == 1:
            return True
        if _ov(a[1:], b):
            return True
        if b[0] == "**":
            return True
        return _ov(a, b[1:])
    if b[0] == "**":
        return _ov(b, a)
    return _seg_overlap(a[0], b[0]) and _ov(a[1:], b[1:])


def overlaps(pattern_a: str, pattern_b: str) -> bool:
    return _ov(normalize_pattern(pattern_a).split("/"),
               normalize_pattern(pattern_b).split("/"))


def disjoint(globs_a: Sequence[str], globs_b: Sequence[str]) -> bool:
    for pa in globs_a or ():
        for pb in globs_b or ():
            if overlaps(pa, pb):
                return False
    return True


# ── SDD_LEASE 해석 (D-21) ───────────────────────────────────────────────────
@dataclass(frozen=True)
class Resolution:
    status: str
    path: Optional[str] = None
    lease: Optional[dict] = None
    reason: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    @property
    def root(self) -> Optional[str]:
        return os.path.realpath(self.lease["root"]) if self.ok else None

    @property
    def writes(self) -> List[str]:
        return list((self.lease or {}).get("writes") or [])


def resolve(env: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> Resolution:
    """리스 바인딩 키는 cwd 도 agent_id 도 아닌 `SDD_LEASE` 환경변수다 (D-21)."""
    environ = os.environ if env is None else env
    raw = (environ.get("SDD_LEASE") or "").strip()
    if not raw:
        return Resolution(STATUS_UNSET, reason="SDD_LEASE 환경변수 없음")
    path = os.path.realpath(os.path.expanduser(raw))
    if not os.path.isfile(path):
        return Resolution(STATUS_MISSING, path=path, reason="리스 파일이 없다")
    try:
        data = io.read_json(path, default=None)
    except Exception as exc:
        return Resolution(STATUS_MALFORMED, path=path, reason="리스 JSON 파싱 실패: %s" % exc)
    if not isinstance(data, dict):
        return Resolution(STATUS_MALFORMED, path=path, reason="리스가 JSON 객체가 아니다")
    missing = [f for f in REQUIRED_FIELDS if not data.get(f)]
    missing += [f for f in PRESENT_FIELDS if f not in data]
    if missing:
        return Resolution(STATUS_MALFORMED, path=path,
                          reason="리스 필수 필드 누락: %s" % ", ".join(missing))
    if not isinstance(data.get("writes"), list):
        return Resolution(STATUS_MALFORMED, path=path, reason="writes 가 배열이 아니다")
    if io.expired(data.get("expires_at"), now):
        return Resolution(STATUS_EXPIRED, path=path, lease=data,
                          reason="리스가 만료되었다 (expires_at=%s)" % data.get("expires_at"))
    return Resolution(STATUS_OK, path=path, lease=data)


# ── 리스 파일 수명주기 ──────────────────────────────────────────────────────
@dataclass
class LeaseFile:
    path: str
    data: Dict[str, Any] = field(default_factory=dict)

    @property
    def tid(self) -> str:
        return str(self.data.get("tid") or "")

    @property
    def writes(self) -> List[str]:
        return list(self.data.get("writes") or [])


def _require_abs(root: str) -> str:
    if not root or not os.path.isabs(root):
        raise LeaseError("PROJECT 절대경로가 필요하다 (받은 값: %r)" % root)
    return root


def _int_or(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def write(task: Dict[str, Any], root: str, base_sha: str, *,
          project_root: Optional[str] = None, feature: Optional[str] = None,
          run_id: Optional[str] = None, kind: str = "task",
          config: Optional[dict] = None, ttl_s: Optional[int] = None,
          exec_ac: Optional[Dict[str, Any]] = None) -> LeaseFile:
    """태스크 리스를 원자 생성한다. `root` 는 이 리스의 소유 루트(슬롯 또는 PROJECT).

    우선순위는 **태스크 > 실행 경로 AC > config 기본값** 이다. `exec_ac` 는 plan.md Part 1 의
    「실행 경로 Acceptance Criteria」이고, 이것이 여기 닿지 않으면 계획에 적은 상한이
    장식이 된다 — `tool_calls_max` 는 자식의 `--max-turns` 이기도 하므로 미배선은
    "계획이 12 라고 말했는데 자식은 120 턴을 받는" 상태를 만든다.
    """
    proot = _require_abs(project_root or project.find_root() or "")
    feat = feature or task.get("feature")
    tid = task.get("tid")
    if not feat or not tid:
        raise LeaseError("리스 생성에 feature 와 tid 가 필요하다")
    cfg = config if config is not None else project.load_config(proot)
    defaults = (cfg.get("defaults") or {}).get("budget") or {}
    plan_ac = dict(exec_ac or {})
    budget = dict(task.get("budget") or {})
    tool_calls = _int_or(budget.get("tool_calls"),
                         _int_or(plan_ac.get("tool_calls_max"),
                                 _int_or(defaults.get("tool_calls"), 120)))
    edits_per_file = _int_or(budget.get("edits_per_file"),
                             _int_or(plan_ac.get("edits_per_file_max"),
                                     _int_or(defaults.get("edits_per_file"), 6)))
    forbidden = list(task.get("forbidden_bash") or plan_ac.get("forbidden_bash") or [])
    data = {
        "schema": SCHEMA, "tid": tid, "feature": feat,
        "run_id": run_id or os.environ.get("SDD_RUN_ID"),
        # 리스 생존 판정의 근거는 run_id 가 아니라 **보유 프로세스**다. run_id 는
        # 환경변수로 상속되므로 같은 값을 가진 두 러너를 구분하지 못한다.
        "pid": os.getpid(),
        "root": os.path.realpath(root), "kind": kind,
        "branch": task.get("task_branch") or "task/%s/%s" % (feat, tid),
        "base_sha": base_sha,
        "writes": list(task.get("writes") or []),
        "isolation": task.get("isolation") or "L1",
        "budget": {"tool_calls": tool_calls, "edits_per_file": edits_per_file,
                   "tool_calls_used": int(budget.get("tool_calls_used", 0)),
                   "edits": dict(budget.get("edits") or {})},
        "forbidden_bash": [str(item) for item in forbidden if str(item).strip()],
        "started_at": io.now_iso(), "heartbeat_at": io.now_iso(),
        "expires_at": io.iso_after(int(ttl_s if ttl_s is not None
                                       else (cfg.get("run") or {}).get("ttl_s", 21600))),
    }
    path = project.lease_path(proot, feat, tid)
    io.write_json(path, data)
    return LeaseFile(path=path, data=data)


def load(path: str) -> Dict[str, Any]:
    data = io.read_json(path, default=None)
    if not isinstance(data, dict):
        raise LeaseError("리스를 읽을 수 없다: %s" % path)
    return data


def check_budget(lease: Dict[str, Any], rel: Optional[str] = None) -> Optional[str]:
    """증가 **전** 검사 (§6.2 8단계). 위반이면 deny 사유 문자열."""
    budget = lease.get("budget") or {}
    used = int(budget.get("tool_calls_used", 0))
    cap = int(budget.get("tool_calls", 0))
    if cap and used + 1 > cap:
        return "예산 초과: tool_calls %d/%d" % (used + 1, cap)
    if rel:
        per_file = int(budget.get("edits_per_file", 0))
        edits = int((budget.get("edits") or {}).get(rel, 0))
        if per_file and edits + 1 > per_file:
            return "예산 초과: %s 편집 %d/%d" % (rel, edits + 1, per_file)
    return None


def bump_budget(lease_path_: str, rel: Optional[str] = None,
                now_iso: Optional[str] = None) -> Dict[str, Any]:
    """카운터 증가 + heartbeat 를 **같은 원자 쓰기**로 묶는다. 초과면 BudgetExceeded."""
    with io.with_flock(lease_path_ + ".lock"):
        lease = load(lease_path_)
        reason = check_budget(lease, rel)
        if reason:
            raise BudgetExceeded(reason)
        budget = lease.setdefault("budget", {})
        budget["tool_calls_used"] = int(budget.get("tool_calls_used", 0)) + 1
        if rel:
            edits = budget.setdefault("edits", {})
            edits[rel] = int(edits.get(rel, 0)) + 1
        lease["heartbeat_at"] = now_iso or io.now_iso()
        io.write_json(lease_path_, lease)
        return lease


def release(root: str, feature: str, tid: str) -> bool:
    path = project.lease_path(_require_abs(root), feature, tid)
    try:
        os.unlink(path)
    except OSError:
        return False
    try:
        os.unlink(path + ".lock")
    except OSError:
        pass
    return True


def _lease_files(root: str) -> List[str]:
    directory = os.path.join(_require_abs(root), ".sdd", "leases")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    return [os.path.join(directory, n) for n in names if n.endswith(".json")]


def release_all(root: str, feature: Optional[str] = None) -> List[str]:
    released = []
    for path in _lease_files(root):
        name = os.path.basename(path)
        if name == "_test.json":
            continue
        if feature and not name.startswith(feature + "__"):
            continue
        try:
            os.unlink(path)
            released.append(path)
        except OSError:
            pass
    return released


def foreign(root: str, run_id: Optional[str] = None,
            now: Optional[float] = None) -> List[Dict[str, Any]]:
    """**다른 run_id 가 잡고 있는 활성 리스**. pre-flight 의 다중 세션 감지 근거다.

    fail-closed 규칙 둘:
    - 판독 불가한 리스는 **외래로 접는다** — '내 것인지 모른다' 는 '내 것' 이 아니다.
    - `run_id` 를 안 넘기면 만료되지 않은 리스 전부가 외래다 (소유를 주장할 근거가 없다).

    만료된 리스는 제외한다 — 그것은 `reclaim_expired` 가 회수할 잔재이지 경합이 아니다.
    """
    out: List[Dict[str, Any]] = []
    for path in _lease_files(root):
        name = os.path.basename(path)
        data = _read_holder(path)
        if data is None:
            out.append({"path": path, "name": name, "malformed": True,
                        "run_id": None, "tid": None, "feature": None, "expires_at": None})
            continue
        if io.expired(data.get("expires_at"), now):
            continue
        holder = data.get("run_id")
        if run_id and holder and str(holder) == str(run_id):
            continue
        out.append({"path": path, "name": name, "malformed": False,
                    "run_id": holder, "tid": data.get("tid") or data.get("kind"),
                    "feature": data.get("feature"), "expires_at": data.get("expires_at")})
    return out


def reclaim_expired(root: str, now: Optional[float] = None) -> List[str]:
    reclaimed = []
    for path in _lease_files(root):
        data = _read_holder(path)
        if data is None or io.expired(data.get("expires_at"), now):
            if os.path.basename(path) == "_test.json":
                if data is not None and project.pid_alive(data.get("pid")):
                    continue  # 만료됐어도 보유 프로세스가 살아 있으면 건드리지 않는다
                testlease_release(root, (data or {}).get("feature") or "", stale=True)
                reclaimed.append(path)
                continue
            try:
                os.unlink(path)
                reclaimed.append(path)
            except OSError:
                pass
    return reclaimed


# ── test-lease (§8.2, D-30) — docker 스위트 배타 직렬화 ─────────────────────
def _compose_project(cfg: dict, feature: str) -> str:
    template = str((cfg.get("test_lease") or {}).get("compose_project") or "sdd_${feature}")
    return template.replace("${feature}", feature or "default")


def _teardown(root: str, feature: str, cfg: dict) -> None:
    cmd = (cfg.get("test_lease") or {}).get("teardown_cmd")
    if not cmd:
        return
    rendered = str(cmd).replace("${feature}", feature or "default")
    try:
        subprocess.run(rendered, shell=True, cwd=root, capture_output=True, timeout=300)
    except Exception as exc:
        io.log("test-lease teardown 실패: %s (%s)" % (rendered, exc), root)


def testlease_acquire(root: str, feature: str, *, run_id: Optional[str] = None,
                      config: Optional[dict] = None, wait_s: Optional[float] = None,
                      poll_s: float = 1.0) -> Optional[str]:
    """`_test.json` 을 O_EXCL 로 만든다. 경합 시 대기, stale 은 회수. 미사용이면 None."""
    proot = _require_abs(root)
    cfg = config if config is not None else project.load_config(proot)
    tl = cfg.get("test_lease") or {}
    if not tl.get("enabled", True):
        return None
    path = project.test_lease_path(proot)
    deadline = time.time() + float(wait_s if wait_s is not None else tl.get("wait_s", 900))
    payload = {"schema": SCHEMA, "kind": "test", "feature": feature,
               "run_id": run_id or os.environ.get("SDD_RUN_ID"), "pid": os.getpid(),
               "compose_project": _compose_project(cfg, feature),
               "started_at": io.now_iso(),
               "expires_at": io.iso_after(int(tl.get("ttl_s", 3600)))}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    while True:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            return path
        except FileExistsError:
            holder = _read_holder(path)
            stale = holder is None or (io.expired(holder.get("expires_at"))
                                       and not project.pid_alive(holder.get("pid")))
            if stale:
                _teardown(proot, (holder or {}).get("feature") or "", cfg)
                try:
                    os.unlink(path)
                except OSError:
                    pass
                io.log("stale test-lease 회수: %s" % path, proot)
                continue
            if time.time() >= deadline:
                raise TestLeaseBusy("test-lease 대기 시간 초과: %s (보유 %s)"
                                    % (path, (holder or {}).get("feature")))
            time.sleep(poll_s)


def _read_holder(path: str) -> Optional[dict]:
    try:
        data = io.read_json(path, default=None)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def testlease_release(root: str, feature: str = "", *, config: Optional[dict] = None,
                      stale: bool = False) -> bool:
    proot = _require_abs(root)
    cfg = config if config is not None else project.load_config(proot)
    path = project.test_lease_path(proot)
    holder = _read_holder(path) or {}
    _teardown(proot, feature or holder.get("feature") or "", cfg)
    try:
        os.unlink(path)
    except OSError:
        return False
    if stale:
        io.log("test-lease stale 해제: %s" % path, proot)
    return True


def testlease_run(root: str, feature: str, cmd: Any, *, cwd: Optional[str] = None,
                  env: Optional[Dict[str, str]] = None, config: Optional[dict] = None,
                  timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """acquire → 실행 → 무조건 release (try/finally). exit code 는 호출자가 전파한다."""
    proot = _require_abs(root)
    cfg = config if config is not None else project.load_config(proot)
    held = testlease_acquire(proot, feature, config=cfg)
    child_env = dict(os.environ if env is None else env)
    child_env["COMPOSE_PROJECT_NAME"] = _compose_project(cfg, feature)
    try:
        return subprocess.run(cmd, shell=isinstance(cmd, str), cwd=cwd or proot,
                              env=child_env, capture_output=True, text=True, timeout=timeout)
    finally:
        if held:
            testlease_release(proot, feature, config=cfg)
