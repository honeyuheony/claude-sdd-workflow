"""`sdd doctor` / `sdd doctor --update` 구현 (매니페스트 §7 doctor.md, D-43/D-45/D-46/D-47).

`lib/runner.py` 에서 떼어낸 절단면이다. 러너의 나머지는 '상태를 읽고 lib 를 엮는' 조립층인데
doctor 는 **설치 자체를 검사하는** 코드라 의존 방향이 다르다(설정·훅 배선·파일 mode·매니페스트
드리프트·바이너리 존재). 러너는 `cmd_doctor`/`cmd_update` 두 이름만 다시 내보내고
(`sdd` 디스패처가 `getattr(runner, "cmd_doctor")` 로 찾는다) 검사 헬퍼는 전부 여기 있다.

계약은 러너와 같다.
- `cmd_*` 는 `(ctx) -> dict` 이고 반환 dict 가 그대로 JSON 1개로 stdout 에 나간다.
- 검사 레벨은 `ok | warn | fail` 3종이고 **fail 이 하나라도 있으면 `ok:false`** 다.
- 침묵 no-op 금지: `--update` 는 템플릿 소스를 모르면 성공을 가장하지 않고 `ok:false` 를 낸다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from lib import io, leases, project, schedule

if TYPE_CHECKING:  # 순환 import 방지 — 런타임에는 Ctx 를 duck-typing 으로만 쓴다
    from lib.runner import Ctx

# D-46 / D-47 예산 (tests/test_template_tree.py 와 같은 수치를 쓴다)
CLAUDE_MD_MAX, SKILL_MAX, CMD_MAX, AGENT_MAX = 4_000, 2_000, 1_500, 700
SESSION_START_BUDGET, ALWAYS_LOADED_MAX, ADOPTION_COST_MAX = 2_000, 10_500, 400

#: 축소판이 실제로 배선하는 훅 (`template/.claude/settings.json.tmpl` 의 실측값).
#: 관측용 Stop/StopFailure/SessionEnd/PreCompact 는 걷어냈고 SessionStart 브리핑만 남았다.
EXPECTED_HOOKS = {"PreToolUse": 3, "PostToolUse": 1, "SessionStart": 1}
EXPECTED_HOOK_TOTAL = sum(EXPECTED_HOOKS.values())
HOOK_CMD_PREFIX = "$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd-hook.sh "
#: 우리 훅 엔트리를 식별하는 유일한 표식 (`install.sh` 의 settings 병합과 같은 문자열).
#: 이것이 없는 command 는 **사용자의 훅**이고, 그것을 세면 정상 설치가 FAIL 로 뒤집힌다.
HOOK_CMD_MARK = "/hooks/sdd/sdd-hook.sh"
GITIGNORE_BEGIN, GITIGNORE_END = "# >>> sdd v2 >>>", "# <<< sdd v2 <<<"

#: `install.sh` 2절이 config 디렉토리 밖에서 끌어오며 이름이 바뀌는 파일들.
#: 키는 매니페스트의 config 상대 경로, 값은 템플릿 트리 상대 경로다.
REPO_TEMPLATE_SOURCES = {
    "hooks/sdd/repo-template/CLAUDE.md": "CLAUDE.md.tmpl",
    "hooks/sdd/repo-template/gitignore.fragment": ".gitignore.fragment",
    "hooks/sdd/repo-template/config.json": ".sdd/config.json.tmpl",
    "hooks/sdd/repo-template/glossary.md": ".sdd/glossary.md.tmpl",
    "hooks/sdd/repo-template/sdd-README.md": ".sdd/README.md",
    "hooks/sdd/repo-template/settings.json": ".claude/settings.json.tmpl",
}

# 합성 자기시험: §6.3 무조건 deny 대상이므로 무장 여부와 무관하게 반드시 deny 여야 한다.
SELFTEST_REL = ".claude/settings.json"

# 네이티브 리뷰 커맨드. 하네스는 자체 SAST 룰셋을 만들지 않고 이것을 쓴다.
# 부재는 **정보**다 — 게이트를 열지도 닫지도 않으므로 warn/fail 로 올리지 않는다.
NATIVE_REVIEW_COMMANDS = ("code-review", "security-review")


# ── 검사 헬퍼 ───────────────────────────────────────────────────────────────
def _check(checks: List[Dict[str, Any]], ident: str, level: str, message: str,
           **detail: Any) -> None:
    checks.append({"id": ident, "level": level, "message": message, "detail": detail})


def _frontmatter(path: str) -> Dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return {}
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    out: Dict[str, str] = {}
    key = None
    for raw in text[4:end].splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[:1] in (" ", "\t") and key:
            out[key] += " " + raw.strip()
            continue
        if ":" not in raw:
            continue
        key, _, value = raw.partition(":")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _desc_bytes(base: str, pattern: str, prefix: str = "") -> int:
    """`base` 아래 frontmatter `description` 의 바이트 합.

    **`base` 는 config 디렉토리 기준으로 넘겨라** (`config_dir` 참조). 예전에는 레포 루트와
    `.claude/…` 조각을 따로 받았는데, 유저 레벨 설치에서는 그 경로가 없어 세 항목이 전부 0 이
    됐다 — 예산이 초과한 채로 `ok` 를 냈다.
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(base):
        # 스킬은 이제 **1단**이라 `<CFG>/skills/` 아래에 남의 스킬도 함께 산다(F-37).
        # 접두로 거르지 않으면 사용자가 설치한 플러그인·개인 스킬의 description 이
        # 하네스 예산에 합산되어, **하네스를 아무리 줄여도 못 고치는 FAIL** 이 난다.
        if prefix and not os.path.basename(dirpath).startswith(prefix):
            continue
        for name in filenames:
            if pattern == "SKILL.md" and name != "SKILL.md":
                continue
            if pattern == "*.md" and not name.endswith(".md"):
                continue
            total += len(_frontmatter(os.path.join(dirpath, name)).get(
                "description", "").encode("utf-8"))
    return total


def config_dir(root: str) -> str:
    """설치기가 실제로 쓴 config 디렉토리.

    `install.sh` 는 **하나의 config 디렉토리**에만 쓰고 매니페스트도 그 안
    (`<CFG>/hooks/sdd/manifest.json`)에 둔다. doctor 가 `<repo>/.sdd/manifest.json` 을
    보던 동안에는 아무도 그 파일을 만들지 않아 깨끗한 설치에서도 manifest 검사가 늘 FAIL 했고
    `--update`(D-43) 경로가 통째로 죽어 있었다. 그래서 검사의 기준점을 여기 하나로 모은다 —
    `hooks`·`exec:*`·`manifest` 세 검사와 자기시험이 전부 이 값을 쓴다.

    프로젝트 스코프가 우선이다. 레포 안에 벤더링된 하네스가 있으면 그것이 이 레포에서
    실제로 로드되는 것이고, 유저 레벨 설치는 그 뒤에 온다. 어디에도 없으면 프로젝트 상대
    경로를 돌려준다 — "설치되지 않았다" 를 유저 홈의 남의 설치로 가리지 않기 위해서다.
    """
    local = os.path.join(root, ".claude")
    if os.path.isdir(os.path.join(local, "hooks", "sdd")):
        return local
    user = os.path.abspath(os.path.expanduser(
        os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude")))
    if os.path.isdir(os.path.join(user, "hooks", "sdd")):
        return user
    return local


def _sha256(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def _self_test(ctx: "Ctx") -> Dict[str, Any]:
    """합성 자기시험 — 정해진 payload 를 stdin 으로 먹여 deny JSON 이 stdout 에 나오는지."""
    # 유저 레벨 설치에서 실제로 실행되는 디스패처는 `<CFG>/hooks/sdd/sdd-hook.sh` 다.
    # 레포 안의 없는 경로를 때리면 "설치가 깨졌다" 가 아니라 "설치 위치를 잘못 봤다" 가 된다.
    dispatcher = os.path.join(config_dir(ctx.root), "hooks", "sdd", "sdd-hook.sh")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Write",
               "session_id": "sdd-doctor-selftest", "cwd": ctx.root,
               "tool_input": {"file_path": os.path.join(ctx.root, SELFTEST_REL),
                              "content": "doctor self-test"}}
    if not os.path.isfile(dispatcher):
        return {"ok": False, "reason": "디스패처가 없다: %s" % dispatcher}
    env = dict(os.environ, SDD_PROJECT_DIR=ctx.root, SDD_AUTONOMY="auto")
    env.pop("SDD_LEASE", None)
    try:
        proc = subprocess.run(["bash", dispatcher, "write-guard"], cwd=ctx.root, env=env,
                              input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "reason": "자기시험을 실행하지 못했다: %s" % exc}
    out = (proc.stdout or b"").decode("utf-8", "replace")
    try:
        decision = json.loads(out).get("hookSpecificOutput", {}).get("permissionDecision")
    except ValueError:
        decision = None
    ok = proc.returncode == 0 and decision == "deny"
    return {"ok": ok, "exit": proc.returncode, "decision": decision, "stdout": out[:600],
            "stderr": (proc.stderr or b"").decode("utf-8", "replace")[-400:],
            "target": SELFTEST_REL,
            "reason": None if ok else "write-guard 가 deny JSON 을 stdout 으로 내지 않았다"}


def _manifest_drift(ctx: "Ctx") -> Dict[str, Any]:
    # `files[].path` 는 **config 디렉토리 상대**다(`hooks/sdd/lib/io.py` 처럼).
    # 기준선을 `ctx.root` 로 잡으면 전부 `missing` 으로 세고 doctor 가 통째로 거짓말한다.
    base = config_dir(ctx.root)
    path = os.path.join(base, "hooks", "sdd", "manifest.json")
    doc = io.read_json(path, default=None)
    if not isinstance(doc, dict) or not doc.get("files"):
        return {"ok": False, "reason": "manifest.json 이 없거나 비어 있다 (install.sh 를 실행했나?)",
                "modified": [], "missing": [], "base": base,
                "path": project.rel(ctx.root, path)}
    modified: List[str] = []
    user_modified: List[str] = []
    missing: List[str] = []
    zones = [str(z) for z in (doc.get("user_zones") or [])]
    for entry in doc.get("files") or []:
        rel = str(entry.get("path") or "")
        if not rel:
            continue
        current = _sha256(os.path.join(base, rel))
        if current is None:
            missing.append(rel)
        elif entry.get("deployed_sha") and current != entry.get("deployed_sha"):
            # 사용자 소유 구역은 **고치라고 준 파일**이다. 그 변경을 드리프트로 세면
            # 경고가 상시 켜져 있게 되고, 상시 켜진 경고는 곧 무시된다.
            if entry.get("zone") == "user" or leases.match(rel, zones):
                user_modified.append(rel)
            else:
                modified.append(rel)
    return {"ok": not missing, "modified": modified, "user_modified": user_modified,
            "missing": missing, "base": base,
            "harness_version": doc.get("harness_version"),
            "user_zones": doc.get("user_zones") or [], "count": len(doc.get("files") or []),
            "path": project.rel(ctx.root, path)}


def _gitignore_block(ctx: "Ctx", repair: bool) -> Dict[str, Any]:
    path = os.path.join(ctx.root, ".gitignore")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            body = handle.read()
    except OSError:
        body = ""
    if GITIGNORE_BEGIN in body and GITIGNORE_END in body:
        return {"ok": True}
    if not repair:
        return {"ok": False, "reason": ".gitignore 에 sdd 마커 블록이 없다 (`--repair` 로 삽입)"}
    block = "\n".join([GITIGNORE_BEGIN, ".sdd/", GITIGNORE_END, ""])
    io.atomic_write(path, (body.rstrip("\n") + "\n\n" if body.strip() else "") + block)
    return {"ok": True, "repaired": True}


def _compose_orphans(ctx: "Ctx") -> Dict[str, Any]:
    if not shutil.which("docker"):
        return {"ok": True, "skipped": "docker 없음", "orphans": []}
    try:
        proc = subprocess.run(["docker", "compose", "ls", "--format", "json"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        rows = json.loads((proc.stdout or b"[]").decode("utf-8", "replace") or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"ok": True, "skipped": "docker compose ls 실패: %s" % exc, "orphans": []}
    orphans = [r.get("Name") for r in rows if str(r.get("Name") or "").startswith("sdd_")]
    return {"ok": not orphans, "orphans": orphans}


#: 하네스에서 **제거된** config 키 → 대신 무엇을 하라는 안내.
#:
#: `project._merge` 는 미지 키를 거부하지 않고 **보존만** 한다. 그래서 기능을 걷어내도
#: 사용자의 `.sdd/config.json` 에 키가 그대로 남고, 사용자는 그것이 여전히 동작한다고 믿는다 —
#: 켜 두었던 강제가 경고 한 줄 없이 사라지는 것이다. 이 하네스가 금지하는 침묵 강등이라
#: 제거할 때마다 여기 한 줄을 남긴다.
RETIRED_CONFIG_KEYS = {
    "verify.coverage":
        "커버리지 게이트는 제거됐다. `verify.batch` 에 "
        "`uv run pytest -q --cov --cov-fail-under=<임계>` 를 넣어라 — 배치 결과는 must-pass "
        "AC 로 집계에 들어가므로 미달은 그대로 FAIL 이다.",
}


def _retired_config(ctx: "Ctx") -> Dict[str, Any]:
    """사용자 config 에 남은 은퇴 키를 찾는다. **경고이지 실패가 아니다** — 아무 동작도
    하지 않을 뿐 하네스를 깨뜨리지는 않는다. 다만 조용히 두지는 않는다."""
    found = []
    for dotted in sorted(RETIRED_CONFIG_KEYS):
        node: Any = ctx.cfg
        for part in dotted.split("."):
            node = node.get(part) if isinstance(node, dict) else None
            if node is None:
                break
        if node is not None:
            found.append(dotted)
    return {"found": found,
            "hints": ["`%s` — %s" % (k, RETIRED_CONFIG_KEYS[k]) for k in found]}


def _name_conflicts(ctx: "Ctx") -> List[str]:
    """`sdd` 라는 이름이 이미 쓰이고 있는지 — 기준점은 **설치된 config 디렉토리**다."""
    out: List[str] = []
    cfg = config_dir(ctx.root)
    ours = os.path.realpath(os.path.join(cfg, "hooks", "sdd", "sdd"))
    found = shutil.which("sdd")
    if found and os.path.realpath(found) != ours:
        out.append("PATH 의 다른 `sdd` 실행파일: %s" % found)
    for rel in ("commands/sdd.md", "agents/sdd.md"):
        path = os.path.join(cfg, rel)
        if os.path.exists(path):
            out.append("이름 충돌: %s" % project.rel(ctx.root, path))
    # 스킬은 1단이라 충돌면이 `skills/sdd.md` 가 아니라 **`skills/sdd-<name>/`** 다(F-37).
    # 런타임은 템플릿 목록을 모르므로 접두만 보고, 껍데기만 남은 디렉토리를 보고한다 —
    # `--update` 가 옛 경로를 지우고 새 경로를 못 깔면 정확히 그 모양이 된다.
    skills = os.path.join(cfg, "skills")
    for name in sorted(os.listdir(skills)) if os.path.isdir(skills) else []:
        if name.startswith("sdd-") and not os.path.isfile(
                os.path.join(skills, name, "SKILL.md")):
            out.append("빈 스킬 디렉토리: %s" % project.rel(ctx.root, os.path.join(skills, name)))
    return out


def _native_reviews(ctx: "Ctx") -> Dict[str, Any]:
    """네이티브 `/code-review`·`/security-review` 가용성 — **정보성 검사**.

    두 커맨드는 `claude` CLI 내장이라 파일로 존재하지 않는 것이 정상이다. 그래서 여기서
    확인할 수 있는 것은 두 가지뿐이다: (a) CLI 가 있는가, (b) 프로젝트/사용자 커맨드 디렉토리에
    같은 이름의 파일이 있는가(오버라이드). 어느 쪽도 "이 버전에 그 커맨드가 실제로 있다"를
    증명하지 못하므로 **없다고 판정하지 않고 `info` 로 보고한다**. 게이트는 저지 패널과
    verify 배치가 잡고 있고, 리뷰 커맨드는 그 위의 사람용 절차다.
    """
    overrides: Dict[str, str] = {}
    for base in (os.path.join(ctx.root, ".claude", "commands"),
                 os.path.expanduser("~/.claude/commands")):
        for name in NATIVE_REVIEW_COMMANDS:
            path = os.path.join(base, "%s.md" % name)
            if name not in overrides and os.path.isfile(path):
                overrides[name] = path
    cli = shutil.which("claude")
    return {"ok": bool(cli) or len(overrides) == len(NATIVE_REVIEW_COMMANDS),
            "cli": cli, "overrides": overrides,
            "commands": list(NATIVE_REVIEW_COMMANDS),
            "note": "내장 커맨드라 파일로는 확인되지 않는다 — 실제 가용성은 세션에서 "
                    "`/code-review` 를 호출해 확인한다"}


def _adoption_cost(ctx: "Ctx") -> Dict[str, Any]:
    """D-47 채택 비용. **측정 대상은 타깃 레포다** — 그래서 부분 측정이 정상이다.

    `install.sh` 는 하네스의 `README.md`·`docs/` 를 타깃에 벤더링하지 않는다. 따라서
    설치된 레포에서 이 함수가 볼 수 있는 것은 커맨드 파일 수뿐이고 `quickstart` 는 0 이
    나온다. 그것은 "읽을 것이 없다"는 뜻이 아니라 **"여기서는 잴 수 없다"**는 뜻이다.
    두 숫자를 구분하지 않으면 예산이 스스로를 속인다 — `unmeasured` 가 그 구분이다.
    Quickstart 전체를 포함한 값은 하네스 레포에서 `tests/test_template_tree.py` 가 잰다.
    """
    quick, depth = 0, None
    readme = os.path.join(ctx.root, "README.md")
    try:
        with open(readme, "r", encoding="utf-8") as handle:
            for line in handle.read().splitlines():
                match = re.match(r"^(#+)\s", line)
                if match and depth is not None and len(match.group(1)) <= depth:
                    break
                if depth is not None:
                    quick += 1
                elif match and re.search(r"quickstart|빠른\s*시작", line, re.I):
                    depth = len(match.group(1))
    except OSError:
        pass
    required = 0
    docs = os.path.join(ctx.root, "docs")
    for name in sorted(os.listdir(docs)) if os.path.isdir(docs) else []:
        if not name.endswith(".md"):
            continue
        try:
            with open(os.path.join(docs, name), "r", encoding="utf-8") as handle:
                body = handle.read().splitlines()
        except OSError:
            continue
        if any("sdd:required-reading" in ln for ln in body[:20]):
            required += len(body)
    cmds = os.path.join(config_dir(ctx.root), "commands", "sdd")
    n_cmd = len([n for n in os.listdir(cmds) if n.endswith(".md")]) \
        if os.path.isdir(cmds) else 0
    unmeasured = []
    if not quick:
        unmeasured.append("README Quickstart (하네스 레포에만 있다)")
    if not os.path.isdir(os.path.join(ctx.root, "docs")):
        unmeasured.append("docs/ 필독 마커 (하네스 레포에만 있다)")
    return {"lines": quick + required + n_cmd, "quickstart": quick, "docs": required,
            "commands": n_cmd, "unmeasured": unmeasured}


# ── doctor ──────────────────────────────────────────────────────────────────
def cmd_doctor(ctx: "Ctx") -> Dict[str, Any]:
    repair = ctx.flag("repair")
    checks: List[Dict[str, Any]] = []

    _check(checks, "python", "ok" if sys.version_info >= (3, 9) else "fail",
           "python %d.%d" % sys.version_info[:2])
    # `uv` 는 "관련 기능만 강등" 이 아니다 — 이 하네스의 기본 `config.verify.*` 가 전부
    # `uv run …` 이라 부재하면 배치·AC·최종 독립 검증이 **전부** exit 127 로 죽는다.
    # 설치 직후 진단에 나오지 않으면 사용자는 첫 build 의 verify 실패를 하네스 버그로 읽는다.
    absent = {"uv": "없음 — 기본 `config.verify.*` 가 전부 `uv run …` 이라 검증이 exit 127 로 죽는다."
                    " uv 를 설치하거나 `.sdd/config.json` 의 verify 명령을 바꿔라"}
    for tool, level in (("claude", "fail"), ("git", "fail"),
                        ("uv", "warn"), ("gh", "warn"), ("docker", "warn")):
        found = shutil.which(tool)
        _check(checks, "bin:%s" % tool, "ok" if found else level,
               "%s %s" % (tool, "있음" if found
                          else absent.get(tool, "없음 — 관련 기능이 강등된다")), path=found)

    # 검사 기준점은 **설치기가 쓴 config 디렉토리** 하나다 (`config_dir` 의 docstring).
    cfg = config_dir(ctx.root)
    cfg_is_project = os.path.normpath(cfg) == os.path.normpath(
        os.path.join(ctx.root, ".claude"))
    # 프로젝트 스코프에서는 `$CLAUDE_PROJECT_DIR/.claude` 가 곧 config 디렉토리라 템플릿
    # 경로가 그대로 정답이고, 그 밖에서는 설치기가 절대 경로로 치환한다 — 같은 규칙을 쓴다.
    hook_prefix = (HOOK_CMD_PREFIX if cfg_is_project
                   else os.path.join(cfg, "hooks", "sdd", "sdd-hook.sh") + " ")
    settings = io.read_json(os.path.join(cfg, "settings.json"), default=None)
    if not isinstance(settings, dict):
        _check(checks, "hooks", "fail", "%s 를 읽을 수 없다"
               % project.rel(ctx.root, os.path.join(cfg, "settings.json")), config_dir=cfg)
    else:
        # **우리 엔트리만 센다.** settings.json 은 사용자와 공유하는 파일이고 병합도 남의 훅을
        # 보존하도록 설계돼 있다. 전체를 세면 자기 훅을 가진 레포 — 프로젝트 스코프의 주
        # 대상이 정확히 그런 레포다 — 가 정상 설치인데도 FAIL 로 뒤집힌다.
        ours = {ev: [h for g in groups for h in (g.get("hooks") or [])
                     if HOOK_CMD_MARK in str(h.get("command") or "")]
                for ev, groups in (settings.get("hooks") or {}).items()}
        got = {ev: len(hs) for ev, hs in ours.items() if hs}
        bad = [h.get("command") for hs in ours.values() for h in hs
               if not str(h.get("command") or "").startswith(hook_prefix)]
        wired = got == EXPECTED_HOOKS and not bad
        _check(checks, "hooks", "ok" if wired else "fail",
               "훅 배선 %s" % ("정상 %d개" % EXPECTED_HOOK_TOTAL if wired else "불일치"),
               expected=EXPECTED_HOOKS, got=got, bad_commands=bad,
               config_dir=cfg, command_prefix=hook_prefix,
               foreign=sum(len(g.get("hooks") or []) for groups in
                           (settings.get("hooks") or {}).values() for g in groups)
                       - sum(got.values()))
    # id 는 커맨드 문서가 부르는 **정본 경로**로 고정한다(init.md·doctor.md 가 이 id 를 적는다).
    # 실제로 검사하는 파일은 config 디렉토리 아래이며 `path` 에 그대로 싣는다.
    for rel, absent in ((".claude/hooks/sdd/sdd-hook.sh", "fail"),
                        (".claude/hooks/sdd/sdd", "fail"),
                        # statusline 은 게이팅 경로가 아니다 — 없어도 강제는 계속 동작한다.
                        (".claude/scripts/sdd-statusline.sh", "warn")):
        path = os.path.join(cfg, rel[len(".claude/"):])
        shown = project.rel(ctx.root, path)
        if not os.path.exists(path):
            _check(checks, "exec:%s" % rel, absent, "%s 가 없다" % shown, path=path)
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o111 != 0o111 and repair:
            os.chmod(path, 0o755)
            mode = 0o755
        _check(checks, "exec:%s" % rel, "ok" if mode & 0o111 else "fail",
               "%s mode %s" % (shown, oct(mode)), path=path)

    self_test = _self_test(ctx)
    _check(checks, "self-test", "ok" if self_test["ok"] else "fail",
           "합성 자기시험: write-guard 가 %s" % ("deny 를 냈다" if self_test["ok"]
                                             else "deny 를 내지 못했다"), **self_test)

    try:
        with open(os.path.join(ctx.root, "CLAUDE.md"), "rb") as handle:
            n_claude = len(handle.read())
    except OSError:
        n_claude = 0
    # 스킬은 **1단**이다 — `<CFG>/skills/<name>/SKILL.md`. 2단으로 두면 Claude Code 가
    # 발견하지 못한다(공식 문서의 경로 표). 그래서 `sdd-<name>` 접두로 구분한다.
    n_skill = _desc_bytes(os.path.join(cfg, "skills"), "SKILL.md", prefix="sdd-")
    n_cmd = _desc_bytes(os.path.join(cfg, "commands", "sdd"), "*.md")
    n_agent = _desc_bytes(os.path.join(cfg, "agents", "sdd"), "*.md")
    total = n_claude + n_skill + n_cmd + n_agent + SESSION_START_BUDGET
    _check(checks, "budget:always-loaded", "ok" if total <= ALWAYS_LOADED_MAX else "fail",
           "항상 로딩 %d B / %d B" % (total, ALWAYS_LOADED_MAX),
           claude_md=n_claude, skills=n_skill, commands=n_cmd, agents=n_agent,
           caps={"CLAUDE.md": CLAUDE_MD_MAX, "skills": SKILL_MAX, "commands": CMD_MAX,
                 "agents": AGENT_MAX})
    cost = _adoption_cost(ctx)
    _check(checks, "budget:adoption", "ok" if cost["lines"] <= ADOPTION_COST_MAX else "warn",
           "채택 비용 %d줄 / %d줄%s" % (cost["lines"], ADOPTION_COST_MAX,
                                    " — 부분 측정: %s 는 못 셌다" % ", ".join(cost["unmeasured"])
                                    if cost["unmeasured"] else ""), **cost)

    drift = _manifest_drift(ctx)
    _check(checks, "manifest", "ok" if drift["ok"] and not drift["modified"] else
           ("fail" if not drift["ok"] else "warn"),
           "manifest: 관리 파일 수정 %d건 / 유실 %d건 (사용자 구역 편집 %d건은 정상)"
           % (len(drift["modified"]), len(drift["missing"]),
              len(drift.get("user_modified") or [])),
           **drift)

    retired = _retired_config(ctx)
    _check(checks, "config:retired", "warn" if retired["found"] else "ok",
           "은퇴한 config 키 %d건%s" % (len(retired["found"]),
                                     " — 아무 동작도 하지 않는다" if retired["found"] else ""),
           **retired)

    backend = (ctx.cfg.get("review") or {}).get("backend")
    # 탐지는 `lib/project.plannotator` 단일 함수다 — SessionStart 의 caps.json 과 같은 답을 낸다.
    plannotator = project.plannotator(ctx.root)
    _check(checks, "plannotator",
           "warn" if (backend == "plannotator" and not plannotator) else "ok",
           "review.backend=%s, plannotator %s" % (backend, "탐지됨" if plannotator else "없음"),
           note="plannotator 백엔드는 프롬프트가 가능한 permission_mode 를 요구한다 — "
                "bypassPermissions 자식 세션에서는 강등된다")

    ignore = _gitignore_block(ctx, repair)
    _check(checks, "gitignore", "ok" if ignore["ok"] else "fail",
           ".gitignore 마커 블록%s" % (" (복구함)" if ignore.get("repaired") else ""), **ignore)

    try:
        armed = project.armed(ctx.root)
    except project.EnforceUnreadable as exc:
        armed, stale = None, None
        _check(checks, "enforce", "fail", "enforce.json 을 읽을 수 없다: %s" % exc)
    else:
        stale = bool(armed and not project.pid_alive(armed.get("pid")))
        if stale and repair:
            schedule.disarm(ctx.root, str(armed.get("run_id") or ""))
        _check(checks, "enforce", "warn" if stale else "ok",
               "무장 %s%s" % ("있음" if armed else "없음",
                             " — pid 부재(stale). 복구: `sdd build --abort`" if stale else ""),
               armed=armed)

    test_lease = io.read_json(project.test_lease_path(ctx.root), default=None)
    tl_stale = bool(isinstance(test_lease, dict) and io.expired(test_lease.get("expires_at")))
    if tl_stale and repair:
        leases.testlease_release(ctx.root, str(test_lease.get("feature") or ""),
                                 config=ctx.cfg, stale=True)
    _check(checks, "test-lease", "warn" if tl_stale else "ok",
           "test-lease %s" % ("stale (만료)" if tl_stale else "정상"), holder=test_lease)

    compose = _compose_orphans(ctx)
    _check(checks, "compose-orphans", "ok" if compose["ok"] else "warn",
           "고아 sdd_* compose 스택 %d건" % len(compose.get("orphans") or []), **compose)

    ceil = schedule.ceiling(ctx.root, ctx.cfg)
    _check(checks, "ceiling", "warn" if ceil["clamped"] else "ok",
           "nproc %s → CEILING %d (요청 %d, 구속 %s)"
           % (os.cpu_count(), ceil["value"], ceil["requested"], ",".join(ceil["binding"])),
           **ceil)

    autonomy = project.autonomy()
    # permissions 는 `sdd init` 이 **레포** settings 에 넣는다 — 설치 config 디렉토리가 아니다.
    # (유저 레벨 설치에서는 두 파일이 서로 다르다.)
    repo_settings = (settings if cfg_is_project else
                     io.read_json(os.path.join(ctx.root, ".claude", "settings.json"),
                                  default=None))
    ask = ((repo_settings or {}).get("permissions") or {}).get("ask") or []
    _check(checks, "unattended", "warn" if (autonomy == "auto" and ask) else "ok",
           "SDD_AUTONOMY=%s, ask 규칙 %d건%s"
           % (autonomy, len(ask),
              " — 무인 등급에서 프롬프트를 유발할 수 있다" if (autonomy == "auto" and ask) else ""),
           ask=ask)

    reviews = _native_reviews(ctx)
    _check(checks, "native-review", "ok" if reviews["ok"] else "info",
           "네이티브 리뷰 커맨드(/%s): %s"
           % (", /".join(NATIVE_REVIEW_COMMANDS),
              "claude CLI 있음" if reviews["cli"] else "claude CLI 없음 — 사용할 수 없다"),
           **reviews)

    conflict = _name_conflicts(ctx)
    _check(checks, "name-conflict", "warn" if conflict else "ok",
           "`sdd` 이름 충돌 %d건" % len(conflict), conflicts=conflict)

    out: Dict[str, Any] = {"ok": True, "root": ctx.root, "checks": checks,
                           "degradations": ctx.degradations}
    if ctx.flag("update"):
        out["update"] = cmd_update(ctx, drift)
        if not out["update"].get("ok"):
            _check(checks, "update", "fail", str(out["update"].get("error") or "업데이트 실패"))
    fails = [c for c in checks if c["level"] == "fail"]
    warns = [c for c in checks if c["level"] == "warn"]
    # `info` 는 ok 도 warn 도 아니다. ok 로 세면 "확인했다"는 거짓 주장이 되므로 따로 센다.
    infos = [c for c in checks if c["level"] == "info"]
    out["ok"] = not fails
    out["summary"] = {"fail": len(fails), "warn": len(warns), "info": len(infos),
                      "ok": len(checks) - len(fails) - len(warns) - len(infos)}
    out["failures"] = [c["id"] for c in fails]
    out["warnings"] = [c["id"] for c in warns]
    out["infos"] = [c["id"] for c in infos]
    return out


# ── doctor --update (D-43) ─────────────────────────────────────────────────
def cmd_update(ctx: "Ctx", drift: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """`current_sha == deployed_sha` 인 파일만 덮어쓴다. 사용자 수정본은 `.sdd-new` 병기."""
    info = drift or _manifest_drift(ctx)
    base = config_dir(ctx.root)
    mpath = os.path.join(base, "hooks", "sdd", "manifest.json")
    doc = io.read_json(mpath, default=None)
    if not isinstance(doc, dict):
        return {"ok": False, "error": "manifest.json 이 없다 — install.sh 를 먼저 실행하라",
                "classification": info}
    src = ctx.opt("from") or os.environ.get("SDD_TEMPLATE_DIR")
    if not src:
        return {"ok": False,
                "error": "템플릿 소스를 모른다 — `--from <하네스 레포>` 또는 $SDD_TEMPLATE_DIR 이 필요하다",
                "classification": info,
                "note": "수정본 판별은 이미 끝났다: modified=%d missing=%d"
                        % (len(info.get("modified") or []), len(info.get("missing") or []))}
    # 템플릿 트리는 `.claude/hooks/sdd/sdd-hook.sh` 를 가진 디렉토리다. ".claude 가 있으면
    # src 자체" 라는 어림짐작은 **하네스 레포 자신**에서 틀린다 — 이 레포도 자기 개발용
    # `.claude/settings.json` 을 갖고 있어서 src 를 트리로 오인하고, 그러면 아래 루프가
    # 모든 파일을 "템플릿에서 사라졌다" 로 읽어 설치본을 통째로 지운다(실측: 62개 삭제).
    tpl = ""
    for cand in (os.path.join(src, "template"), src):
        if os.path.isfile(os.path.join(cand, ".claude", "hooks", "sdd", "sdd-hook.sh")):
            tpl = cand
            break
    if not tpl:
        return {"ok": False,
                "error": "템플릿 트리를 찾을 수 없다 (.claude/hooks/sdd/sdd-hook.sh 가 없다): %s"
                         % src,
                "classification": info}
    zones = [str(z) for z in (doc.get("user_zones") or [])]
    updated: List[str] = []
    sidecars: List[str] = []
    removed: List[str] = []
    kept: List[str] = []

    # 원본 해석을 **먼저 전부** 끝낸다. 이 루프에는 파일을 지우는 가지가 있고, 그 가지의
    # 전제는 "템플릿에서 은퇴한 파일" 이다. 그 전제가 깨지는 방식은 하나뿐인데(트리를
    # 잘못 잡았다) 그때는 은퇴가 아니라 **전멸**이라서 한 파일씩 판단해서는 구별되지 않는다.
    # 은퇴는 몇 개고 오해는 전부다 — 과반이 원본을 잃었으면 한 글자도 건드리지 않는다.
    managed = [e for e in (doc.get("files") or [])
               if str(e.get("path") or "") and e.get("zone") != "user"
               and not leases.match(str(e.get("path")), zones)]
    sources = {str(e["path"]): _find_template_file(tpl, str(e["path"])) for e in managed}
    orphans = [rel for rel, s in sources.items() if s is None]
    if managed and len(orphans) * 2 > len(managed):
        return {"ok": False,
                "error": "템플릿 트리에서 관리 파일 %d/%d 의 원본을 찾지 못했다 — "
                         "트리를 잘못 잡았을 때의 증상이다. 아무것도 지우지 않았다."
                         % (len(orphans), len(managed)),
                "template": tpl, "base": base, "orphans": sorted(orphans)[:10],
                "classification": info}

    for entry in doc.get("files") or []:
        rel = str(entry.get("path") or "")
        if not rel or entry.get("zone") == "user" or leases.match(rel, zones):
            kept.append(rel)
            continue
        dest = os.path.join(base, rel)      # `files[].path` 는 config 디렉토리 상대다
        current = _sha256(dest)
        source = sources.get(rel)
        mode = int(str(entry.get("mode") or "644"), 8)
        if source is None:
            if current is not None and current == entry.get("deployed_sha"):
                try:
                    os.unlink(dest)
                    removed.append(rel)
                except OSError:
                    kept.append(rel)
            else:
                kept.append(rel)
            continue
        tsha = _sha256(source)
        if current == tsha:
            os.chmod(dest, mode)
            entry["template_sha"] = entry["deployed_sha"] = tsha
            continue
        if current is not None and current != entry.get("deployed_sha"):
            shutil.copyfile(source, dest + ".sdd-new")
            os.chmod(dest + ".sdd-new", mode)
            sidecars.append(rel)
            entry["template_sha"] = tsha
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(source, dest)
        os.chmod(dest, mode)
        entry["template_sha"] = entry["deployed_sha"] = tsha
        updated.append(rel)
    # 템플릿에 있는데 매니페스트가 모르는 것 = **신규**다. 이 가지가 없으면 새 파일이
    # 영원히 배포되지 않고, 이름이 바뀐 파일은 삭제만 되고 다시 생기지 않는다.
    known = {str(e.get("path") or "") for e in doc.get("files") or []}
    added: List[str] = []
    for rel, source in sorted(_template_files(tpl).items()):
        if rel in known or leases.match(rel, zones):
            continue
        dest = os.path.join(base, rel)
        mode = 0o755 if (rel.endswith(".sh") or os.path.basename(rel) == "sdd") else 0o644
        tsha = _sha256(source)
        current = _sha256(dest)
        if current is not None and current != tsha:
            # 매니페스트 밖인데 내용이 다르다 = 사용자가 놓아 둔 것이다. 덮지 않는다.
            shutil.copyfile(source, dest + ".sdd-new")
            os.chmod(dest + ".sdd-new", mode)
            sidecars.append(rel)
            continue
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(source, dest)
            os.chmod(dest, mode)
        except OSError:
            continue
        doc.setdefault("files", []).append(
            {"path": rel, "template_sha": tsha, "deployed_sha": tsha,
             "mode": "%o" % mode, "zone": "managed"})
        added.append(rel)

    doc["updated_at"] = io.now_iso()
    io.write_json(mpath, doc)
    return {"ok": True, "updated": updated, "added": added, "sidecars": sidecars,
            "removed": removed, "kept_user_zone": len(kept), "template": tpl, "base": base,
            "classification": info,
            "note": "사용자 수정본은 덮어쓰지 않고 `<path>.sdd-new` 로 병기했다"}


def _template_files(tpl: str) -> Dict[str, str]:
    """템플릿이 배치할 **config 상대 경로 → 원본 절대 경로** 전수. `install.sh` 1·2절과 같은 규칙.

    `cmd_update` 가 기존 매니페스트만 순회하면 **템플릿에 새로 생긴 파일이 영원히 설치되지
    않는다.** 그리고 파일 이름이 바뀌면(rename = 삭제 + 신규) 삭제 쪽만 일어나 사용자가
    그 기능을 통째로 잃는다 — 스킬 디렉토리를 1단으로 평탄화했을 때 실제로 그랬다:
    옛 경로 8개는 "템플릿에서 은퇴했다" 로 지워지고 새 경로는 매니페스트에 없어 설치되지
    않아 **스킬이 0개가 된다.** 과반 바닥도 8/62 라 발동하지 않는다.
    """
    out: Dict[str, str] = {}
    root = os.path.join(tpl, ".claude")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".pytest_cache")]
        for name in filenames:
            if name.endswith((".pyc", ".pyo", ".pyd")) or name == ".DS_Store":
                continue
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            if rel == "settings.json.tmpl":      # 병합 대상이라 배치하지 않는다
                continue
            out[rel] = os.path.join(dirpath, name)
    for rel, mapped in REPO_TEMPLATE_SOURCES.items():
        source = os.path.join(tpl, mapped)
        if os.path.isfile(source):
            out[rel] = source
    return out


def _find_template_file(tpl: str, rel: str) -> Optional[str]:
    """config 디렉토리 상대 경로 → 템플릿 트리의 원본 파일.

    `install.sh` 2절이 config 디렉토리 **밖에서** 끌어오는 6개는 이름이 바뀌므로 표로 건다.
    표가 없으면 `--update` 가 원본을 못 찾아 "템플릿에서 사라진 파일" 로 오인하고 지운다.
    """
    candidates = []
    mapped = REPO_TEMPLATE_SOURCES.get(rel)
    if mapped:
        candidates.append(os.path.join(tpl, mapped))
    candidates += [os.path.join(tpl, ".claude", rel), os.path.join(tpl, ".claude", rel + ".tmpl"),
                   os.path.join(tpl, rel), os.path.join(tpl, rel + ".tmpl")]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None
