"""검증 3레이어 + 5섹션 verdict 렌더 + 최종 실패 귀속.

레이어 1 (결정적 배치) — 독립 read-only 체크를 **한 페이즈에 병렬**로 돌린다.
  `&&` 로 잇지 않는다(단축 평가는 뒤 항목의 실패를 통째로 가린다). `&` 로 인터리브하지도
  않는다. 항목마다 **별도 프로세스 + 별도 로그 파일**이며, 실패해도 나머지가 전부 돈다.
  `config.verify.coverage.enabled` 면 커버리지 명령도 같은 페이즈에서 돌고, 출력에서 뽑은
  퍼센트가 `min` 미달이면 **must-pass AC 실패**로 집계에 들어간다(파싱 실패는 INCONCLUSIVE).
레이어 2 (AC 러너) — AC 의 `verify:` 를 돌려 `expect_exit` 와 비교한다. 어서션 0건 /
  매칭 파일 0건이면 **PASS 가 아니라 INCONCLUSIVE** 다 (A11: 0 == 0 은 공허한 비교).
레이어 3 (저지 팬아웃) — L0 자식 `claude -p` 를 차원별로 띄운다. **컨텍스트 격리**:
  저지는 diff 파일 경로 + 루브릭 + AC 만 본다. 작성자 서술을 받는 인자가 이 모듈에
  아예 존재하지 않는다(지시가 아니라 능력 제거로 강제한다, A10/A12).

집계는 `lib/aggregate.py` 의 순수 함수가 한다. 여기서 산술을 하지 않는다.
`--fresh` 는 스냅샷 **소비**를 전면 금지한다. 기록은 계속한다 (A2).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from lib import aggregate, budget, gitq, io, leases, project, prompts, snapshot, spawn

DEFAULT_TIMEOUT_S = 1800.0
TAIL_BYTES = 2000
EVIDENCE_TAIL_BYTES = 1200

EXIT_TIMEOUT = 124
EXIT_LEASE_BUSY = 125
EXIT_SPAWN_FAILED = 126

# 셸 연결자. 배치 항목에 있으면 단축 평가로 실패가 가려질 수 있으므로 강등으로 올린다.
_CONNECTORS = ("&&", "||", ";", " & ")

# A11: 어서션 0건 / 매칭 파일 0건 신호. 전부 소문자로 비교한다.
VACUOUS_PATTERNS: Tuple[str, ...] = (
    "no tests ran", "no tests were collected", "collected 0 items", "ran 0 tests",
    "0 tests ran", "no tests found", "no test files found",
    "no files to check", "no python files found", "there are no .py",
    "nothing to check", "no matches found", "0 files checked", "no files matched",
)
_RUNNER_HINTS = ("pytest", "unittest", "ruff", "mypy", "jest", "vitest",
                 "go test", "cargo test", "npm test", "tox")

_TID_RE = re.compile(r"\bT[0-9]{2,4}\b")

# 커버리지 게이트. pytest-cov 의 `TOTAL ... NN%` 줄이 기본형이고 `config.verify.coverage.regex`
# 로 덮을 수 있다. 첫 캡처 그룹이 퍼센트 숫자여야 한다.
DEFAULT_COVERAGE_REGEX = r"^TOTAL\s+.*?(\d+(?:\.\d+)?)%"
COVERAGE_NAME = "coverage"          # 배치 항목 이름 == 로그 파일 이름
COVERAGE_AC_ID = "COVERAGE"         # 집계에 넘길 합성 must-pass AC 의 id
COVERAGE_SKIPPED = "SKIPPED"        # run_acs 의 미선택 AC 와 같은 문자열을 쓴다


class EvidenceSchemaViolation(Exception):
    """Evidence 섹션이 요약이다. verbatim tail + exit + 경로가 없으면 스키마 위반이다."""


def logs_dir(root: str, run_id: Optional[str] = None) -> str:
    return os.path.join(project.run_dir(os.path.abspath(root), run_id), "verify")


def report_path(root: str, feature: str, run_id: str) -> str:
    return os.path.join(os.path.abspath(root), "specs", feature, "verify", "%s.json" % run_id)


# ── 레이어 0: 명령 1개 (스냅샷 소비/기록의 유일한 지점) ──────────────────────
def run(cmd: str, *, root: str, feature: str = "", test_lease: bool = False,
        fresh: bool = False, timeout_s: float = DEFAULT_TIMEOUT_S,
        run_id: Optional[str] = None, config: Optional[dict] = None,
        log_dir: Optional[str] = None, expect_exit: int = 0,
        tree: Optional[str] = None, name: Optional[str] = None,
        env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """명령 1개를 돌린다. 스냅샷이 신선하면 재사용하고 **인용을 반드시 붙인다**."""
    where = os.path.abspath(root)
    cfg = config if config is not None else project.load_config(where)
    ttl = snapshot.ttl_for(cfg)
    markers = snapshot.markers_for(cfg)
    key = tree if tree is not None else snapshot.tree_key(where)
    degradations: List[str] = []

    rec, why = snapshot.lookup_detail(where, cmd, tree=key, ttl_s=ttl, fresh=fresh,
                                      markers=markers)
    if rec is not None:
        return {"cmd": cmd, "exit": rec.get("exit"), "expect_exit": expect_exit,
                "ok": rec.get("exit") == expect_exit, "reused": True,
                "log_path": rec.get("log_path") or "", "tail": rec.get("tail") or "",
                "duration_s": rec.get("duration_s", 0.0), "tree_key": key,
                "scope": rec.get("scope"), "recorded": rec.get("path"),
                "citation": snapshot.citation(rec), "lookup": why,
                "degradations": degradations}

    directory = log_dir or logs_dir(where, run_id)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        degradations.append("로그 디렉토리를 만들 수 없다: %s" % exc)
        directory = where
    log_path = os.path.join(directory, "%s.log" % (name or snapshot.cmd_key(cmd)))
    if any(c in cmd for c in _CONNECTORS):
        degradations.append("명령에 셸 연결자가 있다 — 단축 평가로 실패가 가려질 수 있다: %r" % cmd)

    started = time.time()
    child_env = dict(os.environ if env is None else env)
    if fresh:
        # A2 의 전이 절: 자식(하위 도구)도 스냅샷을 소비하면 안 된다.
        child_env["SDD_FRESH"] = "1"
    output, code, ran = "", EXIT_SPAWN_FAILED, False
    try:
        if test_lease:
            proc = leases.testlease_run(where, feature, cmd, cwd=where, config=cfg,
                                        timeout=timeout_s, env=child_env)
        else:
            proc = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=where, env=child_env,
                                  capture_output=True, text=True, timeout=timeout_s)
        output = (proc.stdout or "") + (proc.stderr or "")
        code, ran = proc.returncode, True
    except subprocess.TimeoutExpired as exc:
        code, output = EXIT_TIMEOUT, "타임아웃 %.0fs 초과: %s" % (timeout_s, exc)
        degradations.append("타임아웃 — 도구 실패는 승인이 아니다 (A19)")
    except leases.TestLeaseBusy as exc:
        code, output = EXIT_LEASE_BUSY, "test-lease 획득 실패: %s" % exc
        degradations.append("test-lease 대기 초과 — 실행하지 못했다")
    except (OSError, ValueError) as exc:
        code, output = EXIT_SPAWN_FAILED, "명령을 실행할 수 없다: %s" % exc
        degradations.append("실행 실패: %s" % exc)
    duration = time.time() - started

    try:
        io.atomic_write(log_path, output)
    except OSError as exc:
        degradations.append("로그를 쓸 수 없다: %s" % exc)
        log_path = ""
    tail = output[-TAIL_BYTES:]

    recorded, record_why = None, "실행 실패는 기록하지 않는다 (A19)"
    if ran:  # 타임아웃/스폰 실패는 '측정'이 아니므로 절대 기록하지 않는다
        recorded, record_why = snapshot.record(where, cmd, code, tree=key, log_path=log_path,
                                               tail=tail[-EVIDENCE_TAIL_BYTES:],
                                               duration_s=duration, ttl_s=ttl, markers=markers)
    return {"cmd": cmd, "exit": code, "expect_exit": expect_exit, "ok": code == expect_exit,
            "reused": False, "log_path": log_path, "tail": tail, "duration_s": round(duration, 3),
            "tree_key": key, "scope": snapshot.scope_of(cmd, root=where, markers=markers),
            "recorded": recorded, "citation": snapshot.citation(None),
            "lookup": why, "record": record_why, "degradations": degradations}


# ── 레이어 1: 결정적 배치 (한 페이즈 병렬) ──────────────────────────────────
def batch(items: Sequence[Any], *, root: str, feature: str = "", fresh: bool = False,
          run_id: Optional[str] = None, config: Optional[dict] = None,
          ceiling: int = 4, timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """독립 read-only 체크를 병렬로 전부 돌린다. 하나가 실패해도 나머지를 멈추지 않는다.

    `test_lease: true` 항목은 test-lease 파일이 상호배제를 강제하므로 자연히 직렬화된다
    (배리어가 아니라 리스다 — 비-blocking 항목은 그동안에도 계속 돈다).
    """
    where = os.path.abspath(root)
    cfg = config if config is not None else project.load_config(where)
    key = snapshot.tree_key(where)
    normalized: List[Dict[str, Any]] = []
    for index, item in enumerate(items or []):
        spec = {"cmd": item, "test_lease": False} if isinstance(item, str) else dict(item)
        spec.setdefault("test_lease", False)
        spec["name"] = spec.get("name") or "batch-%02d" % index
        normalized.append(spec)

    # 커버리지 게이트도 독립 read-only 체크다 — 같은 페이즈에서 같은 방식으로 돈다.
    cov_cfg = dict((cfg.get("verify") or {}).get("coverage") or {})
    cov_cmd = str(cov_cfg.get("cmd") or "").strip()
    if cov_cfg.get("enabled") and cov_cmd:
        normalized.append({"cmd": cov_cmd, "test_lease": False, "name": COVERAGE_NAME,
                           "timeout_s": timeout_s, "expect_exit": 0})

    def one(spec: Dict[str, Any]) -> Dict[str, Any]:
        res = run(str(spec["cmd"]), root=where, feature=feature,
                  test_lease=bool(spec.get("test_lease")), fresh=fresh, run_id=run_id,
                  config=cfg, tree=key, name=spec["name"],
                  timeout_s=float(spec.get("timeout_s", timeout_s)),
                  expect_exit=int(spec.get("expect_exit", 0)))
        res["name"] = spec["name"]
        return res

    results: List[Dict[str, Any]] = []
    if normalized:
        with ThreadPoolExecutor(max_workers=max(1, min(int(ceiling), len(normalized)))) as pool:
            results = list(pool.map(one, normalized))
    coverage = coverage_verdict(cov_cfg,
                                next((r for r in results
                                      if r.get("name") == COVERAGE_NAME), None))
    degradations = [d for r in results for d in r.get("degradations", [])]
    degradations += list(coverage.get("degradations") or [])
    failed = [r["name"] for r in results if not r["ok"]]
    # exit 0 인데 임계 미달/파싱 불가인 경우 — 명령은 성공했지만 게이트는 실패다.
    if coverage["enabled"] and coverage["status"] != aggregate.AC_PASS \
            and COVERAGE_NAME not in failed:
        failed.append(COVERAGE_NAME)
    return {"results": results, "ok": not failed, "failed": failed, "coverage": coverage,
            "tree_key": key, "degradations": degradations}


# ── 커버리지 게이트 (config.verify.coverage) ────────────────────────────────
def parse_coverage(output: str, pattern: Optional[str] = None) -> Tuple[Optional[float], str]:
    """출력에서 커버리지 퍼센트를 뽑는다. 실패는 `(None, 사유)` 다 — 절대 0% 로 접지 않는다.

    기본형은 pytest-cov 의 `TOTAL   123   45   67%` 줄이고, `config.verify.coverage.regex`
    로 덮을 수 있다(첫 캡처 그룹이 퍼센트). 여러 번 매치되면 **마지막** 값을 쓴다 — 요약 줄이
    출력 끝에 오기 때문이다.
    """
    expr = str(pattern or DEFAULT_COVERAGE_REGEX)
    try:
        matches = re.compile(expr, re.M).findall(output or "")
    except re.error as exc:
        return None, "coverage.regex 를 컴파일할 수 없다: %r (%s)" % (expr, exc)
    if not matches:
        return None, "출력에서 커버리지 퍼센트를 찾지 못했다 (regex %r)" % expr
    raw = matches[-1]
    if isinstance(raw, tuple):
        raw = next((g for g in raw if str(g).strip()), "")
    try:
        return float(str(raw).strip().rstrip("%")), ""
    except ValueError:
        return None, "커버리지 퍼센트를 숫자로 읽을 수 없다: %r" % raw


def coverage_verdict(cov: Optional[Dict[str, Any]],
                     result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """`config.verify.coverage` 판정. 그대로 must-pass AC 레코드로 집계에 넘길 수 있다.

    `enabled:false` 가 기본이다 — 커버리지 도구가 없는 프로젝트에서 조용히 실패하면
    그것이 곧 침묵 강등이다. 켠 뒤에는 **파싱 실패가 PASS 가 아니라 INCONCLUSIVE** 이고
    (A19: 측정하지 못한 것은 승인이 아니다) 임계 미달은 must-pass FAIL 이다.
    """
    cfg = dict(cov or {})
    entry: Dict[str, Any] = {
        "id": COVERAGE_AC_ID, "class": "coverage", "must_pass": True,
        "enabled": bool(cfg.get("enabled")), "cmd": str(cfg.get("cmd") or "").strip(),
        "min": cfg.get("min"), "percent": None, "exit": None, "log_path": "",
        "status": aggregate.AC_INCONCLUSIVE, "reason": "", "degradations": []}

    def decide(status: str, reason: str, degrade: bool = False) -> Dict[str, Any]:
        entry["status"], entry["reason"] = status, reason
        if degrade:
            entry["degradations"].append("커버리지 게이트: %s" % reason)
        return entry

    if not entry["enabled"]:
        return decide(COVERAGE_SKIPPED, "config.verify.coverage.enabled 가 false 다 — 게이트가 꺼져 있다")
    if not entry["cmd"]:
        return decide(aggregate.AC_INCONCLUSIVE,
                      "coverage.enabled 인데 cmd 가 비어 있다 — 실행하지 못했다", True)
    minimum = cfg.get("min")
    if isinstance(minimum, bool) or not isinstance(minimum, (int, float)):
        return decide(aggregate.AC_INCONCLUSIVE,
                      "coverage.min 이 숫자가 아니다: %r" % (minimum,), True)
    if not isinstance(result, dict):
        return decide(aggregate.AC_INCONCLUSIVE,
                      "커버리지 명령의 실행 결과가 없다 — 측정되지 않았다", True)
    entry["exit"] = result.get("exit")
    entry["log_path"] = result.get("log_path") or ""
    if entry["exit"] in (EXIT_TIMEOUT, EXIT_LEASE_BUSY, EXIT_SPAWN_FAILED):
        return decide(aggregate.AC_INCONCLUSIVE,
                      "커버리지 명령을 실행하지 못했다 (exit %s) — 도구 실패는 승인이 아니다 (A19)"
                      % entry["exit"], True)
    if entry["exit"] != 0:
        return decide(aggregate.AC_FAIL, "커버리지 명령이 exit %s 로 실패했다" % entry["exit"])
    body = _read_log(entry["log_path"]) or result.get("tail") or ""
    percent, why = parse_coverage(body, cfg.get("regex"))
    if percent is None:
        return decide(aggregate.AC_INCONCLUSIVE, "%s — PASS 가 아니다 (A19)" % why, True)
    entry["percent"] = percent
    if percent < float(minimum):
        return decide(aggregate.AC_FAIL,
                      "커버리지 %.2f%% < 임계 %.2f%%" % (percent, float(minimum)))
    return decide(aggregate.AC_PASS, "커버리지 %.2f%% ≥ 임계 %.2f%%" % (percent, float(minimum)))


# ── 레이어 2: AC 러너 (A11 공허한 통과 탐지) ────────────────────────────────
def vacuity_reason(cmd: str, output: str, exit_code: int, expect_exit: int = 0) -> Optional[str]:
    """어서션 0건 / 매칭 파일 0건이면 사유 문자열. 아니면 None."""
    if exit_code != expect_exit:
        return None                     # 실패는 공허하지 않다 — 반례를 실제로 냈다
    low = (output or "").lower()
    for pattern in VACUOUS_PATTERNS:
        if pattern in low:
            return "어서션/매칭 0건 신호: %r" % pattern
    if not low.strip() and any(hint in cmd.lower() for hint in _RUNNER_HINTS):
        return "러너가 아무 출력도 내지 않았다 — 무엇이 검증됐는지 알 수 없다"
    return None


def run_acs(acs: Sequence[Dict[str, Any]], *, root: str, feature: str = "",
            only: Optional[Sequence[str]] = None, fresh: bool = False,
            run_id: Optional[str] = None, config: Optional[dict] = None,
            timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """AC 마다 `verify:` 를 돌린다. verify 가 없으면 PASS 가 아니라 INCONCLUSIVE 다."""
    where = os.path.abspath(root)
    cfg = config if config is not None else project.load_config(where)
    key = snapshot.tree_key(where)
    wanted = set(only or ())
    results: List[Dict[str, Any]] = []
    degradations: List[str] = []
    for ac in acs or []:
        ident = str(ac.get("id") or "AC-?")
        entry = {"id": ident, "title": ac.get("title") or "", "class": ac.get("class"),
                 "must_pass": bool(ac.get("must_pass", True)), "cmd": ac.get("verify"),
                 "expect_exit": int(ac.get("expect_exit", 0) or 0), "exit": None,
                 "log_path": "", "tail": "", "citation": "", "reused": False,
                 "status": aggregate.AC_INCONCLUSIVE, "reason": ""}
        if wanted and ident not in wanted:
            entry.update(status="SKIPPED", reason="--only-ac 로 선택되지 않았다")
            results.append(entry)
            continue
        if not ac.get("verify"):
            entry["reason"] = "verify 명령이 없다 — 검증되지 않은 AC 는 PASS 가 아니다"
            results.append(entry)
            continue
        res = run(str(ac["verify"]), root=where, feature=feature, fresh=fresh, run_id=run_id,
                  config=cfg, tree=key, name="ac-%s" % ident, timeout_s=timeout_s,
                  expect_exit=entry["expect_exit"])
        entry.update(exit=res["exit"], log_path=res["log_path"], tail=res["tail"],
                     citation=res["citation"], reused=res["reused"])
        degradations.extend(res.get("degradations", []))
        body = res["tail"] if res["reused"] else _read_log(res["log_path"]) or res["tail"]
        if not res["ok"]:
            entry.update(status=aggregate.AC_FAIL,
                         reason="exit %s ≠ expect_exit %s" % (res["exit"], entry["expect_exit"]))
        else:
            vacuous = vacuity_reason(str(ac["verify"]), body, res["exit"], entry["expect_exit"])
            if vacuous:
                entry.update(status=aggregate.AC_INCONCLUSIVE, reason=vacuous)
            else:
                entry.update(status=aggregate.AC_PASS, reason="exit %s == expect_exit"
                             % res["exit"])
        results.append(entry)
    classes, gaps = _falsification_coverage(results)
    return {"results": results, "classes": classes, "gaps": gaps, "tree_key": key,
            "degradations": degradations}


def _read_log(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _falsification_coverage(results: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, int], List[str]]:
    """A11: 존재하는 class 마다 최소 1개는 **실패할 수 있었던** 프로브여야 한다."""
    classes: Dict[str, int] = {}
    probed: Dict[str, int] = {}
    for entry in results:
        name = str(entry.get("class") or "(class 미지정)")
        classes[name] = classes.get(name, 0) + 1
        decisive = entry["status"] in (aggregate.AC_PASS, aggregate.AC_FAIL)
        if decisive and (entry.get("tail") or "").strip():
            probed[name] = probed.get(name, 0) + 1
    gaps = ["class %s: 반증 가능한 프로브가 0건이다 (공허한 통과 위험)" % name
            for name in sorted(classes) if not probed.get(name)]
    return classes, gaps


# ── 레이어 3: 저지 팬아웃 (컨텍스트 격리) ───────────────────────────────────
def judge_panel(dims: Sequence[str], diff_path: str, *, root: str,
                acs: Sequence[Dict[str, Any]] = (), run_id: Optional[str] = None,
                model: Optional[str] = None, effort: Optional[str] = None,
                ceiling: int = 3, timeout_s: float = 900.0,
                ledger: Optional[Any] = None,
                spawn_fn: Optional[Callable[..., List[Any]]] = None) -> List[Dict[str, Any]]:
    """차원마다 저지 1인. **작성자 서술을 받는 인자가 없다** — 격리는 능력 제거로 강제된다.

    자식이 죽거나 스키마를 어기면 `score: None` 인 null judge 가 되고, 집계 전순서가
    그것을 INCONCLUSIVE 로 접는다. 도구 실패는 절대 승인이 되지 않는다 (A19).

    `ledger`(lib/budget.Ledger)를 주면 L0 자식도 달러 상한 회계에 들어간다. 상한이 이미
    소진됐으면 **띄우지 않고** null judge 를 돌려준다 — 그래서 판정은 PASS 가 아니라
    INCONCLUSIVE 로 접힌다(돈이 없다는 이유로 통과시키지 않는다).
    """
    where = os.path.abspath(root)
    if ledger is not None and ledger.exhausted():
        return [{"dimension": dim, "score": None, "findings": [],
                 "error": "런 비용 상한 도달 — 저지 %s 를 띄우지 않았다 (%s)"
                          % (dim, ledger.message())} for dim in dims]
    specs: List[Dict[str, Any]] = []
    for dim in dims:
        key = "judge-%s" % dim
        cap = ledger.reserve(key) if ledger is not None else None
        specs.append({"key": key, "type": "judge", "cwd": where, "lease": None,
                      "prompt": prompts.judge(dim, diff_path, acs=acs, project_root=where),
                      "schema": prompts.SCHEMAS.JUDGE_RESULT, "model": model, "effort": effort,
                      "max_budget_usd": cap,
                      "project_root": where, "run_id": run_id, "timeout_s": timeout_s})
    procs = (spawn_fn or spawn.parallel)(specs, ceiling)
    if ledger is not None:
        settled = set()
        for proc in procs:
            key = getattr(proc, "key", None)
            if key is None:
                continue
            settled.add(key)
            ledger.settle(key, getattr(proc, "cost_usd", None),
                          kind=str(getattr(proc, "kind", "?")),
                          exhausted=bool((getattr(proc, "meta", None) or {})
                                         .get("budget_exhausted")))
        for spec in specs:      # 회신되지 않은 자식의 예약은 되돌린다(유령 예약 금지)
            if spec["key"] not in settled:
                ledger.release(spec["key"])
    # ★ spawn.parallel 은 **완료 순서**로 돌려준다(웨이브 배리어가 아니므로). 위치로
    # 짝지으면 차원과 점수가 뒤바뀐다. 반드시 key 로 맞춘다.
    by_key = {getattr(p, "key", None): p for p in procs}
    out: List[Dict[str, Any]] = []
    for dim in dims:
        name = "judge-%s" % dim
        proc = by_key.get(name)
        payload = getattr(proc, "result", None)
        if proc is None:
            out.append({"dimension": dim, "score": None, "findings": [],
                        "error": "저지 %s 의 결과가 회신되지 않았다" % name})
        elif getattr(proc, "failed", True):
            out.append({"dimension": dim, "score": None, "findings": [],
                        "error": "저지 자식 실패(%s): %s" % (getattr(proc, "kind", "?"),
                                                        getattr(proc, "summary", ""))})
        elif not isinstance(payload, dict):
            out.append({"dimension": dim, "score": None, "findings": [],
                        "error": "저지 응답이 JUDGE_RESULT 객체가 아니다 (%s)" % name})
        else:
            item = dict(payload)
            item["dimension"] = dim     # 자식이 뭐라 적었든 팬아웃한 차원이 권위다
            out.append(item)
    return out


# ── 5섹션 verdict (A3) ──────────────────────────────────────────────────────
def evidence_entry(result: Dict[str, Any]) -> Dict[str, Any]:
    """Evidence 1건. 요약이 아니라 명령 + exit + 로그 경로 + verbatim tail 이다."""
    return {"cmd": result.get("cmd"), "exit": result.get("exit"),
            "path": result.get("log_path") or result.get("recorded") or "",
            "tail": (result.get("tail") or "")[-EVIDENCE_TAIL_BYTES:],
            "reused": bool(result.get("reused")), "citation": result.get("citation") or ""}


def assert_evidence(entries: Sequence[Dict[str, Any]]) -> None:
    """Evidence 스키마 강제. 하나라도 요약이면 렌더 자체를 거부한다."""
    if not entries:
        raise EvidenceSchemaViolation("Evidence 가 0 건이다 — 근거 없는 주장은 스키마 위반이다")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise EvidenceSchemaViolation("Evidence[%d] 가 객체가 아니다" % index)
        for field in ("cmd", "exit", "path", "tail"):
            if entry.get(field) in (None, ""):
                raise EvidenceSchemaViolation(
                    "Evidence[%d] 에 %s 가 없다 — 요약은 증거가 아니다" % (index, field))


def render_verdict(verdict: Dict[str, Any], *, claim: str, evidence: Sequence[Dict[str, Any]],
                   baseline: Optional[Dict[str, Any]] = None, gaps: Sequence[str] = (),
                   residual: Sequence[str] = ()) -> str:
    """Claim / Evidence / Baseline-attribution / Gaps / Residual-risk 5섹션."""
    assert_evidence(evidence)
    base = baseline or {}
    lines = ["## Claim", claim.strip() or "(주장 없음)",
             "판정: %s" % aggregate.summarize(verdict), "", "## Evidence"]
    for entry in evidence:
        lines += ["- `%s` → exit %s  (로그: `%s`%s)"
                  % (entry["cmd"], entry["exit"], entry["path"],
                     ", 스냅샷 재사용" if entry.get("reused") else ""),
                  "```", str(entry["tail"]).rstrip(), "```"]
        if entry.get("reused") and entry.get("citation"):
            lines.append("  인용: %s" % entry["citation"])
    lines += ["", "## Baseline-attribution"]
    for name, label in (("resolved", "Resolved"), ("persisting", "Persisting"),
                        ("regressions", "Regression")):
        items = list(base.get(name) or [])
        lines.append("- %s (%d): %s" % (label, len(items), ", ".join(str(i) for i in items)
                                        or "(없음)"))
    if base.get("regressions"):
        lines.append("- ★ Regression 은 되돌려 재확인하거나 `file:line` 으로 보고해야 한다."
                     " 조용한 수용은 금지다.")
    lines += ["", "## Gaps"]
    gap_list = list(gaps) or list(verdict.get("must_pass_unresolved") or [])
    lines += ["- " + str(g) for g in gap_list] if gap_list \
        else ["- (없음) — 빈 Gaps 는 그 자체로 강한 주장이다."]
    lines += ["", "## Residual-risk"]
    risks = list(residual) or [f["summary"] for f in verdict.get("optional_findings") or []]
    lines += ["- " + str(r) for r in risks] if risks else ["- (없음)"]
    return "\n".join(lines) + "\n"


# ── D-32: 최종 검증 실패의 귀속 ─────────────────────────────────────────────
def attribute_failure(root: str, base_sha: str, cmd: str, *,
                      tasks: Sequence[str] = (), timeout_s: float = 3600.0) -> Dict[str, Any]:
    """`base..HEAD` 를 bisect 해 실패를 태스크에 귀속한다. 무결정이면 후보 전부를 남긴다."""
    where = os.path.abspath(root)
    candidates = [str(t) for t in tasks]
    if not base_sha:
        return {"ok": False, "sha": None, "tid": None, "candidates": candidates,
                "reason": "base_sha 가 없어 bisect 범위를 만들 수 없다"}
    outcome = gitq.bisect_run(where, base_sha, "HEAD", ["sh", "-c", cmd], timeout_s=timeout_s)
    sha = outcome.get("sha")
    if not outcome.get("ok") or not sha:
        return {"ok": False, "sha": None, "tid": None, "candidates": candidates,
                "reason": outcome.get("reason") or "bisect 가 커밋을 특정하지 못했다",
                "exit_kind": "final-verify-unattributed"}
    subject = gitq.log_line(where, sha)
    found = [t for t in candidates if t in subject] or _TID_RE.findall(subject)
    return {"ok": True, "sha": sha, "tid": found[0] if found else None,
            "candidates": candidates, "subject": subject,
            "reason": None if found else "커밋은 특정했으나 TID 를 읽을 수 없다: %s" % subject}


def final_pass(cmd: str, *, root: str, feature: str = "", base_sha: str = "",
               tasks: Sequence[str] = (), run_id: Optional[str] = None,
               config: Optional[dict] = None,
               timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """최종 독립 패스. **언제나 fresh** — 자기가 만든 증거로 자기를 통과시킬 수 없다 (A2)."""
    result = run(cmd, root=root, feature=feature, fresh=True, run_id=run_id, config=config,
                 timeout_s=timeout_s, name="final")
    result["attribution"] = None
    if not result["ok"]:
        result["attribution"] = attribute_failure(root, base_sha, cmd, tasks=tasks)
    return result


def runner_for(root: str, *, run_id: Optional[str] = None,
               config: Optional[dict] = None) -> Callable[..., Dict[str, Any]]:
    """`lib/schedule.py` 의 `VERIFY_RUNNER` 주입 슬롯에 맞는 어댑터.

    스케줄러는 `(cmd, cwd=, test_lease=, feature=, fresh=, timeout_s=)` 로 부르고
    `exit`/`tail` 키를 기대한다. `cwd`(워크트리 슬롯)가 곧 **검증 대상 트리**이므로
    스냅샷 키와 레코드도 그 트리 기준으로 잡는다.
    """
    project_root = os.path.abspath(root)
    cfg = config if config is not None else project.load_config(project_root)

    def runner(cmd: str, cwd: Optional[str] = None, test_lease: bool = False,
               feature: str = "", fresh: bool = False,
               timeout_s: float = DEFAULT_TIMEOUT_S, **_ignored: Any) -> Dict[str, Any]:
        return run(str(cmd), root=cwd or project_root, feature=feature or "",
                   test_lease=bool(test_lease), fresh=bool(fresh), timeout_s=timeout_s,
                   run_id=run_id, config=cfg, log_dir=logs_dir(project_root, run_id))

    return runner


def write_report(root: str, feature: str, run_id: str, report: Dict[str, Any]) -> str:
    path = report_path(root, feature, run_id)
    io.write_json(path, report)
    return path
