"""자식 `claude -p` 드라이버 (D-03). 에이전트를 띄우는 유일한 방법이다.

죽은 위임을 성공으로 세지 않는다: 스폰 실패·타임아웃·비정상 종료·스키마 위반은 전부
`Proc.failed = True` 인 **명시적 실패 레코드**가 되며 조용히 버려지는 경로가 없다.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib import budget, io

CLI = os.environ.get("SDD_CLAUDE_BIN") or "claude"
DEFAULT_TIMEOUT_S = 3600.0
KILL_GRACE_S = 5.0
POLL_S = 0.05

# `--max-turns <turns>` 는 claude 2.1.222 `--help` 목록에 **없지만 실재한다**(숨은 옵션).
# 파서 프로브로 확인: `claude -p --max-turns low x` → "option '--max-turns <turns>' argument
# 'low' is invalid. must be a number". 숫자만 받는다.
SUPPORTS_MAX_TURNS = True

# `--max-budget-usd <amount>` 는 `--help` 에 **있다**(claude 2.1.222). "only works with
# --print" 이고 우리는 언제나 `-p` 로 띄운다. 값은 0 보다 큰 수만 받는다(실측 에러 메시지:
# "--max-budget-usd must be a positive number greater than 0").
SUPPORTS_MAX_BUDGET_USD = True

KIND_OK = "ok"
KIND_BUDGET = "budget-exhausted"
FAILURE_KINDS = ("spawn-failed", "timeout", "killed", "nonzero-exit",
                 "cli-error", "unparseable-output", "no-structured-output", KIND_BUDGET)

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


@dataclass
class Proc:
    """자식 1개. 회계 단위이며, 실패해도 사라지지 않는다."""

    key: str
    agent_type: str
    argv: Tuple[str, ...]
    cwd: str
    out_path: str
    err_path: str
    popen: Optional[subprocess.Popen] = None
    deadline: Optional[float] = None
    started_at: float = 0.0
    max_turns: Optional[int] = None
    max_budget_usd: Optional[float] = None
    # 라우팅으로 **선택된 셀**. `meta` 가 아니라 필드인 이유는 `record()` 가 원장 계약이기
    # 때문이다 — 어느 태스크가 왜 비쌌는지는 meta 의 선택적 키로 물으면 답이 흔들린다.
    # 미지정(None)도 값이다: "세션 기본 강도로 돌았다" 를 뜻하며 그대로 기록된다.
    model: Optional[str] = None
    effort: Optional[str] = None
    exit_code: Optional[int] = None
    kind: str = "running"
    summary: str = ""
    result: Optional[Any] = None
    envelope: Optional[Dict[str, Any]] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def pid(self) -> Optional[int]:
        return self.popen.pid if self.popen else None

    @property
    def done(self) -> bool:
        return self.kind != "running"

    @property
    def failed(self) -> bool:
        return self.done and self.kind != KIND_OK

    @property
    def elapsed_s(self) -> float:
        return max(0.0, time.time() - self.started_at)

    @property
    def cost_usd(self) -> Optional[float]:
        """이 자식이 실제로 쓴 돈. **모르면 0 이 아니라 None** 이다 (보수 계상은 원장 몫)."""
        return self.meta.get("total_cost_usd")

    def record(self) -> Dict[str, Any]:
        """실패도 성공과 같은 모양으로 원장에 남는다."""
        return {"key": self.key, "agent": self.agent_type, "kind": self.kind,
                "failed": self.failed, "exit": self.exit_code,
                "summary": self.summary, "elapsed_s": round(self.elapsed_s, 3),
                "cost_usd": self.cost_usd, "max_budget_usd": self.max_budget_usd,
                "model": self.model, "effort": self.effort,
                "stdout": self.out_path, "stderr": self.err_path,
                "cwd": self.cwd, "meta": self.meta}


PID_SUFFIX = ".pid.json"
# `/proc/<pid>/cmdline` 이 이 토큰을 포함할 때만 죽인다. pid 는 재사용되므로 잔재 pid 파일
# 하나가 무관한 프로세스를 죽이는 경로를 만들면 안 된다.
# ★ `--agent` 만으로는 너무 느슨하다 — 사용자가 손으로 띄운 `claude --agent foo` 나
#   **다른 런**의 자식까지 매치한다. 우리 자식은 언제나 `--agent sdd-<type>` 이고
#   환경에 `SDD_RUN_ID` 를 들고 있으므로, 지문은 (1) argv 토큰 + (2) run_id 두 겹이다.
PID_FINGERPRINT = "--agent sdd-"


def pidfile_dir(project_root: str, run_id: str) -> str:
    return os.path.join(project_root, ".sdd", "run", run_id, "spawn")


def _write_pidfile(path: str, proc: "Proc") -> None:
    """자식 pid 를 디스크에 남긴다 — 러너가 죽은 뒤 `sdd build --abort` 가 볼 유일한 단서다.

    자식은 `start_new_session=True` 로 뜨므로 러너의 프로세스 그룹에 SIGTERM 을 보내도
    닿지 않는다. 이 파일이 없으면 중단된 런의 자식이 리스도 없이 계속 살아 돈을 쓴다(실측).
    """
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"pid": proc.pid, "key": proc.key, "agent": proc.agent_type,
                       "cwd": proc.cwd, "run_id": proc.meta.get("run_id"),
                       "started_at": io.now_iso()}, handle)
    except OSError:
        pass


def _clear_pidfile(proc: "Proc") -> None:
    path = proc.meta.get("pidfile")
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _cmdline(pid: int) -> str:
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as handle:
            return handle.read().decode("utf-8", "replace").replace("\0", " ")
    except OSError:
        return ""


def _proc_run_id(pid: int) -> Optional[str]:
    """`/proc/<pid>/environ` 의 SDD_RUN_ID. 읽을 수 없으면 None(판정 보류)."""
    try:
        with open("/proc/%d/environ" % pid, "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    for item in raw.split("\0"):
        if item.startswith("SDD_RUN_ID="):
            return item[len("SDD_RUN_ID="):]
    return ""


def _fingerprint_reason(pid: int, data: Dict[str, Any], run_id: str) -> Optional[str]:
    """죽여도 되는 자식인가. 돌려주는 문자열이 있으면 **죽이지 않는** 사유다."""
    cmdline = _cmdline(pid)
    if not cmdline:
        return "already-gone"
    if PID_FINGERPRINT not in cmdline:
        return "skipped-fingerprint-mismatch"     # pid 재사용. 남의 프로세스를 죽이지 않는다
    holder = _proc_run_id(pid)
    if holder is not None and holder and str(holder) != str(run_id):
        return "skipped-other-run"                # 같은 지문이지만 **다른 런**의 자식이다
    return None


def kill_stray(project_root: str, run_id: str) -> List[Dict[str, Any]]:
    """런의 pid 파일을 훑어 살아 있는 자식을 프로세스 그룹째 끊는다.

    지문(`--agent`)이 맞는 것만 죽이고, 어긋나면 `skipped` 로 남긴다 — 침묵으로 접지 않는다.
    """
    out: List[Dict[str, Any]] = []
    base = pidfile_dir(project_root, run_id)
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not name.endswith(PID_SUFFIX):
            continue
        path = os.path.join(base, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            out.append({"file": name, "action": "unreadable"})
            continue
        pid = data.get("pid")
        record = {"file": name, "key": data.get("key"), "pid": pid}
        if not isinstance(pid, int) or pid <= 0:
            out.append(dict(record, action="no-pid"))
            continue
        reason = _fingerprint_reason(pid, data, run_id)
        if reason == "already-gone":
            out.append(dict(record, action=reason))
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        if reason:
            out.append(dict(record, action=reason))
            continue
        for sig, label in ((signal.SIGTERM, "sigterm"), (signal.SIGKILL, "sigkill")):
            try:
                os.killpg(os.getpgid(pid), sig)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, sig)
                except OSError:
                    break
            deadline = time.time() + (KILL_GRACE_S if sig == signal.SIGTERM else 1.0)
            while time.time() < deadline and _cmdline(pid):
                time.sleep(POLL_S)
            if not _cmdline(pid):
                record["action"] = label
                break
        else:
            record.setdefault("action", "survived")
        out.append(dict(record, action=record.get("action", "survived")))
        try:
            os.unlink(path)
        except OSError:
            pass
    return out


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _tail(path: str, limit: int = 800) -> str:
    return _read(path)[-limit:].strip()


def build_env(*, lease: Any = None, root: Optional[str] = None,
              project_root: Optional[str] = None, run_id: Optional[str] = None,
              tid: Optional[str] = None, evidence_dir: Optional[str] = None,
              base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """리스 바인딩 키는 cwd 가 아니라 환경변수다 (D-21/F-08)."""
    env = dict(os.environ if base is None else base)
    lease_path = getattr(lease, "path", lease) if lease is not None else None
    paths = {"SDD_LEASE": lease_path, "SDD_ROOT": root,
             "SDD_PROJECT_DIR": project_root, "SDD_EVIDENCE_DIR": evidence_dir}
    plain = {"SDD_RUN_ID": run_id, "SDD_TID": tid}
    for key, value in paths.items():
        if value:
            env[key] = os.path.abspath(os.path.expanduser(str(value)))
        else:
            env.pop(key, None)
    for key, value in plain.items():
        if value:
            env[key] = str(value)
        else:
            env.pop(key, None)
    # F-09: 자식은 CLAUDE_PROJECT_DIR 를 슬롯으로 새로 설정한다. 지우는 것으로 막을 수 없으므로
    # 우리 코드가 그 변수를 아예 신뢰하지 않는다(D-18). 여기서는 오해를 줄이려 제거만 한다.
    env.pop("CLAUDE_PROJECT_DIR", None)
    return env


def build_argv(agent_type: str, prompt: str, *, schema: Optional[Any] = None,
               max_turns: Optional[int] = None, model: Optional[str] = None,
               effort: Optional[str] = None, max_budget_usd: Optional[float] = None,
               add_dirs: Sequence[str] = (), cli: str = CLI) -> List[str]:
    if prompt.startswith("-"):
        raise ValueError("프롬프트가 '-' 로 시작하면 CLI 플래그로 오인된다")
    argv = [cli, "-p", "--agent", "sdd-%s" % agent_type,
            "--output-format", "json", "--permission-mode", "bypassPermissions"]
    if schema is not None:
        argv += ["--json-schema",
                 schema if isinstance(schema, str)
                 else json.dumps(schema, ensure_ascii=False, separators=(",", ":"))]
    if SUPPORTS_MAX_TURNS and max_turns:
        argv += ["--max-turns", str(int(max_turns))]
    # 달러 상한은 **CLI 가 스스로 끊는다**. 러너가 죽어도 이 상한은 살아 있다.
    cap = budget.amount(max_budget_usd)
    if SUPPORTS_MAX_BUDGET_USD and cap is not None and cap >= budget.MIN_CAP_USD:
        argv += ["--max-budget-usd", budget.format_usd(cap)]
    if model:
        argv += ["--model", str(model)]
    if effort:
        argv += ["--effort", str(effort)]
    for directory in add_dirs:
        if directory:
            # ★ `--add-dir` 는 **가변 인자**다(claude 2.1.222 실측). 두 토큰으로 쓰면 뒤에
            # 오는 위치 인자(프롬프트)까지 디렉토리로 삼켜서 자식이
            # "Input must be provided ... when using --print" 로 즉사한다.
            # `--add-dir=<v>` 단일 토큰은 삼킬 수 없다.
            argv.append("--add-dir=%s" % directory)
    argv.append(prompt)
    return argv


def agent(type: str, cwd: str, lease: Any = None, prompt: str = "", schema: Any = None,
          max_turns: Optional[int] = None, model: Optional[str] = None,
          effort: Optional[str] = None, *, key: Optional[str] = None,
          max_budget_usd: Optional[float] = None,
          project_root: Optional[str] = None, run_id: Optional[str] = None,
          tid: Optional[str] = None, evidence_dir: Optional[str] = None,
          timeout_s: float = DEFAULT_TIMEOUT_S, log_dir: Optional[str] = None,
          cli: str = CLI) -> Proc:
    """자식 `claude -p` 를 띄운다. 실패해도 예외가 아니라 Proc 을 돌려준다."""
    slot = os.path.realpath(cwd)
    ident = key or tid or type
    directory = log_dir or os.path.join(project_root or slot, ".sdd", "run",
                                        run_id or "adhoc", "spawn")
    os.makedirs(directory, exist_ok=True)
    out_path = os.path.join(directory, "%s.out.json" % ident)
    err_path = os.path.join(directory, "%s.err.log" % ident)
    add_dirs = []
    if evidence_dir and not os.path.realpath(evidence_dir).startswith(slot + os.sep):
        add_dirs.append(evidence_dir)  # 증거 디렉토리는 PROJECT 절대경로다 (D-06)
    cap = budget.amount(max_budget_usd)
    argv = build_argv(type, prompt, schema=schema, max_turns=max_turns, model=model,
                      effort=effort, max_budget_usd=cap, add_dirs=add_dirs, cli=cli)
    proc = Proc(key=ident, agent_type=type, argv=tuple(argv), cwd=slot,
                out_path=out_path, err_path=err_path, started_at=time.time(),
                max_turns=max_turns, max_budget_usd=cap,
                model=model or None, effort=effort or None,
                meta={"max_turns": max_turns, "max_budget_usd": cap, "run_id": run_id})
    env = build_env(lease=lease, root=slot, project_root=project_root, run_id=run_id,
                    tid=tid, evidence_dir=evidence_dir)
    try:
        out_handle = open(out_path, "wb")
        err_handle = open(err_path, "wb")
    except OSError as exc:
        return _finish(proc, None, "spawn-failed", "로그 파일을 열 수 없다: %s" % exc)
    try:
        # stdin=DEVNULL: 없으면 런타임이 3초 기다린 뒤 경고를 낸다.
        proc.popen = subprocess.Popen(argv, cwd=slot, env=env, stdin=subprocess.DEVNULL,
                                      stdout=out_handle, stderr=err_handle, start_new_session=True)
    except (FileNotFoundError, OSError) as exc:
        return _finish(proc, None, "spawn-failed", "claude 를 실행할 수 없다: %s" % exc)
    finally:
        out_handle.close()
        err_handle.close()
    proc.deadline = time.time() + float(timeout_s) if timeout_s else None
    proc.started_at = time.time()
    proc.meta["pidfile"] = os.path.join(directory, "%s%s" % (ident, PID_SUFFIX))
    proc.meta["pid"] = proc.pid
    _write_pidfile(proc.meta["pidfile"], proc)
    return proc


# ── 수확 ────────────────────────────────────────────────────────────────────
def _finish(proc: Proc, exit_code: Optional[int], kind: str, summary: str) -> Proc:
    proc.exit_code = exit_code
    proc.kind = kind
    proc.summary = summary
    return proc


def parse_output(text: str) -> Tuple[Optional[Any], Optional[Dict[str, Any]], Optional[str]]:
    """`--output-format json` 봉투에서 구조화 결과를 꺼낸다. (result, envelope, error)."""
    raw = (text or "").strip()
    if not raw:
        return None, None, "자식이 stdout 에 아무것도 쓰지 않았다"
    try:
        envelope = json.loads(raw)
    except ValueError as exc:
        return None, None, "출력이 JSON 이 아니다: %s" % exc
    if not isinstance(envelope, dict):
        return None, None, "출력 봉투가 JSON 객체가 아니다"
    if envelope.get("is_error") or (envelope.get("subtype") not in (None, "success")):
        return None, envelope, "자식 CLI 가 오류로 끝났다: subtype=%s" % envelope.get("subtype")
    for field_name in ("structured_output", "structuredOutput"):
        value = envelope.get(field_name)
        if isinstance(value, (dict, list)):
            return value, envelope, None
    body = envelope.get("result")
    if isinstance(body, (dict, list)):
        return body, envelope, None
    if isinstance(body, str) and body.strip():
        candidate = body.strip()
        fenced = _FENCE.search(candidate)
        if fenced:
            candidate = fenced.group(1).strip()
        parsed = _loads_lenient(candidate)
        if parsed is not None:
            return parsed, envelope, None
        return None, envelope, "result 본문이 JSON 이 아니다 (스키마 위반)"
    return None, envelope, "구조화 결과가 없다"


def _loads_lenient(candidate: str) -> Optional[Any]:
    """JSON 을 꺼낸다. 앞뒤에 붙은 산문을 **버린다**.

    실측(빌드 1회에 자식 4개 중 2개): 모델이 스키마 제목을 펜스 **안**에 넣었다.

        ```json
        TASK_RESULT
        {"tid": "T003", "status": "done", …}
        ```

    작업 자체는 완결돼 있었는데(파일 기록·RED 증거 포함) 이 한 줄 때문에 결과가 통째로
    폐기됐다. 자식 하나가 $0.75 다. `--json-schema` 는 CLI 가 강제해 주지 않으므로(F-23)
    관대함의 비용과 엄격함의 비용을 견주면 여기서는 관대한 쪽이 옳다 —
    **형식이 아니라 내용을 검증하는 것은 러너가 파싱 뒤에 어차피 한다.**

    다만 관대함에 바닥을 둔다: 바깥 괄호 쌍 하나만 본다. 여러 객체를 이어 붙였거나
    괄호가 안 맞으면 `None` 이고 그것은 스키마 위반이다. 추측으로 복구하지 않는다.
    """
    try:
        return json.loads(candidate)
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = candidate.find(opener), candidate.rfind(closer)
        if start < 0 or end <= start:
            continue
        try:
            return json.loads(candidate[start:end + 1])
        except ValueError:
            continue
    return None


def reap(proc: Proc, exit_code: int) -> Proc:
    """종료된 자식을 회계한다. 여기서만 kind 가 확정된다."""
    _clear_pidfile(proc)                 # 끝난 자식의 pid 파일은 잔재다 (abort 의 오탐 방지)
    if exit_code < 0:
        return _finish(proc, exit_code, "killed",
                       "시그널 %d 로 죽었다: %s" % (-exit_code, _tail(proc.err_path, 300)))
    result, envelope, error = parse_output(_read(proc.out_path))
    proc.envelope = envelope
    # ★ 회계는 **성공 경로 전용이 아니다**. 상한에 닿아 죽은 자식도, 스키마를 어긴 자식도
    #   돈은 이미 썼고 봉투에 `total_cost_usd` 가 실려 온다(실측). 아래 분기들보다 먼저
    #   기록하지 않으면 실패한 자식의 비용이 조용히 사라져 런 상한이 뚫린다.
    if envelope:
        proc.meta["num_turns"] = envelope.get("num_turns")
        proc.meta["session_id"] = envelope.get("session_id")
        proc.meta["total_cost_usd"] = budget.cost_of(envelope)
        proc.meta["budget_exhausted"] = budget.child_exhausted(envelope)
    if envelope and budget.child_exhausted(envelope):
        # 상한 도달은 `--print` 에서 **exit 0** 으로 온다. cli-error 로 뭉뚱그리면
        # "왜 멈췄나" 가 사라진다 — 전용 kind 로 남긴다.
        return _finish(proc, exit_code, KIND_BUDGET,
                       "자식이 --max-budget-usd 상한에 닿았다 (소비 $%s): %s"
                       % (proc.meta.get("total_cost_usd"),
                          "; ".join(str(e) for e in (envelope.get("errors") or []))[:200]))
    if exit_code != 0 and result is None:
        return _finish(proc, exit_code, "nonzero-exit",
                       "exit %d: %s" % (exit_code, _tail(proc.err_path, 400) or (error or "")))
    if error:
        kind = "cli-error" if (envelope and envelope.get("is_error")) else (
            "no-structured-output" if result is None and envelope else "unparseable-output")
        return _finish(proc, exit_code, kind, error)
    proc.result = result
    return _finish(proc, exit_code, KIND_OK, "ok")


def _kill(proc: Proc) -> None:
    popen = proc.popen
    if popen is None:
        return
    try:
        os.killpg(os.getpgid(popen.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            popen.terminate()
        except OSError:
            pass
    deadline = time.time() + KILL_GRACE_S
    while time.time() < deadline:
        if _poll_pid(popen) is not None:
            return
        time.sleep(POLL_S)
    try:
        os.killpg(os.getpgid(popen.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            popen.kill()
        except OSError:
            pass
    _poll_pid(popen, block=True)


def _poll_pid(popen: subprocess.Popen, block: bool = False) -> Optional[int]:
    """os.waitpid 로 직접 수확하고 Popen 에 결과를 되돌려 놓는다(이중 wait 방지)."""
    if popen.returncode is not None:
        return popen.returncode
    try:
        pid, status = os.waitpid(popen.pid, 0 if block else os.WNOHANG)
    except ChildProcessError:
        popen.returncode = popen.returncode if popen.returncode is not None else -1
        return popen.returncode
    if pid == 0:
        return None
    popen.returncode = os.waitstatus_to_exitcode(status)
    return popen.returncode


def wait_first(active: Dict[str, Proc]) -> Tuple[str, Proc]:
    """가장 먼저 끝난 자식을 돌려준다. 웨이브 배리어가 아니다."""
    if not active:
        raise ValueError("wait_first 에 빈 집합이 들어왔다")
    for key, proc in list(active.items()):
        if proc.done:
            return key, proc
    while True:
        now = time.time()
        for key, proc in list(active.items()):
            if proc.popen is None:
                return key, _finish(proc, None, "spawn-failed", proc.summary or "자식이 없다")
            code = _poll_pid(proc.popen)
            if code is not None:
                return key, reap(proc, code)
            if proc.deadline and now > proc.deadline:
                _kill(proc)
                # 타임아웃은 `reap` 을 타지 않는다 → pid 파일을 여기서 지우지 않으면 잔재가
                # 남아 다음 `--abort` 가 **재사용된 pid** 를 우리 자식으로 오인한다.
                _clear_pidfile(proc)
                return key, _finish(proc, proc.popen.returncode, "timeout",
                                    "타임아웃 %.0fs 초과 후 강제 종료" % proc.elapsed_s)
        time.sleep(POLL_S)


def parallel(specs: Sequence[Dict[str, Any]], ceiling: int = 4) -> List[Proc]:
    """specs 각각을 agent(**spec) 로 띄우고 전부 수확한다. 실패도 결과 목록에 남는다.

    key 는 `active` dict 의 유일 키이자 로그 파일 이름이다. 중복을 허용하면 먼저 뜬 자식이
    dict 에서 밀려나 **영원히 wait 되지 않고**(고아) 로그가 서로 덮어써진다. 스폰 **전에** 막는다.
    """
    queue: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for index, raw in enumerate(specs):
        spec = dict(raw)
        spec.setdefault("key", spec.get("tid") or "job-%d" % index)
        key = str(spec["key"])
        if key in seen:
            raise ValueError("spawn.parallel 에 중복 key 가 있다: %r (spec #%d 와 #%d)"
                             % (key, seen[key], index))
        seen[key] = index
        queue.append(spec)
    active: Dict[str, Proc] = {}
    done: List[Proc] = []
    while queue or active:
        while queue and len(active) < max(1, int(ceiling)):
            spec = queue.pop(0)
            proc = agent(**spec)
            if proc.done:  # 스폰 실패는 즉시 실패 레코드로 확정된다
                done.append(proc)
                continue
            active[proc.key] = proc
        if not active:
            continue
        key, proc = wait_first(active)
        del active[key]
        done.append(proc)
    return done


def log_records(procs: Sequence[Proc], path: str) -> None:
    for proc in procs:
        io.append_event(path, {"type": "spawn", "at": io.now_iso(), **proc.record()})
