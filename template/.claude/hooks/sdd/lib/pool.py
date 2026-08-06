"""워크트리 풀 (D-29). 슬롯은 태스크 생애 동안 고정되고, 브랜치는 한 슬롯에만 매인다.

`git worktree` 를 러너가 직접 소유한다 — 런타임의 `isolation:'worktree'` 는 경로·베이스를
스스로 정하고 재사용 개념이 없어(F-05) 제어 평면으로 쓸 수 없다.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from lib import gitq, io, leases, project

LOCK_FILES = ("uv.lock", "poetry.lock", "Pipfile.lock", "package-lock.json",
              "pnpm-lock.yaml", "yarn.lock", "requirements.txt", "pyproject.toml")
MANDATORY_PRESERVE = (".venv", ".env")
SLOT_BRANCH_PREFIX = "sdd/pool-"


class PoolError(Exception):
    """풀 조작 실패. 러너는 이것을 삼키지 않는다."""


class BranchBusy(PoolError):
    """목표 브랜치가 다른 워크트리에 이미 매여 있다 (D-29 하드 에러)."""


class PoolExhausted(PoolError):
    """빈 슬롯이 없다. CEILING 계산과 어긋났다는 뜻이다."""


# ── 경로 / 등록부 ───────────────────────────────────────────────────────────
def _cfg(root: str, config: Optional[dict]) -> dict:
    return config if config is not None else project.load_config(root)


def pool_root(root: str, config: Optional[dict] = None) -> str:
    wt = (_cfg(root, config).get("worktree") or {}).get("root") or project.DEFAULT_WORKTREE_ROOT
    return os.path.join(root, wt)


def slot_path(root: str, index: int, config: Optional[dict] = None) -> str:
    return os.path.realpath(os.path.join(pool_root(root, config), "pool-%d" % index))


def slot_branch(index: int) -> str:
    return "%s%d" % (SLOT_BRANCH_PREFIX, index)


def registry_dir(root: str) -> str:
    return os.path.join(project.run_dir(root), "pool")


def registry_path(root: str, index: int) -> str:
    return os.path.join(registry_dir(root), "%d.json" % index)


def _lock_path(root: str) -> str:
    return os.path.join(registry_dir(root), ".lock")


def _read_registry(root: str) -> List[Dict[str, Any]]:
    directory = registry_dir(root)
    entries: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
        if not name.endswith(".json"):
            continue
        data = io.read_json(os.path.join(directory, name), default=None)
        if isinstance(data, dict) and data.get("slot"):
            entries.append(data)
    entries.sort(key=lambda e: int(e.get("slot") or 0))
    return entries


def _save(root: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    io.write_json(registry_path(root, int(entry["slot"])), entry)
    return entry


def size(root: str) -> int:
    return len(_read_registry(root))


def slot_of(root: str, tid: str) -> Optional[str]:
    for entry in _read_registry(root):
        if entry.get("tid") == tid:
            return entry.get("path")
    return None


# ── 부트스트랩 ──────────────────────────────────────────────────────────────
def lockfile_hash(root: str) -> str:
    """의존성 락파일들의 내용 해시. 슬롯당 1회 부트스트랩의 무효화 키다."""
    digest = hashlib.sha256()
    for name in LOCK_FILES:
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        with open(path, "rb") as handle:
            digest.update(handle.read())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _bootstrap_env(slot: str) -> Dict[str, str]:
    env = dict(os.environ)
    # 슬롯 로컬 고정. `.venv` 를 공유·심링크하면 `uv run` 의 암묵 재동기화가
    # 태스크 간 의존성을 서로 덮어쓴다.
    env["UV_PROJECT_ENVIRONMENT"] = os.path.join(slot, ".venv")
    env.setdefault("UV_CACHE_DIR", os.path.expanduser("~/.cache/uv"))  # 캐시는 공유가 이득
    env.pop("VIRTUAL_ENV", None)
    return env


def bootstrap(root: str, slot: str, config: Optional[dict] = None) -> Dict[str, Any]:
    """`config.bootstrap.command` 를 슬롯에서 1회 실행한다. 도구 부재는 강등이지 crash 가 아니다."""
    cfg = _cfg(root, config)
    boot = cfg.get("bootstrap") or {}
    command = str(boot.get("command") or "").strip()
    if not command:
        return {"ok": True, "skipped": "bootstrap.command 가 비어 있다"}
    try:
        proc = subprocess.run(shlex.split(command), cwd=slot, env=_bootstrap_env(slot),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,
                              timeout=float(boot.get("timeout_s") or 900))
    except FileNotFoundError:
        io.log("bootstrap 도구 부재 (강등): %s" % command, root)
        return {"ok": False, "degraded": "bootstrap 도구 없음: %s" % command.split()[0]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "degraded": "bootstrap 타임아웃: %s" % command}
    tail = (proc.stdout or b"").decode("utf-8", "replace")[-2000:]
    if proc.returncode != 0:
        return {"ok": False, "degraded": "bootstrap exit %d" % proc.returncode, "tail": tail}
    return {"ok": True, "cmd": command}


def copy_secrets(root: str, slot: str, config: Optional[dict] = None) -> List[str]:
    """PROJECT → 슬롯 시크릿 복사. 원본 권한을 보존한다(copy2). 없으면 skip."""
    cfg = _cfg(root, config)
    copied: List[str] = []
    for name in (cfg.get("worktree") or {}).get("copy_files") or []:
        src = os.path.join(root, name)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(slot, name)
        os.makedirs(os.path.dirname(dst) or slot, exist_ok=True)
        shutil.copy2(src, dst)
        os.chmod(dst, os.stat(src).st_mode & 0o7777)
        copied.append(name)
    return copied


def _preserved(root: str, config: Optional[dict] = None) -> List[str]:
    preserve = list((_cfg(root, config).get("worktree") or {}).get("preserve") or [])
    for name in MANDATORY_PRESERVE:
        if name not in preserve:
            preserve.append(name)
    return preserve


def _clean(root: str, slot: str, config: Optional[dict] = None) -> gitq.GitResult:
    cfg = _cfg(root, config)
    args = ["clean", "-xdf"]
    for name in _preserved(root, cfg):
        args += ["-e", name]
    return gitq.run(args, slot)


def _is_slot(root: str, slot: str, config: Optional[dict] = None) -> bool:
    """`slot` 이 정말 러너가 소유한 풀 슬롯인가. 하드 리셋 전에 반드시 확인한다."""
    base = os.path.realpath(pool_root(root, config))
    target = os.path.realpath(slot)
    return target != os.path.realpath(root) and target.startswith(base + os.sep)


def reset_slot(root: str, slot: str, ref: str = "HEAD",
               config: Optional[dict] = None) -> gitq.GitResult:
    """슬롯을 `ref` 상태로 되돌린다 — **추적 파일 수정분까지** 지운다.

    ★ D-33 이 금지하는 `reset --hard` 는 **메인 체크아웃**의 것이다. 거기서는 사용자의
      미커밋 작업을 정의상 폐기하기 때문이다(F-16). 풀 슬롯은 러너가 만들고 러너만 쓰는
      일회용 체크아웃이고, 여기서 하드 리셋을 **안 하면** 앞 태스크의 미커밋 편집이
      슬롯에 남아 다음 태스크의 `git add -A` 커밋으로 랜딩한다 — 실패한 미검증 작업이
      남의 TID 로 통합 브랜치에 들어간다(실측: T001 의 편집이 T002 커밋으로 랜딩).
      그래서 슬롯 한정 하드 리셋은 금지가 아니라 **의무**다.
    """
    cfg = _cfg(root, config)
    if not _is_slot(root, slot, cfg):
        raise PoolError("풀 슬롯이 아닌 경로에 하드 리셋을 시도했다 (D-33): %s" % slot)
    res = gitq.run(["reset", "--hard", ref], slot)
    if not res.ok:
        io.log("슬롯 리셋 실패 %s: %s" % (slot, res.stderr.strip()[:200]), root)
    return res


def dirty_paths(root: str, slot: str, config: Optional[dict] = None) -> List[str]:
    """정리 후에도 남은 더러움. 보존 대상(`.venv`/`.env` 등)은 더러움이 아니다."""
    cfg = _cfg(root, config)
    keep = set(_preserved(root, cfg))
    res = gitq.run(["status", "--porcelain", "-uall", "-z"], slot)
    if not res.ok:
        return ["status 실패: %s" % res.stderr.strip()[:200]]
    out: List[str] = []
    for entry in res.nul_fields():
        # rename 의 원본 경로 필드에는 `XY ` 접두가 없다 — 그때는 통째로 경로다.
        path = entry[3:] if len(entry) > 3 and entry[2:3] == " " else entry
        if not path:
            continue
        head = path.split("/", 1)[0]
        if head in keep or path in keep:
            continue
        out.append(path)
    return out


# ── stale tid 회수 (크래시 잔재) ────────────────────────────────────────────
def live_tids(root: str) -> List[str]:
    """지금 누가 실제로 슬롯을 쥐고 있는가. 소유의 증거는 두 가지뿐이다.

    1. 어떤 feature 의 `state.json` 에 **미종결**로 남아 있는 태스크
    2. 만료되지 않은 리스

    둘 다 없는데 등록부가 점유를 주장하면 그것은 크래시 잔재다 — 아무도 지우지 않으면
    다음 계획의 새 TID 가 전부 `PoolExhausted` 로 죽는다.
    """
    from lib import state  # 지연 import: pool 은 state 의 하위 레이어다

    live: List[str] = []
    features = os.path.join(root, ".sdd", "features")
    for name in sorted(os.listdir(features)) if os.path.isdir(features) else []:
        st = state.load_or_none(root, name)
        if not isinstance(st, dict):
            continue
        for task in state.tasks(st):
            tid = str(task.get("tid") or "")
            if tid and task.get("status") not in state.TERMINAL_STATES:
                live.append(tid)
    try:
        for item in leases.foreign(root, None):     # 만료되지 않은 리스 전부
            tid = str(item.get("tid") or "")
            if tid:
                live.append(tid)
    except Exception as exc:  # 리스 스캔 실패로 남의 슬롯을 잘못 비우지 않는다 (fail-closed)
        raise PoolError("리스를 스캔할 수 없어 stale 슬롯을 판정하지 못한다: %s" % exc)
    return sorted(set(live))


def _reclaim_stale(root: str, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """등록부에서 아무도 소유하지 않는 tid 를 비운다. 반환은 비운 목록(보고용)."""
    holders = [e for e in entries if e.get("tid")]
    if not holders:
        return []
    try:
        live = set(live_tids(root))
    except PoolError:
        return []                       # 판정 불가면 건드리지 않는다
    cleared: List[Dict[str, Any]] = []
    for entry in holders:
        if str(entry.get("tid")) in live:
            continue
        cleared.append({"slot": entry.get("slot"), "tid": entry.get("tid"),
                        "path": entry.get("path")})
        entry["tid"] = None
        entry["branch_held"] = None
        entry["freed_at"] = io.now_iso()
        entry["reclaimed_stale_at"] = io.now_iso()
        _save(root, entry)
    return cleared


# ── ensure / claim / free / gc ──────────────────────────────────────────────
def ensure(root: str, k: int, integration_sha: Optional[str] = None, *,
           config: Optional[dict] = None) -> Dict[str, Any]:
    """슬롯 1..k 를 존재시킨다. 이미 있으면 재부트스트랩하지 않는다."""
    cfg = _cfg(root, config)
    base = integration_sha or gitq.head(root)
    os.makedirs(registry_dir(root), exist_ok=True)
    os.makedirs(pool_root(root, cfg), exist_ok=True)
    created: List[int] = []
    degradations: List[str] = []
    reclaimed: List[Dict[str, Any]] = []
    with io.with_flock(_lock_path(root), timeout_s=120.0):
        reclaimed = _reclaim_stale(root, _read_registry(root))
        current = {int(e["slot"]): e for e in _read_registry(root)}
        for index in range(1, int(k) + 1):
            slot = slot_path(root, index, cfg)
            entry = current.get(index)
            if not os.path.isdir(os.path.join(slot, ".git")) and not os.path.isfile(
                    os.path.join(slot, ".git")):
                res = gitq.run(["worktree", "add", "-f", "-B", slot_branch(index), slot, base],
                               root)
                if not res.ok:
                    raise PoolError("워크트리 생성 실패 pool-%d: %s"
                                    % (index, res.stderr.strip()[:300]))
                created.append(index)
                entry = None
            if entry is None:
                entry = {"schema": 2, "slot": index, "path": slot,
                         "branch": slot_branch(index), "tid": None,
                         "bootstrap_hash": "", "bootstrap_at": None,
                         "detach_failed": False, "created_at": io.now_iso(),
                         "last_claim_at": None}
            entry["path"] = slot
            copy_secrets(root, slot, cfg)
            want = lockfile_hash(root)
            if entry.get("bootstrap_hash") != want:
                result = bootstrap(root, slot, cfg)
                if result.get("ok"):
                    entry["bootstrap_hash"] = want
                    entry["bootstrap_at"] = io.now_iso()
                else:
                    degradations.append("pool-%d: %s" % (index, result.get("degraded")))
            _save(root, entry)
    for item in reclaimed:
        degradations.append("pool-%s: 앞선 런의 잔재 tid %s 를 등록부에서 비웠다"
                            % (item.get("slot"), item.get("tid")))
    return {"slots": [slot_path(root, i, cfg) for i in range(1, int(k) + 1)],
            "created": created, "degradations": degradations,
            "reclaimed_slots": reclaimed}


def claim(root: str, task: Dict[str, Any], base_sha: str, *,
          config: Optional[dict] = None, feature: Optional[str] = None) -> str:
    """태스크에 슬롯을 배정하고 태스크 브랜치를 체크아웃한다. 반환은 슬롯 절대경로."""
    cfg = _cfg(root, config)
    tid = str(task.get("tid") or "")
    feat = feature or task.get("feature") or ""
    if not tid or not feat:
        raise PoolError("claim 에 tid 와 feature 가 필요하다")
    branch = str(task.get("task_branch") or "task/%s/%s" % (feat, tid))
    with io.with_flock(_lock_path(root), timeout_s=120.0):
        entries = _read_registry(root)
        if not entries:
            raise PoolError("풀이 비어 있다. ensure() 를 먼저 호출하라")
        # 1. 슬롯 고정: 같은 tid 가 이전에 쓰던 슬롯으로 반드시 되돌아온다 (D-29).
        entry = next((e for e in entries if e.get("tid") == tid), None)
        if entry is None and task.get("slot"):
            want = os.path.realpath(os.path.join(root, str(task["slot"])))
            # ★ 힌트라도 **점유 중인 슬롯은 뺏지 않는다**. tid 검사 없이 채택하면 두 태스크가
            #   같은 워크트리에서 동시에 일하고 서로의 편집을 커밋한다.
            entry = next((e for e in entries
                          if os.path.realpath(e["path"]) == want and not e.get("tid")), None)
        if entry is None:
            entry = next((e for e in entries if not e.get("tid")), None)
        if entry is None:
            held = ", ".join("pool-%s→%s" % (e.get("slot"), e.get("tid")) for e in entries)
            raise PoolExhausted(
                "빈 슬롯이 없다 (슬롯 %d개 전부 점유: %s). 앞선 런의 잔재라면"
                " `sdd build --abort` 로 등록부를 정리하거나 `sdd doctor --repair` 를"
                " 실행하라." % (len(entries), held or "(불명)"))
        slot = entry["path"]
        if not os.path.isdir(slot):
            raise PoolError("슬롯 디렉토리가 사라졌다: %s (sdd doctor --repair)" % slot)

        # 2. 브랜치 참조를 먼저 놓는다. 이걸 빼먹으면 아래 중복 검사가 자기 자신에 걸린다.
        detach = gitq.run(["checkout", "--detach"], slot)
        if not detach.ok:
            io.log("슬롯 detach 실패 %s: %s" % (slot, detach.stderr.strip()[:200]), root)

        # 3. `checkout -B` 는 already-checked-out 가드를 우회한다(F-18). 직접 확인한다.
        holder = gitq.worktree_holder(root, branch)
        if holder and os.path.realpath(holder) != os.path.realpath(slot):
            raise BranchBusy("브랜치 %s 가 이미 %s 에 매여 있다. 슬롯 고정이 깨졌다" % (branch, holder))

        res = gitq.run(["checkout", "-B", branch, base_sha], slot)
        if not res.ok:
            raise PoolError("슬롯 체크아웃 실패 %s: %s" % (slot, res.stderr.strip()[:300]))
        # `checkout -B` 는 추적 파일의 워킹트리 수정분을 **이월한다**. 앞 태스크가 실패로
        # 남긴 편집이 여기서 살아남으면 다음 태스크의 커밋으로 랜딩한다 → 슬롯 한정 하드 리셋.
        reset_slot(root, slot, base_sha, cfg)
        _clean(root, slot, cfg)
        dirt = dirty_paths(root, slot, cfg)
        if dirt:
            raise PoolError("슬롯을 깨끗하게 만들지 못했다 %s: %s (sdd doctor --repair)"
                            % (slot, ", ".join(dirt[:10])))
        copy_secrets(root, slot, cfg)
        want = lockfile_hash(root)
        if entry.get("bootstrap_hash") != want:
            result = bootstrap(root, slot, cfg)
            if result.get("ok"):
                entry["bootstrap_hash"] = want
                entry["bootstrap_at"] = io.now_iso()
            else:
                io.log("pool-%s 부트스트랩 강등: %s" % (entry["slot"], result.get("degraded")), root)
        entry["tid"] = tid
        entry["branch_held"] = branch
        entry["last_claim_at"] = io.now_iso()
        entry["detach_failed"] = not detach.ok
        _save(root, entry)
    return slot


def free(root: str, tid: str, *, config: Optional[dict] = None) -> Optional[str]:
    """슬롯을 놓는다. `checkout --detach` 는 선택이 아니라 필수다 (D-29).

    반납은 **비워서** 한다: 실패한 자식이 남긴 추적 파일 수정분을 여기서 지우지 않으면
    다음 태스크가 그 슬롯을 잡았을 때 그 편집이 남의 커밋으로 통합 브랜치에 들어간다.
    """
    cfg = _cfg(root, config)
    with io.with_flock(_lock_path(root), timeout_s=120.0):
        entry = next((e for e in _read_registry(root) if e.get("tid") == tid), None)
        if entry is None:
            return None
        slot = entry["path"]
        if os.path.isdir(slot) and _is_slot(root, slot, cfg):
            reset_slot(root, slot, "HEAD", cfg)   # 슬롯 한정 하드 리셋 (D-33 은 메인 체크아웃 규칙)
            _clean(root, slot, cfg)
        detach = gitq.run(["checkout", "--detach"], slot) if os.path.isdir(slot) else None
        if detach is not None and not detach.ok:
            io.log("free detach 실패 %s: %s" % (slot, detach.stderr.strip()[:200]), root)
        entry["tid"] = None
        entry["branch_held"] = None
        entry["detach_failed"] = bool(detach is not None and not detach.ok)
        entry["freed_at"] = io.now_iso()
        _save(root, entry)
    return slot


def gc(root: str, *, config: Optional[dict] = None) -> Dict[str, Any]:
    """런 종료 정리. 슬롯 디렉토리 자체는 유지한다(재부트스트랩 회피)."""
    cfg = _cfg(root, config)
    report: Dict[str, Any] = {"pruned": False, "detached": [], "orphans": [],
                              "reclaimed_leases": [], "reclaimed_slots": []}
    with io.with_flock(_lock_path(root), timeout_s=120.0):
        report["reclaimed_slots"] = _reclaim_stale(root, _read_registry(root))
        for entry in _read_registry(root):
            slot = entry.get("path") or ""
            if entry.get("detach_failed") and os.path.isdir(slot):
                if gitq.run(["checkout", "--detach"], slot).ok:
                    entry["detach_failed"] = False
                    report["detached"].append(slot)
                    _save(root, entry)
        report["pruned"] = gitq.worktree_prune(root).ok
        known = {os.path.realpath(e["path"]) for e in _read_registry(root)}
        base = pool_root(root, cfg)
        for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
            path = os.path.realpath(os.path.join(base, name))
            if os.path.isdir(path) and path not in known:
                report["orphans"].append(path)
    try:
        report["reclaimed_leases"] = leases.reclaim_expired(root)
    except Exception as exc:  # 정리 실패가 런 종료를 막으면 안 된다
        io.log("리스 회수 실패: %s" % exc, root)
    return report
