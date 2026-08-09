"""`sdd build` 다중 세션 pre-flight — **러너가** 강제한다 (SAFETY).

이 검사가 커맨드 산문에 있던 동안에는 강제력이 0 이었다(build.md 가 스스로 "러너는 phase 를
검사하지 않는다" 고 적어 두었다). 산문은 모델이 읽고 넘길 수 있지만 `boot()` 는 넘길 수 없다.

검사 4건, **전부 모아서** 한 번에 보고한다(하나씩 실패시키며 왕복시키지 않는다).

| id | 판정 | 실패 시 |
|---|---|---|
| `worktree-dirty` | 메인 체크아웃 추적 파일 수정 0 | **중단** — 되돌림이 revert 뿐이라(D-33) 수정분이 있으면 시작하지 않는다 |
| `fetch` | 원격 갱신 (짧은 타임아웃) | **강등** — 네트워크 실패로 빌드를 막지 않는다 |
| `behind` | 통합 브랜치가 upstream 보다 뒤지지 않음 | **중단** — 남의 커밋 위가 아닌 곳에서 머지하면 통합 결과가 거짓말이 된다 |
| `foreign-lease` | 다른 run_id 의 활성 리스 0 | **중단** — 다른 세션이 같은 트리를 쓰고 있다. 보수적으로 멈춘다 |

`--force` 는 **중단을 강등으로 낮출 뿐** 검사를 끄지 않는다. 우회 사실은 degradations 와
typed residue 양쪽에 남는다 — 우회했다는 사실 자체가 은폐되면 안 된다 (D-04/D-16).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from lib import gitq, io, leases, project

SCHEMA = 2

DEFAULT_FETCH_TIMEOUT_S = 15.0

#: `--force` 우회 흔적의 typed residue / degradation 이름.
FORCED_KIND = "preflight-forced"

BLOCK, DEGRADE, OK, SKIP = "block", "degrade", "ok", "skip"

#: 기존 메시지를 보존한다 — build.md 와 테스트가 "clean" 이라는 단어로 이 상태를 가리킨다.
DIRTY_MESSAGE = ("메인 체크아웃 워킹트리가 clean 하지 않다. 되돌림이 revert 뿐이므로"
                 " (D-33) 추적 파일 수정분이 있으면 시작하지 않는다."
                 " 커밋하거나 stash 한 뒤 다시 실행하라.")


def _cfg(config: Optional[dict]) -> Dict[str, Any]:
    node = ((config or {}).get("preflight") or {})
    try:
        timeout = float(node.get("fetch_timeout_s") or DEFAULT_FETCH_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = DEFAULT_FETCH_TIMEOUT_S
    return {"fetch": bool(node.get("fetch", True)), "fetch_timeout_s": max(1.0, timeout)}


def _check(ident: str, level: str, message: str, **detail: Any) -> Dict[str, Any]:
    return {"id": ident, "level": level, "ok": level in (OK, SKIP), "message": message,
            "detail": detail}


# ── 개별 검사 ───────────────────────────────────────────────────────────────
def check_worktree(root: str) -> Dict[str, Any]:
    """추적 파일 수정 0. **판정 불가도 중단**이다 (fail-closed)."""
    try:
        clean = gitq.is_clean(root)
    except gitq.GitError as exc:
        return _check("worktree-dirty", BLOCK,
                      "워킹트리 상태를 확인할 수 없다 (clean 여부 불명): %s" % exc)
    if clean:
        return _check("worktree-dirty", OK, "워킹트리가 clean 하다")
    dirty = gitq.run(["status", "--porcelain", "-uno"], root)
    return _check("worktree-dirty", BLOCK, DIRTY_MESSAGE, paths=dirty.lines()[:20])


def remotes(root: str) -> List[str]:
    res = gitq.run(["remote"], root)
    return res.lines() if res.ok else []


def upstream_ref(root: str) -> Optional[str]:
    """현재 브랜치의 `@{upstream}` 전체 이름. 없으면 None (detached HEAD 포함)."""
    res = gitq.run(["rev-parse", "--symbolic-full-name", "--verify", "--quiet", "@{upstream}"],
                   root)
    return res.stdout.strip() or None


def _remote_of(ref: Optional[str], known: List[str]) -> Optional[str]:
    if ref and ref.startswith("refs/remotes/"):
        name = ref[len("refs/remotes/"):].split("/", 1)[0]
        if name in known:
            return name
    if "origin" in known:
        return "origin"
    return known[0] if known else None


def check_fetch(root: str, *, config: Optional[dict] = None,
                enabled: Optional[bool] = None) -> Dict[str, Any]:
    """원격을 갱신한다. 실패·타임아웃은 **강등**이지 중단이 아니다."""
    settings = _cfg(config)
    if enabled is not None:
        settings["fetch"] = bool(enabled)
    known = remotes(root)
    if not known:
        return _check("fetch", SKIP, "원격이 없다 — fetch 할 것이 없다")
    if not settings["fetch"]:
        return _check("fetch", DEGRADE,
                      "원격을 갱신하지 않았다 (config.preflight.fetch=false 또는 읽기 전용"
                      " 미리보기) — behind 판정이 오래된 원격 참조 기준이다", remotes=known)
    name = _remote_of(upstream_ref(root), known)
    res = gitq.run(["fetch", "--quiet", "--no-tags", str(name)], root,
                   timeout_s=settings["fetch_timeout_s"])
    if res.ok:
        return _check("fetch", OK, "원격 %s 를 갱신했다" % name, remote=name)
    return _check("fetch", DEGRADE,
                  "git fetch %s 실패 (%.0fs 제한, exit %s) — behind 판정이 오래된 원격 참조"
                  " 기준이다: %s" % (name, settings["fetch_timeout_s"], res.exit,
                                     res.stderr.strip()[:200]),
                  remote=name, exit=res.exit)


def check_behind(root: str) -> Dict[str, Any]:
    """통합 브랜치가 upstream 보다 뒤졌는가. 판정 불가는 강등, 뒤졌으면 중단."""
    known = remotes(root)
    branch = gitq.current_branch(root) or "(detached HEAD)"
    if not known:
        return _check("behind", SKIP, "원격이 없다 — behind 를 판정할 대상이 없다")
    ref = upstream_ref(root)
    if not ref:
        return _check("behind", DEGRADE,
                      "브랜치 %s 에 upstream 이 없다 — 원격보다 뒤졌는지 판정할 수 없다"
                      " (`git branch --set-upstream-to`)" % branch, branch=branch)
    res = gitq.run(["rev-list", "--left-right", "--count", "HEAD...@{upstream}"], root)
    fields = res.stdout.split()
    if not res.ok or len(fields) != 2:
        return _check("behind", DEGRADE,
                      "ahead/behind 를 셀 수 없다 (exit %s): %s"
                      % (res.exit, res.stderr.strip()[:200]), branch=branch, upstream=ref)
    try:
        ahead, behind = int(fields[0]), int(fields[1])
    except ValueError:
        return _check("behind", DEGRADE, "rev-list 출력을 해석할 수 없다: %r" % res.stdout.strip(),
                      branch=branch, upstream=ref)
    if behind <= 0:
        return _check("behind", OK, "%s 는 %s 보다 뒤지지 않았다 (ahead %d)" % (branch, ref, ahead),
                      branch=branch, upstream=ref, ahead=ahead, behind=0)
    return _check("behind", BLOCK,
                  "통합 브랜치 %s 가 %s 보다 %d 커밋 뒤졌다 — 오래된 베이스 위에서 머지하면"
                  " 통합 결과가 거짓말이 된다. `git pull --rebase` 또는 `git merge %s` 로"
                  " 먼저 따라잡은 뒤 다시 실행하라."
                  % (branch, ref, behind, ref),
                  branch=branch, upstream=ref, ahead=ahead, behind=behind)


def _same_run_other_process(root: str, run_id: Optional[str]) -> List[Dict[str, Any]]:
    """`run_id` 는 같은데 **보유 프로세스가 나와 다른** 활성 리스.

    `SDD_RUN_ID` 를 손으로 고정한 두 러너(같은 스크립트를 두 번 실행)는 run_id 비교만으로는
    서로를 외래로 보지 못한다 — 서로의 `running` 태스크를 뺏는다. 소유의 진짜 근거는
    run_id 가 아니라 **보유 프로세스의 생존**이다.

    (리스에 `pid` 가 없으면 판정할 근거가 없으므로 조용히 통과시킨다 —
     `lib/leases.py` 가 `write()` 에 `pid` 를 실어 주면 그때부터 이 검사가 살아난다.)
    """
    if not run_id:
        return []
    mine = os.getpid()
    out: List[Dict[str, Any]] = []
    for item in leases.foreign(root, None):        # 만료되지 않은 리스 전부
        if item.get("malformed") or str(item.get("run_id") or "") != str(run_id):
            continue
        try:
            data = leases.load(str(item.get("path")))
        except (leases.LeaseError, OSError):
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or pid <= 0 or pid == mine:
            continue
        if project.pid_alive(pid):
            out.append(dict(item, pid=pid))
    return out


def check_foreign_leases(root: str, run_id: Optional[str]) -> Dict[str, Any]:
    """다른 run_id 의 **활성** 리스. 있으면 다른 세션이 같은 트리를 쓰고 있다는 뜻이다."""
    try:
        found = leases.foreign(root, run_id)
        twins = _same_run_other_process(root, run_id)
    except leases.LeaseError as exc:
        return _check("foreign-lease", BLOCK, "리스 디렉토리를 스캔할 수 없다: %s" % exc)
    if twins:
        names = ["%s(pid=%s)" % (t.get("tid") or t.get("name"), t.get("pid")) for t in twins[:10]]
        return _check("foreign-lease", BLOCK,
                      "같은 run_id(%s)를 쓰는 **다른 살아 있는 러너**의 리스 %d건이 있다 (%s)."
                      " run_id 가 같다는 이유로 서로의 태스크를 회수하면 살아 있는 자식의"
                      " 작업이 통째로 사라진다 — 보수적으로 시작하지 않는다."
                      " 한쪽을 끝내거나 `SDD_RUN_ID` 를 다르게 주고 다시 실행하라."
                      % (run_id, len(twins), ", ".join(names)),
                      leases=twins[:10])
    if not found:
        return _check("foreign-lease", OK, "외래 리스가 없다")
    names = ["%s(run=%s)" % (item.get("tid") or item.get("name"), item.get("run_id") or "?")
             for item in found[:10]]
    return _check("foreign-lease", BLOCK,
                  "다른 런의 활성 리스 %d건이 남아 있다 (%s). 다른 세션이 같은 트리를 쓰고"
                  " 있거나 이전 런이 정리되지 않았다 — 보수적으로 시작하지 않는다."
                  " `sdd abort` 로 정리한 뒤 다시 실행하라."
                  % (len(found), ", ".join(names)),
                  leases=found[:10])


# ── 조립 ────────────────────────────────────────────────────────────────────
def run(root: str, *, config: Optional[dict] = None, run_id: Optional[str] = None,
        force: bool = False, fetch: Optional[bool] = None) -> Dict[str, Any]:
    """검사 4건을 전부 돌리고 결과를 모아 돌려준다. **여기서 예외를 던지지 않는다.**

    반환: `{ok, forced, checks[], blocking[], degradations[]}`.
    `ok:false` 면 호출자가 중단한다. `force=True` 면 `ok` 는 언제나 True 이고 중단 사유는
    전부 `degradations[]` 로 내려온다 — 사라지지 않는다.
    """
    where = os.path.abspath(root)
    checks = [check_worktree(where),
              check_fetch(where, config=config, enabled=fetch),
              check_behind(where),
              check_foreign_leases(where, run_id)]
    blocking = [c for c in checks if c["level"] == BLOCK]
    degradations = [{"kind": "preflight:%s" % c["id"], "message": c["message"],
                     "at": io.now_iso(), "detail": c["detail"]}
                    for c in checks if c["level"] == DEGRADE]
    if force and blocking:
        degradations += [{"kind": FORCED_KIND,
                          "message": "--force 로 pre-flight 중단 사유를 우회했다 [%s]: %s"
                                     % (c["id"], c["message"]),
                          "at": io.now_iso(), "detail": c["detail"]}
                         for c in blocking]
    return {"schema": SCHEMA, "ok": not blocking or bool(force), "forced": bool(force and blocking),
            "checks": checks, "blocking": blocking, "degradations": degradations}


def summary(result: Dict[str, Any]) -> str:
    """중단 사유를 한 번에 보여주는 문자열. 하나씩 실패시키지 않는다."""
    lines = ["pre-flight 중단 — %d건을 먼저 처리하라 (우회하려면 `--force`)"
             % len(result.get("blocking") or [])]
    for check in result.get("blocking") or []:
        lines.append("  - [%s] %s" % (check["id"], check["message"]))
    for record in result.get("degradations") or []:
        if record.get("kind") != FORCED_KIND:
            lines.append("  · (강등) %s" % record["message"])
    return "\n".join(lines)
