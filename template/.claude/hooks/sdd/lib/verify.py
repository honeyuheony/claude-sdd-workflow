"""검증 2레이어 + 5섹션 verdict 렌더.

레이어 1 (결정적 배치) — 독립 read-only 체크를 **한 페이즈에 병렬**로 돌린다.
  `&&` 로 잇지 않는다(단축 평가는 뒤 항목의 실패를 통째로 가린다). `&` 로 인터리브하지도
  않는다. 항목마다 **별도 프로세스 + 별도 로그 파일**이며, 실패해도 나머지가 전부 돈다.
  `config.verify.coverage.enabled` 면 커버리지 명령도 같은 페이즈에서 돌고, 출력에서 뽑은
  퍼센트가 `min` 미달이면 **must-pass AC 실패**로 집계에 들어간다(파싱 실패는 INCONCLUSIVE).
레이어 2 (AC 러너) — AC 의 `verify:` 를 돌려 `expect_exit` 와 비교한다. 어서션 0건 /
  매칭 파일 0건이면 **PASS 가 아니라 INCONCLUSIVE** 다 (A11: 0 == 0 은 공허한 비교).

집계는 `lib/aggregate.py` 의 순수 함수가 한다. 여기서 산술을 하지 않는다.
최종 독립 패스와 실패 귀속(D-32)은 `lib/schedule.py` 의 `Scheduler.final_verify` 가 한다.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from lib import aggregate, io, leases, project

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

# 커버리지 게이트. pytest-cov 의 `TOTAL ... NN%` 줄이 기본형이고 `config.verify.coverage.regex`
# 로 덮을 수 있다. 첫 캡처 그룹이 퍼센트 숫자여야 한다.
DEFAULT_COVERAGE_REGEX = r"^TOTAL\s+.*?(\d+(?:\.\d+)?)%"
COVERAGE_NAME = "coverage"          # 배치 항목 이름 == 로그 파일 이름
COVERAGE_AC_ID = "COVERAGE"         # 집계에 넘길 합성 must-pass AC 의 id
COVERAGE_SKIPPED = "SKIPPED"        # run_acs 의 미선택 AC 와 같은 문자열을 쓴다

# ── Baseline-attribution 의 출처 ────────────────────────────────────────────
# 이 섹션은 오래도록 출처 없이 `Resolved (0) / Persisting (0) / Regression (0)` 을 냈다.
# 그것은 "회귀가 없다" 가 아니라 "아무것도 보지 않았다" 였고, 읽는 사람은 둘을 구별할 수
# 없었다. 그래서 **숫자보다 출처를 먼저 말한다.**
BASELINE_NONE = "none"                  # 셀 것이 없었다 (빌드 회신이 없다)
BASELINE_SELF_REPORTED = "self-reported"   # 자식이 스스로 보고했다 — git 관측이 아니다
BASELINE_SOURCES = {
    BASELINE_NONE:
        "- 측정하지 않았다 — 이 판정에는 참조할 빌드 회신이 없다. `0건` 을 주장하지 않는다.",
    BASELINE_SELF_REPORTED:
        "- ⚠ 아래는 **구현 자식이 스스로 보고한 값**이다 (`TASK_RESULT.baseline_delta`). "
        "git 으로 관측한 것이 아니므로 자기 신고 이상의 근거가 아니다.",
}


class EvidenceSchemaViolation(Exception):
    """Evidence 섹션이 요약이다. verbatim tail + exit + 경로가 없으면 스키마 위반이다."""


def logs_dir(root: str, run_id: Optional[str] = None) -> str:
    return os.path.join(project.run_dir(os.path.abspath(root), run_id), "verify")


def report_path(root: str, feature: str, run_id: str) -> str:
    return os.path.join(os.path.abspath(root), "specs", feature, "verify", "%s.json" % run_id)


def _cmd_key(cmd: str) -> str:
    """로그 파일 이름."""
    import hashlib
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(cmd))[:48].strip("-")
    return "%s-%s" % (safe or "cmd", hashlib.sha256(str(cmd).encode()).hexdigest()[:8])


# ── 레이어 0: 명령 1개 ──────────────────────────────────────────────────────
def run(cmd: str, *, root: str, feature: str = "", test_lease: bool = False,
        fresh: bool = False, timeout_s: float = DEFAULT_TIMEOUT_S,
        run_id: Optional[str] = None, config: Optional[dict] = None,
        log_dir: Optional[str] = None, expect_exit: int = 0,
        name: Optional[str] = None,
        env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """명령 1개를 돌린다."""
    where = os.path.abspath(root)
    cfg = config if config is not None else project.load_config(where)
    degradations: List[str] = []
    directory = log_dir or logs_dir(where, run_id)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        degradations.append("로그 디렉토리를 만들 수 없다: %s" % exc)
        directory = where
    log_path = os.path.join(directory, "%s.log" % (name or _cmd_key(cmd)))
    if any(c in cmd for c in _CONNECTORS):
        degradations.append("명령에 셸 연결자가 있다 — 단축 평가로 실패가 가려질 수 있다: %r" % cmd)

    started = time.time()
    child_env = dict(os.environ if env is None else env)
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

    return {"cmd": cmd, "exit": code, "expect_exit": expect_exit, "ok": code == expect_exit,
            "log_path": log_path, "tail": tail, "duration_s": round(duration, 3),
            "ran": ran, "degradations": degradations}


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
                  config=cfg, name=spec["name"],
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
            "degradations": degradations}


def batch_ac_records(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """배치 결과를 집계가 읽는 **must-pass AC 레코드**로 바꾼다.

    코드 리뷰에서 나온 critical 의 수정이다. `cmd_verify` 는 `acs["results"]` 와 커버리지만
    집계에 넣었고 `batch["ok"]`/`batch["failed"]` 는 **아무도 소비하지 않았다** —
    `batch["results"]` 는 증거 렌더용으로만 흘렀다. 그래서 `config.verify.batch` 의
    pytest·ruff·mypy 가 exit 1 이어도 AC 만 통과하면 `verdict: PASS` 가 나고
    `/sdd:close` 가 **테스트가 깨진 채로 PR 을 열었다.**

    저지 레이어가 구조적으로 없는 이 하네스에서 배치는 판정의 **절반**이다. 커버리지가
    이미 "새 스키마가 아니라 AC 레코드 1건" 으로 들어가는 것과 같은 방식을 쓴다.

    상태 매핑은 AC 레이어(`run_acs`)와 **같은 규칙**이다. 다르게 하면 같은 명령이 어느
    레이어에 실렸는지에 따라 다른 판정을 받는다.
    """
    records: List[Dict[str, Any]] = []
    for item in result.get("results") or []:
        name = str(item.get("name") or "batch")
        if name == COVERAGE_NAME:
            continue          # 커버리지는 자기 레코드로 따로 들어간다 — 두 번 세지 않는다
        entry = {"id": "BATCH:%s" % name, "class": "batch", "must_pass": True,
                 "cmd": item.get("cmd"), "log_path": item.get("log_path"),
                 "exit": item.get("exit"), "expect_exit": item.get("expect_exit")}
        if not item.get("ok"):
            entry.update(status=aggregate.AC_FAIL,
                         reason="exit %s ≠ expect_exit %s"
                                % (item.get("exit"), item.get("expect_exit")))
            records.append(entry)
            continue
        body = _read_log(item.get("log_path") or "") or item.get("tail") or ""
        vacuous = vacuity_reason(str(item.get("cmd") or ""), body,
                                 item.get("exit"), item.get("expect_exit"))
        if vacuous:
            entry.update(status=aggregate.AC_INCONCLUSIVE, reason=vacuous)
        else:
            entry.update(status=aggregate.AC_PASS,
                         reason="exit %s == expect_exit" % item.get("exit"))
        records.append(entry)
    return records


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
    wanted = set(only or ())
    results: List[Dict[str, Any]] = []
    degradations: List[str] = []
    for ac in acs or []:
        ident = str(ac.get("id") or "AC-?")
        entry = {"id": ident, "title": ac.get("title") or "", "class": ac.get("class"),
                 "must_pass": bool(ac.get("must_pass", True)), "cmd": ac.get("verify"),
                 "expect_exit": int(ac.get("expect_exit", 0) or 0), "exit": None,
                 "log_path": "", "tail": "",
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
                  config=cfg, name="ac-%s" % ident, timeout_s=timeout_s,
                  expect_exit=entry["expect_exit"])
        entry.update(exit=res["exit"], log_path=res["log_path"], tail=res["tail"],
                     ran=res.get("ran", False))
        degradations.extend(res.get("degradations", []))
        body = _read_log(res["log_path"]) or res["tail"]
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
    return {"results": results, "classes": classes, "gaps": gaps,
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


# ── 5섹션 verdict (A3) ──────────────────────────────────────────────────────
def evidence_entry(result: Dict[str, Any]) -> Dict[str, Any]:
    """Evidence 1건. 요약이 아니라 명령 + exit + 로그 경로 + verbatim tail 이다."""
    return {"cmd": result.get("cmd"), "exit": result.get("exit"),
            "path": result.get("log_path") or result.get("recorded") or "",
            "tail": (result.get("tail") or "")[-EVIDENCE_TAIL_BYTES:],
            "ran": bool(result.get("ran"))}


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


def baseline_from_tasks(root: str, tasks: Sequence[Any]) -> Dict[str, Any]:
    """완료된 태스크의 자식 회신에서 `baseline_delta` 3집합을 모은다.

    이 데이터는 **이미 디스크에 있다.** 구현 자식은 `prompts.TASK_RESULT` 스키마가
    `baseline_delta{resolved,persisting,regressions}` 를 **required** 로 요구하므로 반드시
    보고하고, `schedule._ledger` 가 그 회신을 통째로
    `.sdd/run/<run_id>/results/<TID>.json` 에 쓰고 `task["result_ref"]` 로 가리킨다.
    그런데 `cmd_verify` 는 그 파일을 한 번도 읽지 않고 `{"base_sha": …}` 를 넘겼고,
    렌더는 없는 키를 찾다 실패해 **항상 `Regression (0)` 을 사실로 주장했다.**

    합집합을 쓴다 — 태스크마다 자기가 건드린 범위를 보고하므로 겹치는 항목은 한 번만 센다.
    정렬은 출력 안정성을 위한 것이다(같은 입력이면 같은 리포트).

    **이 값은 자기 신고다.** `schedule` 이 write-set 을 다룰 때 "자기 신고는 근거가 아니다"
    라고 못박은 것과 같은 종류이므로, 여기서도 관측으로 위장하지 않는다 —
    `source` 를 함께 실어 렌더가 그 사실을 먼저 말하게 한다.
    """
    buckets: Dict[str, set] = {"resolved": set(), "persisting": set(), "regressions": set()}
    seen = 0
    for task in tasks or ():
        if not isinstance(task, dict):
            continue
        ref = str(task.get("result_ref") or "")
        if not ref:
            continue
        # `result_ref` 는 PROJECT 상대 경로다. 절대 경로가 들어와도 join 이 그대로 받는다.
        payload = io.read_json(os.path.join(root, ref), default=None)
        if not isinstance(payload, dict):
            continue                       # 파일이 지워졌거나 깨졌다 — 없는 것으로 센다
        delta = (payload.get("result") or {}).get("baseline_delta") \
            if isinstance(payload.get("result"), dict) else None
        if not isinstance(delta, dict):
            continue
        seen += 1
        for key in buckets:
            for item in delta.get(key) or ():
                text = " ".join(str(item).split())
                if text:
                    buckets[key].add(text)
    if not seen:
        return {"source": BASELINE_NONE}
    out: Dict[str, Any] = {"source": BASELINE_SELF_REPORTED, "tasks": seen}
    out.update({key: sorted(value) for key, value in buckets.items()})
    return out


def residual_risks(*, degradations: Sequence[Any] = (),
                   ac_records: Sequence[Any] = (),
                   coverage: Optional[Dict[str, Any]] = None) -> List[str]:
    """Residual-risk 섹션에 넣을 항목을 모은다. 원칙 하나: **측정하지 못한 것과 강등된 것.**

    `render_verdict` 의 Residual-risk 는 호출부(`runner.cmd_verify`)가 `residual=` 을 아예
    넘기지 않아 **언제나 "(없음)"** 을 냈다. 빈 Residual-risk 는 "잔여 위험이 없다" 는 강한
    주장인데, 아무것도 보지 않고 그렇게 렌더한 것이다 — 이 하네스가 금지하는 침묵 강등이다.

    셋을 본다. 전부 판정 시점에 이미 손에 있는 데이터다:
      - 강등 (`ctx.degradations` + 배치·AC 러너의 강등). 저지 패널 부재도 여기로 들어온다.
      - 집계에 넘어간 AC 레코드 중 결론이 안 난 것 — INCONCLUSIVE·UNVERIFIED 는 물론
        `--only-ac` 로 **선택되지 않아 돌지 않은** SKIPPED 도 포함한다. 안 돌린 AC 는
        통과한 AC 가 아니다.
      - 커버리지 게이트가 SKIPPED(꺼져 있음) 이거나 INCONCLUSIVE(파싱·실행 실패) 인 경우.

    FAIL 은 넣지 않는다 — 그것은 잔여 위험이 아니라 판정 그 자체이고 Claim 줄이 이미 말한다.
    """
    risks: List[str] = []

    def add(line: str) -> None:
        # 개행이 섞이면 `- ` 불릿 하나가 markdown 에서 여러 줄로 깨진다. 강등 메시지에는
        # 예외 문자열이 그대로 실려 오므로 공백으로 접는다.
        text = " ".join(str(line).split())
        if text and text not in risks:      # 배치와 AC 러너가 같은 강등을 각각 실어 올 수 있다
            risks.append(text)

    for item in degradations or ():
        if isinstance(item, dict):
            add("강등(%s): %s" % (item.get("kind") or "?", item.get("message") or ""))
        else:
            add("강등: %s" % item)

    unresolved = (aggregate.AC_INCONCLUSIVE, aggregate.AC_UNVERIFIED, COVERAGE_SKIPPED)
    for entry in ac_records or ():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id") or "") == COVERAGE_AC_ID:
            continue                        # 커버리지는 아래에서 한 줄로 낸다 — 두 번 세지 않는다
        status = str(entry.get("status") or "")
        if status in unresolved:
            add("%s 미해결(%s): %s" % (entry.get("id") or "AC-?", status,
                                       entry.get("reason") or "사유 없음"))

    if isinstance(coverage, dict) \
            and str(coverage.get("status") or "") in (COVERAGE_SKIPPED, aggregate.AC_INCONCLUSIVE):
        reason = " ".join(str(coverage.get("reason") or "사유 없음").split())
        # 커버리지 INCONCLUSIVE 는 `coverage_verdict` 가 같은 사유로 강등도 함께 올린다.
        # 두 줄로 내면 같은 말이 두 번 보인다. 꺼져 있을 때(SKIPPED)는 강등이 없으므로
        # 이 줄이 유일한 통로다.
        if not any(reason in line for line in risks):
            add("커버리지 미측정: %s" % reason)
    return risks


def render_verdict(verdict: Dict[str, Any], *, claim: str, evidence: Sequence[Dict[str, Any]],
                   baseline: Optional[Dict[str, Any]] = None, gaps: Sequence[str] = (),
                   residual: Sequence[str] = ()) -> str:
    """Claim / Evidence / Baseline-attribution / Gaps / Residual-risk 5섹션."""
    assert_evidence(evidence)
    base = baseline or {}
    lines = ["## Claim", claim.strip() or "(주장 없음)",
             "판정: %s" % aggregate.summarize(verdict), "", "## Evidence"]
    for entry in evidence:
        lines += ["- `%s` → exit %s  (로그: `%s`)"
                  % (entry["cmd"], entry["exit"], entry["path"]),
                  "```", str(entry["tail"]).rstrip(), "```"]
    lines += ["", "## Baseline-attribution"]
    # **출처를 먼저 말한다.** 이 섹션은 오래도록 `Resolved (0) / Persisting (0) /
    # Regression (0)` 을 냈는데, 그것은 "회귀가 없다" 가 아니라 "아무것도 보지 않았다" 였다.
    # 숫자만 있고 출처가 없으면 읽는 사람이 그 둘을 구별할 방법이 없다.
    note = BASELINE_SOURCES.get(str(base.get("source") or ""))
    if note:
        lines.append(note)
    # 출처가 없을 때는 3줄을 아예 내지 않는다. `Resolved (0)` 은 셌다는 뜻인데 세지 않았다.
    if str(base.get("source") or "") != BASELINE_NONE:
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
    risks = list(residual)
    lines += ["- " + str(r) for r in risks] if risks else ["- (없음)"]
    return "\n".join(lines) + "\n"


def runner_for(root: str, *, run_id: Optional[str] = None,
               config: Optional[dict] = None) -> Callable[..., Dict[str, Any]]:
    """`lib/schedule.py` 의 `VERIFY_RUNNER` 주입 슬롯에 맞는 어댑터.

    스케줄러는 `(cmd, cwd=, test_lease=, feature=, fresh=, timeout_s=)` 로 부르고
    `exit`/`tail` 키를 기대한다. `cwd`(워크트리 슬롯)가 곧 **검증 대상 트리**다.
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
