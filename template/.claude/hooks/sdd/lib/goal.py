"""Goal 루프의 판정 엔진과 typed residue (§11, A6).

세 가지만 기억하면 된다.

1. **종료는 기계가 판정한다.** 조건은 `mechanical`(명령 exit)과 `state`(JSON Pointer 비교)
   두 종류뿐이고, 모델의 완료 문장은 입력이 아니다(D-42, 반-목표 19). 조건이 하나도 없으면
   `INCONCLUSIVE` 다 — "증명할 게 없으니 통과" 는 fail-open 이다.
2. **모르면 INCONCLUSIVE 다.** 타임아웃·예외·파일 부재·파싱 실패는 전부 PASS 가 아니라
   무결론이며, 무결론이 연속되면 종료 사유가 된다.
3. **흔적을 먼저 남긴다.** `write_partial()` 은 평가 **이전에** 부르고 `clear_partial()` 은
   정상 종료 시 부른다. 훅이 kill 되면 `partial` residue 가 남아 `unknown-exit` 를 면한다.

residue 소비는 rename 이 아니라 **필드 기록**이다(§11.4). `O_EXCL` 사이드카로 클레임하고
`consumed_at`/`consumed_by` 를 파일에 써 넣는다 — 소비 이력이 한 파일에 남는다.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from lib import io, project, snapshot, state

SCHEMA = 2

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"

#: §11.3 exit_kind 열거. `partial` 은 write-ahead 전용이다.
EXIT_KINDS: Tuple[str, ...] = ("ceiling", "stagnation", "inconclusive", "abort", "deadlock",
                               "lease_violation", "verify_fail", "final-verify-unattributed",
                               # SAFETY: 달러 상한 도달 / pre-flight `--force` 우회 흔적.
                               "budget-exhausted", "preflight-forced",
                               "partial")

DEFAULT_COND_TIMEOUT_S = 300.0
DEFAULT_MAX_TURNS = 8
DEFAULT_MAX_WALL_S = 10800
DEFAULT_STAGNATION_N = 3
DEFAULT_INJECT_K = 5

#: D-39. 런타임이 연속 block 을 이 값에서 끊는다. env 가 없으면 런타임 기본값과 같은 8.
RUNTIME_CAP_ENV = "CLAUDE_CODE_STOP_HOOK_BLOCK_CAP"
DEFAULT_RUNTIME_CAP = 8

TAIL_LINES = 20
TAIL_BYTES = 1600
MAX_FINGERPRINTS = 64
CLAIM_GRACE_S = 600.0


class GoalError(Exception):
    """goal.json 을 판독할 수 없다. 루프를 계속 돌리면 안 된다."""


# ── 경로 ────────────────────────────────────────────────────────────────────
def goal_path(root: str) -> str:
    return os.path.join(project.run_dir(root), "goal.json")


def done_path(root: str) -> str:
    return os.path.join(project.run_dir(root), "goal-done.json")


def suspend_path(root: str) -> str:
    return os.path.join(project.run_dir(root), "goal-suspend")


def residue_dir(root: str) -> str:
    return os.path.join(root, ".sdd", "residue")


def partial_path(root: str, goal_id: str) -> str:
    return os.path.join(residue_dir(root), "%s-partial.json" % (goal_id or "g_unknown"))


def evidence_dir(root: str) -> str:
    return os.path.join(project.run_dir(root), "goal")


# ── goal.json (stop.py 단독 소유) ───────────────────────────────────────────
def load(root: str) -> Optional[Dict[str, Any]]:
    """부재는 None. **파싱 실패는 GoalError** — 조용히 None 으로 접으면 루프가 유령이 된다."""
    path = goal_path(root)
    if not os.path.exists(path):
        return None
    try:
        data = io.read_json(path, default=None)
    except (ValueError, OSError) as exc:
        raise GoalError("goal.json 을 읽을 수 없다: %s (%s)" % (path, exc)) from exc
    if data is None:
        return None
    if not isinstance(data, dict):
        raise GoalError("goal.json 이 JSON 객체가 아니다: %s" % path)
    return data


def save(root: str, goal: Dict[str, Any]) -> str:
    return io.write_json(goal_path(root), goal)


def quarantine(root: str) -> Optional[str]:
    """판독 불가한 goal.json 을 옆으로 치운다. 증거는 남기고 루프는 끊는다."""
    path = goal_path(root)
    dest = path + ".malformed"
    try:
        os.replace(path, dest)
    except OSError:
        return None
    return dest


def effective_turns(config: Optional[dict] = None, *,
                    runtime_cap: Optional[int] = None) -> Dict[str, Any]:
    """`effective_max_turns = min(config.max_turns, 런타임 캡)` (D-39)."""
    cfg_max = _int(((config or {}).get("goal") or {}).get("max_turns"), DEFAULT_MAX_TURNS)
    if runtime_cap is None:
        runtime_cap = _int(os.environ.get(RUNTIME_CAP_ENV), DEFAULT_RUNTIME_CAP)
    cap = max(1, int(runtime_cap))
    cfg_max = max(1, cfg_max)
    effective = min(cfg_max, cap)
    return {"config_max": cfg_max, "runtime_cap": cap, "effective": effective,
            "mismatch": cfg_max != cap,
            "source": "config" if effective == cfg_max else "runtime-cap"}


def new_goal(feature: str, conditions: Sequence[Dict[str, Any]], *, goal_id: str,
             session_id: str = "", config: Optional[dict] = None,
             runtime_cap: Optional[int] = None) -> Dict[str, Any]:
    """러너가 무장할 때 쓰는 초기 goal.json. 이후 turns/fingerprints 갱신은 stop.py 몫이다."""
    cfg_goal = (config or {}).get("goal") or {}
    turns = effective_turns(config, runtime_cap=runtime_cap)
    return {"schema": SCHEMA, "goal_id": goal_id, "session_id": session_id, "feature": feature,
            "armed": True, "created_at": io.now_iso(), "started_at": io.now_iso(),
            "conditions": [dict(c) for c in conditions],
            "ceiling": {"max_turns": turns["config_max"],
                        "max_wall_s": _int(cfg_goal.get("max_wall_s"), DEFAULT_MAX_WALL_S)},
            "runtime_block_cap": turns["runtime_cap"],
            "effective_max_turns": turns["effective"],
            "ceiling_source": turns["source"],
            "stagnation_n": _int(cfg_goal.get("stagnation_n"), DEFAULT_STAGNATION_N),
            "turns_used": 0, "fingerprints": [], "last_inconclusive": []}


# ── goal-suspend 마커 (D-40 / StopFailure) ──────────────────────────────────
def suspend(root: str, error: str, *, ttl_s: float = 600.0,
            details: Any = None) -> str:
    """StopFailure 가 남기는 복구 신호. 출력이 무시되는 이벤트라 이것이 유일한 수단이다."""
    payload = {"schema": SCHEMA, "error": str(error), "at": io.now_iso(),
               "expires_at": io.iso_after(ttl_s)}
    if details is not None:
        payload["details"] = details if isinstance(details, (dict, list, str)) else str(details)
    return io.write_json(suspend_path(root), payload)


def consume_suspend(root: str) -> Optional[Dict[str, Any]]:
    """S2: 존재하면 소비(unlink)하고 내용을 돌려준다. 만료 여부와 무관하게 소비한다."""
    path = suspend_path(root)
    if not os.path.exists(path):
        return None
    try:
        data = io.read_json(path, default=None)
    except (ValueError, OSError):
        data = None
    try:
        os.unlink(path)
    except OSError:
        return None
    out = data if isinstance(data, dict) else {"error": "unknown"}
    out["expired"] = io.expired(out.get("expires_at"))
    return out


# ── 조건 평가 (S3) ──────────────────────────────────────────────────────────
def resolve_pointer(doc: Any, pointer: str) -> Tuple[bool, Any]:
    """RFC 6901 JSON Pointer. (찾음?, 값). 빈 문자열은 문서 전체다."""
    if pointer in ("", None):
        return True, doc
    text = str(pointer)
    if not text.startswith("/"):
        return False, None
    cur = doc
    for raw in text[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if token not in cur:
                return False, None
            cur = cur[token]
        elif isinstance(cur, list):
            try:
                index = int(token)
            except ValueError:
                return False, None
            if index < 0 or index >= len(cur):
                return False, None
            cur = cur[index]
        else:
            return False, None
    return True, cur


def tail_of(text: str) -> str:
    lines = (text or "").splitlines()[-TAIL_LINES:]
    return io.truncate("\n".join(lines), TAIL_BYTES)


def _default_runner(cmd: str, *, cwd: str, timeout_s: float,
                    env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout_s, env=env)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _result(cid: str, kind: str, status: str, **extra: Any) -> Dict[str, Any]:
    out = {"id": cid, "kind": kind, "status": status, "cmd": "", "exit": None,
           "expect_exit": 0, "evidence": "", "tail": "", "reused": False,
           "reason": "", "duration_s": 0.0}
    out.update(extra)
    return out


def _eval_mechanical(cond: Dict[str, Any], cid: str, *, root: str, tree: str,
                     cfg: dict, runner: Any, fresh: bool) -> Dict[str, Any]:
    cmd = str(cond.get("cmd") or "").strip()
    expect = _int(cond.get("expect_exit"), 0)
    if not cmd:
        return _result(cid, "mechanical", INCONCLUSIVE, expect_exit=expect,
                       reason="조건에 cmd 가 없다")
    timeout_s = float(cond.get("timeout_s") or DEFAULT_COND_TIMEOUT_S)
    rec, why = snapshot.lookup_detail(root, cmd, tree=tree, ttl_s=snapshot.ttl_for(cfg),
                                      fresh=fresh, markers=snapshot.markers_for(cfg))
    if rec is not None:
        code = _int(rec.get("exit"), 1)
        return _result(cid, "mechanical", PASS if code == expect else FAIL, cmd=cmd,
                       exit=code, expect_exit=expect, reused=True,
                       evidence=rec.get("log_path") or rec.get("path") or "",
                       tail=str(rec.get("tail") or ""), reason=snapshot.citation(rec))

    log_path = os.path.join(evidence_dir(root), "%s.log" % _safe(cid))
    started = time.time()
    try:
        code, output = (runner or _default_runner)(cmd, cwd=root, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        return _result(cid, "mechanical", INCONCLUSIVE, cmd=cmd, expect_exit=expect,
                       duration_s=round(time.time() - started, 3),
                       reason="타임아웃 %.0fs 초과 — 무결론 (통과가 아니다)" % timeout_s)
    except TimeoutError:
        return _result(cid, "mechanical", INCONCLUSIVE, cmd=cmd, expect_exit=expect,
                       duration_s=round(time.time() - started, 3),
                       reason="타임아웃 %.0fs 초과 — 무결론 (통과가 아니다)" % timeout_s)
    except (OSError, ValueError) as exc:
        return _result(cid, "mechanical", INCONCLUSIVE, cmd=cmd, expect_exit=expect,
                       duration_s=round(time.time() - started, 3),
                       reason="명령을 실행할 수 없다: %s" % exc)
    duration = time.time() - started
    code = _int(code, 1)
    output = output if isinstance(output, str) else str(output)
    try:
        io.atomic_write(log_path, output)
    except OSError:
        log_path = ""
    tail = tail_of(output)
    recorded, record_why = snapshot.record(root, cmd, code, tree=tree, log_path=log_path,
                                           tail=tail, duration_s=duration,
                                           ttl_s=snapshot.ttl_for(cfg),
                                           markers=snapshot.markers_for(cfg))
    return _result(cid, "mechanical", PASS if code == expect else FAIL, cmd=cmd, exit=code,
                   expect_exit=expect, evidence=log_path, tail=tail,
                   duration_s=round(duration, 3),
                   reason=record_why if recorded is None else "기록: %s" % recorded)


def _eval_state(cond: Dict[str, Any], cid: str, *, root: str) -> Dict[str, Any]:
    rel = str(cond.get("path") or "")
    pointer = cond.get("pointer") or ""
    target = rel if os.path.isabs(rel) else os.path.join(root, rel)
    label = "%s%s" % (rel, pointer)
    if not rel:
        return _result(cid, "state", INCONCLUSIVE, cmd=label, reason="조건에 path 가 없다")
    try:
        doc = io.read_json(target, default=None)
    except (ValueError, OSError) as exc:
        return _result(cid, "state", INCONCLUSIVE, cmd=label, evidence=target,
                       reason="파싱 실패: %s" % exc)
    if doc is None:
        return _result(cid, "state", INCONCLUSIVE, cmd=label, evidence=target,
                       reason="파일이 없다")
    found, value = resolve_pointer(doc, pointer)
    if not found:
        return _result(cid, "state", INCONCLUSIVE, cmd=label, evidence=target,
                       reason="pointer 가 가리키는 값이 없다: %s" % pointer)
    expected = cond.get("equals")
    ok = value == expected
    return _result(cid, "state", PASS if ok else FAIL, cmd=label, exit=0 if ok else 1,
                   evidence=target, tail="%r (기대 %r)" % (value, expected),
                   reason="일치" if ok else "불일치")


def evaluate(goal: Dict[str, Any], *, root: str, tree: Optional[str] = None,
             config: Optional[dict] = None, runner: Any = None,
             fresh: bool = False) -> List[Dict[str, Any]]:
    """조건별 결과 리스트. 조건이 0건이면 통과가 아니라 INCONCLUSIVE 1건이다."""
    where = os.path.abspath(root)
    cfg = config if config is not None else {}
    key = tree if tree is not None else snapshot.tree_key(where)
    conds = goal.get("conditions")
    if not isinstance(conds, list) or not conds:
        return [_result("(none)", "missing", INCONCLUSIVE,
                        reason="goal 에 조건이 없다 — 완료를 증명할 수 없다")]
    results: List[Dict[str, Any]] = []
    for index, cond in enumerate(conds):
        if not isinstance(cond, dict):
            results.append(_result("c%d" % (index + 1), "malformed", INCONCLUSIVE,
                                   reason="조건이 JSON 객체가 아니다"))
            continue
        cid = str(cond.get("id") or "c%d" % (index + 1))
        kind = str(cond.get("kind") or "mechanical")
        try:
            if kind == "mechanical":
                results.append(_eval_mechanical(cond, cid, root=where, tree=key, cfg=cfg,
                                                runner=runner, fresh=fresh))
            elif kind == "state":
                results.append(_eval_state(cond, cid, root=where))
            else:
                results.append(_result(cid, kind, INCONCLUSIVE,
                                       reason="알 수 없는 조건 kind: %s" % kind))
        except Exception as exc:  # noqa: BLE001 — 평가 예외는 통과가 아니라 무결론이다
            results.append(_result(cid, kind, INCONCLUSIVE, reason="평가 예외: %s" % exc))
    return results


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(name))[:60] or "cond"


# ── S4 fingerprint / S5-c 정체 ──────────────────────────────────────────────
def fingerprint(results: Sequence[Dict[str, Any]], tree_key: str) -> str:
    """sha256( join(sorted("<id>:<exit>")) + "|" + tree_key ). exit 부재는 `?` 다."""
    parts = sorted("%s:%s" % (r.get("id"), "?" if r.get("exit") is None else r.get("exit"))
                   for r in results or ())
    raw = "\n".join(parts) + "|" + str(tree_key or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def stagnant(fingerprints: Sequence[str], n: int) -> bool:
    window = int(n or 0)
    if window < 2:
        return False
    tail = list(fingerprints or [])[-window:]
    return len(tail) >= window and len(set(tail)) == 1


# ── residue (§11.3) ─────────────────────────────────────────────────────────
def condition_record(result: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": result.get("id"), "cmd": result.get("cmd") or "",
            "status": result.get("status"), "last_exit": result.get("exit"),
            "expect_exit": result.get("expect_exit"),
            "evidence": result.get("evidence") or "", "tail": result.get("tail") or "",
            "reason": result.get("reason") or ""}


def issue(summary: str, action: str, *, severity: str = "blocking", source: str = "goal",
          file: Optional[str] = None, line: Optional[int] = None) -> Dict[str, Any]:
    """residue `remaining_issues[]` 1건. `optional` 은 자동 수정 라우팅되지 않는다(§11.4)."""
    return {"severity": severity, "file": file, "line": line, "summary": summary,
            "suggested_action": action, "source": source}


def issues_from_results(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in results or ():
        if r.get("status") == PASS:
            continue
        out.append(issue("조건 %s %s: %s (exit=%s)"
                         % (r.get("id"), r.get("status"), r.get("cmd") or r.get("reason"),
                            r.get("exit")),
                         "이 명령을 그대로 재실행해 exit=%s 를 만든다" % r.get("expect_exit"),
                         source="goal", file=r.get("evidence") or None))
    return out


def issues_from_state(st: Optional[Dict[str, Any]], limit: int = 5) -> List[Dict[str, Any]]:
    """미완 태스크를 잔여 이슈로 옮긴다. state.pending 순서를 그대로 쓴다."""
    if not isinstance(st, dict):
        return []
    out: List[Dict[str, Any]] = []
    for task in state.pending(st)[:max(0, int(limit))]:
        out.append(issue("%s 미완 (%s): %s" % (task.get("tid"), task.get("status"),
                                               task.get("title") or ""),
                         "%s 를 이어서 실행한다" % task.get("tid"), source="integrator"))
    return out


def write_residue(root: str, feature: str, goal_id: str, exit_kind: str, *,
                  conditions: Iterable[Dict[str, Any]] = (),
                  remaining: Iterable[Dict[str, Any]] = (),
                  next_actions: Iterable[str] = (),
                  iterations_used: int = 0, ceiling_applied: int = 0,
                  ceiling_source: str = "config", path: Optional[str] = None) -> str:
    """§11.3 typed residue. 파일 포맷은 `lib/schedule.write_residue` 와 동일하다."""
    if exit_kind not in EXIT_KINDS:
        io.log("goal: 알 수 없는 exit_kind %r — 그대로 기록한다" % exit_kind, root)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    # `path` 가 명시되면 그대로 쓴다 (partial 은 **고정 경로**를 덮어쓰는 것이 계약이다).
    # 자동 생성 경로는 초 단위라 한 초 안의 두 건이 서로를 덮어쓴다 — 선점해서 막는다.
    target = path or io.claim_path(
        os.path.join(residue_dir(root), "%s-%s.json" % (goal_id or "g_unknown", stamp)))
    io.write_json(target, {"schema": SCHEMA, "goal_id": goal_id, "feature": feature,
                           "exit_kind": exit_kind,
                           "iterations_used": int(iterations_used),
                           "ceiling_applied": int(ceiling_applied),
                           "ceiling_source": ceiling_source,
                           "conditions": list(conditions),
                           "remaining_issues": list(remaining),
                           "next_actions": list(next_actions),
                           "created_at": io.now_iso(),
                           "consumed_at": None, "consumed_by": None})
    return target


def write_partial(root: str, feature: str, goal_id: str, **kwargs: Any) -> str:
    """★ 평가 **이전에** 부른다. 훅이 kill 돼도 `partial` 이 남아 unknown-exit 를 면한다."""
    kwargs.pop("exit_kind", None)
    return write_residue(root, feature, goal_id, "partial",
                         path=partial_path(root, goal_id), **kwargs)


def clear_partial(root: str, goal_id: str) -> bool:
    try:
        os.unlink(partial_path(root, goal_id))
    except OSError:
        return False
    return True


def _residue_files(root: str) -> List[str]:
    base = residue_dir(root)
    try:
        names = os.listdir(base)
    except OSError:
        return []
    return [os.path.join(base, n) for n in names if n.endswith(".json")]


def _sort_key(entry: Dict[str, Any]) -> Tuple[float, str]:
    stamp = io.parse_iso(entry.get("created_at")) or 0.0
    return (stamp, str(entry.get("path") or ""))


def pending(root: str, feature: Optional[str] = None, *,
            include_partial: bool = False) -> List[Dict[str, Any]]:
    """`consumed_at == null` 인 residue 를 **최신순**으로. 읽기만 하고 클레임하지 않는다.

    `partial` 은 기본적으로 제외한다 — 평가 중인 write-ahead 흔적이라 작업 큐가 아니다.
    남아 있는 `partial` 을 세고 싶으면 `include_partial=True` 로 부른다(훅이 kill 된 증거다).
    """
    out: List[Dict[str, Any]] = []
    for path in _residue_files(root):
        try:
            data = io.read_json(path, default=None)
        except (ValueError, OSError):
            continue
        if not isinstance(data, dict) or data.get("consumed_at") is not None:
            continue
        if not include_partial and data.get("exit_kind") == "partial":
            continue
        if feature and data.get("feature") and data.get("feature") != feature:
            continue
        data["path"] = path
        out.append(data)
    return sorted(out, key=_sort_key, reverse=True)


def _open_claim(lock: str) -> Optional[int]:
    """`O_EXCL` 클레임. 크래시로 남은 사이드카는 유예(CLAIM_GRACE_S) 후 한 번 넘겨받는다."""
    for attempt in (0, 1):
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if attempt:
                return None
            try:
                age = time.time() - os.path.getmtime(lock)
            except OSError:
                return None
            if age < CLAIM_GRACE_S:
                return None
            try:
                os.unlink(lock)
            except OSError:
                return None
        except OSError:
            return None
    return None


def claim_residue(root: str, by: str, *, feature: Optional[str] = None,
                  now: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """`O_EXCL` 사이드카로 클레임하고 `consumed_at`/`consumed_by` 를 **필드로 기록**한다."""
    for entry in pending(root, feature):
        path = str(entry.get("path"))
        fd = _open_claim(path + ".claim")
        if fd is None:
            continue
        lock = path + ".claim"
        try:
            os.write(fd, (by or "?").encode("utf-8"))
        finally:
            os.close(fd)
        try:
            fresh = io.read_json(path, default=None)
            if not isinstance(fresh, dict) or fresh.get("consumed_at") is not None:
                continue
            fresh["consumed_at"] = now or io.now_iso()
            fresh["consumed_by"] = by
            io.write_json(path, fresh)
            fresh["path"] = path
            return fresh
        except (ValueError, OSError) as exc:
            io.log("goal: residue 클레임 실패 %s (%s)" % (path, exc), root)
            continue
        finally:
            try:
                os.unlink(lock)
            except OSError:
                pass
    return None


def inject_queue(root: str, k: int = DEFAULT_INJECT_K, *, by: str = "runner",
                 feature: Optional[str] = None,
                 config: Optional[dict] = None) -> Dict[str, Any]:
    """§11.4: 클레임 → `blocking` 우선 정렬 → 상위 k 건만 작업 큐로. `optional` 은 제외."""
    limit = _int(((config or {}).get("residue") or {}).get("inject_k"), int(k))
    items: List[Dict[str, Any]] = []
    sources: List[str] = []
    notes: List[str] = []
    stagnation = False
    while len(items) < max(0, limit):
        claimed = claim_residue(root, by, feature=feature)
        if claimed is None:
            break
        sources.append(str(claimed.get("path")))
        if claimed.get("exit_kind") == "stagnation":
            stagnation = True
            notes.append("직전 종료가 stagnation 이다 — **같은 접근을 재시도하지 마라**. "
                         "컨텍스트 격리된 sdd-critic (effort: max) 으로 escalation 한다.")
        blocking = [i for i in (claimed.get("remaining_issues") or [])
                    if isinstance(i, dict) and i.get("severity") != "optional"]
        skipped = len(claimed.get("remaining_issues") or []) - len(blocking)
        if skipped > 0:
            notes.append("optional %d 건은 자동 라우팅하지 않는다" % skipped)
        for item in blocking:
            if len(items) >= limit:
                break
            entry = dict(item)
            entry["residue"] = claimed.get("path")
            entry["exit_kind"] = claimed.get("exit_kind")
            items.append(entry)
        for action in (claimed.get("next_actions") or []):
            notes.append(str(action))
    return {"items": items, "sources": sources, "stagnation": stagnation, "notes": notes,
            "remaining": len(pending(root, feature))}


def exit_summary(root: str) -> Dict[str, Any]:
    """D-42 표시 규칙. **residue 없이 끝난 종료는 `unknown-exit`** 다 — 런타임 캡에 걸려
    강제 종료되면 우리 코드가 한 줄도 돌지 않으므로 그 사실을 이름으로 남긴다.
    `/sdd:status` 와 statusline 은 이 함수를 쓰고 goal.json 을 직접 파싱하지 않는다.
    """
    partials = [r for r in pending(root, include_partial=True)
                if r.get("exit_kind") == "partial"]
    out: Dict[str, Any] = {"state": "none", "exit_kind": None, "goal_id": None,
                           "turns_used": 0, "effective_max_turns": 0,
                           "residue": len(pending(root)), "partial": len(partials)}
    try:
        g = load(root)
    except GoalError as exc:
        out["state"] = "malformed"
        out["reason"] = str(exc)
        return out
    if g is None:
        return out
    out.update({"goal_id": g.get("goal_id"),
                "turns_used": _int(g.get("turns_used"), 0),
                "effective_max_turns": _int(g.get("effective_max_turns"), 0),
                "exit_kind": g.get("exit_kind")})
    if g.get("armed"):
        out["state"] = "interrupted" if partials else "active"
    elif g.get("exit_kind"):
        out["state"] = str(g.get("exit_kind"))
    else:
        out["state"] = "unknown-exit"
    return out


def summarize(results: Sequence[Dict[str, Any]]) -> str:
    return " ".join("%s=%s" % (r.get("id"), r.get("status")) for r in results or ())


def as_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
