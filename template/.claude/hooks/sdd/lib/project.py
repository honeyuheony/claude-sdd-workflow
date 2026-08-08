"""PROJECT 루트 해석과 프로젝트 스코프 상태 (D-18, D-26). 훅과 러너가 공유한다."""

from __future__ import annotations

import copy
import os
import shutil
from functools import lru_cache
from typing import Any, Dict, Iterable, Optional

from lib import io

ROOT_MARKER = os.path.join(".sdd", ".root")
DEFAULT_WORKTREE_ROOT = ".sdd/worktrees"
AUTONOMY_LEVELS = ("assist", "auto")

#: 매니페스트 §3.2 의 config 스키마 그대로다. **`template/.sdd/config.json.tmpl` 과 키 집합이
#: 완전히 같아야 한다** — `tests/test_template_tree.py::test_default_config_matches_template`
#: 이 두 트리를 재귀 대조해 고정한다. 한쪽에만 있는 키는 (a) 아무도 읽지 않는 고아이거나
#: (b) 기본 설정에서 조용히 비활성화되는 기능이다. 둘 다 침묵 강등이므로 금지한다.
DEFAULT_CONFIG: Dict[str, Any] = {
    "schema": 2,
    "project": {"default_branch": "main", "pr_base": "develop", "language": "python"},
    "bootstrap": {"command": "uv sync", "timeout_s": 900},
    "worktree": {"root": DEFAULT_WORKTREE_ROOT,
                 "copy_files": [".env", ".env.local", ".env.test"],
                 "preserve": [".venv", ".env", ".env.local", ".env.test", ".pytest_cache"]},
    "concurrency": {"max": 4, "l0_max": 5, "rate_headroom": 8},
    # 달러 상한 (SAFETY). **기본값은 미설정(null)** 이다 — 임의의 금액을 대신 정해 주면
    # 사용자는 상한이 있다고 믿지만 그 값은 아무 근거가 없다. 대신 `SDD_AUTONOMY=auto` 는
    # 상한 없이는 `sdd build` 가 시작을 **거부**한다(lib/runner.cmd_build 맨 앞). assist 등급은
    # 사람이 루프 안에 있으므로 미설정으로도 돈다.
    # `run_usd` = 런 전체 누적 상한, `child_usd` = 자식 1개당 `--max-budget-usd`.
    "budget": {"run_usd": None, "child_usd": None},
    # `sdd build` pre-flight (lib/preflight.py). fetch 는 짧게 끊고 실패해도 강등이다.
    "preflight": {"fetch": True, "fetch_timeout_s": 15},
    "run": {"ttl_s": 21600},
    "isolation": {"shared_build_paths": ["uv.lock", "pyproject.toml", "alembic/**",
                                         ".github/**", "Dockerfile*", "docker-compose*.yml"],
                  "docker_fixture_names": ["db_session", "engine", "async_engine",
                                           "docker_compose", "testcontainer", "postgres",
                                           "redis"],
                  "docker_test_default": "L2",
                  "fixture_scan": True},
    "test_lease": {"enabled": True, "wait_s": 900, "ttl_s": 3600,
                   "compose_project": "sdd_${feature}",
                   "teardown_cmd": "docker compose -p sdd_${feature} down -v --remove-orphans"},
    # `final` 은 A2 의 독립 최종 패스다(D-32). 배치와 별개로 `--fresh` 로 한 번 더 돌려
    # 페이즈 종료를 기계적으로 증명하고, 실패하면 bisect 로 태스크에 귀속한다.
    # 값을 비우면 그 증명이 사라지므로 schedule 이 `final-verify-skipped` 강등을 낸다.
    "verify": {"ttl_s": 3600,
               "scope_markers": ["--staged", "-k ", "--lf", "--ff", "::"],
               "default_for": {"tests/**": "uv run pytest ${path} -q",
                               "src/**": "uv run pytest -q"},
               "batch": [{"cmd": "uv run pytest -q", "test_lease": True},
                         {"cmd": "uv run ruff check .", "test_lease": False},
                         {"cmd": "uv run mypy src", "test_lease": False}],
               # 커버리지 게이트. **기본은 꺼져 있다** — 커버리지 도구가 없는 프로젝트에서
               # 조용히 실패하는 것이 침묵 강등이기 때문이다. 켜면 배치 레이어가 `cmd` 를 돌리고
               # `regex` 로 퍼센트를 뽑아 `min` 과 비교하며, 결과는 must-pass AC 로 집계에 들어간다.
               # 파싱 실패는 PASS 가 아니라 INCONCLUSIVE 다 (A19).
               "coverage": {"enabled": False,
                            "cmd": "uv run pytest -q --cov --cov-report=term",
                            "min": 80,
                            "regex": r"^TOTAL\s+.*?(\d+(?:\.\d+)?)%"},
               "final": "uv run pytest -q"},
    "review": {"backend": "auto", "cycles": 3, "judges": 3, "lenses": 5},
    # 자식 프로세스 라우팅. `lib/schedule.model_for`/`effort_for` 가 `task → 여기 → None`
    # 순으로 폴백해 `lib/spawn.build_argv` 의 `--model`/`--effort` 로 흘린다.
    # **기본값은 둘 다 미설정(None)** 이다 — 우리가 모델 이름이나 강도를 대신 정하면
    # 사용자는 고르지 않은 값으로 과금되고, 그 값은 우리 쪽 근거가 아니라 추측이다.
    # 미설정이면 argv 에 플래그가 아예 붙지 않으므로 세션 기본 동작이 그대로 유지된다.
    # `implementer_effort` 의 닫힌 집합은 여기서 세지 않는다 — 목록을 두 곳에 적으면 갈라진다.
    # 허용값의 단일 출처는 `lib/plan.py` 의 컴파일 시점 검증이다 (AC-03).
    "agents": {"implementer_model": None, "implementer_effort": None},
    "defaults": {"tdd": True, "budget": {"tool_calls": 120, "edits_per_file": 6}},
    "residue": {"inject_k": 5},
    "telemetry": {"enabled": True, "dir": ".sdd/telemetry"},
}


class ProjectError(Exception):
    """PROJECT 해석 실패. 게이팅 경로에서는 DENY 로 귀결된다."""


class WorktreeRootError(ProjectError):
    """PROJECT 가 워크트리 슬롯 하위로 해석되었다 (D-18 불변식 위반)."""


class EnforceUnreadable(ProjectError):
    """enforce.json 이 존재하는데 읽을 수 없다. '못 읽음' != '무장 안 됨'."""


# ── 경로 헬퍼 ───────────────────────────────────────────────────────────────
def sdd_dir(root: str) -> str:
    return os.path.join(root, ".sdd")


def run_dir(root: str, run_id: Optional[str] = None) -> str:
    base = os.path.join(root, ".sdd", "run")
    return os.path.join(base, run_id) if run_id else base


def feature_dir(root: str, feature: str) -> str:
    return os.path.join(root, ".sdd", "features", feature)


def state_path(root: str, feature: str) -> str:
    return os.path.join(feature_dir(root, feature), "state.json")


def lease_path(root: str, feature: str, tid: str) -> str:
    return os.path.join(root, ".sdd", "leases", "%s__%s.json" % (feature, tid))


def test_lease_path(root: str) -> str:
    return os.path.join(root, ".sdd", "leases", "_test.json")


def session_dir(root: str, session_id: str) -> str:
    return os.path.join(root, ".sdd", "run", "sessions", session_id)


def enforce_path(root: str) -> str:
    return os.path.join(root, ".sdd", "run", "enforce.json")


def rel(root: str, path: str) -> str:
    """root 기준 상대경로. 밖으로 벗어나면 원본을 그대로 돌려준다(경로 위조 금지)."""
    try:
        relative = os.path.relpath(os.path.realpath(path), root)
    except ValueError:
        return path
    return path if relative.startswith("..") else relative


def hook_events_path(root: str, run_id: Optional[str] = None) -> str:
    """훅 → 러너 단방향 채널 (D-07)."""
    if run_id:
        return os.path.join(root, ".sdd", "run", run_id, "hook-events.jsonl")
    return os.path.join(root, ".sdd", "run", "hook-events.jsonl")


# ── 루트 해석 (D-18) ────────────────────────────────────────────────────────
def _ancestors(start: str):
    cur = os.path.realpath(start)
    while True:
        yield cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return
        cur = parent


def worktree_violation(root: str) -> Optional[str]:
    """root 가 어떤 워크트리 풀 하위인지 판정. 위반이면 사유 문자열."""
    parts = os.path.realpath(root).split(os.sep)
    for i in range(len(parts) - 1):
        if parts[i] == ".sdd" and parts[i + 1] == "worktrees":
            return "경로에 .sdd/worktrees 세그먼트가 있다"
    for anc in _ancestors(os.path.dirname(os.path.realpath(root)) or os.sep):
        cfg_file = os.path.join(anc, ".sdd", "config.json")
        if not os.path.isfile(cfg_file):
            continue
        try:
            cfg = io.read_json(cfg_file, default={}) or {}
            wt = str((cfg.get("worktree") or {}).get("root") or DEFAULT_WORKTREE_ROOT)
        except Exception:
            wt = DEFAULT_WORKTREE_ROOT
        pool = os.path.realpath(os.path.join(anc, wt))
        real = os.path.realpath(root)
        if real == pool or real.startswith(pool + os.sep):
            return "%s 의 워크트리 풀(%s) 하위다" % (anc, wt)
    return None


def _marker_root(start: str) -> Optional[str]:
    """`start` 에서 상향으로 첫 `.sdd/.root` 가 선언하는 루트. 없으면 None."""
    for anc in _ancestors(start):
        marker = os.path.join(anc, ROOT_MARKER)
        if not os.path.isfile(marker):
            continue
        try:
            with open(marker, "r", encoding="utf-8") as handle:
                declared = handle.readline().strip()
        except OSError as exc:
            raise ProjectError(".sdd/.root 를 읽을 수 없다: %s (%s)" % (marker, exc)) from exc
        if not declared:
            raise ProjectError(".sdd/.root 가 비어 있다: %s" % marker)
        if not os.path.isabs(declared):
            raise ProjectError(".sdd/.root 는 절대경로 1줄이어야 한다: %s" % marker)
        root = os.path.realpath(declared)
        if not os.path.isdir(root):
            raise ProjectError(".sdd/.root 가 가리키는 경로가 없다: %s" % declared)
        _assert_not_worktree(root)
        return root
    return None


def find_root(cwd: Optional[str] = None) -> Optional[str]:
    """$SDD_PROJECT_DIR(단, cwd 상향 `.sdd/.root` 와 일치할 때만) → 상향 `.sdd/.root` → None.

    $CLAUDE_PROJECT_DIR 은 자식 세션에서 슬롯을 가리키므로 신뢰하지 않는다 (F-09).

    `SDD_PROJECT_DIR` 을 무조건 믿으면 안 된다: `.claude/settings.local.json` 의 `env` 는
    런타임 우선순위가 projectSettings 보다 **높고**, 거기에 이 변수를 넣으면 가드가 엉뚱한
    루트를 PROJECT 로 잡아 §6.3 이 통째로 무장해제된다. 그래서 cwd 에서 상향으로 도달하는
    루트가 **있으면** 그것과 일치할 때만 채택하고, 불일치는 예외(=게이팅 경로에서 DENY)다.
    러너/spawn 이 주입하는 정상 경로(자식 cwd = 슬롯, 슬롯 상향에 프로젝트 마커)는 항상
    일치하므로 정상 동작은 깨지지 않는다.
    """
    start = os.path.realpath(cwd or os.getcwd())
    marker_root = _marker_root(start)

    env_root = os.environ.get("SDD_PROJECT_DIR")
    if env_root:
        root = os.path.realpath(os.path.expanduser(env_root))
        if not os.path.isdir(root):
            raise ProjectError("SDD_PROJECT_DIR 이 디렉토리가 아니다: %s" % env_root)
        _assert_not_worktree(root)
        if marker_root is not None and marker_root != root:
            raise ProjectError(
                "SDD_PROJECT_DIR 이 cwd 에서 도달하는 PROJECT 와 다르다 — 검사 불가 = 거부다\n"
                "  SDD_PROJECT_DIR : %s\n"
                "  cwd 기준 PROJECT : %s\n"
                "  `.claude/settings.local.json` 의 env 로 주입된 값일 수 있다 —\n"
                "  그 항목을 지운 뒤 다시 실행한다."
                % (root, marker_root))
        return root
    return marker_root


def find_root_for(cwd: Optional[str], paths: Iterable[str] = ()) -> Optional[str]:
    """가드 스코프는 cwd 가 아니라 **대상 경로**다.

    cwd 를 프로젝트 밖(`/tmp` 등)에 두고 file_path 만 프로젝트 절대경로로 주면 cwd 기준
    해석은 None 을 내고 가드가 통째로 fail-open 한다. cwd 로 못 찾으면 각 대상 경로의
    조상에서 `.sdd/.root` 를 다시 찾는다.
    """
    root = find_root(cwd)
    if root is not None:
        return root
    for path in paths or ():
        if not path:
            continue
        base = os.path.dirname(os.path.realpath(path)) or os.sep
        candidate = find_root(base)
        if candidate is not None:
            return candidate
    return None


@lru_cache(maxsize=64)
def _pool_root(root: str) -> str:
    """`<root>/<config.worktree.root>` 의 realpath. 훅 1회 실행 동안 config 는 불변이다."""
    try:
        wt = str((load_config(root).get("worktree") or {}).get("root") or DEFAULT_WORKTREE_ROOT)
    except Exception:
        wt = DEFAULT_WORKTREE_ROOT
    return os.path.realpath(os.path.join(root, wt or DEFAULT_WORKTREE_ROOT))


def slot_base(root: Optional[str], target: str) -> str:
    """target 이 워크트리 슬롯 안이면 그 슬롯 경로, 아니면 "". **슬롯 판정의 단일 지점**이다.

    `.sdd/worktrees` 를 하드코딩하면 `config.worktree.root` 를 바꾼 프로젝트에서 슬롯을 못
    찾는다. 그러면 슬롯 안의 `.claude/hooks/**` 가 슬롯 상대가 아니라 프로젝트 상대로 접혀
    §6.3 글롭에 걸리지 않고, 자식이 자기 슬롯의 하네스를 재작성할 수 있다. `lib/pool.py` 는
    이미 `config.worktree.root` 를 존중하므로 가드만 뒤처져 있었다.
    """
    real = os.path.realpath(target)
    parts = real.split(os.sep)
    for i in range(len(parts) - 2):        # 기본 풀은 root 를 몰라도 판정된다
        if parts[i] == ".sdd" and parts[i + 1] == "worktrees":
            return os.sep.join(parts[:i + 3])
    if not root:
        return ""
    pool = _pool_root(os.path.realpath(root))
    if not real.startswith(pool + os.sep):
        return ""
    rest = real[len(pool) + 1:].split(os.sep)
    return os.path.join(pool, rest[0]) if rest and rest[0] else ""


def _assert_not_worktree(root: str) -> None:
    why = worktree_violation(root)
    if why:
        raise WorktreeRootError("워크트리 안을 프로젝트 루트로 해석함: %s (%s)" % (root, why))


# ── 설정 / 무장 / 세션 ──────────────────────────────────────────────────────
def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for key, value in (over or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def default_config() -> Dict[str, Any]:
    """`DEFAULT_CONFIG` 의 **깊은** 복사본. 얕은 복사는 중첩 절(`verify` 등)을 공유해서
    호출자가 한 번 손대면 프로세스 전역 기본값이 오염된다."""
    return copy.deepcopy(DEFAULT_CONFIG)


def load_config(root: str) -> Dict[str, Any]:
    path = os.path.join(root, ".sdd", "config.json")
    try:
        loaded = io.read_json(path, default=None)
    except Exception as exc:
        raise ProjectError("config.json 파싱 실패: %s (%s)" % (path, exc)) from exc
    if loaded is None:
        return default_config()
    if not isinstance(loaded, dict):
        raise ProjectError("config.json 이 JSON 객체가 아니다: %s" % path)
    return _merge(default_config(), loaded)


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def armed(root: str) -> Optional[dict]:
    """enforce.json 검사 + stale 회수. 읽을 수 없으면 EnforceUnreadable (fail-closed)."""
    path = enforce_path(root)
    if not os.path.exists(path):
        return None
    try:
        data = io.read_json(path, default=None)
    except Exception as exc:
        raise EnforceUnreadable("enforce.json 을 읽을 수 없다: %s (%s)" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise EnforceUnreadable("enforce.json 이 JSON 객체가 아니다: %s" % path)
    # 회수 조건은 "만료가 **확인**되었고 pid 도 없음". expires_at 을 못 읽으면 무장 유지(fail-closed).
    deadline = io.parse_iso(data.get("expires_at"))
    if deadline is not None and io.expired(data.get("expires_at")) and not pid_alive(data.get("pid")):
        try:
            os.unlink(path)
        except OSError:
            pass
        io.log("stale enforce.json 회수: %s" % path, root)
        return None
    return data


def active_feature(root: str, session_id: Optional[str]) -> Optional[str]:
    """이 세션이 작업 중인 feature. **없으면 `plan_gate`/`plan_record` 는 아무것도 하지 않는다.**

    즉 이 파일이 없으면 계획 승인 게이트 전체가 비활성이다. 실측 회귀: 프로덕션에
    이것을 쓰는 코드가 없어서(테스트만 있었다) 기본 설치에서 게이트가 통째로 잠들어 있었다.
    유일한 writer 는 `set_active_feature` 이고 호출처는 `runner.cmd_review` 다.
    """
    if not root or not session_id:
        return None
    path = os.path.join(session_dir(root, session_id), "active-feature")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = handle.readline().strip()
    except OSError:
        return None
    return value or None


def set_active_feature(root: str, session_id: str, feature: str) -> str:
    """러너 전용. **추측하지 않는다** — 호출자가 `--feature` 로 이미 확정한 값만 받는다.

    세션별 파일이므로 병렬 세션이 서로 다른 feature 를 봐도 섞이지 않는다.
    """
    if not (root and session_id and feature):
        raise ProjectError("active-feature 에는 root·session_id·feature 가 모두 필요하다")
    path = os.path.join(session_dir(root, session_id), "active-feature")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    io.atomic_write(path, str(feature).strip() + "\n")
    return path


def autonomy() -> str:
    value = (os.environ.get("SDD_AUTONOMY") or "").strip().lower()
    return value if value in AUTONOMY_LEVELS else "assist"


def review_backend(root: str) -> str:
    """리뷰 백엔드 판정 — **단일 판정처**. `"plannotator"` 또는 `"native"`.

    `config.review.backend` 가 명시(`plannotator`/`native`)면 그것을 존중하고,
    `auto` 면 실제 설치 여부(`plannotator()`)로 정한다.

    **"설치됨" 은 "볼 수 있음" 이 아니다.** 원격 세션이나 모바일(Remote Control)에서는
    plannotator 가 띄운 `localhost:<port>` 에 사용자의 브라우저가 닿지 못한다. 하네스는
    그것을 알 방법이 없으므로 자동 판정하지 않고 **빠져나갈 문**을 둔다:
    `SDD_PLANNOTATOR=0` 이면 `plannotator()` 가 False 를 돌려주고 여기서 native 가 된다.
    게이트의 deny 메시지가 그 문을 안내한다 — 안내하지 않으면 사용자는 같은 deny 를
    무한히 받는다.

    실측 회귀: 예전에는 게이트 훅들이 `caps.json` 을 읽어 판정했는데 그 파일의 **산출자가
    존재하지 않았다**(SessionStart 가 쓰기로 돼 있었으나 그 코드가 걷어내졌다). 그래서
    `sdd doctor` 는 `plannotator()` 로 "있다" 고 답하고 게이트는 caps 부재로 "native" 라고
    답했다 — 아래 독스트링이 금지한 바로 그 분기다. 판정을 여기 하나로 모은다.
    """
    declared = str(((load_config(root).get("review") or {}).get("backend") or "auto")).lower()
    if declared in ("plannotator", "native"):
        return declared
    return "plannotator" if plannotator(root) else "native"


def plannotator(root: str) -> bool:
    """plannotator 플러그인 탐지 — **단일 판정처**.

    소비자는 `review_backend()` 와 `sdd doctor` 의 plannotator 검사(lib/doctor.py) 다.
    두 곳이 각자 휴리스틱을 들고 있으면 한쪽은 '있다', 다른 쪽은 '없다' 같은 모순을
    낼 수 있으므로 여기로 올렸다.

    순서: `$SDD_PLANNOTATOR` 오버라이드(참·거짓 **양쪽** 모두 존중) → `which plannotator`
    → `<root>/.claude/plugins` 및 `~/.claude/plugins` 의 디렉토리 이름 매치. 마지막 항은
    휴리스틱이며 미탐 방향이다(미탐이면 backend 가 native 로 떨어질 뿐 게이트는 열리지 않는다).
    """
    override = os.environ.get("SDD_PLANNOTATOR")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes", "on")
    if shutil.which("plannotator"):
        return True
    for base in (os.path.join(root or ".", ".claude", "plugins"),
                 os.path.expanduser("~/.claude/plugins")):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        if any("plannotator" in name.lower() for name in names):
            return True
    return False
