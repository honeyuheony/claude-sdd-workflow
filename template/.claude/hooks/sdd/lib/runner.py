"""러너 서브커맨드 구현 (control plane, D-02).

`.claude/hooks/sdd/sdd` 는 **인자 파싱과 디스패치만** 한다. 실제 조립은 여기 있고,
결정 로직은 그보다 아래 `lib/*` 에 있다. 이 파일은 lib 호출을 엮는 접착층이다.

계약:
- 모든 `cmd_*` 는 `(ctx) -> dict` 다. 반환 dict 가 그대로 JSON 1개로 stdout 에 나간다.
- 강등은 전부 반환 dict 의 `degradations[]` 에 실린다 (D-04). **침묵 강등 금지.**
- `state.json` 을 쓰는 유일한 주체가 이 모듈이다 (D-07). 저장 전에 반드시
  `state.absorb_hook_events()` 로 훅 이벤트를 tail-consume 한다.
- 게이팅 성격의 판정(verify/close)은 fail-closed 다. 예외·부재·파싱 실패는 통과가 아니다.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib import (aggregate, budget, doctor, fanout, gitq, goal, io, leases, plan, pool,
                 preflight, project, prompts, schedule, spawn, state, verify)

SCHEMA = 2

# 저지 차원 기본값. `--dims` 로 덮어쓸 수 있고 개수는 config.review.judges 가 자른다.
DIMENSIONS: Tuple[str, ...] = ("correctness", "completeness", "regression-risk")

# `sdd doctor` / `sdd doctor --update` 는 `lib/doctor.py` 에 있다. 디스패처가
# `getattr(runner, "cmd_<name>")` 로 찾으므로 이름만 여기서 다시 내보낸다.
cmd_doctor = doctor.cmd_doctor
cmd_update = doctor.cmd_update

FIX_SCANS = {"ruff": "uv run ruff check .", "mypy": "uv run mypy src",
             "pytest": "uv run pytest -q"}
FIX_QUEUE_MAX = 50
_DIAG_RE = re.compile(r"(?P<path>[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9]+):(?P<line>\d+)")
_PYTEST_RE = re.compile(r"^(?:FAILED|ERROR)\s+(?P<path>[A-Za-z0-9_./\\-]+\.py)")
_FEATURE_RE = re.compile(r"^\d{3,}-")

WATCH_POLL_S = 1.0
WATCH_TIMEOUT_S = 90.0
WATCH_RUNNING, WATCH_DONE, WATCH_FAILED = 0, 10, 20


class RunnerError(Exception):
    """러너가 사용자에게 보여줄 실패. `sdd` 가 JSON 으로 접어 exit_code 로 나간다."""

    def __init__(self, message: str, exit_code: int = 1, **detail: Any) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.detail = detail


# ── 컨텍스트 ────────────────────────────────────────────────────────────────
class Ctx:
    def __init__(self, root: str, args: Dict[str, Any], rest: Sequence[str],
                 argv: Sequence[str]) -> None:
        self.root = os.path.realpath(root)
        self.args = dict(args)
        self.rest = list(rest)
        self.argv = list(argv)
        self.degradations: List[Dict[str, Any]] = []
        self._feature: Optional[str] = None
        try:
            self.cfg = project.load_config(self.root)
        except Exception as exc:                       # 설정 불가 → 기본값 + 강등 (침묵 금지)
            self.cfg = project.default_config()
            self.degrade("config-unreadable",
                         ".sdd/config.json 을 읽을 수 없어 기본값으로 진행한다: %s" % exc)
        self.run_id = str(self.args.get("run") or os.environ.get("SDD_RUN_ID")
                          or "r%s-%x" % (time.strftime("%Y%m%d-%H%M%S"), os.getpid()))

    # 옵션 접근
    def opt(self, name: str, default: Any = None) -> Any:
        value = self.args.get(name)
        return default if value in (None, "") else value

    def flag(self, name: str) -> bool:
        return bool(self.args.get(name))

    def csv(self, name: str) -> Optional[List[str]]:
        raw = self.opt(name)
        if raw is None:
            return None
        return [item.strip() for item in str(raw).replace(" ", ",").split(",") if item.strip()]

    def num(self, name: str, default: Optional[float] = None) -> Optional[float]:
        raw = self.opt(name)
        if raw is None:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise RunnerError("--%s 는 수여야 한다: %r" % (name, raw), 2) from exc

    def degrade(self, kind: str, message: str, **detail: Any) -> None:
        record = {"kind": kind, "message": message, "at": io.now_iso(), "detail": detail}
        self.degradations.append(record)
        io.log("[runner] 강등 %s: %s" % (kind, message), getattr(self, "root", None))

    def rundir(self) -> str:
        path = project.run_dir(self.root, self.run_id)
        os.makedirs(path, exist_ok=True)
        return path

    def feature(self) -> str:
        """`--feature` → `$SDD_FEATURE` → 세션 active-feature → 유일 후보. 모호하면 실패."""
        if self._feature:
            return self._feature
        explicit = self.opt("feature") or os.environ.get("SDD_FEATURE")
        if not explicit:
            sid = os.environ.get("SDD_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
            explicit = project.active_feature(self.root, sid)
        candidates: List[str] = []
        if not explicit:
            for base in (os.path.join(project.sdd_dir(self.root), "features"),
                         os.path.join(self.root, "specs")):
                names = _subdirs(base, _FEATURE_RE if base.endswith("specs") else None)
                candidates = sorted(set(candidates) | set(names))
            if len(candidates) == 1:
                explicit = candidates[0]
        if not explicit:
            raise RunnerError("feature 를 해석할 수 없다 — `--feature NNN-slug` 를 넘겨라", 2,
                              candidates=candidates)
        self._feature = str(explicit)
        return self._feature


def _subdirs(base: str, pattern: Optional["re.Pattern[str]"] = None) -> List[str]:
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    return [n for n in names if os.path.isdir(os.path.join(base, n))
            and (pattern is None or pattern.match(n))]


def load_state(ctx: Ctx, feature: Optional[str] = None,
               create: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """state 를 읽고 훅 이벤트를 접합한다. 저장은 호출자가 `save_state` 로 한다."""
    feat = feature or ctx.feature()
    st = state.load_or_none(ctx.root, feat)
    if st is None:
        if not create:
            raise RunnerError("feature 상태가 없다: %s — 먼저 `sdd plan-compile` 을 실행한다"
                              % feat, 1)
        st = state.new_state(feat, autonomy=project.autonomy())
    absorbed = state.absorb_hook_events(ctx.root, st, ctx.run_id)
    if absorbed.get("skipped"):
        ctx.degrade("hook-events-skipped", "해석하지 못한 훅 이벤트 %d건" % absorbed["skipped"],
                    **{"applied": absorbed.get("applied")})
    return st, absorbed


def save_state(ctx: Ctx, st: Dict[str, Any], by: str) -> str:
    return state.save(ctx.root, st, by)


# ── init detect ─────────────────────────────────────────────────────────────
def _default_branch(ctx: Ctx) -> str:
    res = gitq.run(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], ctx.root)
    if res.ok and res.stdout.strip():
        return res.stdout.strip().rsplit("/", 1)[-1]
    for cand in ("main", "master", "develop"):
        if gitq.branch_exists(ctx.root, cand):
            return cand
    current = gitq.current_branch(ctx.root)
    ctx.degrade("default-branch-guess",
                "origin/HEAD 가 없어 기본 브랜치를 현재 브랜치로 추정했다: %s" % current)
    return current or "main"


def _stack(root: str) -> Tuple[str, str, str]:
    has = lambda name: os.path.exists(os.path.join(root, name))  # noqa: E731
    if has("uv.lock") or has("pyproject.toml"):
        return "python", "uv sync", "uv run pytest -q"
    if has("package.json"):
        return "node", "npm ci", "npm test"
    if has("go.mod"):
        return "go", "go mod download", "go test ./..."
    if has("Cargo.toml"):
        return "rust", "cargo fetch", "cargo test"
    return "unknown", "", ""


def _docker_fixture_scan(ctx: Ctx, limit: int = 600) -> Dict[str, Any]:
    """픽스처 스캔으로 docker 스위트를 판정한다 (경로 정규식이 아니라 실측 이름)."""
    names = list(((ctx.cfg.get("isolation") or {}).get("docker_fixture_names")) or [])
    hits: Dict[str, List[str]] = {}
    scanned = 0
    truncated = False
    for base in ("tests", "test", "src"):
        top = os.path.join(ctx.root, base)
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "__"))]
            for name in filenames:
                if not name.endswith((".py", ".ts", ".js", ".tsx")):
                    continue
                if scanned >= limit:
                    truncated = True
                    break
                scanned += 1
                path = os.path.join(dirpath, name)
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as handle:
                        body = handle.read(200_000)
                except OSError:
                    continue
                for fixture in names:
                    if re.search(r"\b%s\b" % re.escape(str(fixture)), body):
                        hits.setdefault(str(fixture), []).append(project.rel(ctx.root, path))
            if truncated:
                break
        if truncated:
            break
    if truncated:
        ctx.degrade("fixture-scan-truncated",
                    "픽스처 스캔이 %d 파일에서 잘렸다 — docker 판정이 불완전할 수 있다" % limit)
    return {"fixtures": {k: v[:5] for k, v in sorted(hits.items())}, "scanned": scanned,
            "truncated": truncated, "docker_suite": bool(hits)}


def cmd_detect(ctx: Ctx) -> Dict[str, Any]:
    """`sdd init detect` — 값을 **제안**만 한다. config 를 쓰는 것은 커맨드의 몫이다."""
    if not gitq.run(["rev-parse", "--git-dir"], ctx.root).ok:
        raise RunnerError("git 레포가 아니다: %s" % ctx.root, 1)
    branch = _default_branch(ctx)
    language, bootstrap, test_cmd = _stack(ctx.root)
    if language == "unknown":
        ctx.degrade("stack-unknown",
                    "언어/부트스트랩을 탐지하지 못했다 — config.bootstrap.command 를 손으로 채워라")
    docker = _docker_fixture_scan(ctx)
    caps = {name: bool(shutil.which(name))
            for name in ("git", "claude", "gh", "docker", "uv", "rg", "plannotator")}
    for name in ("claude", "gh", "docker"):
        if not caps[name]:
            ctx.degrade("cap-missing", "%s 실행파일이 없다 — 관련 기능이 강등된다" % name, cap=name)
    try:
        envs = sorted(n for n in os.listdir(ctx.root) if n.startswith(".env"))
    except OSError:
        envs = []
    nproc = os.cpu_count() or 1
    ceil = schedule.ceiling(ctx.root, ctx.cfg, cpu_count=nproc)
    batch = [{"cmd": test_cmd, "test_lease": bool(docker["docker_suite"])}] if test_cmd else []
    return {"ok": True, "root": ctx.root,
            "detected": {"default_branch": branch, "language": language,
                         "bootstrap": bootstrap, "test_command": test_cmd,
                         "docker_suite": docker["docker_suite"], "fixtures": docker["fixtures"],
                         "env_files": envs, "nproc": nproc, "caps": caps,
                         "ceiling": ceil},
            "config_suggestion": {
                "project": {"default_branch": branch, "language": language},
                "bootstrap": {"command": bootstrap},
                "worktree": {"copy_files": envs},
                "isolation": {"docker_test_default": "L2" if docker["docker_suite"] else "L1"},
                "test_lease": {"enabled": bool(docker["docker_suite"])},
                "verify": {"batch": batch},
                "concurrency": {"max": ceil["value"]}},
            "degradations": ctx.degradations}


# ── plan-compile ────────────────────────────────────────────────────────────
def _merge_tasks(old: Sequence[Dict[str, Any]],
                 new: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """재컴파일이 진행 상태를 지우지 않게 한다. plan 이 진실, 실행 이력은 보존."""
    keep = ("status", "attempts", "lease", "slot", "task_branch", "merged_sha", "base_sha",
            "last_error", "started_at", "finished_at", "adopted", "tdd_exempt",
            "adopted_evidence", "skipped_reason")
    by_tid = {str(t.get("tid")): t for t in old or []}
    out: List[Dict[str, Any]] = []
    for task in new:
        merged = dict(task)
        merged.setdefault("status", "pending")
        prev = by_tid.get(str(task.get("tid")))
        if prev:
            for field in keep:
                if field in prev:
                    merged[field] = prev[field]
        out.append(merged)
    return out


def _merge_acs(old: Sequence[Dict[str, Any]],
               new: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {str(a.get("id")): a for a in old or []}
    out: List[Dict[str, Any]] = []
    for ac in new:
        merged = dict(ac)
        merged.setdefault("status", aggregate.AC_UNVERIFIED)
        prev = by_id.get(str(ac.get("id")))
        for field in ("status", "unverified_reason", "evidence"):
            if prev and field in prev:
                merged[field] = prev[field]
        out.append(merged)
    return out


def cmd_plan_compile(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    path = ctx.opt("file")
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                md = handle.read()
        except OSError as exc:
            raise RunnerError("plan 파일을 읽을 수 없다: %s" % exc, 1) from exc
    else:
        try:
            md = plan.read_plan(ctx.root, feat)
        except plan.PlanError as exc:
            raise RunnerError(str(exc), 1) from exc
    result = plan.compile(md, ctx.cfg)
    out: Dict[str, Any] = {"ok": bool(result["ok"]), "feature": feat,
                           "tasks": result["tasks"], "acs": result["acs"],
                           "exec_ac": result["exec_ac"], "errors": result["errors"],
                           "warnings": result["warnings"],
                           "ignored_lines": result["ignored_lines"],
                           "suggestions": result["suggestions"],
                           "summary": result["summary"],
                           "report": plan.format_summary(result), "written": False}
    if result["ok"] and not ctx.flag("no-write"):
        st, _ = load_state(ctx, feat, create=True)
        st["plan_path"] = project.rel(ctx.root, plan.plan_path(ctx.root, feat))
        st["plan_sha256"] = plan.sha256_normalized(md)
        st["tasks"] = _merge_tasks(st.get("tasks") or [], result["tasks"])
        st["acs"] = _merge_acs(st.get("acs") or [], result["acs"])
        st["exec_ac"] = result["exec_ac"]
        save_state(ctx, st, "runner:plan-compile")
        out["written"] = True
        out["state_path"] = project.rel(ctx.root, project.state_path(ctx.root, feat))
    elif not result["ok"]:
        out["error"] = "plan.md 하드 룰 위반 %d건 — 전이하지 않는다" % len(result["errors"])
    out["degradations"] = ctx.degradations
    return out


# ── build ───────────────────────────────────────────────────────────────────
def _final_cmd(ctx: Ctx) -> Optional[str]:
    """최종 독립 패스(D-32)의 명령. `config.verify.final` 이 정본이고, 없으면 배치 첫 항목."""
    explicit = str((ctx.cfg.get("verify") or {}).get("final") or "").strip()
    if explicit:
        return explicit
    for item in ((ctx.cfg.get("verify") or {}).get("batch") or []):
        cmd = item.get("cmd") if isinstance(item, dict) else item
        if cmd:
            return str(cmd)
    return None


def cmd_build(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    if ctx.flag("abort"):
        return cmd_abort(ctx)
    st, _ = load_state(ctx, feat)
    skip, adopt = ctx.args.get("skip"), ctx.args.get("adopt")
    if skip or adopt:                      # 처분은 스케줄러를 돌리지 않는다 (D-16 / D-17)
        tid = (skip if isinstance(skip, str) else None) \
            or (adopt if isinstance(adopt, str) else None) \
            or (ctx.rest[0] if ctx.rest else "")
        if not tid:
            raise RunnerError("--skip/--adopt 에는 TID 가 필요하다", 2)
        out = (schedule.skip(ctx.root, st, str(tid), str(ctx.opt("reason") or ""),
                             config=ctx.cfg) if skip
               else schedule.adopt(ctx.root, st, str(tid), str(ctx.opt("evidence") or ""),
                                   config=ctx.cfg))
        out["degradations"] = ctx.degradations
        return out
    # G5 의 주입 슬롯에 G6 의 3레이어 검증을 배선한다 (fallback subprocess 를 대체).
    schedule.VERIFY_RUNNER = verify.runner_for(ctx.root, run_id=ctx.run_id, config=ctx.cfg)
    ceil = ctx.num("ceiling")               # `if ceil` 이면 `--ceiling 0` 이 조용히 사라진다
    report = schedule.run(ctx.root, feat, only=ctx.csv("only"),
                          requested_ceiling=None if ceil is None else int(ceil),
                          config=ctx.cfg, run_id=ctx.run_id, st=st,
                          final_cmd=_final_cmd(ctx), force=ctx.flag("force"))
    report["degradations"] = list(report.get("degradations") or []) + ctx.degradations
    return report


# ── verify ──────────────────────────────────────────────────────────────────
def _diff_path(ctx: Ctx, st: Dict[str, Any]) -> Optional[str]:
    base = st.get("base_sha") or ""
    args = ["diff", "--no-color"] + ([base, "HEAD"] if base else ["HEAD~1", "HEAD"])
    res = gitq.run(args, ctx.root)
    if not res.ok:
        ctx.degrade("diff-failed", "저지에게 줄 diff 를 만들지 못했다: %s"
                    % res.stderr.strip()[:200])
        return None
    path = os.path.join(ctx.rundir(), "diff.patch")
    io.atomic_write(path, res.stdout_bytes)
    return path


def _evidence(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for res in results:
        entry = verify.evidence_entry(res)
        if not entry.get("tail"):
            entry["tail"] = "(출력 없음, exit %s)" % entry.get("exit")
        if not entry.get("path"):
            entry["path"] = "(로그 없음)"
        out.append(entry)
    return out


def cmd_verify(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    st, _ = load_state(ctx, feat)
    fresh = ctx.flag("fresh")
    only_ac = ctx.csv("only-ac")
    batch_items = (ctx.cfg.get("verify") or {}).get("batch") or []
    ceil = schedule.ceiling(ctx.root, ctx.cfg)["value"]
    batch = verify.batch(batch_items, root=ctx.root, feature=feat, fresh=fresh,
                         run_id=ctx.run_id, config=ctx.cfg, ceiling=ceil)
    acs = verify.run_acs(st.get("acs") or [], root=ctx.root, feature=feat, only=only_ac,
                         fresh=fresh, run_id=ctx.run_id, config=ctx.cfg)

    dims = list(ctx.csv("dims") or DIMENSIONS)
    want = int(((ctx.cfg.get("review") or {}).get("judges")) or len(dims))
    dims = dims[:max(1, want)]
    judges: List[Dict[str, Any]] = []
    ledger = budget.Ledger.load(ctx.root, ctx.run_id, ctx.cfg)
    if ctx.flag("no-judges"):
        ctx.degrade("judges-skipped",
                    "--no-judges 로 저지 팬아웃을 건너뛰었다 — 판정은 INCONCLUSIVE 로 접힌다")
    elif not shutil.which("claude"):
        ctx.degrade("judges-unavailable",
                    "claude 실행파일이 없어 저지 팬아웃을 띄우지 못했다 — 판정은 INCONCLUSIVE 다")
    elif ledger.exhausted():
        ctx.degrade(budget.EXIT_KIND,
                    "%s — 저지 팬아웃을 띄우지 않았다 (판정은 INCONCLUSIVE 다)"
                    % ledger.message(), **ledger.snapshot())
    else:
        diff = _diff_path(ctx, st)
        if diff is None:
            ctx.degrade("judges-skipped", "diff 가 없어 저지를 띄우지 않았다")
        else:
            judges = verify.judge_panel(dims, diff, root=ctx.root, acs=st.get("acs") or [],
                                        run_id=ctx.run_id, ceiling=len(dims), ledger=ledger)

    # 커버리지 게이트는 배치 레이어가 판정하고 여기서 **must-pass AC 로** 집계에 들어간다.
    # 새 스키마가 아니라 AC 레코드 1건이다 — 임계 미달은 FAIL, 파싱 실패는 INCONCLUSIVE.
    coverage = batch.get("coverage") or {}
    ac_records = list(acs["results"]) + ([coverage] if coverage.get("enabled") else [])
    verdict = aggregate.compute_verdict(judges, ac_records, {"required_dimensions": dims})
    results = list(batch["results"]) + [r for r in acs["results"] if r.get("cmd")]
    report: Dict[str, Any] = {
        "schema": SCHEMA, "ok": verdict["verdict"] == aggregate.PASS, "run_id": ctx.run_id,
        "feature": feat, "at": io.now_iso(), "fresh": fresh, "only_ac": only_ac,
        "verdict": verdict, "batch": batch, "acs": acs, "dimensions": dims,
        "coverage": coverage, "tree_key": batch.get("tree_key"),
        "budget": ledger.snapshot(),
        "degradations": ctx.degradations + [{"kind": "verify", "message": str(d),
                                             "at": io.now_iso(), "detail": {}}
                                            for d in (batch.get("degradations") or [])
                                            + (acs.get("degradations") or [])]}
    claim = "%s 의 Acceptance Criteria 와 배치 검증 결과에 대한 판정" % feat
    try:
        report["rendered"] = verify.render_verdict(
            verdict, claim=claim, evidence=_evidence(results),
            baseline={"tree_key": batch.get("tree_key"), "base_sha": st.get("base_sha")},
            gaps=list(acs.get("gaps") or []),
            residual=[f.get("summary") for f in verdict.get("optional_findings") or []])
    except verify.EvidenceSchemaViolation as exc:
        # 증거 스키마 위반은 삼키지 않는다 — 렌더 실패가 곧 판정 실패다.
        report["ok"] = False
        report["render_error"] = str(exc)
        report["degradations"].append({"kind": "evidence-schema", "message": str(exc),
                                       "at": io.now_iso(), "detail": {}})
    report["report_path"] = verify.write_report(ctx.root, feat, ctx.run_id, report)
    st.setdefault("verify", {})["last_run"] = {
        "run_id": ctx.run_id, "at": report["at"], "verdict": verdict,
        "report": project.rel(ctx.root, report["report_path"]), "tree_key": batch.get("tree_key")}
    for entry in acs["results"]:
        for ac in st.get("acs") or []:
            if str(ac.get("id")) == str(entry.get("id")) and entry.get("status") != "SKIPPED":
                ac["status"] = entry["status"]
                ac["evidence"] = entry.get("log_path") or entry.get("citation") or ""
    if st.get("phase") == "implementing":
        try:
            state.transition(st, "verifying", "runner:verify")
        except state.IllegalTransition as exc:
            ctx.degrade("phase", "phase 전이 실패: %s" % exc)
    save_state(ctx, st, "runner:verify")
    report["report_path"] = project.rel(ctx.root, report["report_path"])
    return report


# ── close ───────────────────────────────────────────────────────────────────
def _debt_scan(ctx: Ctx, limit: int = 400) -> List[Dict[str, Any]]:
    res = gitq.run(["grep", "-n", "-I", "--", "@DEBT"], ctx.root)
    if not res.ok:
        return []
    out = []
    for line in res.lines()[:limit]:
        path, _, rest = line.partition(":")
        num, _, text = rest.partition(":")
        out.append({"file": path, "line": num, "text": text.strip()[:200]})
    return out


def cmd_close(ctx: Ctx) -> Dict[str, Any]:
    feat = ctx.feature()
    st, _ = load_state(ctx, feat)
    last = (st.get("verify") or {}).get("last_run") or {}
    allowed, reason = aggregate.gate_allows_close(last.get("verdict"))
    tasks = state.tasks(st)
    skipped = [{"tid": t.get("tid"), "reason": t.get("skipped_reason")}
               for t in tasks if t.get("status") == "skipped"]
    adopted = [{"tid": t.get("tid"), "evidence": t.get("adopted_evidence")}
               for t in tasks if t.get("status") == "adopted"]
    unverified = [{"id": a.get("id"), "reason": a.get("unverified_reason")}
                  for a in (st.get("acs") or [])
                  if str(a.get("status")) != aggregate.AC_PASS]
    backend = (st.get("review") or {}).get("backend") or (ctx.cfg.get("review") or {}).get(
        "backend")
    pr_body = _pr_body(feat, st, last, skipped, adopted, unverified, backend, _debt_scan(ctx))
    out: Dict[str, Any] = {"ok": allowed, "feature": feat, "gate": reason,
                           "verdict": last.get("verdict"), "skipped": skipped,
                           "adopted": adopted, "unverified_acs": unverified,
                           "pr_body": pr_body, "snapshot": None,
                           "branch": st.get("integration_branch") or gitq.current_branch(ctx.root),
                           "degradations": ctx.degradations}
    if not allowed:
        out["error"] = "verify 판정이 PASS 가 아니라 close 하지 않는다: %s" % reason
        return out
    out["drafts"] = _close_drafts(ctx, feat, st, last)
    snapshot_path = os.path.join(ctx.root, "specs", feat, "state-snapshot.json")
    io.write_json(snapshot_path, dict(st, snapshot_at=io.now_iso()))
    out["snapshot"] = project.rel(ctx.root, snapshot_path)
    if st.get("phase") in ("verifying", "closing"):
        try:
            if st.get("phase") == "verifying":
                state.transition(st, "closing", "runner:close")
            state.transition(st, "closed", "runner:close")
        except state.IllegalTransition as exc:
            ctx.degrade("phase", "phase 전이 실패: %s" % exc)
    else:
        ctx.degrade("phase", "phase 가 %s 라 closed 로 전이하지 않았다" % st.get("phase"))
    save_state(ctx, st, "runner:close")
    return out


def _draft_context(feat: str, st: Dict[str, Any], last: Dict[str, Any]) -> str:
    """드래프터에게 줄 배경. 절대경로·타임스탬프를 넣지 않는다(프롬프트 계약)."""
    verdict = last.get("verdict") or {}
    tasks = [t for t in state.tasks(st) if t.get("status") in state.DONE_STATES]
    acs = [str(a.get("id")) for a in (st.get("acs") or [])
           if str(a.get("status")) == aggregate.AC_PASS]
    return "\n".join([
        "feature: %s — %s" % (feat, st.get("title") or "(제목 없음)"),
        "판정: %s" % (verdict.get("verdict") or "(없음)"),
        "완료 태스크: %s" % (", ".join("%s %s" % (t.get("tid"), t.get("title") or "")
                                   for t in tasks) or "(없음)"),
        "통과한 AC: %s" % (", ".join(acs) or "(없음)")])


def _close_drafts(ctx: Ctx, feat: str, st: Dict[str, Any],
                  last: Dict[str, Any]) -> Dict[str, Any]:
    """FO-5 문서 드래프터 팬아웃 → **단일 어플라이어**.

    드래프터는 L0(리스 없음)라 쓰기가 기계적으로 불가능하고, 파일에 닿는 것은
    `fanout.apply_drafts` 하나다. 여러 드래프터가 같은 대상을 주장하면 양쪽 다 쓰지 않는다.
    """
    raw = ctx.args.get("drafts")
    if not raw:
        return {"requested": False, "written": [], "skipped": [], "pending": []}
    kinds = [] if raw is True else [k.strip() for k in str(raw).replace(" ", ",").split(",")
                                    if k.strip()]
    try:
        items = fanout.draft_items(feat, kinds)
    except fanout.FanoutError as exc:
        raise RunnerError(str(exc), 2) from exc
    out: Dict[str, Any] = {"requested": True, "items": [i["kind"] for i in items],
                           "written": [], "skipped": [], "pending": [], "drafts": []}
    if not _l0_available(ctx, "문서 드래프터"):
        return out
    ledger = budget.Ledger.load(ctx.root, ctx.run_id, ctx.cfg)
    try:
        drafts = fanout.draft_panel(items, root=ctx.root,
                                    context=_draft_context(feat, st, last),
                                    sources=["specs/%s/plan.md" % feat],
                                    run_id=ctx.run_id, config=ctx.cfg, ledger=ledger,
                                    model=ctx.opt("model"), effort=ctx.opt("effort"))
    except prompts.PromptContractError as exc:
        ctx.degrade("draft-prompt-rejected", "드래프터 프롬프트가 계약을 위반해 팬아웃을 띄우지 않았다: %s"
                    % exc)
        return out
    except fanout.FanoutError as exc:
        raise RunnerError(str(exc), 2) from exc
    for draft in drafts:
        if draft.get("error"):
            ctx.degrade("draft-failed", "드래프터 %s 가 결과를 내지 못했다: %s"
                        % (draft["kind"], draft["error"]), kind=draft["kind"])
    applied = fanout.apply_drafts(drafts, root=ctx.root)
    _fanout_degrade(ctx, applied["degradations"])
    out.update(written=applied["written"], skipped=applied["skipped"],
               pending=applied["pending"], applier=applied["applier"],
               budget=ledger.snapshot(),
               drafts=[{"kind": d["kind"], "target": d["target"], "gaps": d.get("gaps") or "",
                        "error": d.get("error")} for d in drafts])
    return out


def _pr_body(feat: str, st: Dict[str, Any], last: Dict[str, Any],
             skipped: Sequence[Dict[str, Any]], adopted: Sequence[Dict[str, Any]],
             unverified: Sequence[Dict[str, Any]], backend: Any,
             debt: Sequence[Dict[str, Any]]) -> str:
    verdict = last.get("verdict") or {}
    lines = ["## 요약", "feature: `%s` — %s" % (feat, st.get("title") or ""), "",
             "## 판정", aggregate.summarize(verdict) if verdict else "판정 레코드 없음",
             "증거: `%s`" % (last.get("report") or "(없음)"), "",
             "## 스킵된 태스크 (D-16)"]
    lines += ["- `%s`: %s" % (s["tid"], s["reason"]) for s in skipped] or ["- 없음"]
    lines += ["", "## adopted 태스크 (D-17)"]
    lines += ["- `%s`: 증거 `%s` (exit 0)"
              % (a["tid"], (a.get("evidence") or {}).get("cmd")) for a in adopted] or ["- 없음"]
    lines += ["", "## 미검증 AC"]
    lines += ["- `%s`: %s" % (u["id"], u.get("reason") or "") for u in unverified] or ["- 없음"]
    lines += ["", "## 승인 고지 (D-12)",
              "계획 승인은 `%s` 백엔드의 ExitPlanMode 레코드로 기록되었다 "
              "(`specs/%s/review/part-N.json`)." % (backend, feat),
              "", "## @DEBT"]
    lines += ["- `%s:%s` %s" % (d["file"], d["line"], d["text"]) for d in debt[:20]] or ["- 없음"]
    if len(debt) > 20:
        lines.append("- … 외 %d건" % (len(debt) - 20))
    return "\n".join(lines)


# ── 읽기전용 L0 팬아웃 (FO-1 / FO-2) ────────────────────────────────────────
def _l0_available(ctx: Ctx, what: str) -> bool:
    """`claude` 가 없으면 팬아웃은 **띄우지 못한 것**이다. 통과로 접지 않는다 (A19)."""
    if shutil.which("claude"):
        return True
    ctx.degrade("l0-unavailable", "claude 실행파일이 없어 %s 팬아웃을 띄우지 못했다" % what)
    return False


def _fanout_degrade(ctx: Ctx, degradations: Sequence[Dict[str, Any]]) -> None:
    for item in degradations or ():
        ctx.degrade(str(item.get("kind") or "fanout"), str(item.get("message") or ""),
                    **(item.get("detail") or {}))


def cmd_research(ctx: Ctx) -> Dict[str, Any]:
    """FO-1 리서치 렌즈 팬아웃. 렌즈는 읽기 전용(L0, 리스 없음)이고 결과는 스키마 강제다."""
    feat = ctx.feature()
    question = " ".join(ctx.rest).strip() or str(ctx.opt("question") or "").strip()
    if not question:
        raise RunnerError("`sdd research --feature NNN-slug \"<조사 질문>\"` — "
                          "질문 없이 렌즈를 띄우지 않는다", 2)
    lenses = ctx.csv("lenses") or list(fanout.DEFAULT_LENSES)
    want = int(((ctx.cfg.get("review") or {}).get("lenses")) or len(lenses))
    lenses = lenses[:max(1, want)]
    scope = ctx.csv("scope") or []
    out: Dict[str, Any] = {"ok": False, "feature": feat, "question": question,
                           "lenses": lenses, "status": fanout.INSUFFICIENT,
                           "results": [], "failed": list(lenses), "empty": [], "retried": []}
    if not _l0_available(ctx, "리서치 렌즈"):
        out["report"] = ("렌즈 %d개를 하나도 띄우지 못했다 — 커버리지 0. "
                         "추측으로 계획을 세우지 않는다." % len(lenses))
        out["degradations"] = ctx.degradations
        return out
    ledger = budget.Ledger.load(ctx.root, ctx.run_id, ctx.cfg)
    try:
        result = fanout.research(lenses, root=ctx.root, question=question, scope=scope,
                                 run_id=ctx.run_id, config=ctx.cfg, ledger=ledger,
                                 model=ctx.opt("model"), effort=ctx.opt("effort"))
    except prompts.PromptContractError as exc:
        raise RunnerError("리서치 프롬프트가 계약을 위반한다: %s" % exc, 2) from exc
    except fanout.FanoutError as exc:
        raise RunnerError(str(exc), 2) from exc
    _fanout_degrade(ctx, result["degradations"])
    path = io.write_json(os.path.join(ctx.rundir(), "research.json"), result)
    out.update(ok=result["status"] == fanout.OK, status=result["status"],
               results=result["results"], failed=result["failed"], empty=result["empty"],
               retried=result["retried"], ceiling=result["ceiling"],
               report=result["report"], path=project.rel(ctx.root, path),
               budget=ledger.snapshot())
    if result["status"] != fanout.OK:
        out["error"] = ("리서치 커버리지가 성립하지 않는다 (%s) — 계속할지 사용자에게 묻는다"
                        % ", ".join(result["failed"]))
    out["degradations"] = ctx.degradations
    return out


def _feature_or_none(ctx: Ctx) -> Optional[str]:
    """feature 가 있으면 좋고 없어도 되는 경로용. 모호함을 실패로 올리지 않는다."""
    try:
        return ctx.feature()
    except RunnerError:
        return None


def _readable_rel(ctx: Ctx, path: str) -> str:
    """크리틱에게 줄 경로. PROJECT 안의 **실존 파일**만 통과한다 (부재는 조용히 넘기지 않는다)."""
    candidate = os.path.realpath(os.path.join(ctx.root, os.path.expanduser(str(path))))
    if candidate != ctx.root and not candidate.startswith(ctx.root + os.sep):
        raise RunnerError("PROJECT 밖 경로는 크리틱에게 줄 수 없다: %s" % path, 2)
    if not os.path.exists(candidate):
        raise RunnerError("없는 경로는 크리틱 대상이 아니다: %s" % path, 1)
    return project.rel(ctx.root, candidate)


def _part_body_path(ctx: Ctx, feat: str, part: int, body: str) -> str:
    """크리틱이 읽을 Part 본문 파일. run_id 를 넣지 않는다 — 같은 입력은 같은 프롬프트다."""
    path = os.path.join(project.run_dir(ctx.root), "critique", feat, "part-%d.md" % part)
    io.atomic_write(path, body if body.endswith("\n") else body + "\n")
    return path


def cmd_critique(ctx: Ctx) -> Dict[str, Any]:
    """FO-2 크리틱 패널. 결과는 **기계 제안**이며 자동 적용하지 않는다 (`applied: false`).

    대상은 두 가지다: `--part N`(plan.md 의 Part 본문) 또는 `--paths a.py,b.py`
    (3-failure 상담처럼 현재 파일 상태를 보는 경우). 어느 쪽이든 크리틱이 받는 것은
    **경로와 루브릭뿐**이다 — 서술을 넘길 인자가 러너에도 프롬프트에도 없다.
    """
    explicit = ctx.csv("paths")
    part: Optional[int] = None
    if explicit:
        feat = _feature_or_none(ctx)
        targets = [_readable_rel(ctx, p) for p in explicit]
    else:
        feat = ctx.feature()
        raw = ctx.opt("part") or (ctx.rest[0] if ctx.rest else None)
        try:
            part = int(str(raw))
        except (TypeError, ValueError) as exc:
            raise RunnerError("`sdd critique --feature NNN-slug --part <1..4>` 또는 "
                              "`sdd critique --paths <경로,경로>` 가 필요하다", 2) from exc
        if part not in plan.PARTS:
            raise RunnerError("Part 번호는 %s 중 하나여야 한다: %r"
                              % ("/".join(str(p) for p in plan.PARTS), raw), 2)
        try:
            md = plan.read_plan(ctx.root, feat)
        except plan.PlanError as exc:
            raise RunnerError(str(exc), 1) from exc
        body = plan.parse_parts(md).get(part)
        if not (body or "").strip():
            raise RunnerError("Part %d 본문이 plan.md 에 없다 — 없는 파트는 크리틱하지 않는다"
                              % part, 1)
        targets = [project.rel(ctx.root, _part_body_path(ctx, feat, part, body))]
    dims = ctx.csv("dims") or list(fanout.DEFAULT_CRITIC_DIMS)
    out: Dict[str, Any] = {"ok": False, "feature": feat, "part": part, "dims": dims,
                           "source": targets, "applied": False,
                           "note": "크리틱 결과는 제안이다. 반영 여부는 사람이 정한다."}
    if not _l0_available(ctx, "계획 크리틱"):
        out["panel"] = aggregate.compute_panel([], {})
        out["critics"] = []
        out["degradations"] = ctx.degradations
        return out
    ledger = budget.Ledger.load(ctx.root, ctx.run_id, ctx.cfg)
    try:
        critics = fanout.critic_panel(dims, targets, root=ctx.root, run_id=ctx.run_id,
                                      config=ctx.cfg, ledger=ledger, model=ctx.opt("model"),
                                      effort=ctx.opt("effort"))
    except prompts.PromptContractError as exc:
        raise RunnerError("크리틱 프롬프트가 계약을 위반한다: %s" % exc, 2) from exc
    except fanout.FanoutError as exc:
        raise RunnerError(str(exc), 2) from exc
    panel = aggregate.compute_panel(critics, {})
    for null in panel["nulls"]:
        ctx.degrade("critic-null", "차원 %s 를 판정하지 못했다: %s"
                    % (null["dimension"], null["reason"]), dimension=null["dimension"])
    if panel["conflicts"]:
        ctx.degrade("critic-conflict", "같은 차원에서 상충하는 심각도가 보고됐다: %s"
                    % ", ".join(panel["conflicts"]), dimensions=panel["conflicts"])
    name = "critique-part-%d.json" % part if part else "critique.json"
    path = io.write_json(os.path.join(ctx.rundir(), name),
                         {"feature": feat, "part": part, "source": targets,
                          "critics": critics, "panel": panel})
    out.update(ok=bool([c for c in panel["critics"] if c["score"] is not None]),
               critics=critics, panel=panel, suggestions=panel["suggestions"],
               path=project.rel(ctx.root, path), budget=ledger.snapshot())
    if not out["ok"]:
        out["error"] = "크리틱이 한 차원도 판정하지 못했다 — 패널 결과가 없다"
    out["degradations"] = ctx.degradations
    return out


# ── fix-compile ─────────────────────────────────────────────────────────────
def _scan_cmd(ctx: Ctx, tool: str) -> str:
    for item in ((ctx.cfg.get("verify") or {}).get("batch") or []):
        cmd = str(item.get("cmd") if isinstance(item, dict) else item)
        if re.search(r"\b%s\b" % re.escape(tool), cmd):
            return cmd
    return FIX_SCANS.get(tool, tool)


def cmd_fix_compile(ctx: Ctx) -> Dict[str, Any]:
    source = ctx.opt("from")
    description = " ".join(ctx.rest).strip()
    if not source and not description:
        raise RunnerError("`sdd fix-compile \"<설명>\"` 또는 `--from ruff|mypy|pytest` 가 필요하다",
                          2)
    feat = ctx.opt("feature") or "fix"
    queue: List[Dict[str, Any]] = []
    scan: Dict[str, Any] = {}
    if source:
        if source not in FIX_SCANS:
            raise RunnerError("--from 은 %s 중 하나여야 한다" % "|".join(sorted(FIX_SCANS)), 2)
        cmd = _scan_cmd(ctx, str(source))
        res = verify.run(cmd, root=ctx.root, feature=feat, fresh=True, run_id=ctx.run_id,
                         config=ctx.cfg, name="fix-scan")
        scan = {"cmd": cmd, "exit": res["exit"], "log_path": res["log_path"],
                "tail": res["tail"]}
        body = res["tail"]
        try:
            with open(res["log_path"], "r", encoding="utf-8", errors="replace") as handle:
                body = handle.read()
        except OSError:
            ctx.degrade("scan-log-missing", "스캔 로그를 읽지 못해 tail 로만 큐를 만들었다")
        queue = _parse_diagnostics(body)
        if res["exit"] == 0 and not queue:
            return {"ok": True, "empty": True, "feature": feat, "scan": scan, "queue": [],
                    "message": "스캔이 깨끗하다 — 고칠 것이 없다",
                    "degradations": ctx.degradations}
    else:
        queue = [{"path": p, "line": None, "text": description}
                 for p in (ctx.csv("writes") or [])] or \
                [{"path": None, "line": None, "text": description}]
    paths = sorted({q["path"] for q in queue if q.get("path")})
    if not paths:
        raise RunnerError(
            "리스에 넣을 파일 집합이 비었다 — 빈 writes 리스는 아무것도 쓸 수 없다. "
            + ("스캔 출력에서 경로를 뽑지 못했다 (exit %s)" % scan.get("exit") if source
               else "`--writes <경로,경로>` 로 고칠 파일을 고정하거나 `--from ruff|mypy|pytest` 를 쓴다"),
            1, scan=scan)
    tid = "TFIX%s" % time.strftime("%H%M%S")
    task = {"tid": tid, "feature": feat, "title": description or ("%s 스캔 큐 정리" % source),
            "writes": paths, "needs": [], "isolation": "L1", "tdd": False,
            "verify": scan.get("cmd") or _final_cmd(ctx), "ac": [], "status": "pending",
            "kind": "fix",
            # 훅 강제 (§3.5): 파일 생성 금지 = writes 가 실존 파일 목록으로 고정된다.
            "forbidden_bash": ["git push", "git commit --amend", "git rebase", "uv add",
                               "uv remove", "docker"]}
    try:
        base = gitq.head(ctx.root)
    except gitq.GitError as exc:
        raise RunnerError("HEAD 를 해석할 수 없다: %s" % exc, 1) from exc
    lease = leases.write(task, ctx.root, base, project_root=ctx.root, feature=feat,
                         run_id=ctx.run_id, kind="fix", config=ctx.cfg)
    # 수정 브리프는 기계가 만든다. 큐·리스 범위·증거 규율이 한 곳에서 나오지 않으면
    # 커맨드 산문과 리스가 갈라지고, 갈라진 쪽은 아무도 강제하지 않는다.
    brief = ""
    try:
        brief = prompts.fix([{"summary": q.get("text"), "file": q.get("path"),
                              "line": q.get("line")} for q in queue[:FIX_QUEUE_MAX]],
                            tid=tid, writes=paths,
                            verify_cmd=str(task.get("verify") or ""), project_root=ctx.root)
    except prompts.PromptContractError as exc:
        ctx.degrade("fix-brief-rejected",
                    "수정 브리프가 프롬프트 계약을 위반해 생성하지 않았다 (큐·리스는 유효하다): %s" % exc)
    return {"ok": True, "empty": False, "feature": feat, "task": task, "brief": brief,
            "lease": project.rel(ctx.root, lease.path), "base_sha": base,
            "queue": queue[:FIX_QUEUE_MAX], "queue_total": len(queue), "scan": scan,
            "constraints": ["파일 생성 금지 (writes 는 실존 파일 목록으로 고정)",
                            "specs/** · pyproject.toml · uv.lock 수정 금지",
                            "브랜치 + PR 은 생략하지 않는다"],
            "degradations": ctx.degradations}


def _parse_diagnostics(body: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for line in (body or "").splitlines():
        match = _PYTEST_RE.match(line.strip()) or _DIAG_RE.search(line)
        if not match:
            continue
        path = match.group("path")
        num = match.groupdict().get("line")
        key = (path, num)
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": path, "line": int(num) if num else None,
                    "text": line.strip()[:300]})
        if len(out) >= FIX_QUEUE_MAX:
            break
    return out


# ── review ticket (D-15) ────────────────────────────────────────────────────
def _session_id(ctx: Ctx) -> str:
    for source in (ctx.opt("session"), os.environ.get("SDD_SESSION_ID"),
                   os.environ.get("CLAUDE_SESSION_ID")):
        if source:
            return str(source)
    raise RunnerError("session_id 를 해석할 수 없다 — `--session <id>` 를 넘겨라", 2)


def cmd_review(ctx: Ctx) -> Dict[str, Any]:
    """Part N 제출 티켓을 발급한다. **verdict 는 만들지 않는다** (D-12).

    승인 레코드의 유일한 writer 는 PostToolUse `plan-record` 훅이고, 이 커맨드는 그 훅이
    소비할 1회용 통과권만 만든다. 티켓이 있어도 사람이 ESC 로 거부하면 PostToolUse 가
    발화하지 않아 레코드는 생기지 않는다.
    """
    feat = ctx.feature()
    raw = ctx.opt("part") or (ctx.rest[0] if ctx.rest else None)
    try:
        part = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise RunnerError("`sdd review --part <1-4>` — 파트 번호가 필요하다", 2) from exc
    try:
        md = plan.read_plan(ctx.root, feat)
    except plan.PlanError as exc:
        raise RunnerError(str(exc), 1) from exc
    body = plan.parse_parts(md).get(part)
    if body is None:
        raise RunnerError("plan.md 에 Part %d 본문이 없다 — 없는 파트를 제출하지 않는다" % part, 1)
    sid = _session_id(ctx)
    try:
        minted = plan.mint_ticket(ctx.root, sid, part, feat, ttl_s=ctx.num("ttl", plan.TICKET_TTL_S))
    except plan.PlanError as exc:
        raise RunnerError(str(exc), 2) from exc
    statuses = plan.part_status(ctx.root, feat, md)
    return {"ok": True, "feature": feat, "part": part, "session_id": sid,
            "ticket": project.rel(ctx.root, minted["path"]), "round": minted["ticket"]["round"],
            "expires_at": minted["ticket"]["expires_at"],
            "body_sha256": plan.sha256_normalized(body),
            "parts": {str(p): statuses[p]["status"] for p in plan.PARTS},
            "parts_table": plan.format_part_table(statuses),
            "next": "ExitPlanMode 로 Part %d 본문 그대로를 제출한다" % part,
            "degradations": ctx.degradations}


# ── status ──────────────────────────────────────────────────────────────────
def _lease_summary(root: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    base = os.path.join(project.sdd_dir(root), "leases")
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not name.endswith(".json"):
            continue
        try:
            data = leases.load(os.path.join(base, name))
        except leases.LeaseError:
            out.append({"file": name, "malformed": True})
            continue
        lease_budget = data.get("budget") or {}   # 리스 도구호출 예산 ≠ lib.budget 달러 예산
        used = int(lease_budget.get("tool_calls_used") or 0)
        cap = max(1, int(lease_budget.get("tool_calls") or 1))
        out.append({"file": name, "tid": data.get("tid"), "feature": data.get("feature"),
                    "writes": data.get("writes"), "expires_at": data.get("expires_at"),
                    "expired": io.expired(data.get("expires_at")),
                    "budget_pct": int(round(100.0 * used / cap))})
    return out


def cmd_status(ctx: Ctx) -> Dict[str, Any]:
    try:
        feat: Optional[str] = ctx.feature()
    except RunnerError:
        feat = None
    st = state.load_or_none(ctx.root, feat) if feat else None
    if st is not None:
        absorbed = state.absorb_hook_events(ctx.root, st, ctx.run_id)
        if absorbed.get("applied"):
            save_state(ctx, st, "runner:status")
    tasks = state.tasks(st or {})
    done = [t for t in tasks if t.get("status") in state.DONE_STATES]
    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        armed = {"unreadable": str(exc)}
        ctx.degrade("enforce-unreadable", str(exc))
    lease_list = _lease_summary(ctx.root)
    summary = goal.exit_summary(ctx.root)
    spend = budget.status(ctx.root, ctx.opt("run"), ctx.cfg)
    parts = plan.part_status(ctx.root, feat) if feat else {}
    out: Dict[str, Any] = {
        "ok": True, "root": ctx.root, "feature": feat,
        "phase": (st or {}).get("phase"),
        "parts": {str(k): v for k, v in parts.items()},
        "parts_table": plan.format_part_table(parts) if parts else "",
        "tasks": {"total": len(tasks), "done": len(done),
                  "blocked": state.blocking_set(st or {}) if st else {},
                  "list": [{"tid": t.get("tid"), "status": t.get("status"),
                            "title": t.get("title"), "attempts": t.get("attempts"),
                            "last_error": t.get("last_error")} for t in tasks]},
        "leases": lease_list, "armed": armed,
        "verify": (st or {}).get("verify", {}).get("last_run"),
        "goal": summary, "residue": summary.get("residue"),
        "counters": (st or {}).get("counters") or {},
        "budget": spend,
        "degradations": ctx.degradations}
    if not ctx.flag("line"):
        # pre-flight **미리보기**. statusline(`--line`)은 매 렌더마다 불리므로 여기서 뺀다 —
        # 진단 한 줄을 위해 git 을 4번 더 부르면 안 된다. fetch 는 어느 쪽이든 하지 않는다.
        out["preflight"] = preflight.run(ctx.root, config=ctx.cfg, run_id=ctx.run_id,
                                         fetch=False)
    target = ctx.opt("target") or (ctx.rest[0] if ctx.rest else None)
    if ctx.flag("why") or target:
        out["why"] = _why(ctx, st, str(target or ""))
    out["line"] = _status_line(ctx, st, lease_list, summary, spend)
    return out


def _status_line(ctx: Ctx, st: Optional[Dict[str, Any]], lease_list: Sequence[Dict[str, Any]],
                 summary: Dict[str, Any], spend: Optional[Dict[str, Any]] = None) -> str:
    tasks = state.tasks(st or {})
    done = len([t for t in tasks if t.get("status") in state.DONE_STATES])
    lease_pct = max([int(item.get("budget_pct") or 0) for item in lease_list] or [0])
    branch = gitq.current_branch(ctx.root) or "-"
    feat = (st or {}).get("feature") or "-"
    phase = (st or {}).get("phase") or "-"
    parts = [branch, "%s/%s" % (feat, phase), "tasks %d/%d" % (done, len(tasks)),
             "leases %d" % len(lease_list), "budget %d%%" % lease_pct,
             "residue %d" % int(summary.get("residue") or 0)]
    # 달러 절은 **상한이 설정됐거나 실제로 돈을 쓴 런에만** 붙는다 — 기본 설치의 한 줄
    # 형식(G8 계약)을 바꾸지 않으면서 무인 실행에서는 소비/상한이 반드시 보이게 한다.
    usd = budget.line_segment(spend or {})
    if usd:
        parts.append(usd)
    return " │ ".join(parts)


def _why(ctx: Ctx, st: Optional[Dict[str, Any]], target: str) -> Dict[str, Any]:
    """대상의 전체 이력을 시간순 한 화면으로. 상태가 흩어져 있다는 사실을 사용자에게 넘기지 않는다."""
    timeline: List[Dict[str, Any]] = []
    task = state.get_task(st or {}, target) if st else None
    if task:
        for field, kind in (("started_at", "task-start"), ("finished_at", "task-end")):
            if task.get(field):
                timeline.append({"at": task[field], "kind": kind, "detail": dict(task)})
        if not task.get("started_at"):
            timeline.append({"at": "", "kind": "task", "detail": dict(task)})
    for ac in (st or {}).get("acs") or []:
        if str(ac.get("id")) == target:
            timeline.append({"at": "", "kind": "ac", "detail": dict(ac)})
    for item in _lease_summary(ctx.root):
        if item.get("tid") == target:
            timeline.append({"at": item.get("expires_at") or "", "kind": "lease",
                             "detail": item})
    events = project.hook_events_path(ctx.root, None)
    for path in (events, project.hook_events_path(ctx.root, ctx.run_id)):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle.readlines()[-2000:]:
                    if target and target in line:
                        try:
                            timeline.append({"at": json.loads(line).get("at") or "",
                                             "kind": "hook-event", "detail": json.loads(line)})
                        except ValueError:
                            continue
        except OSError:
            continue
    for entry in goal.pending(ctx.root, include_partial=True):
        if not target or target in json.dumps(entry, ensure_ascii=False):
            timeline.append({"at": entry.get("created_at") or "", "kind": "residue",
                             "detail": entry})
    timeline.sort(key=lambda item: str(item.get("at") or ""))
    return {"target": target, "found": bool(timeline), "timeline": timeline}


# ── goal ────────────────────────────────────────────────────────────────────
def cmd_goal(ctx: Ctx) -> Dict[str, Any]:
    if ctx.flag("off"):
        current = None
        try:
            current = goal.load(ctx.root)
        except goal.GoalError as exc:
            ctx.degrade("goal-malformed", str(exc))
            goal.quarantine(ctx.root)
        if current:
            current["armed"] = False
            current["exit_kind"] = "abort"
            current["ended_at"] = io.now_iso()
            goal.save(ctx.root, current)
        return {"ok": True, "armed": False, "goal": current,
                "degradations": ctx.degradations}
    if project.autonomy() != "auto":
        raise RunnerError("SDD_AUTONOMY=%s 에서는 goal 루프를 무장하지 않는다 "
                          "(settings.json 의 env.SDD_AUTONOMY 를 auto 로 바꿔라)"
                          % project.autonomy(), 1)
    # ★ 안전 바닥: 무인 goal 루프 × 병렬 자식에는 **달러 상한이 필수**다. 상한이 없으면
    #   루프를 끊는 것은 벽시계와 턴 수뿐이고 그 둘은 비용의 대리 지표가 아니다.
    #   assist 등급은 사람이 루프 안에 있으므로 이 요구가 없다 (auto 에서만 강제).
    if not budget.configured(ctx.cfg):
        raise RunnerError(
            "SDD_AUTONOMY=auto 인데 비용 상한이 없다 — goal 루프를 무장하지 않는다. "
            "`.sdd/config.json` 의 `budget.run_usd`(런 전체) 와 `budget.child_usd`"
            "(자식 1개당, `claude -p --max-budget-usd` 로 실린다) 중 최소 하나를 "
            "0 보다 큰 수로 설정하라.", 1,
            budget=budget.clause(ctx.cfg), autonomy="auto")
    feat = ctx.feature()
    conditions: List[Dict[str, Any]] = []
    if ctx.flag("from-plan"):
        st, _ = load_state(ctx, feat)
        for ac in st.get("acs") or []:
            if ac.get("verify") and ac.get("must_pass", True):
                conditions.append({"id": str(ac.get("id")), "kind": "mechanical",
                                   "cmd": str(ac["verify"]),
                                   "expect_exit": int(ac.get("expect_exit", 0) or 0)})
    for index, raw in enumerate(ctx.rest):
        conditions.append({"id": "C%02d" % (index + 1), "kind": "mechanical",
                           "cmd": str(raw), "expect_exit": 0})
    if not conditions:
        raise RunnerError("조건이 0건이다 — 조건 없는 goal 루프는 무장하지 않는다", 2)
    turns = goal.effective_turns(ctx.cfg)
    if turns["mismatch"]:
        ctx.degrade("goal-cap-mismatch",
                    "config.goal.max_turns=%d 와 런타임 캡 %d 가 다르다 → 실효 %d회 (source=%s)"
                    % (turns["config_max"], turns["runtime_cap"], turns["effective"],
                       turns["source"]), **turns)
    sid = os.environ.get("SDD_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID") or ""
    g = goal.new_goal(feat, conditions, goal_id=ctx.run_id, session_id=sid, config=ctx.cfg)
    goal.save(ctx.root, g)
    io.write_json(os.path.join(ctx.rundir(), "degradations.json"), ctx.degradations)
    return {"ok": True, "armed": True, "goal": g, "effective_turns": turns,
            "degradations": ctx.degradations}


# ── task ────────────────────────────────────────────────────────────────────
def cmd_task(ctx: Ctx) -> Dict[str, Any]:
    """`--skip`/`--adopt` 는 TID 를 값으로 받거나, TID 를 위치 인자로 두고 단독 플래그로 쓴다."""
    skip, adopt = ctx.args.get("skip"), ctx.args.get("adopt")
    tid = (skip if isinstance(skip, str) else None) or (adopt if isinstance(adopt, str) else None)
    tid = tid or ctx.opt("tid") or (ctx.rest[0] if ctx.rest else None)
    if not tid:
        raise RunnerError("`sdd task <TID> [--skip --reason R|--adopt --evidence CMD]`", 2)
    st, _ = load_state(ctx)
    if skip:
        out = schedule.skip(ctx.root, st, str(tid), str(ctx.opt("reason") or ""), config=ctx.cfg)
    elif adopt:
        out = schedule.adopt(ctx.root, st, str(tid), str(ctx.opt("evidence") or ""),
                             config=ctx.cfg)
    else:
        task = state.get_task(st, str(tid))
        if task is None:
            raise RunnerError("알 수 없는 TID: %s" % tid, 1)
        out = {"ok": True, "tid": tid, "task": task,
               "blocked": state.blocking_set(st).get(str(tid))}
    out["degradations"] = ctx.degradations
    return out


# ── testlease ───────────────────────────────────────────────────────────────
def cmd_testlease(ctx: Ctx) -> Dict[str, Any]:
    action = (ctx.rest[0] if ctx.rest else "").strip()
    rest = ctx.rest[1:]
    feat = ctx.opt("feature") or (state.load_or_none(ctx.root, ctx.opt("feature") or "") or {}
                                  ).get("feature") or "adhoc"
    if action == "acquire":
        held = leases.testlease_acquire(ctx.root, str(feat), run_id=ctx.run_id, config=ctx.cfg,
                                        wait_s=ctx.num("wait"))
        return {"ok": held is not None, "path": held, "feature": feat,
                "reason": None if held else "test_lease.enabled=false — 리스를 잡지 않았다",
                "degradations": ctx.degradations}
    if action == "release":
        return {"ok": leases.testlease_release(ctx.root, str(feat), config=ctx.cfg),
                "feature": feat, "degradations": ctx.degradations}
    if action == "run":
        # 토큰이 여러 개면 **리스트 그대로** 넘긴다. " ".join 하면 인용이 사라져
        # `python3 -c "print(1)"` 이 셸 문법 오류가 된다(실측). 1개면 셸 문자열로 본다.
        cmd: Any = rest[0] if len(rest) == 1 else list(rest)
        if not rest:
            raise RunnerError("`sdd testlease run -- <명령>` 형태로 명령을 넘겨라", 2)
        try:
            proc = leases.testlease_run(ctx.root, str(feat), cmd, config=ctx.cfg,
                                        timeout=ctx.num("timeout", 1800.0))
        except leases.TestLeaseBusy as exc:
            raise RunnerError("test-lease 를 잡지 못했다: %s" % exc, 1) from exc
        tail = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
        return {"ok": proc.returncode == 0, "exit": proc.returncode,
                "cmd": cmd if isinstance(cmd, str) else shlex.join(cmd), "tail": tail,
                "feature": feat, "degradations": ctx.degradations}
    raise RunnerError("`sdd testlease acquire|release|run -- <명령>`", 2)


# ── abort ───────────────────────────────────────────────────────────────────
def cmd_abort(ctx: Ctx) -> Dict[str, Any]:
    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        armed = None
        ctx.degrade("enforce-unreadable", str(exc))
    run_id = str(ctx.opt("run") or (armed or {}).get("run_id") or ctx.run_id)
    killed: List[int] = []
    pid = (armed or {}).get("pid")
    progress = _read_progress(ctx.root, run_id)
    for candidate in (pid, (progress or {}).get("pid")):
        if candidate and project.pid_alive(candidate) and int(candidate) != os.getpid():
            try:
                os.kill(int(candidate), signal.SIGTERM)
                killed.append(int(candidate))
            except OSError as exc:
                ctx.degrade("kill-failed", "pid %s 를 종료하지 못했다: %s" % (candidate, exc))
    # ★ 러너 pid 만 죽이면 자식은 살아남는다. 자식은 start_new_session=True 로 뜨므로
    #   러너의 프로세스 그룹에 SIGTERM 을 보내도 닿지 않는다 — 실측으로 `--abort` 뒤에도
    #   자식 2개가 리스 없이 계속 돌았다. pid 파일을 근거로 명시적으로 끊는다.
    try:
        strays = spawn.kill_stray(ctx.root, run_id)
    except OSError as exc:
        strays = []
        ctx.degrade("stray-kill-failed", "자식 pid 파일을 훑지 못했다: %s" % exc)
    survivors = [item for item in strays if item.get("action") in ("survived", "unreadable",
                                                                  "skipped-fingerprint-mismatch")]
    if survivors:
        ctx.degrade("stray-children",
                    "중단 후에도 정리되지 않은 자식이 %d건 있다 — 직접 확인하라" % len(survivors),
                    survivors=survivors)
    disarmed = schedule.disarm(ctx.root, run_id)
    if not disarmed and armed:
        ctx.degrade("disarm-refused",
                    "다른 런의 enforce.json 이라 해제하지 않았다 (run_id=%s)"
                    % (armed or {}).get("run_id"))
    try:
        feat: Optional[str] = ctx.feature()
    except RunnerError:
        feat = None
    released = leases.release_all(ctx.root, feat)
    gc = pool.gc(ctx.root, config=ctx.cfg)
    residue = schedule.write_residue(
        ctx.root, feat or "", run_id, "abort",
        remaining=[schedule.issue("사용자가 런을 중단했다", "원인을 확인하고 재개하라", "runner")],
        next_actions=["`sdd status --why <TID>` 로 막힌 지점을 확인한다"])
    if progress:
        _write_progress(ctx.root, run_id, dict(progress, state="failed",
                                               error="abort", updated_at=io.now_iso()))
    return {"ok": True, "run_id": run_id, "disarmed": disarmed,
            "killed": sorted(set(killed)), "children": strays,
            "released_leases": released, "pool_gc": gc,
            "residue": project.rel(ctx.root, residue), "degradations": ctx.degradations}


# ── telemetry ───────────────────────────────────────────────────────────────
def cmd_telemetry(ctx: Ctx) -> Dict[str, Any]:
    tel = ctx.cfg.get("telemetry") or {}
    if not tel.get("enabled", True):
        return {"ok": True, "enabled": False, "degradations": ctx.degradations}
    base = tel.get("dir") or ".sdd/telemetry"
    path = os.path.join(ctx.root, base, "events.jsonl")
    event = ctx.opt("event")
    if event:
        payload = {"at": io.now_iso(), "run_id": ctx.run_id, "event": str(event)}
        for pair in ctx.rest:
            key, _, value = str(pair).partition("=")
            if key:
                payload[key] = value
        io.append_event(path, payload)
        return {"ok": True, "enabled": True, "recorded": project.rel(ctx.root, path),
                "event": payload, "degradations": ctx.degradations}
    features: Dict[str, Any] = {}
    fbase = os.path.join(project.sdd_dir(ctx.root), "features")
    for name in _subdirs(fbase):
        st = state.load_or_none(ctx.root, name) or {}
        tasks = state.tasks(st)
        features[name] = {"phase": st.get("phase"), "tasks": len(tasks),
                          "done": len([t for t in tasks if t.get("status")
                                       in state.DONE_STATES]),
                          "counters": st.get("counters") or {},
                          "verdict": ((st.get("verify") or {}).get("last_run") or {}
                                      ).get("verdict", {}).get("verdict")}
    runs = _subdirs(project.run_dir(ctx.root))
    events = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            events = sum(1 for _ in handle)
    except OSError:
        events = 0
    return {"ok": True, "enabled": True, "features": features, "runs": len(runs),
            "events": events, "residue": len(goal.pending(ctx.root)),
            "path": project.rel(ctx.root, path), "degradations": ctx.degradations}


# ── detach / watch (D-02 폴링 프로토콜) ─────────────────────────────────────
def progress_path(root: str, run_id: str) -> str:
    return os.path.join(project.run_dir(root, run_id), "progress.json")


def report_path(root: str, run_id: str) -> str:
    return os.path.join(project.run_dir(root, run_id), "report.json")


def _read_progress(root: str, run_id: str) -> Optional[Dict[str, Any]]:
    data = io.read_json(progress_path(root, run_id), default=None)
    return data if isinstance(data, dict) else None


def _write_progress(root: str, run_id: str, payload: Dict[str, Any]) -> str:
    return io.write_json(progress_path(root, run_id), payload)


def start_detached(ctx: Ctx, name: str, script: str) -> Dict[str, Any]:
    """`--detach` 를 뺀 같은 argv 를 자식으로 띄우고 즉시 run_id 를 돌려준다."""
    rundir = ctx.rundir()
    argv = [a for a in ctx.argv if a not in ("--detach", "--detach=true")]
    argv += ["--run", ctx.run_id]
    _write_progress(ctx.root, ctx.run_id,
                    {"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name, "state": "starting",
                     "pid": None, "started_at": io.now_iso(), "updated_at": io.now_iso()})
    log = os.path.join(rundir, "runner.out")
    env = dict(os.environ, SDD_RUN_ID=ctx.run_id, SDD_PROJECT_DIR=ctx.root, SDD_DETACHED="1")
    try:
        handle = open(log, "ab", buffering=0)
    except OSError as exc:
        raise RunnerError("detach 로그를 열 수 없다: %s" % exc, 1) from exc
    try:
        proc = subprocess.Popen([sys.executable, script] + argv, cwd=ctx.root, env=env,
                                stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                                start_new_session=True)
    except OSError as exc:
        handle.close()
        raise RunnerError("백그라운드 러너를 띄우지 못했다: %s" % exc, 1) from exc
    handle.close()
    _write_progress(ctx.root, ctx.run_id,
                    {"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name, "state": "running",
                     "pid": proc.pid, "started_at": io.now_iso(), "updated_at": io.now_iso()})
    return {"ok": True, "detached": True, "run_id": ctx.run_id, "pid": proc.pid, "cmd": name,
            "progress": project.rel(ctx.root, progress_path(ctx.root, ctx.run_id)),
            "log": project.rel(ctx.root, log),
            "poll": "sdd watch --run %s --timeout 90" % ctx.run_id,
            "protocol": {"exit_running": WATCH_RUNNING, "exit_done": WATCH_DONE,
                         "exit_failed": WATCH_FAILED},
            "degradations": ctx.degradations}


def finish_detached(ctx: Ctx, name: str, result: Dict[str, Any], failed: bool) -> None:
    """자식이 끝나며 남기는 완료 신호. watch 는 오직 이 파일들만 본다."""
    io.write_json(report_path(ctx.root, ctx.run_id), result)
    progress = _read_progress(ctx.root, ctx.run_id) or {}
    progress.update({"schema": SCHEMA, "run_id": ctx.run_id, "cmd": name,
                     "state": "failed" if failed else "done", "pid": os.getpid(),
                     "updated_at": io.now_iso(), "finished_at": io.now_iso(),
                     "report": project.rel(ctx.root, report_path(ctx.root, ctx.run_id))})
    _write_progress(ctx.root, ctx.run_id, progress)


def cmd_watch(ctx: Ctx) -> Tuple[Dict[str, Any], int]:
    """폴링 프로토콜: `progress.json` 의 state 만 본다.

    - `done`/`failed` → `report.json` 을 실어 exit 10 / 20
    - `running`/`starting` 인데 pid 가 죽었다 → **실패**(exit 20). 침묵 성공 금지.
    - 타임아웃까지 진행 중 → exit 0. 호출자가 다시 부르면 된다.
    """
    run_id = str(ctx.opt("run") or "")
    if not run_id:
        raise RunnerError("`sdd watch --run <run_id>` 가 필요하다", 2)
    # `or 기본값` 을 쓰면 `--timeout 0` 이 기본 90s 로 되살아난다 (0 은 falsy).
    timeout = ctx.num("timeout", WATCH_TIMEOUT_S)
    poll = ctx.num("poll", WATCH_POLL_S)
    timeout = WATCH_TIMEOUT_S if timeout is None else float(timeout)
    poll = WATCH_POLL_S if poll is None else max(0.01, float(poll))
    deadline = time.time() + max(0.0, timeout)
    while True:
        progress = _read_progress(ctx.root, run_id)
        if progress is None:
            if time.time() >= deadline:
                return ({"ok": False, "run_id": run_id, "state": "unknown",
                         "error": "progress.json 이 없다 — 그런 런이 없거나 기동에 실패했다",
                         "degradations": ctx.degradations}, WATCH_FAILED)
        else:
            stage = str(progress.get("state") or "")
            if stage in ("done", "failed"):
                report = io.read_json(report_path(ctx.root, run_id), default=None)
                ok = stage == "done" and (report or {}).get("ok") is not False
                return ({"ok": ok, "run_id": run_id, "state": stage, "progress": progress,
                         "report": report, "degradations": ctx.degradations},
                        WATCH_DONE if ok else WATCH_FAILED)
            pid = progress.get("pid")
            if pid and not project.pid_alive(pid):
                return ({"ok": False, "run_id": run_id, "state": "crashed", "progress": progress,
                         "error": "러너 프로세스(pid %s)가 완료 신호 없이 사라졌다" % pid,
                         "log": project.rel(ctx.root, os.path.join(
                             project.run_dir(ctx.root, run_id), "runner.out")),
                         "degradations": ctx.degradations}, WATCH_FAILED)
        if time.time() >= deadline:
            return ({"ok": True, "run_id": run_id, "state": "running",
                     "progress": progress, "timeout_s": timeout,
                     "next": "sdd watch --run %s --timeout %d" % (run_id, int(timeout)),
                     "degradations": ctx.degradations}, WATCH_RUNNING)
        time.sleep(min(poll, max(0.0, deadline - time.time())))
