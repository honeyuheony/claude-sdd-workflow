"""DAG 스케줄러 + 직렬 통합 (§9). 웨이브 배리어가 없는 것이 유일한 설계 목표다.

세 가지 불변식만 기억하면 된다.
1. **admission 은 결정적이다** — `(round, TID)` 순서(D-37). 재개가 같은 순서를 재현한다.
2. **통합 게이트는 관측값으로 판정한다** — 에이전트 자기 신고가 아니라 `gitq.changed_paths`
   가 만든 집합만 근거다(D-31). 열거 불가하면 센티널 때문에 자동으로 fail-closed 다.
3. **되돌림은 `revert` 뿐이다** — `reset --hard` 는 메인 체크아웃의 추적 파일 수정분을
   정의상 폐기한다(D-33/F-16). 이 파일에는 하드 리셋 경로가 존재하지 않는다.
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from lib import budget, gitq, io, leases, pool, preflight, project, prompts, spawn, state

SCHEMA = 2

#: 재시도 예산. 초과분 1회차에 L3 로 승격하고, 승격 후에도 초과하면 typed residue 다.
RETRY_BUDGET = 2
DEFAULT_VERIFY_TIMEOUT_S = 1800.0
FINAL_VERIFY_ROUNDS = 2

#: G6(lib/verify.py)가 `verify.run` 을 주입하는 자리. None 이면 아래 fallback 이 쓰인다.
#: 주입된 러너는 `(cmd, cwd=, test_lease=, feature=, fresh=, timeout_s=)` 를 받고
#: `exit`/`tail` 키를 가진 매핑을 돌려주어야 한다.
VERIFY_RUNNER = None


class ScheduleError(Exception):
    """스케줄러가 계속할 수 없다. 러너는 이것을 삼키지 않는다."""


class IntegrationError(ScheduleError):
    """통합 브랜치가 알 수 없는 상태다(되돌림 실패 등). 계속하면 귀속이 거짓말이 된다."""


class SchedulerDeadlock(ScheduleError):
    """진행 가능한 태스크가 0인데 미완 태스크가 남았다. 절대 조용히 성공하지 않는다."""

    def __init__(self, blocking: Optional[Dict[str, Any]] = None) -> None:
        self.blocking: Dict[str, Any] = dict(blocking or {})
        lines = ["  - %s (%s): %s" % (tid, info.get("status"), info.get("reason"))
                 for tid, info in sorted(self.blocking.items())]
        super().__init__("스케줄러 교착: 진행 가능한 태스크가 없다 (%d건 대기)\n%s"
                         % (len(self.blocking), "\n".join(lines)))


# ── 무장 (.sdd/run/enforce.json) ────────────────────────────────────────────
def arm(root: str, run_id: str, pid: Optional[int] = None,
        ttl_s: Optional[int] = None, *, config: Optional[dict] = None) -> str:
    """가드를 무장한다. 이 파일이 있는 동안 훅은 리스 없는 쓰기를 전부 거부한다."""
    cfg = config if config is not None else project.load_config(root)
    ttl = int(ttl_s if ttl_s is not None else (cfg.get("run") or {}).get("ttl_s", 21600))
    path = project.enforce_path(root)
    io.write_json(path, {"schema": SCHEMA, "run_id": run_id, "pid": int(pid or os.getpid()),
                         "started_at": io.now_iso(), "expires_at": io.iso_after(ttl)})
    return path


def disarm(root: str, run_id: Optional[str] = None) -> bool:
    """자기 런의 무장만 해제한다. 남의 enforce.json 을 지우면 그 런이 무방비가 된다."""
    path = project.enforce_path(root)
    data = io.read_json(path, default=None)
    if run_id and isinstance(data, dict) and data.get("run_id") not in (None, run_id):
        io.log("다른 런의 enforce.json 이라 해제하지 않았다: %s" % data.get("run_id"), root)
        return False
    try:
        os.unlink(path)
    except OSError:
        return False
    return True


# ── CEILING (D-36) ──────────────────────────────────────────────────────────
def ceiling(root: str, config: Optional[dict] = None, *, requested: Optional[int] = None,
            pool_size: Optional[int] = None, cpu_count: Optional[int] = None) -> Dict[str, Any]:
    """`min(config.max, nproc-2, rate_headroom[, pool.size])`. clamp 는 반드시 보고된다."""
    cfg = config if config is not None else project.load_config(root)
    conc = cfg.get("concurrency") or {}
    req = int(requested if requested is not None else (conc.get("max") or 4))
    cpus = int(cpu_count if cpu_count is not None else (os.cpu_count() or 2))
    limits: List[Tuple[str, int]] = [("config.concurrency.max", req),
                                     ("nproc-2", cpus - 2),
                                     ("rate_headroom", int(conc.get("rate_headroom") or 8))]
    if pool_size is not None:
        limits.append(("pool.size", int(pool_size)))
    raw = min(value for _, value in limits)
    value = max(1, raw)
    return {"value": value, "requested": req, "raw": raw, "floored": value != raw,
            "limits": dict(limits), "binding": [n for n, v in limits if v == raw],
            "clamped": value < req}


# ── admission (순수 함수 — D-37) ────────────────────────────────────────────
def writes_of(task: Dict[str, Any]) -> List[str]:
    return [str(g) for g in (task.get("writes") or []) if str(g).strip()]


def glob_error(task: Dict[str, Any]) -> Optional[str]:
    """리스 glob 이 문법 오류면 사유 문자열. 게이팅 경로이므로 조용히 넘기지 않는다."""
    try:
        leases.match("__sdd_probe__", writes_of(task))
    except leases.GlobSyntaxError as exc:
        return "writes glob 문법 오류: %s" % exc
    return None


def _conflicts(writes: Sequence[str], held: Sequence[str]) -> bool:
    """겹치면 True. 판정 불가(문법 오류)도 겹침으로 접는다 — 더 직렬화하는 방향이다."""
    try:
        return not leases.disjoint(writes, held)
    except leases.GlobSyntaxError:
        return True


#: 슬롯이 더 필요 없는 상태. 여기 있는 태스크는 워크트리를 잡지 않는다.
_SETTLED = ("done", "done-unverified", "skipped", "adopted", "failed")


def dag_width(tasks: Sequence[Dict[str, Any]]) -> int:
    """이 DAG 가 **동시에 쓸 수 있는 슬롯의 최대 개수**.

    풀 크기를 CEILING 으로 잡으면 완전 직렬 DAG 에도 워크트리 4개를 만들고 `bootstrap`
    (`uv sync`, timeout 900s)을 4번 돌린다. 실측: 003 은 4태스크가 완전 직렬인데 pool-2·3·4 가
    0회 쓰였고 002 도 마찬가지였다. **만들고 부트스트랩한 뒤 한 번도 쓰지 않는다.**

    최대 동시 실행 수 = DAG 의 **최대 antichain** 크기다. Dilworth 정리로 그것은 최소 경로
    덮개와 같고, 도달가능성 그래프의 이분 매칭으로 `n - 최대매칭` 이 된다. 레벨(깊이)별 개수의
    최댓값을 쓰는 흔한 근사는 **과소 추정한다** — 서로 다른 깊이의 태스크도 동시에 돌 수 있기
    때문이다. 슬롯이 모자라면 스케줄러가 기다리므로 과소 추정은 곧 느려짐이다. 그래서 정확히 센다.

    격리 티어는 보지 않는다. L3 는 슬롯을 쓰지 않지만(`_dispatch` 의 L3 분기) 그 판정은
    디스패치 시점이고 여기는 boot 시점이라, 미리 빼면 재시도로 티어가 승격될 때 슬롯이
    모자란다. **이 함수는 상한만 좁힌다** — 그것만으로 002·003 이 4 → 2, 4 → 1 이 된다.
    """
    live = [t for t in tasks or [] if str(t.get("status") or "pending") not in _SETTLED]
    ids = [str(t.get("tid")) for t in live]
    if len(ids) <= 1:
        return len(ids)
    index = {tid: i for i, tid in enumerate(ids)}
    n = len(ids)

    # 직접 의존 → 도달가능성 (Floyd-Warshall). n 은 태스크 수라 언제나 작다.
    reach = [[False] * n for _ in range(n)]
    for task in live:
        row = index[str(task.get("tid"))]
        for need in task.get("needs") or []:
            col = index.get(str(need))
            if col is not None:
                reach[col][row] = True          # need → task
    for k in range(n):
        for i in range(n):
            if reach[i][k]:
                for j in range(n):
                    if reach[k][j]:
                        reach[i][j] = True

    # 최소 경로 덮개 = n - 최대 이분 매칭. 증가 경로 DFS 로 충분하다.
    match: Dict[int, int] = {}

    def augment(u: int, seen: set) -> bool:
        for v in range(n):
            if not reach[u][v] or v in seen:
                continue
            seen.add(v)
            if v not in match or augment(match[v], seen):
                match[v] = u
                return True
        return False

    matched = sum(1 for u in range(n) if augment(u, set()))
    return max(1, n - matched)


def plan_admissions(st: Dict[str, Any], *, active_iso: Optional[Dict[str, str]] = None,
                    held: Sequence[str] = (), ceiling: int = 1,
                    only: Optional[Sequence[str]] = None,
                    ready: Optional[Sequence[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """이번 라운드에 승인할 태스크. `state.ready_tasks` 가 이미 `(attempts, TID)` 정렬이다.

    승인은 시뮬레이션이 아니라 **확정 순서**다 — 같은 입력이면 언제나 같은 목록이 나온다.
    """
    iso_map = dict(active_iso or {})
    count = len(iso_map)
    l3_active = any(value == "L3" for value in iso_map.values())
    held_globs = list(held)
    admitted: List[Dict[str, Any]] = []
    pool_of = state.ready_tasks(st, only) if ready is None else list(ready)
    for task in pool_of:
        if count >= int(ceiling):
            break
        iso = str(task.get("isolation") or "L1")
        if iso == "L3" and count:
            continue          # L3 는 빈 필드를 요구한다
        if iso != "L3" and l3_active:
            continue          # L3 가 도는 동안 아무도 끼어들지 않는다
        if glob_error(task):
            continue          # 판정 불가한 리스로는 아무것도 쓸 수 없다 — `_admit` 이 실패로 접는다
        writes = writes_of(task)
        if _conflicts(writes, held_globs):
            continue
        admitted.append(task)
        count += 1
        held_globs += writes
        if iso == "L3":
            l3_active = True
    return admitted


# ── requeue (순수 함수 — 슬롯은 건드리지 않는다, D-29) ──────────────────────
def requeue(st: Dict[str, Any], tid: str, reason: str, *,
            max_attempts: int = RETRY_BUDGET) -> Dict[str, Any]:
    """예산 → L3 승격 → 실패. `slot` 은 어떤 경로에서도 지우지 않는다(슬롯 고정)."""
    task = state.get_task(st, tid)
    if task is None:
        raise ScheduleError("알 수 없는 TID: %s" % tid)
    task["attempts"] = int(task.get("attempts") or 0) + 1
    task["base_sha"] = st.get("integration_sha") or task.get("base_sha") or st.get("base_sha") or ""
    task["last_error"] = reason
    escalated_now = False
    if task["attempts"] <= int(max_attempts):
        task["status"] = "needs-rebase"
    elif not task.get("escalated"):
        task["isolation"] = "L3"
        task["isolation_source"] = "escalated:%s" % reason
        task["escalated"] = True
        task["attempts"] = 0
        task["status"] = "needs-rebase"
        escalated_now = True
    else:
        task["status"] = "failed"
    return {"tid": tid, "reason": reason, "status": task["status"],
            "attempts": task["attempts"], "escalated": bool(task.get("escalated")),
            "escalated_now": escalated_now, "isolation": task.get("isolation"),
            "slot": task.get("slot"), "base_sha": task["base_sha"]}


# ── verify 실행 (L2 는 단일 test-lease 뒤로 직렬화) ─────────────────────────
def run_verify(root: str, cmd: str, *, cwd: Optional[str] = None, test_lease: bool = False,
               feature: str = "", config: Optional[dict] = None, fresh: bool = False,
               timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S) -> Dict[str, Any]:
    """검증 명령 1회. 예외는 전부 exit≠0 으로 정규화한다 — 실패를 성공으로 접지 않는다."""
    if VERIFY_RUNNER is not None:
        try:
            raw = VERIFY_RUNNER(cmd, cwd=cwd or root, test_lease=test_lease,
                                feature=feature, fresh=fresh, timeout_s=timeout_s)
            out = dict(raw or {})
            out.setdefault("cmd", cmd)
            out.setdefault("exit", 1)
            out.setdefault("tail", "")
            out.setdefault("unverified", False)
            out.setdefault("via", "lib.verify")
            return out
        except Exception as exc:  # 주입된 러너의 사고가 검증을 통과시키면 안 된다
            return {"cmd": cmd, "exit": 125, "tail": "verify 러너 예외: %s" % exc,
                    "unverified": False, "via": "lib.verify"}
    env = dict(os.environ)
    where = cwd or root
    try:
        if test_lease:
            proc = leases.testlease_run(root, feature, cmd, cwd=where, env=env,
                                        config=config, timeout=timeout_s)
        else:
            proc = subprocess.run(cmd, shell=True, cwd=where, env=env,
                                  capture_output=True, text=True, timeout=timeout_s)
    except leases.TestLeaseBusy as exc:
        return {"cmd": cmd, "exit": 126, "tail": str(exc), "unverified": False, "via": "test-lease"}
    except subprocess.TimeoutExpired:
        return {"cmd": cmd, "exit": 124, "tail": "타임아웃 %.0fs 초과" % timeout_s,
                "unverified": False, "via": "subprocess"}
    except OSError as exc:
        return {"cmd": cmd, "exit": 127, "tail": str(exc), "unverified": False, "via": "subprocess"}
    tail = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
    return {"cmd": cmd, "exit": int(proc.returncode), "tail": tail,
            "unverified": False, "via": "test-lease" if test_lease else "subprocess"}


# ── residue (§11.3 스키마. lib/goal.py 가 붙기 전까지 여기서 직접 쓴다) ─────
def write_residue(root: str, feature: str, run_id: str, exit_kind: str, *,
                  remaining: Iterable[Dict[str, Any]] = (),
                  next_actions: Iterable[str] = (),
                  conditions: Iterable[Dict[str, Any]] = ()) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    # 파일명이 초 단위라 한 초 안에 두 건이 나면 뒤엣것이 앞엣것을 덮어썼다 — 종료 사유가
    # 조용히 사라지는 경로다. `claim_path` 가 빈 경로를 선점한다.
    path = io.claim_path(os.path.join(root, ".sdd", "residue", "%s-%s.json" % (run_id, stamp)))
    io.write_json(path, {"schema": SCHEMA, "goal_id": run_id, "feature": feature,
                         "exit_kind": exit_kind, "iterations_used": 0, "ceiling_applied": 0,
                         "ceiling_source": "runtime-cap",
                         "conditions": list(conditions),
                         "remaining_issues": list(remaining),
                         "next_actions": list(next_actions),
                         "created_at": io.now_iso(), "consumed_at": None, "consumed_by": None})
    return path


def exit_of(verdict: Optional[Dict[str, Any]]) -> int:
    """검증 결과의 exit code. 부재·None 은 **실패**다 (`or 0` 을 쓰면 fail-open 이 된다)."""
    value = (verdict or {}).get("exit")
    try:
        return 1 if value is None else int(value)
    except (TypeError, ValueError):
        return 1



def pending_residue(root: str) -> "List[Dict[str, Any]]":
    """미소비 residue 목록. 축소판에는 goal 루프가 없으므로 읽는 쪽은 여기 하나뿐이다."""
    import glob
    out: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(root, ".sdd", "residue", "*.json"))):
        data = io.read_json(path, default=None)
        if isinstance(data, dict) and not data.get("consumed_at"):
            out.append(dict(data, path=project.rel(root, path)))
    return out


def harness_owned_paths(feature: str) -> "Tuple[str, ...]":
    """빌드 도중 **러너 자신이** 쓰는 추적 파일. 관측 write-set 에서 뺀다.

    `_log_line()` 이 태스크 결말마다 `specs/<feature>/session-log.md` 에 한 줄을 덧붙인다.
    그 파일은 추적되므로 관측 write-set(커밋 diff ∪ 워킹트리 status)에 들어오는데,
    **어떤 태스크도 그것을 선언하지 않았고 선언할 수도 없다** — `writes:` 는 태스크의
    산출물이지 하네스의 기록이 아니다.

    실측(002 빌드): T003·T004 가 이것 하나로 전부 lease-violation 이 됐다. 로그는 태스크가
    끝날 때마다 길어지므로 **뒤에 오는 태스크일수록 확실히 죽는다** — 즉 이 결함은
    태스크가 3개 이상인 첫 빌드에서 거의 반드시 터진다.

    목록은 **이 한 경로로 끝낸다.** `specs/**` 를 통째로 열면 태스크가 승인 레코드
    (`review/**`)와 verdict(`verify/**`)를 덮어쓸 수 있고, 그것이 D-12 의 근간이다.
    """
    return ("specs/%s/session-log.md" % feature,)


def _drop_harness_owned(observed: "gitq.ChangeSet",
                        feature: str) -> "Tuple[gitq.ChangeSet, List[str]]":
    """면제 경로를 관측에서 빼고, **뺀 것을 그대로 돌려준다.**

    돌려주는 이유가 핵심이다. `write_guard` 의 무조건 deny 목록에 session-log 는 없으므로
    자식도 그 파일을 쓸 수 있고, 면제는 그 쓰기를 머지까지 통과시킨다. 면제가 그것을
    **조용하게** 만들면 게이트를 약화시킨 것이다 — 호출부가 finding 과 강등에 남긴다 (D-04).
    """
    owned = set(harness_owned_paths(feature))
    dropped = sorted(owned.intersection(observed.paths))
    if not dropped:
        return observed, []
    return (gitq.ChangeSet(tuple(p for p in observed.paths if p not in owned),
                           observed.unbounded, observed.reasons, observed.ignored), dropped)


def _residue_matches(entry: Dict[str, Any], rel: str, selector: str) -> bool:
    if selector == "all":
        return True
    return selector in (str(entry.get("goal_id") or ""), rel, os.path.basename(rel))


def consume_residue(root: str, selector: str, reason: str, *,
                    by: str = "runner:residue") -> Dict[str, Any]:
    """미소비 residue 를 소비 처리한다. `selector` 는 goal_id · 파일명 · `all`.

    실주행에서 드러난 구멍: `consumed_at` 은 `write_residue` 가 `None` 으로 쓰는 것이
    전부였고 **채우는 코드가 어디에도 없었다.** 축소판에는 이것을 소비할 goal 루프가
    없으므로(위 `pending_residue` 독스트링이 말하는 그 루프다) 잔여물은 원인이 해소된
    뒤에도 영구히 미소비로 남았고, SessionStart 브리핑이 매 세션 같은 경고를 반복했다.
    **매번 나오는 경고는 신호가 아니라 소음이다** — 신호를 지키려면 끌 수 있어야 한다.

    이것은 종료 사유를 세탁하지 않는다. 파일은 그대로 남고 `consumed_reason` 에 처분
    근거가 덧붙을 뿐이다. 그래서 `--reason` 이 필수다 (`--skip` 과 같은 규칙, D-16).
    """
    if not str(reason or "").strip():
        raise ValueError("residue 소비에는 --reason 이 필수다. 사유 없는 소비는 은폐다.")
    sel = str(selector or "").strip()
    if not sel:
        raise ScheduleError("소비 대상을 지정하라: goal_id · 파일명 · all")
    now = io.now_iso()
    consumed: List[Dict[str, Any]] = []
    for entry in pending_residue(root):
        rel = str(entry.get("path") or "")
        if not _residue_matches(entry, rel, sel):
            continue
        record = {k: v for k, v in entry.items() if k != "path"}   # 조회용 키는 파일에 안 쓴다
        record.update({"consumed_at": now, "consumed_by": by,
                       "consumed_reason": str(reason).strip()})
        io.write_json(os.path.join(root, rel), record)
        consumed.append({"path": rel, "goal_id": record.get("goal_id"),
                         "exit_kind": record.get("exit_kind")})
    remaining = pending_residue(root)
    io.log("residue consume %s: %d건 소비, %d건 남음 (%s)"
           % (sel, len(consumed), len(remaining), str(reason).strip()), root)
    return {"ok": bool(consumed), "selector": sel, "consumed": consumed,
            "remaining": len(remaining), "reason": str(reason).strip(),
            "error": None if consumed else "일치하는 미소비 residue 가 없다: %s" % sel}


def issue(summary: str, action: str, source: str = "integrator") -> Dict[str, Any]:
    """residue `remaining_issues[]` 1건. blocking 만 자동 수정 라우팅 대상이다 (§11.4)."""
    return {"severity": "blocking", "file": None, "line": None,
            "summary": summary, "suggested_action": action, "source": source}


def model_for(task: Dict[str, Any], config: Optional[dict] = None) -> Optional[str]:
    agents = ((config or {}).get("agents") or {})
    return task.get("model") or agents.get("implementer_model") or None


def effort_for(task: Dict[str, Any], config: Optional[dict] = None) -> Optional[str]:
    agents = ((config or {}).get("agents") or {})
    return task.get("effort") or agents.get("implementer_effort") or None


# ── 스케줄러 ────────────────────────────────────────────────────────────────
class Scheduler:
    """§9 루프 1개. `integrate()` 는 인라인 직렬이라 절대 자기들끼리 겹치지 않는다."""

    def __init__(self, root: str, feature: str, *, only: Optional[Sequence[str]] = None,
                 requested_ceiling: Optional[int] = None, config: Optional[dict] = None,
                 run_id: Optional[str] = None, st: Optional[Dict[str, Any]] = None,
                 final_cmd: Optional[str] = None, force: bool = False,
                 verify_timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S) -> None:
        self.root = os.path.realpath(root)
        self.feature = feature
        self.only = tuple(only) if only else None
        self.cfg = config if config is not None else project.load_config(self.root)
        self.run_id = run_id or os.environ.get("SDD_RUN_ID") or "r_%x" % int(time.time())
        self.st = st if st is not None else state.load(self.root, feature)
        self.requested_ceiling = requested_ceiling
        self.final_cmd = final_cmd
        self.force = bool(force)
        self.verify_timeout_s = verify_timeout_s
        # 비용 원장은 **재개 시 이전 소비를 이어받는다** — run_id 가 같으면 상한도 이어진다.
        self.budget = budget.Ledger.load(self.root, self.run_id, self.cfg)
        self.budget_stopped = False
        self.preflight: Optional[Dict[str, Any]] = None
        self.ceiling = 1
        self.active: Dict[str, Any] = {}
        self.held: Dict[str, List[str]] = {}
        self.iso: Dict[str, str] = {}
        self.degradations: List[Dict[str, Any]] = []
        self.findings: List[Dict[str, Any]] = []
        self.residue: List[str] = []
        self.succeeded: List[str] = []
        self.failed: List[str] = []
        self.retried: List[Dict[str, Any]] = []
        self.integrated: List[Dict[str, Any]] = []
        self.armed_path: Optional[str] = None
        self._shutdown_done = False
        #: 설정되면 shutdown 이 무장을 **해제하지 않는다** (통합 브랜치가 미검증 상태다).
        self.keep_armed: Optional[str] = None
        self._budget_squeezed = False

    # ── 잡동사니 ──
    @property
    def held_globs(self) -> List[str]:
        return [glob for globs in self.held.values() for glob in globs]

    def _counter(self, name: str, delta: int = 1) -> None:
        counters = self.st.setdefault("counters", {})
        counters[name] = int(counters.get(name) or 0) + delta

    def _degrade(self, kind: str, message: str, **detail: Any) -> None:
        """침묵 강등 금지 (D-04). 파일과 반환값 양쪽에 남는다."""
        record = {"kind": kind, "message": message, "at": io.now_iso(), "detail": detail}
        self.degradations.append(record)
        io.log("[schedule] 강등 %s: %s" % (kind, message), self.root)
        io.write_json(os.path.join(project.run_dir(self.root, self.run_id), "degradations.json"),
                      self.degradations)

    def _rel(self, path: str) -> str:
        try:
            rel = os.path.relpath(os.path.realpath(path), self.root)
        except ValueError:
            return path
        return path if rel.startswith("..") else rel

    def _abs(self, path: Optional[str]) -> str:
        if not path:
            return self.root
        return path if os.path.isabs(path) else os.path.join(self.root, path)

    def _save(self) -> None:
        state.save(self.root, self.st, "runner:build")

    def _enter_implementing(self) -> None:
        """phase 를 `implementing` 으로 올린다. 이미 그 상태면 아무것도 하지 않는다.

        저장은 하지 않는다 — 호출부가 자기 시점에 `_save()` 한다.
        """
        if self.st.get("phase") == "implementing":
            return
        try:
            state.transition(self.st, "implementing", "runner:build")
        except state.IllegalTransition as exc:
            self._degrade("phase", "phase 를 implementing 으로 올리지 못했다: %s" % exc)

    def _residue(self, exit_kind: str, remaining: Iterable[Dict[str, Any]] = (),
                 next_actions: Iterable[str] = ()) -> str:
        path = write_residue(self.root, self.feature, self.run_id, exit_kind,
                             remaining=remaining, next_actions=next_actions)
        self.residue.append(path)
        return path

    # ── boot / shutdown ──
    def _preflight(self) -> None:
        """다중 세션 pre-flight (SAFETY). **러너가** 강제한다 — 커맨드 산문이 아니다.

        워킹트리 clean 검사는 여기로 올라왔다. build.md 에만 있던 동안에는 모델이 건너뛰면
        그만이었고, 그 사실을 build.md 스스로 적어 두고 있었다.
        """
        result = preflight.run(self.root, config=self.cfg, run_id=self.run_id,
                               force=self.force)
        self.preflight = result
        for record in result.get("degradations") or []:
            self._degrade(record["kind"], record["message"], **(record.get("detail") or {}))
        if result.get("forced"):
            # 우회는 조용히 지나가지 않는다 — degradations(위) + typed residue(아래) 양쪽에 남는다.
            self._residue(preflight.FORCED_KIND,
                          remaining=[issue("--force 로 우회: [%s] %s"
                                           % (c["id"], c["message"]),
                                           "우회 사유를 PR 본문에 게재하고 원인을 제거하라",
                                           "runner")
                                     for c in result.get("blocking") or []],
                          next_actions=["`sdd status --why` 로 우회한 상태를 확인한다"])
        if not result.get("ok"):
            raise ScheduleError(preflight.summary(result))

    def _lease_is_live(self, task: Dict[str, Any]) -> bool:
        """이 태스크의 리스를 **지금 살아 있는 다른 프로세스**가 쥐고 있는가.

        run_id 비교만으로는 부족하다 — `SDD_RUN_ID` 를 손으로 고정한 두 러너는 run_id 가
        같아서 서로의 `running` 태스크를 회수해 버린다(실측). 소유의 근거는 보유 프로세스의
        생존이고, pid 가 없는 리스에 한해서만 run_id 비교로 되돌아간다.
        """
        path = task.get("lease")
        if not path:
            return False
        candidate = path if os.path.isabs(path) else os.path.join(self.root, path)
        try:
            data = leases.load(candidate)
        except (leases.LeaseError, OSError):
            return False
        if not isinstance(data, dict) or io.expired(data.get("expires_at")):
            return False
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0:
            return pid != os.getpid() and project.pid_alive(pid)
        return str(data.get("run_id") or "") != self.run_id

    def _reclaim_running(self) -> None:
        """이 런에 속하지 않는 `running`/`integrating` 잔재를 `pending` 으로 되돌린다.

        `running` 은 `RUNNABLE_STATES` 에 없다. 앞선 런이 abort/crash 로 끊기면 그때
        `running` 이던 태스크는 **영원히** 승인되지 않고 스케줄러는 매번 교착으로 끝난다
        (실측: `sdd build --abort` 직후 재실행이 "T001 (running) 실행 가능 상태가 아님"
        으로 즉사했다). 회복 경로가 `.sdd/state.json` 손편집뿐인데 그 경로는 모델에게
        닫혀 있다. 살아 있는 리스가 있으면 손대지 않는다 — 그것은 잔재가 아니라 경합이다.
        """
        for task in state.tasks(self.st):
            status = task.get("status")
            if status not in ("running", "integrating"):
                continue
            tid = str(task.get("tid"))
            if self._lease_is_live(task):
                self._degrade("running-lease-live",
                              "%s 가 %s 인데 살아 있는 다른 프로세스의 리스가 있다 —"
                              " 건드리지 않는다" % (tid, status))
                continue
            state.set_task(self.st, tid, status="pending", lease=None,
                           last_error="이전 런의 %s 잔재를 회수했다 (abort/crash)" % status)
            self._degrade("running-reclaimed",
                          "%s 를 %s → pending 으로 회수했다 (앞선 런의 잔재)" % (tid, status))

    def _assert_unique_tids(self) -> None:
        """중복 TID 는 **무한 스폰 루프**다.

        `state.set_task` 는 처음 매치한 태스크만 갱신하므로 두 번째 동명 태스크는 영원히
        `pending` 으로 남고 `_admit` 이 매 라운드 그것을 다시 띄운다. 정상 경로는
        `plan.py` 가 막지만 state 가 손상되면 무인 실행이 무한히 돈다 — 여기서 즉시 끊는다.
        """
        seen: Dict[str, int] = {}
        for task in state.tasks(self.st):
            tid = str(task.get("tid") or "")
            seen[tid] = seen.get(tid, 0) + 1
        dupes = sorted(tid for tid, n in seen.items() if n > 1)
        if dupes:
            raise ScheduleError("state.json 에 중복 TID 가 있다: %s — 계획을 고치거나"
                                " 중복 항목을 제거한 뒤 다시 실행하라 (무한 스폰 방지)"
                                % ", ".join(dupes))
        if "" in seen:
            raise ScheduleError("TID 가 비어 있는 태스크가 있다 — 계획을 고쳐라")

    def boot(self) -> None:
        self._preflight()
        self._assert_unique_tids()
        self._reclaim_running()
        try:
            base = self.st.get("integration_sha") or self.st.get("base_sha") or gitq.head(self.root)
        except gitq.GitError as exc:
            raise ScheduleError("통합 베이스를 해석할 수 없다: %s" % exc) from exc
        self.st["integration_sha"] = self.st.get("integration_sha") or base
        first = ceiling(self.root, self.cfg, requested=self.requested_ceiling)
        # 슬롯은 **DAG 가 실제로 동시에 쓸 수 있는 만큼**만 만든다. CEILING 을 그대로 쓰면
        # 완전 직렬 DAG 에도 워크트리 4개와 `bootstrap` 4회(`uv sync`, timeout 900s)를 치르고
        # 그중 3개는 한 번도 쓰이지 않는다(003 실측). CEILING 은 여전히 상한이다 — 둘 중 작은 값.
        width = dag_width(self.st.get("tasks") or [])
        slots = max(1, min(int(first["value"]), width or 1))
        try:
            ensured = pool.ensure(self.root, slots, base, config=self.cfg)
        except pool.PoolError as exc:
            raise ScheduleError("워크트리 풀을 준비할 수 없다: %s" % exc) from exc
        for message in ensured.get("degradations") or []:
            self._degrade("bootstrap", str(message))
        for item in ensured.get("reclaimed_slots") or []:
            self._degrade("pool-stale-tid",
                          "앞선 런의 잔재 tid %s 가 pool-%s 를 점유하고 있어 비웠다"
                          % (item.get("tid"), item.get("slot")), **item)
        final = ceiling(self.root, self.cfg, requested=self.requested_ceiling,
                        pool_size=len(ensured.get("slots") or []))
        self.ceiling = final["value"]
        # 자식 상한 유도의 근거다 — `child_usd` 가 없으면 `run_usd/ceiling` 이 기본 상한이 된다.
        self.budget.ceiling = self.ceiling
        if final["clamped"] or final["floored"]:
            self._degrade("ceiling-clamped",
                          "동시 실행 상한이 %d 로 조정되었다 (요청 %d, 구속: %s)"
                          % (final["value"], final["requested"], ", ".join(final["binding"])),
                          **final)
        self.armed_path = arm(self.root, self.run_id, os.getpid(), config=self.cfg)
        # pre-flight 를 통과하고 무장까지 끝났으면 이 feature 는 실제로 구현 중이다.
        # 예전에는 `implementing` 으로 가는 전이가 `final_verify` 의 미귀속 **실패** 분기에만
        # 있어서, 성공한 빌드는 phase 를 `planned` 에 둔 채 끝났다(실측). 그 뒤 `cmd_verify` 는
        # `phase == implementing` 일 때만 `verifying` 으로 가고 `cmd_close` 는 `verifying`/
        # `closing` 일 때만 `closed` 로 가므로, **해피패스에서는 phase 가 영원히 `planned`** 였다.
        self._enter_implementing()
        self._save()

    def shutdown(self) -> None:
        """런 종료 정리. **순서가 곧 안전이다.**

        1. 자식을 먼저 끊는다. 2. 리스를 놓는다. 3. 자식이 정말 죽었을 때만 무장을 해제한다.

        반대 순서(예전 코드: disarm → release_all → pool.gc, `kill_stray` 없음)는 최악이다 —
        고아 자식이 살아 있는데 `enforce.json` 이 먼저 사라지면 훅이 fail-closed 를 그만두고
        `_pass()` 로 떨어져 **리스 없는 자식이 무제한 쓰기 권한**을 얻는다. 실측: 런이
        IntegrationError 로 끝난 뒤에도 `claude -p` 자식과 `sleep 120` 손자가 생존했고
        `enforce.json` 은 이미 지워져 있었다.
        """
        if self._shutdown_done:
            return                      # 컨텍스트 매니저와 finally 가 겹쳐 들어와도 1회다
        self._shutdown_done = True
        survivors: List[Dict[str, Any]] = []
        try:
            strays = spawn.kill_stray(self.root, self.run_id)
        except Exception as exc:
            strays = []
            self._degrade("kill-stray", "자식 정리에 실패했다 (고아가 남았을 수 있다): %s" % exc)
        killed = [s for s in strays if s.get("action") in ("sigterm", "sigkill")]
        survivors = [s for s in strays if s.get("action") in ("survived",
                                                              "skipped-fingerprint-mismatch")]
        if killed:
            self._degrade("child-killed",
                          "런 종료 시 살아 있던 자식 %d개를 끊었다: %s"
                          % (len(killed), ", ".join(str(s.get("key")) for s in killed)),
                          strays=killed)
        if survivors:
            self._degrade("child-survived",
                          "자식 %d개가 종료 신호에도 살아남았다 — 무장을 유지한 채 끝낸다"
                          " (리스 없는 쓰기는 훅이 계속 거부한다): %s"
                          % (len(survivors), ", ".join(str(s.get("key")) for s in survivors)),
                          strays=survivors)
        try:
            leases.release_all(self.root, self.feature)
        except Exception as exc:  # 정리 실패가 보고를 막으면 안 된다
            self._degrade("lease-release", "리스 정리 실패: %s" % exc)
        keep = self.keep_armed or ("생존 자식 %d개" % len(survivors) if survivors else None)
        if self.armed_path and not keep:
            disarm(self.root, self.run_id)
        elif self.armed_path:
            self._degrade("armed-kept",
                          "무장(enforce.json)을 유지한 채 종료한다: %s. 원인을 처리한 뒤"
                          " `sdd build --abort` 로 해제하라" % keep)
        try:
            pool.gc(self.root, config=self.cfg)
        except Exception as exc:
            self._degrade("pool-gc", "풀 정리 실패: %s" % exc)

    # 컨텍스트 매니저 — KeyboardInterrupt/SystemExit 에서도 같은 정리 경로를 탄다.
    def __enter__(self) -> "Scheduler":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.shutdown()
        return False

    # ── admission ──
    def _degrade_budget_squeeze(self, planned: int, admitted: int) -> None:
        """예산이 동시성을 깎았다 — 조용히 넘어가면 "왜 1개씩만 도나" 가 미궁이 된다."""
        if self._budget_squeezed or planned <= 1:
            return
        self._budget_squeezed = True
        snapshot = self.budget.snapshot()
        self._degrade("budget-concurrency",
                      "예산 잔액 때문에 이번 라운드 동시 실행이 %d → %d 로 떨어졌다"
                      " (잔액 $%s, 자식 상한 %s). config.budget.child_usd 를 명시하면"
                      " 자식마다 몫이 고정된다."
                      % (planned, admitted,
                         snapshot.get("available_usd"),
                         snapshot.get("child_usd") or snapshot.get("derived_child_usd") or "미설정"),
                      planned=planned, admitted=admitted, **snapshot)

    def _admit(self) -> int:
        for task in state.ready_tasks(self.st, self.only):
            reason = glob_error(task)
            if reason:  # 판정 불가한 리스는 무장 상태에서 아무것도 쓸 수 없다 → 즉시 실패
                self._fail(str(task.get("tid")), "lease-unusable", reason)
        planned = plan_admissions(self.st, active_iso=self.iso, held=self.held_globs,
                                  ceiling=self.ceiling, only=self.only)
        # 반환값은 "이번 라운드에 **처리한** 승인 수" 다. dispatch 실패도 진행이다(태스크가
        # failed 로 종결된다) — 0 을 돌려주면 교착으로 오진한다. 예산으로 멈춘 승인만이
        # 0 을 만들고, 그 0 은 loop 의 예산 종료 경로가 먼저 잡는다.
        attempted = 0
        for index, task in enumerate(planned):
            # ★ 예산 검사는 **라운드 단위가 아니라 자식 단위**다. 여기서 끊지 않으면
            #   한 라운드에 승인된 N개가 잔액을 나눠 갖다가 상한 0 짜리(=무제한) 자식이 뜬다.
            if self.budget.exhausted():
                self._degrade_budget_squeeze(len(planned), index)
                break                     # 남은 승인은 다음 라운드로 미룬다 (순서는 보존된다)
            tid = str(task.get("tid"))
            attempted += 1
            try:
                self._dispatch(task)
            except (pool.PoolError, leases.LeaseError, prompts.PromptContractError,
                    state.StateError, gitq.GitError, ValueError, OSError) as exc:
                self._fail(tid, "dispatch-failed", "%s: %s" % (type(exc).__name__, exc))
        self._save()
        return attempted

    def _dispatch(self, task: Dict[str, Any]) -> None:
        tid = str(task.get("tid"))
        iso = str(task.get("isolation") or "L1")
        # ★ 베이스는 **디스패치 시점에** 다시 해석한다. `requeue` 가 못박아 둔 옛 base_sha 를
        #   그대로 쓰면, 그 사이 다른 태스크가 머지된 경로가 `diff base..HEAD` 에 섞여 들어와
        #   재시도된 L3 가 **언제나** lease-violation 으로 오판된다(실측: T001 재시도가
        #   T002 의 b.py 를 자기 변경으로 관측했다). 우선순위를 뒤집는다.
        base = self.st.get("integration_sha") or task.get("base_sha") or self.st.get("base_sha")
        branch = str(task.get("task_branch") or "task/%s/%s" % (self.feature, tid))
        task["task_branch"] = branch
        if iso == "L3":
            pool.free(self.root, tid, config=self.cfg)   # L3 는 메인 체크아웃에서 단독으로 돈다
            owner = self.root
            try:
                base = gitq.head(self.root)   # L3 의 베이스는 기록값이 아니라 **실제 HEAD** 다
            except gitq.GitError as exc:
                raise ScheduleError("L3 베이스를 해석할 수 없다 (%s): %s" % (tid, exc)) from exc
        else:
            if not base:
                raise ScheduleError("base_sha 를 알 수 없다: %s" % tid)
            owner = pool.claim(self.root, dict(task, feature=self.feature), base,
                               config=self.cfg, feature=self.feature)
        # plan.md 의 「실행 경로 AC」를 리스로 흘린다. 이 인자가 빠지면 `tool_calls_max`/
        # `edits_per_file_max`/`forbidden_bash` 세 줄이 전부 죽은 배선이 된다(실측:
        # 계획에 12 라고 적었는데 자식 argv 는 `--max-turns 120` 이었다).
        lease = leases.write(task, owner, base, project_root=self.root, feature=self.feature,
                             run_id=self.run_id, config=self.cfg,
                             exec_ac=self.st.get("exec_ac") or {})
        evidence = os.path.join(self.root, ".sdd", "evidence", self.run_id)
        os.makedirs(evidence, exist_ok=True)
        prompt = prompts.task(task, lease, self.st, project_root=self.root)
        lease_budget = (lease.data.get("budget") or {})   # 리스 예산(도구 호출) ≠ 달러 예산
        state.set_task(self.st, tid, status="running", lease=lease.path, base_sha=base,
                       slot=None if iso == "L3" else self._rel(owner), task_branch=branch)
        self._save()
        self.held[tid] = writes_of(task)
        self.iso[tid] = iso
        # 자식을 띄우기 **전에** 예약한다. 예약이 없으면 병렬 자식 N개가 각자 잔액 전부를
        # 상한으로 받아 런 상한을 N배로 뚫는다.
        cap = self.budget.reserve(tid)
        try:
            self.active[tid] = spawn.agent(
                type="implementer", cwd=owner, lease=lease, prompt=prompt,
                schema=prompts.task_result_schema(bool(task.get("tdd"))),
                max_turns=lease_budget.get("tool_calls"), max_budget_usd=cap,
                model=model_for(task, self.cfg), effort=effort_for(task, self.cfg),
                key=tid, tid=tid, run_id=self.run_id, project_root=self.root,
                evidence_dir=evidence)
        except BaseException:
            self.budget.release(tid)      # 뜨지도 못한 자식에게 돈을 물리지 않는다
            raise

    # ── 수확 ──
    def _ledger(self, tid: str, proc: Any) -> None:
        """A14: 죽은 위임을 성공으로 간주하지 않는다. 실패도 성공과 같은 모양으로 남는다."""
        record = proc.record() if hasattr(proc, "record") else {"kind": getattr(proc, "kind", "?")}
        path = os.path.join(project.run_dir(self.root, self.run_id), "results", "%s.json" % tid)
        io.write_json(path, {"tid": tid, "at": io.now_iso(), "proc": record,
                             "result": getattr(proc, "result", None)})
        task = state.get_task(self.st, tid)
        if task is not None:
            task["result_ref"] = self._rel(path)

    def _settle(self, tid: str, proc: Any) -> None:
        """자식 1개의 달러 소비를 원장에 확정한다. **실패한 자식도 돈은 썼다.**"""
        entry = self.budget.settle(tid, getattr(proc, "cost_usd", None),
                                   kind=str(getattr(proc, "kind", "?")),
                                   exhausted=bool((getattr(proc, "meta", None) or {})
                                                  .get("budget_exhausted")))
        # 상한이 설정된 런에서만 강등을 낸다 — 지킬 상한이 없으면 강등된 것도 없다.
        # (`entry` 는 `kind` 키를 가지고 있어 `**entry` 로 펴면 _degrade 의 인자와 충돌한다.)
        if entry["assumed"] and self.budget.snapshot()["configured"]:
            self._degrade("budget-unknown-cost",
                          "%s 의 봉투에 total_cost_usd 가 없다 — 예약분 $%.4f 를 쓴 것으로"
                          " 보수 계상한다 (0 으로 접지 않는다)" % (tid, entry["reserved_usd"]),
                          entry=entry)
        if entry["child_exhausted"]:
            self._degrade("budget-child-exhausted",
                          "%s 가 자식 상한(--max-budget-usd)에 닿아 중단됐다 (소비 $%.4f)"
                          % (tid, entry["cost_usd"]), entry=entry)

    def _budget_stop(self) -> None:
        """런 상한 도달. **진행 중 자식은 죽이지 않고 회수만 한다** (A14)."""
        if self.budget_stopped:
            return
        self.budget_stopped = True
        snapshot = self.budget.snapshot()
        self._degrade(budget.EXIT_KIND,
                      "%s — 새 자식 admission 을 멈추고 정상 종료한다" % self.budget.message(),
                      **snapshot)
        remaining = [issue("%s 미실행 (%s): 런 비용 상한 도달"
                           % (t.get("tid"), t.get("status")),
                           "config.budget.run_usd 를 올리거나 남은 태스크를 다음 런으로 넘겨라",
                           "runner")
                     for t in state.pending(self.st, self.only)[:20]]
        self._residue(budget.EXIT_KIND, remaining=remaining,
                      next_actions=["`sdd status` 의 budget 절에서 소비/상한을 확인한다",
                                    "상한을 올린 뒤 같은 명령을 다시 실행하면 이어서 진행된다"])

    def _harvest(self) -> None:
        tid, proc = spawn.wait_first(self.active)
        del self.active[tid]
        self.held.pop(tid, None)
        self.iso.pop(tid, None)
        self._settle(tid, proc)
        try:
            # `save` 를 넘겨 **state 저장이 성공한 뒤에만** 커서를 전진시킨다 (이벤트 유실 방지).
            state.absorb_hook_events(self.root, self.st, self.run_id, save=self._save)
        except Exception as exc:  # 계측 접합 실패가 통합을 막으면 안 된다
            self._degrade("hook-events", "훅 이벤트 접합 실패: %s" % exc)
        self._ledger(tid, proc)
        if getattr(proc, "failed", True):
            self._fail(tid, getattr(proc, "kind", "child-failed"),
                       getattr(proc, "summary", "") or "자식이 비정상 종료했다")
            return
        self.integrate(tid, getattr(proc, "result", None))

    # ── 세션 로그 (D-37 의 사람이 읽는 쪽) ──
    def _log_line(self, tid: str, outcome: str, detail: str = "") -> None:
        """`specs/<feature>/session-log.md` 에 태스크 결말을 한 줄 덧붙인다.

        `state.json` 은 `.sdd/` 안이라 git 비추적이고 이 체크아웃에만 있다. 추적되는
        산출물은 close 때 나오는 state-snapshot 하나뿐이라, **빌드가 중간에 끊기면
        사람이 읽을 서사가 아무 데도 남지 않았다.** 다음 세션은 `sdd status <TID> --why`
        를 스스로 떠올려야 알 수 있었고, 아무도 떠올리지 않았다.

        기록 실패는 강등이지 빌드 실패가 아니다 — 로그 때문에 태스크를 죽이지 않는다.
        """
        task = state.get_task(self.st, tid) or {}
        row = "- `%s` **%s** · attempt %s" % (tid, outcome, task.get("attempts") or 0)
        if detail:
            row += " · %s" % str(detail).splitlines()[0][:160]
        try:
            path = os.path.join(self.root, "specs", str(self.feature), "session-log.md")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            new = not os.path.exists(path)
            with open(path, "a", encoding="utf-8") as handle:
                if new:
                    handle.write("# %s — 세션 로그\n\n"
                                 "러너가 태스크 결말마다 한 줄씩 덧붙인다. 사람이 지워도 된다.\n\n"
                                 % self.feature)
                handle.write(row + "  (" + io.now_iso() + ")\n")
        except OSError as exc:
            self._degrade("session-log", "session-log.md 기록 실패: %s" % exc)

    # ── 종결 ──
    def _release(self, tid: str) -> None:
        task = state.get_task(self.st, tid)
        try:
            leases.release(self.root, self.feature, tid)
        except leases.LeaseError as exc:
            self._degrade("lease-release", "리스 해제 실패 %s: %s" % (tid, exc))
        if task is not None:
            task["lease"] = None
        try:
            pool.free(self.root, tid, config=self.cfg)
        except pool.PoolError as exc:
            self._degrade("pool-free", "슬롯 해제 실패 %s: %s" % (tid, exc))

    def _finish(self, tid: str, status: str = "done", merged_sha: Optional[str] = None,
                already: bool = False) -> Dict[str, Any]:
        state.set_task(self.st, tid, status=status, merged_sha=merged_sha,
                       last_error=None)
        self._counter("tasks_done")
        if merged_sha and not already:
            self._counter("merges")
        self._release(tid)
        self.succeeded.append(tid)
        self.integrated.append({"tid": tid, "status": status, "merged_sha": merged_sha,
                                "already_landed": already})
        self._log_line(tid, status, (merged_sha or "")[:12])
        self._save()
        return {"tid": tid, "outcome": status, "merged_sha": merged_sha, "already": already}

    def _fail(self, tid: str, kind: str, detail: str,
              extra: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        message = detail if not extra else "%s: %s" % (detail, ", ".join(list(extra)[:20]))
        try:
            state.set_task(self.st, tid, status="failed", last_error=message)
        except state.StateError:
            pass
        self._counter("tasks_failed")
        self._release(tid)
        self._log_line(tid, "failed", message)
        if tid not in self.failed:
            self.failed.append(tid)
        violation = kind == "lease-violation"
        self._residue("lease_violation" if violation else "verify_fail",
                      remaining=[issue("%s 실패(%s): %s" % (tid, kind, message),
                                       "sdd build --skip %s --reason \"…\" 또는 계획 수정" % tid,
                                       "lease" if violation else "integrator")],
                      next_actions=["%s 재계획 또는 --skip 처분" % tid])
        self._save()
        return {"tid": tid, "outcome": "failed", "kind": kind, "detail": message}

    def _requeue(self, tid: str, reason: str, evidence: Any = None) -> Dict[str, Any]:
        outcome = requeue(self.st, tid, reason)
        self._counter("retries")
        if reason == "conflict":
            self._counter("conflicts")
        try:
            leases.release(self.root, self.feature, tid)
        except leases.LeaseError:
            pass
        task = state.get_task(self.st, tid)
        if task is not None:
            task["lease"] = None
        if outcome["escalated_now"]:
            self._counter("l3_escalations")
            pool.free(self.root, tid, config=self.cfg)   # L3 는 슬롯을 쓰지 않는다
        if outcome["status"] == "failed":
            self._counter("tasks_failed")
            self._release(tid)
            if tid not in self.failed:
                self.failed.append(tid)
            self._residue("verify_fail",
                          remaining=[issue("%s 재시도 예산 소진 (%s)" % (tid, reason),
                                           "태스크를 더 작게 쪼개거나 writes 를 넓혀라")],
                          next_actions=["나머지 DAG 는 계속 진행된다 — %s 만 처분하라" % tid])
        # ★ slot 은 지우지 않는다. 재시도는 반드시 같은 슬롯으로 돌아온다 (D-29).
        self.retried.append({**outcome, "evidence": evidence})
        self._save()
        return outcome

    # ── 통합 (직렬, 인라인) ──
    def _declared(self, task: Dict[str, Any]) -> Tuple[Optional[List[str]], Optional[str]]:
        path = task.get("lease")
        if not path or not os.path.isfile(str(path)):
            return None, "리스 파일이 없다: %s" % (path or "(미기록)")
        try:
            data = leases.load(str(path))
        except leases.LeaseError as exc:
            return None, "리스를 읽을 수 없다: %s" % exc
        # 빈 write-set 은 오류가 아니라 "읽기 전용 태스크" 다.
        # plan.py 는 경고만 내고 통과시키고, write_guard 는 match(rel, []) = False 로
        # 이미 모든 쓰기를 거부한다. 여기서 하드 실패로 접으면 읽기 전용 태스크가
        # 영구히 통합 불가가 된다. subset(observed, []) 는 observed 가 비었을 때만
        # True 이므로 fail-closed 는 그대로 유지된다.
        return [str(g) for g in (data.get("writes") or [])], None

    def _verify_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(task.get("verify") or "").strip()
        if not cmd:
            return {"cmd": None, "exit": 0, "tail": "", "unverified": True, "via": "none"}
        return run_verify(self.root, cmd, cwd=self.root,
                          test_lease=(str(task.get("isolation")) == "L2"),
                          feature=self.feature, config=self.cfg,
                          timeout_s=self.verify_timeout_s)

    def _noop_reason(self, task: Dict[str, Any], branch: str, base: str,
                     slot: str) -> Optional[str]:
        """자식이 **아무것도** 남기지 않았는가. 남기지 않았으면 그것은 성공이 아니다.

        단, `writes:` 가 빈 **읽기 전용 태스크**는 아무것도 안 남기는 것이 정상이다 —
        그쪽은 verify 가 유일한 판정 근거다.
        """
        if not writes_of(task):
            return None
        tip = gitq.rev_parse(self.root, branch)
        anchor = gitq.rev_parse(self.root, base) if base else None
        if not tip or not anchor or tip != anchor:
            return None
        try:
            dirty = not gitq.is_clean(slot, untracked=True)
        except gitq.GitError:
            return None                    # 판정 불가면 no-op 로 접지 않는다 (아래 경로가 본다)
        if dirty:
            return None
        return ("자식이 커밋도 편집도 남기지 않았다 (브랜치 %s 가 베이스 %s 그대로다)."
                " 위임이 죽었거나 편집이 전부 훅에 거부당했다 — 성공으로 세지 않는다"
                % (branch, anchor[:12]))

    def _report_ignored(self, tid: str, observed: Any, declared: Sequence[str]) -> None:
        """gitignore 된 경로에 대한 쓰기. 게이트는 아니지만 **말은 한다**.

        게이트에 넣으면 `.venv/`·`.sdd/` 같은 정상 잔재까지 위반이 되어 아무 태스크도 통합되지
        않는다. 그래서 관측은 하되 사유를 분리해 finding 으로 남긴다 (침묵 금지, D-04).
        """
        ignored = [p for p in getattr(observed, "ignored", ()) or ()
                   if not str(p).startswith(".sdd/") and str(p) != ".sdd/"]
        if not ignored:
            return
        try:
            stray = [p for p in ignored if not leases.match(str(p).rstrip("/"), list(declared))]
        except leases.GlobSyntaxError:
            stray = list(ignored)
        if not stray:
            return
        self.findings.append({"tid": tid, "kind": "ignored-path-written",
                              "paths": stray[:50], "at": io.now_iso()})
        self._degrade("ignored-path-written",
                      "%s 가 gitignore 된 경로에 썼다 — 관측 write-set 에는 잡히지 않는다: %s"
                      % (tid, ", ".join(stray[:10])), paths=stray[:50])

    def _integration_stuck(self, tid: str, head: str, stderr: str, kind: str) -> IntegrationError:
        """되돌림 실패. **태스크를 갇힌 상태로 두지 않고** 관측값을 기록한 뒤 중단한다.

        예전에는 `integrating` 인 채로 예외가 올라갔다. `integrating` 은 runnable 도 terminal 도
        아니라 다음 런이 `SchedulerDeadlock` 으로 즉사했고, 회복 경로가 `state.json` 손편집뿐인데
        그 경로는 모델에게 닫혀 있다. 게다가 `integration_sha` 가 **되돌리지 못한 머지 이전**을
        가리켜 재개하면 미검증 머지 위에서 일하게 된다.
        """
        try:
            observed = gitq.head(self.root)
        except gitq.GitError:
            observed = head
        self.st["integration_sha"] = observed      # 되돌리지 못한 머지 '이후' 가 관측값이다
        message = ("%s %s 를 되돌리지 못했다: %s — 통합 브랜치 상태를 알 수 없어 중단한다."
                   " (reset --hard 는 쓰지 않는다, D-33)" % (kind, head[:12], stderr[:200]))
        self._requeue(tid, "revert-failed", evidence={"head": observed, "stderr": stderr[:400]})
        self.keep_armed = ("통합 브랜치에 미검증 머지 %s 가 남아 있다 (되돌림 실패)"
                           % observed[:12])
        self._degrade("integration-stuck", message, head=observed, tid=tid)
        self._residue("integration_stuck",
                      remaining=[issue(message,
                                       "`git log %s` 로 미검증 머지를 확인하고 손으로 되돌린 뒤"
                                       " 다시 실행하라" % observed[:12])],
                      next_actions=["되돌림 후 `sdd build` 를 다시 실행하면 %s 부터 재개한다" % tid,
                                    "무장(enforce.json)은 유지된다 — 정리 후 `sdd build --abort`"])
        self._save()
        return IntegrationError(message)

    def _revert_l3(self, tid: str, base: str, head: str,
                   verdict: Dict[str, Any]) -> Dict[str, Any]:
        """검증 실패한 L3 랜딩을 되돌린다. **reset 이 아니라 revert 다** (D-33).

        `base..head` 를 범위로 되돌린다 — 자식이 여러 커밋을 남겼을 수도 있고, 하네스가
        한 개만 남겼을 수도 있다. 두 경우에 서로 다른 코드가 있었던 것이 이 결함의 뿌리라
        (한쪽만 단단했다) 하나로 합친다.
        """
        span = "%s..%s" % (base, head) if base else head
        reverted = gitq.run(["revert", "--no-edit", "--no-commit", span], self.root)
        if reverted.ok:
            committed = gitq.commit_all(
                self.root, 'Revert "sdd(%s)": 검증 실패로 되돌린다' % tid)
            # 되돌릴 것이 없으면(빈 diff) commit 이 실패한다 — 그것은 사고가 아니다.
            if not committed.ok and gitq.head(self.root) != head:
                reverted = committed
        if not reverted.ok and gitq.head(self.root) == head:
            gitq.run(["revert", "--abort"], self.root)
            raise self._integration_stuck(tid, head, reverted.stderr.strip(), "L3 커밋")
        self.st["integration_sha"] = gitq.head(self.root)
        return self._requeue(tid, "verify-failed-after-merge", evidence=verdict)

    def integrate(self, tid: str, result: Any = None) -> Dict[str, Any]:
        task = state.get_task(self.st, tid)
        if task is None:
            raise ScheduleError("알 수 없는 TID: %s" % tid)
        l3 = str(task.get("isolation")) == "L3"
        slot = self.root if l3 else self._abs(task.get("slot"))
        branch = str(task.get("task_branch") or "task/%s/%s" % (self.feature, tid))
        base = str(task.get("base_sha") or self.st.get("integration_sha") or "")
        state.set_task(self.st, tid, status="integrating")

        # 0. ★ 관측된 write-set (자기 신고가 아니다, D-31)
        declared, error = self._declared(task)
        if error:
            return self._fail(tid, "lease-violation", error)
        try:
            # L3 는 통합 브랜치 위에서 직접 일한다 → 비교 대상이 태스크 브랜치가 아니라 HEAD 다.
            observed = gitq.changed_paths(slot, base, "HEAD" if l3 else branch)
        except gitq.GitError as exc:
            return self._fail(tid, "observe-failed", "관측 write-set 을 만들 수 없다: %s" % exc)
        observed, exempted = _drop_harness_owned(observed, self.feature)
        if exempted:
            # 러너 자신도 매 태스크 이 파일을 쓴다. 그래서 이 finding 은 "자식이 썼다" 를
            # 단정하지 않고 **관측 사실만** 말한다 — 단정하면 매번 거짓 고발이 된다.
            self.findings.append({"tid": tid, "kind": "harness-owned-path-written",
                                  "paths": list(exempted)})
            self._degrade("harness-owned-path-written",
                          "하네스 소유 경로가 관측되어 리스 검사에서 면제했다 (%s): %s — "
                          "러너 자신의 기록이면 정상이고, 자식이 쓴 것이면 계획을 다시 봐라"
                          % (tid, ", ".join(exempted)), tid=tid, paths=list(exempted))
        try:
            covered = leases.subset(observed, declared or [])
        except leases.GlobSyntaxError as exc:
            return self._fail(tid, "lease-violation", "리스 glob 을 해석할 수 없다: %s" % exc)
        if not covered:
            stray = leases.not_covered(observed, declared or []) + list(observed.reasons)
            return self._fail(tid, "lease-violation",
                              "선언되지 않은 경로가 관측되었다 (머지하지 않는다)", stray)
        self._report_ignored(tid, observed, declared or [])
        if isinstance(result, dict) and "files_written" in result:
            claimed = {str(p) for p in (result.get("files_written") or [])}
            if claimed != set(observed.paths):
                self.findings.append({"tid": tid, "kind": "files_written-mismatch",
                                      "claimed": sorted(claimed),
                                      "observed": list(observed.paths), "at": io.now_iso()})
        # 자식이 스스로 "다 못 했다" 고 말했으면 그 말을 보고에서 지우지 않는다. 병합 정책은
        # 관측 write-set + verify 가 정하지만(자기 신고는 근거가 아니다), 자기 신고한 blocker 를
        # 삼키면 `succeeded[]` 만 남고 **왜 반쪽인지가 사라진다**(실측: T002 가
        # status:"blocked" + blockers[README.md] 로 회신했는데 보고서에는 성공만 남았다).
        if isinstance(result, dict):
            declared_status = str(result.get("status") or "")
            blockers = [b for b in (result.get("blockers") or []) if isinstance(b, dict)]
            if declared_status not in ("", "done") or blockers:
                self.findings.append({"tid": tid, "kind": "self-reported-incomplete",
                                      "status": declared_status or None,
                                      "blockers": blockers, "at": io.now_iso()})

        # 슬롯의 미커밋 작업을 브랜치에 올린다. 관측·판정 **이후**여야 한다.
        before = gitq.head(self.root)
        try:
            dirty = not gitq.is_clean(slot, untracked=True)
        except gitq.GitError as exc:
            return self._fail(tid, "observe-failed", "슬롯 상태를 확인할 수 없다: %s" % exc)
        if dirty:
            committed = gitq.commit_all(slot, "sdd(%s): %s" % (tid, task.get("title") or ""))
            if not committed.ok:
                return self._fail(tid, "commit-failed",
                                  "슬롯 커밋 실패: %s" % committed.stderr.strip()[:300])

        # 1-L3. L3 는 이미 통합 브랜치 위에 있다 — 머지할 브랜치가 없고 커밋이 곧 랜딩이다.
        if l3:
            head = gitq.head(self.root)
            if head == before:
                # L1 과 같은 규칙이다 — 새 커밋이 하나도 없으면 "이미 랜딩" 이 아니라 no-op 다.
                try:
                    clean = gitq.is_clean(self.root, untracked=True)
                except gitq.GitError:
                    clean = False
                if clean and not observed.paths and writes_of(task):
                    return self._fail(tid, "no-op",
                                      "L3 자식이 통합 브랜치에 아무 커밋도 남기지 않았다 —"
                                      " 성공으로 세지 않는다")
                verdict = self._verify_task(task)
                if exit_of(verdict) != 0:
                    # ★ `head == before` 는 "자식이 커밋을 안 했다" 가 **아니다** —
                    #   `before` 를 자식 종료 뒤에 샘플링하므로, 자식이 스스로 커밋한
                    #   정상 경로에서도 참이 된다. 예전에는 여기서 revert 없이 실패로 접어
                    #   **검증 실패한 커밋이 통합 브랜치에 영구히 남았다**(코드 리뷰 critical).
                    #   판단 기준은 "하네스가 커밋했나" 가 아니라 "base 이후 새 커밋이 있나" 다.
                    if base and head != base:
                        return self._revert_l3(tid, base, head, verdict)
                    return self._fail(tid, "verify-failed",
                                      "이미 랜딩한 상태에서 검증이 실패했다 (exit %s): %s"
                                      % (verdict.get("exit"),
                                         str(verdict.get("tail") or "")[-400:]))
                if base and head != base:
                    # 여기까지 온 새 커밋은 자식이 만든 것이다. 통합 지점을 옮기지 않으면
                    # 후속 태스크의 base 가 이 커밋 **이전**으로 고정되어, `needs:` 를 선언한
                    # 태스크가 선행 산출물 없는 워크트리에서 시작한다 (코드 리뷰 #10).
                    self.st["integration_sha"] = head
                return self._finish(tid, status="done-unverified" if verdict.get("unverified")
                                    else "done", merged_sha=head, already=True)
            verdict = self._verify_task(task)
            if exit_of(verdict) == 0:
                self.st["integration_sha"] = head
                return self._finish(tid, status="done-unverified" if verdict.get("unverified")
                                    else "done", merged_sha=head)
            return self._revert_l3(tid, base, head, verdict)

        # 1. 이미 랜딩했는지 먼저 관찰한다 (A15)
        try:
            landed = gitq.is_ancestor(self.root, branch, "HEAD")
        except gitq.GitError as exc:
            return self._fail(tid, "branch-missing", "태스크 브랜치를 찾을 수 없다: %s" % exc)
        if landed:
            # ★ `pool.claim` 이 `checkout -B branch base` 를 하므로 아무것도 안 한 자식의
            #   브랜치는 base 그 자체다. base 는 언제나 HEAD 의 조상이라 이 검사는 **항상 참**이
            #   된다 — 게으른 자식(또는 편집이 전부 훅에 거부당한 자식)이 verify 도 없이
            #   done 이 되어 tasks_done 를 올렸다(실측). "이미 랜딩" 은 브랜치 tip 이 base 보다
            #   **앞서 있을 때만** 성립한다.
            noop = self._noop_reason(task, branch, base, slot)
            if noop:
                return self._fail(tid, "no-op", noop)
            verdict = self._verify_task(task)     # already 경로도 검증을 건너뛰지 않는다
            if exit_of(verdict) != 0:
                return self._fail(tid, "verify-failed",
                                  "이미 랜딩한 상태에서 검증이 실패했다 (exit %s): %s"
                                  % (verdict.get("exit"), str(verdict.get("tail") or "")[-400:]))
            return self._finish(tid,
                                status="done-unverified" if verdict.get("unverified") else "done",
                                merged_sha=self.st.get("integration_sha"), already=True)

        # 2. 머지
        merged = gitq.merge_no_ff(self.root, branch,
                                  message="sdd(%s): %s" % (tid, task.get("title") or ""))
        if merged.ok:
            head = gitq.head(self.root)
            verdict = self._verify_task(task)
            if exit_of(verdict) == 0:
                self.st["integration_sha"] = head
                return self._finish(tid,
                                    status="done-unverified" if verdict.get("unverified") else "done",
                                    merged_sha=head)
            reverted = gitq.revert_merge(self.root, head)
            if not reverted.ok:
                gitq.run(["revert", "--abort"], self.root)
                raise self._integration_stuck(tid, head, reverted.stderr.strip(), "머지")
            self.st["integration_sha"] = gitq.head(self.root)
            return self._requeue(tid, "verify-failed-after-merge", evidence=verdict)

        # 3. 충돌 → LLM 3-way 병합 금지. 새 베이스에서 **같은 프롬프트로** 재실행한다 (D-34).
        gitq.merge_abort(self.root)
        return self._requeue(tid, "conflict", evidence=merged.stderr.strip()[:400])

    # ── 루프 ──
    def _round_limit(self) -> int:
        """무인 실행이 무한히 돌지 않게 하는 하드 상한. 정상 실행은 절대 닿지 않는다.

        (중복 TID 같은 state 손상은 `boot()` 가 먼저 잡는다. 이것은 그 그물을 빠져나간
         모든 '진행 없는 라운드' 에 대한 마지막 방벽이다.)
        """
        return 64 + 32 * max(1, len(state.tasks(self.st)))

    def loop(self) -> None:
        rounds = 0
        limit = self._round_limit()
        while state.pending(self.st, self.only) or self.active:
            rounds += 1
            if rounds > limit:
                blocking = state.blocking_set(self.st, self.only)
                self._residue("no-progress",
                              remaining=[issue("라운드 상한 %d 를 넘겼다 — 진행 없는 루프를"
                                               " 끊는다" % limit,
                                               "state.json 의 태스크 목록(중복 TID/상태)을"
                                               " 확인하라")],
                              next_actions=["`sdd status --why` 로 남은 태스크를 확인한다"])
                self._save()
                raise ScheduleError("스케줄러가 %d 라운드를 넘겨도 끝나지 않았다 (진행 없음)."
                                    " 남은 태스크: %s"
                                    % (limit, ", ".join(sorted(blocking)) or "(없음)"))
            # 상한에 닿으면 **admission 만** 멈춘다. 진행 중 자식은 아래에서 계속 회수한다.
            stopped = self.budget.exhausted()
            admitted = 0 if stopped else self._admit()
            if not self.active:
                if stopped:
                    self._budget_stop()
                    self._save()
                    return
                if admitted == 0 and state.pending(self.st, self.only):
                    blocking = state.blocking_set(self.st, self.only)
                    self._residue("deadlock",
                                  remaining=[issue("%s: %s" % (tid, info.get("reason")),
                                                   "선행 태스크를 처분하거나 계획을 고쳐라")
                                             for tid, info in sorted(blocking.items())],
                                  next_actions=["sdd build --skip <TID> --reason \"…\""])
                    self._save()
                    raise SchedulerDeadlock(blocking)
                continue
            self._harvest()
            self._save()

    # ── 최종 독립 검증 + bisect 귀속 (D-32) ──
    def final_verify(self, cmd: Optional[str] = None) -> Dict[str, Any]:
        command = cmd or self.final_cmd or ((self.cfg.get("verify") or {}).get("final") or "")
        if not str(command).strip():
            self._degrade("final-verify-skipped",
                          "최종 독립 검증 명령이 없다 (config.verify.final). 페이즈 종료를 기계적으로"
                          " 증명하지 못한다.")
            return {"ok": None, "skipped": True, "attributed": None}
        verdict = run_verify(self.root, str(command), cwd=self.root, fresh=True,
                             feature=self.feature, config=self.cfg,
                             timeout_s=self.verify_timeout_s)
        if exit_of(verdict) == 0:
            return {"ok": True, "attributed": None, **verdict}
        good = self.st.get("base_sha") or ""
        info: Dict[str, Any] = {"ok": False, "sha": None, "reason": "base_sha 가 없어 bisect 불가"}
        if good:
            try:
                info = gitq.bisect_run(self.root, good, gitq.head(self.root), str(command))
            except gitq.GitError as exc:
                info = {"ok": False, "sha": None, "reason": "bisect 실패: %s" % exc}
        tid = None
        if info.get("ok") and info.get("sha"):
            for task in state.tasks(self.st):
                merged = str(task.get("merged_sha") or "")
                if merged and str(info["sha"]).startswith(merged[:12]):
                    tid = str(task.get("tid"))
                    break
        if tid:
            self._requeue(tid, "final-verify-regression", evidence=verdict)
            return {"ok": False, "attributed": tid, "bisect": info, **verdict}
        candidates = [str(t.get("tid")) for t in state.tasks(self.st) if t.get("merged_sha")]
        self._residue("final-verify-unattributed",
                      remaining=[issue("최종 검증 실패를 특정 태스크에 귀속하지 못했다 (%s)"
                                       % info.get("reason"),
                                       "후보 태스크의 교차 파손을 손으로 확인하라")],
                      next_actions=["후보: %s" % ", ".join(candidates)])
        self._enter_implementing()
        self._save()
        return {"ok": False, "attributed": None, "bisect": info,
                "candidates": candidates, **verdict}

    # ── 실행 ──
    def report(self, ok: bool, error: Optional[str] = None) -> Dict[str, Any]:
        tasks = state.tasks(self.st)
        return {"schema": SCHEMA, "ok": ok, "run_id": self.run_id, "feature": self.feature,
                "ceiling": self.ceiling, "error": error,
                "succeeded": list(self.succeeded), "failed": list(self.failed),
                "skipped": [str(t.get("tid")) for t in tasks if t.get("status") == "skipped"],
                "adopted": [str(t.get("tid")) for t in tasks if t.get("status") == "adopted"],
                "retried": list(self.retried), "integrated": list(self.integrated),
                "degradations": list(self.degradations), "findings": list(self.findings),
                "residue": [self._rel(p) for p in self.residue],
                "counters": dict(self.st.get("counters") or {}),
                "budget": self.budget.snapshot(),
                "budget_stopped": self.budget_stopped,
                "keep_armed": self.keep_armed,
                "preflight": self.preflight,
                "integration_sha": self.st.get("integration_sha")}

    def execute(self) -> Dict[str, Any]:
        # `with` 로 감싼다 — KeyboardInterrupt/SystemExit 로 빠져나가도 자식 정리 → 리스 해제 →
        # 무장 해제 순서를 똑같이 탄다. boot() 안에서 터져도 마찬가지다.
        with self:
            self.boot()
            try:
                self.loop()
                verdict: Optional[Dict[str, Any]] = None
                for _ in range(FINAL_VERIFY_ROUNDS):
                    verdict = self.final_verify()
                    if not verdict.get("attributed"):
                        break
                    self.loop()      # 귀속된 태스크가 requeue 되었으니 루프를 재개한다
                # 상한 도달로 태스크를 남긴 채 끝났으면 그것은 성공이 아니다.
                report = self.report(ok=not self.failed and not self.budget_stopped
                                     and (verdict or {}).get("ok") is not False)
                report["final_verify"] = verdict
                if self.budget_stopped:
                    report["error"] = self.budget.message()
                return report
            finally:
                try:
                    self._save()
                except Exception as exc:  # 상태 저장 실패가 정리를 막으면 잔재가 영구히 남는다
                    io.log("[schedule] 최종 state 저장 실패: %s" % exc, self.root)


# ── 막힌 태스크의 합법적 처분 (D-16 / D-17) ────────────────────────────────
def retry(root: str, st: Dict[str, Any], tid: str, reason: str = "", *,
          config: Optional[dict] = None, save: bool = True) -> Dict[str, Any]:
    """`--retry TID` — 실패한 태스크를 다시 실행 대상으로 되돌린다.

    실측으로 드러난 구멍: 하네스 버그로 태스크가 실패하면 되살릴 방법이 **없었다.**
    `failed` 는 종료 상태라 `ready_tasks` 가 잡지 않고, 재컴파일은 `_merge_tasks` 가
    `status` 를 보존하므로 풀리지 않는다. 남은 선택지는 `--skip`(= "안 한다" — 사실과 다르다)
    과 `--adopt`(= "이미 됐다" — 거짓이다) 뿐이었다. 둘 다 기록을 틀리게 만든다.

    **이것은 실패를 세탁하지 않는다.** 태스크를 다시 돌릴 뿐이고, 통과하려면 verify 를
    다시 거쳐야 한다. `attempts` 는 보존해 몇 번 만에 됐는지가 남는다.
    """
    task = state.get_task(st, tid)
    if task is None:
        raise ScheduleError("알 수 없는 TID: %s" % tid)
    if task.get("status") in state.DONE_STATES:
        return {"ok": False, "tid": tid,
                "reason": "이미 종결된 태스크다 (%s) — 되돌릴 것이 없다" % task.get("status")}
    previous = task.get("status")
    task["status"] = "pending"
    task["lease"] = None
    task["slot"] = None
    task["last_error"] = None
    if save:
        state.absorb_hook_events(root, st, save=lambda: state.save(root, st, "runner:retry"))
    io.log("task retry %s: %s → pending%s"
           % (tid, previous, (" (%s)" % reason.strip()) if str(reason or "").strip() else ""), root)
    return {"ok": True, "tid": tid, "from": previous, "to": "pending",
            "attempts": task.get("attempts"), "reason": str(reason or "").strip() or None,
            "note": "다시 실행된다. 통과하려면 verify 를 다시 거쳐야 한다 — 실패는 세탁되지 않는다"}


def skip(root: str, st: Dict[str, Any], tid: str, reason: str, *,
         config: Optional[dict] = None, save: bool = True) -> Dict[str, Any]:
    """`--skip TID --reason` — 진행은 되되 은폐는 불가하다 (D-16)."""
    if not str(reason or "").strip():
        raise ValueError("--skip 에는 --reason 이 필수다. 사유 없는 스킵은 은폐다.")
    task = state.get_task(st, tid)
    if task is None:
        raise ScheduleError("알 수 없는 TID: %s" % tid)
    if task.get("status") in state.DONE_STATES:
        return {"ok": False, "tid": tid, "reason": "이미 종결된 태스크다 (%s)" % task.get("status")}
    task["status"] = "skipped"
    task["skipped_reason"] = str(reason).strip()
    task["last_error"] = "skipped: %s" % str(reason).strip()
    counters = st.setdefault("counters", {})
    counters["tasks_skipped"] = int(counters.get("tasks_skipped") or 0) + 1
    downgraded: List[str] = []
    bound = {str(a) for a in (task.get("ac") or [])}
    for ac in st.get("acs") or []:
        if str(ac.get("id")) in bound:
            ac["status"] = "UNVERIFIED"           # must_pass 면 /sdd:verify 가 FAIL 이다
            ac["unverified_reason"] = "%s 스킵: %s" % (tid, str(reason).strip())
            downgraded.append(str(ac.get("id")))
    try:
        leases.release(root, str(st.get("feature") or ""), tid)
    except leases.LeaseError:
        pass
    task["lease"] = None
    try:
        pool.free(root, tid, config=config)
    except pool.PoolError:
        pass
    if save:
        state.save(root, st, "runner:build")
    return {"ok": True, "tid": tid, "reason": str(reason).strip(),
            "acs_unverified": downgraded,
            "pr_note": "PR 본문에 스킵 목록을 반드시 게재한다 (D-16)."}


def adopt(root: str, st: Dict[str, Any], tid: str, evidence: str, *,
          config: Optional[dict] = None, cwd: Optional[str] = None,
          timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S, save: bool = True) -> Dict[str, Any]:
    """`--adopt TID --evidence "<cmd>"` — **증거 명령의 exit 0 으로만** 인정한다 (D-17)."""
    if not str(evidence or "").strip():
        raise ValueError("--adopt 에는 --evidence 가 필수다. 자기 신고로는 인수하지 않는다.")
    task = state.get_task(st, tid)
    if task is None:
        raise ScheduleError("알 수 없는 TID: %s" % tid)
    cfg = config if config is not None else project.load_config(root)
    verdict = run_verify(root, str(evidence).strip(), cwd=cwd or root,
                         test_lease=(str(task.get("isolation")) == "L2"),
                         feature=str(st.get("feature") or ""), config=cfg, timeout_s=timeout_s)
    if exit_of(verdict) != 0:
        return {"ok": False, "tid": tid, "exit": verdict.get("exit"),
                "tail": verdict.get("tail"),
                "reason": "증거 명령이 exit 0 이 아니다 — 인수하지 않는다"}
    task["status"] = "adopted"
    task["adopted"] = True
    task["tdd_exempt"] = True                     # tdd 요구는 면제하되 흔적은 남는다
    task["last_error"] = None
    task["adopted_evidence"] = {"cmd": str(evidence).strip(), "exit": 0,
                                "tail": str(verdict.get("tail") or "")[-2000:],
                                "at": io.now_iso()}
    try:
        leases.release(root, str(st.get("feature") or ""), tid)
    except leases.LeaseError:
        pass
    task["lease"] = None
    try:
        pool.free(root, tid, config=cfg)
    except pool.PoolError:
        pass
    if save:
        state.save(root, st, "runner:build")
    return {"ok": True, "tid": tid, "evidence": str(evidence).strip(),
            "pr_note": "PR 본문에 adopted 태스크를 반드시 게재한다 (D-17)."}


def run(root: str, feature: str, **kwargs: Any) -> Dict[str, Any]:
    """`/sdd:build` 진입점. 예외는 보고서로 접되 조용히 성공으로 바꾸지 않는다."""
    scheduler = Scheduler(root, feature, **kwargs)
    try:
        return scheduler.execute()
    except SchedulerDeadlock as exc:
        report = scheduler.report(ok=False, error=str(exc))
        report["deadlock"] = exc.blocking
        return report
    except ScheduleError as exc:
        return scheduler.report(ok=False, error=str(exc))
