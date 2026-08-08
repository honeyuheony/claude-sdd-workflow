#!/usr/bin/env bash
# SDD v2 설치 스크립트. python3 표준 라이브러리만 쓰며 jq 에 의존하지 않는다.
#
# 이 스크립트는 **하나의 config 디렉토리**에만 쓴다. 어느 디렉토리인지는 인자가 정한다.
#
#   install.sh                 → 유저 레벨. `$CLAUDE_CONFIG_DIR` 또는 `~/.claude`
#   install.sh <레포>          → 프로젝트 스코프 벤더링. `<레포>/.claude`
#   install.sh --config-dir P  → P 를 config 디렉토리로 그대로 쓴다
#
# 어느 모드든 **레포의 `.sdd/`·`specs/`·`.gitignore`·`CLAUDE.md` 는 건드리지 않는다**.
# 그 준비는 `sdd init` 의 몫이다 — 설치 뒤 레포 최상위에서 한 번 돌려야 한다.
#
# 두 모드의 차이는 하나뿐이다: **커맨드·스킬 문서가 부르는 `.claude/hooks/sdd/sdd` 는
# 프로젝트 상대 경로다.** 프로젝트 스코프로 설치해야 그 경로가 실제로 생긴다
# (`doctor` 의 `exec:.claude/hooks/sdd/*` 검사도 레포 안을 본다).
# 유저 레벨은 `/sdd:` 커맨드가 어느 레포에서나 보이는 대신 그 경로가 생기지 않으므로,
# 러너를 부를 때 `$CLAUDE_CONFIG_DIR/hooks/sdd/sdd` 절대 경로를 써야 한다.
#
# 어느 모드든 안전한 이유는 게이팅 훅 셋(write-guard/bash-guard/plan-gate)이 `.sdd/.root` 를
# 못 찾으면 조용히 통과하기 때문이다(`write_guard.py:247`, `bash_guard.py:508`, `plan_gate.py:105`).
# 즉 SDD 를 안 쓰는 레포에서 훅은 아무것도 하지 않는다.
set -euo pipefail

HARNESS_VERSION="2.0.0"

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TPL="$SRC/template"
CFG="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
# SCOPE 가 곧 "대상이 정해졌는가" 다 — `user` 는 아무도 지정하지 않은 기본값이다.
# 별도의 CFG_SET 플래그를 두면 둘이 어긋날 수 있고, 한쪽만 세팅하는 실수가 조용히 통과한다.
DRY=0; FORCE=0; SCOPE="user"

usage() {
  cat <<'EOF'
사용법: install.sh [<레포 경로>] [--dry-run] [--force] [--config-dir <경로>]

  <레포 경로>        프로젝트 스코프 설치. 그 레포의 `<레포>/.claude/` 에 배치한다.
                     커맨드 문서가 부르는 `.claude/hooks/sdd/sdd` 가 실제로 생기는 모드다.
  --dry-run          아무것도 쓰지 않고 무엇을 할지만 출력한다.
  --force            사용자가 수정한 관리 파일도 덮어쓴다.
  --config-dir <경로> config 디렉토리를 직접 지정한다. 위치 인자와 함께 쓸 수 없다.

  인자가 없으면 유저 레벨: $CLAUDE_CONFIG_DIR 또는 ~/.claude

설치 위치 (<CFG> = 위에서 정해진 config 디렉토리):
  <CFG>/commands/sdd/   <CFG>/skills/sdd/   <CFG>/agents/sdd/
  <CFG>/hooks/sdd/      <CFG>/scripts/
  <CFG>/settings.json   ← hooks/env/statusLine 만 병합한다 (덮어쓰지 않는다)

이 스크립트는 레포의 `.sdd/`·`specs/`·`.gitignore`·`CLAUDE.md` 를 만들지 않는다.
설치 후 레포 최상위에서 반드시 한 번:
  <CFG>/hooks/sdd/sdd init

종료 코드: 0 정상 / 1 인자 오류 / 2 템플릿 없음 / 3 python3 없음 / 4 claude 실행파일 없음
EOF
}
say()  { printf '%s\n' "$*"; }
err()  { printf '%s\n' "$*" >&2; }
die()  { err "오류: $1"; exit "$2"; }
# 인자 오류는 전부 사용법을 함께 낸다. 인자 순서에 따라 사용법이 나오기도 하고 안 나오기도 하면
# 사용자는 그 차이를 자기 실수의 단서로 오해한다.
die_usage() { err "오류: $1"; usage >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)    DRY=1 ;;
    --force)      FORCE=1 ;;
    --config-dir) shift; [ $# -gt 0 ] || die_usage "--config-dir 에 경로가 필요하다"
                  [ "$SCOPE" = user ] || die_usage "설치 대상이 이미 정해졌다: $CFG"
                  CFG="$1"; SCOPE="explicit" ;;
    -h|--help)    usage; exit 0 ;;
    # 위치 인자 = **레포 경로**. 그 레포에 프로젝트 스코프로 벤더링한다.
    # `install.sh .` / `install.sh "$PWD"` 가 README·commands/sdd/init.md 가 안내하는 형태다.
    *)            [ "$SCOPE" = user ] || die_usage "설치 대상이 이미 정해졌다: $CFG"
                  [ -d "$1" ] || die_usage "알 수 없는 인자: $1 (디렉토리가 아니다)"
                  CFG="$1/.claude"; SCOPE="project" ;;
  esac
  shift
done

# --- 사전 검사 (전부 통과해야 한 글자도 쓰지 않는다) -------------------------
[ -d "$TPL" ] || die "템플릿 트리를 찾을 수 없다: $TPL" 2
command -v python3 >/dev/null 2>&1 || die "python3 가 없다. 훅과 러너 전체가 python3 로 동작한다." 3
PY=python3
command -v claude >/dev/null 2>&1 || die "claude 실행파일이 없다. 러너가 자식 프로세스를 띄울 수 없다." 4

CFG="$("$PY" -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$CFG")"

if command -v sha256sum >/dev/null 2>&1; then
  sha256_of() { sha256sum "$1" | cut -d' ' -f1; }
else
  sha256_of() { "$PY" -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }
fi

TEMPLATE_REF="$(git -C "$SRC" describe --tags --always 2>/dev/null || true)"
[ -n "$TEMPLATE_REF" ] || TEMPLATE_REF="v$HARNESS_VERSION"

MANIFEST="$CFG/hooks/sdd/manifest.json"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PREV="$WORK/prev.tsv"; : >"$PREV"
RECS="$WORK/recs.tsv"; : >"$RECS"
SIDECARS="$WORK/sidecars.txt"; : >"$SIDECARS"

INSTALLED_AT=""
if [ -f "$MANIFEST" ]; then
  INSTALLED_AT="$("$PY" - "$MANIFEST" "$PREV" <<'PYEOF' || true
import json, sys
try:
    m = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    m = {}
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    for f in m.get("files", []):
        fh.write("%s\t%s\n" % (f.get("path", ""), f.get("deployed_sha", "")))
print(m.get("installed_at", "") or "")
PYEOF
)"
fi
prev_sha() { awk -F'\t' -v p="$1" '$1==p{print $2; exit}' "$PREV"; }

n_install=0; n_update=0; n_same=0; n_side=0

place() {  # place <src> <dest_rel> <mode>
  local src="$1" rel="$2" mode="$3"
  local dest="$CFG/$rel" tsha csha psha action dsha
  tsha="$(sha256_of "$src")"
  dsha="$tsha"

  if [ ! -e "$dest" ]; then
    action="install"
  else
    csha="$(sha256_of "$dest")"
    if [ "$csha" = "$tsha" ]; then
      action="same"
    else
      psha="$(prev_sha "$rel")"
      if [ -n "$psha" ] && [ "$psha" = "$csha" ]; then
        action="update"          # 지난 설치본 그대로 → 사용자 수정이 아니다
      elif [ "$FORCE" -eq 1 ]; then
        action="update"
      else
        action="sidecar"; dsha="$psha"
      fi
    fi
  fi

  case "$action" in
    install|update)
      if [ "$DRY" -eq 0 ]; then
        mkdir -p "$(dirname "$dest")"
        cp "$src" "$dest"
        chmod "$mode" "$dest"
        rm -f "$dest.sdd-new"
      fi
      say "  [$action] $rel (mode $mode)"
      [ "$action" = install ] && n_install=$((n_install+1)) || n_update=$((n_update+1))
      ;;
    same)
      if [ "$DRY" -eq 0 ]; then chmod "$mode" "$dest"; rm -f "$dest.sdd-new"; fi
      n_same=$((n_same+1))
      ;;
    sidecar)
      if [ "$DRY" -eq 0 ]; then
        mkdir -p "$(dirname "$dest")"
        cp "$src" "$dest.sdd-new"
        chmod "$mode" "$dest.sdd-new"
      fi
      say "  [보류] $rel — 수정본이 있어 $rel.sdd-new 로 병기했다"
      printf '%s\n' "$rel" >>"$SIDECARS"
      n_side=$((n_side+1))
      ;;
  esac
  printf '%s\t%s\t%s\t%s\n' "$rel" "$tsha" "$dsha" "$mode" >>"$RECS"
}

say "SDD v2 설치 — 대상: $CFG (스코프: $SCOPE)"
[ "$DRY" -eq 1 ] && say "(--dry-run: 아무것도 쓰지 않는다)"

# --- 1. `.claude/**` → `$CFG/**` (settings.json.tmpl 만 제외: 병합 대상이다) --
while IFS= read -r -d '' src; do
  rel="${src#"$TPL"/.claude/}"
  [ "$rel" = "settings.json.tmpl" ] && continue
  base="$(basename "$rel")"
  case "$base" in
    *.sh|sdd) mode="755" ;;   # D-45: 훅·러너·스크립트는 실행권한을 보장한다
    *)        mode="644" ;;
  esac
  place "$src" "$rel" "$mode"
done < <(find "$TPL/.claude" \( -name '__pycache__' -o -name '.pytest_cache' \) -prune -o \
              -type f ! -name '*.py[cod]' ! -name '.DS_Store' -print0 \
         | LC_ALL=C sort -z)

# --- 2. 레포용 템플릿 → `$CFG/hooks/sdd/repo-template/` ----------------------
# `sdd init` 이 각 레포에 풀어 놓을 원본이다. 설치기가 레포를 모르므로 여기 보관한다.
place "$TPL/CLAUDE.md.tmpl"        "hooks/sdd/repo-template/CLAUDE.md"         644
place "$TPL/.gitignore.fragment"   "hooks/sdd/repo-template/gitignore.fragment" 644
place "$TPL/.sdd/config.json.tmpl" "hooks/sdd/repo-template/config.json"        644
place "$TPL/.sdd/glossary.md.tmpl" "hooks/sdd/repo-template/glossary.md"        644
place "$TPL/.sdd/README.md"        "hooks/sdd/repo-template/sdd-README.md"      644
# `permissions` 의 단일 소스. `sdd init` 이 이 파일에서 그 절만 떼어 레포 settings 에 넣는다.
place "$TPL/.claude/settings.json.tmpl" "hooks/sdd/repo-template/settings.json"  644

# --- 3. settings.json 병합 — 덮어쓰지 않는다 --------------------------------
# 유저 레벨 settings.json 에는 사용자의 theme·model 등이 이미 있다. SDD 가 소유하는 것은
# ① 우리 sdd-hook.sh 를 가리키는 hooks 엔트리 ② SDD_* env 키 ③ 우리 스크립트를 가리키는 statusLine
# 뿐이고, 그 셋만 교체한다. **permissions 는 건드리지 않는다** — 프로젝트마다 다르고
# 유저 전역에 강요할 성질이 아니다. 그쪽은 `sdd init` 이 레포 settings 에 넣는다.
if [ "$DRY" -eq 0 ]; then mkdir -p "$CFG"; fi
"$PY" - "$CFG/settings.json" "$TPL/.claude/settings.json.tmpl" "$CFG" "$DRY" "$SCOPE" <<'PYEOF'
import json, os, sys

target, tmpl_path, cfg, dry, scope = sys.argv[1:6]
OWNED_ENV = ("SDD_AUTONOMY", "CLAUDE_CODE_STOP_HOOK_BLOCK_CAP")
MARK = "/hooks/sdd/sdd-hook.sh"          # 우리 엔트리를 식별하는 유일한 표식
STATUSLINE = "%s/scripts/sdd-statusline.sh" % cfg

tmpl = json.load(open(tmpl_path, encoding="utf-8"))
try:
    cur = json.load(open(target, encoding="utf-8"))
    if not isinstance(cur, dict):
        raise ValueError("settings.json 이 JSON 객체가 아니다")
except FileNotFoundError:
    cur = {}
except Exception as exc:
    print("  [중단] %s 를 읽을 수 없다: %s — 손으로 고친 뒤 다시 실행하라" % (target, exc))
    sys.exit(1)

before = json.dumps(cur, sort_keys=True, ensure_ascii=False)

# ① hooks — 우리 것만 걷어내고 다시 넣는다. 남의 훅은 손대지 않는다.
def is_ours(entry):
    for h in (entry or {}).get("hooks", []) or []:
        if MARK in str((h or {}).get("command", "")):
            return True
    return False

hooks = cur.setdefault("hooks", {})
if not isinstance(hooks, dict):
    print("  [중단] settings.json 의 hooks 가 객체가 아니다"); sys.exit(1)
for event in list(hooks):
    kept = [e for e in (hooks.get(event) or []) if not is_ours(e)]
    if kept:
        hooks[event] = kept
    else:
        hooks.pop(event, None)
# 프로젝트 스코프에서는 `$CLAUDE_PROJECT_DIR` 이 곧 이 레포라서 템플릿 경로가 이미 정답이다.
# 치환하면 (a) 절대 경로가 박혀 레포를 옮기면 훅이 죽고 (b) `doctor` 의 hooks 검사
# (`doctor.py` HOOK_CMD_PREFIX = "$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd-hook.sh ")가
# 정상 설치에서도 FAIL 한다. 유저 레벨에서는 반대로 치환이 **필수**다 —
# 그대로 두면 훅이 레포 안의 없는 경로를 가리키고 게이팅 훅은 스크립트 부재를 하드 deny 로 접는다.
for event, entries in (tmpl.get("hooks") or {}).items():
    fixed = []
    for entry in entries:
        e = json.loads(json.dumps(entry))
        for h in e.get("hooks", []):
            if scope != "project":
                h["command"] = str(h.get("command", "")).replace(
                    "$CLAUDE_PROJECT_DIR/.claude", cfg)
        fixed.append(e)
    hooks.setdefault(event, []).extend(fixed)
if not hooks:
    cur.pop("hooks", None)

# ② env — 우리 키만 채운다. 사용자가 값을 바꿨으면 존중한다(없을 때만 넣는다).
env = cur.setdefault("env", {})
for key in OWNED_ENV:
    if key in (tmpl.get("env") or {}) and key not in env:
        env[key] = tmpl["env"][key]
if not env:
    cur.pop("env", None)

# ③ statusLine — 비어 있거나 이미 우리 것일 때만 설정한다. 남의 statusLine 을 뺏지 않는다.
sl = cur.get("statusLine")
if not sl or "sdd-statusline.sh" in str((sl or {}).get("command", "")):
    cur["statusLine"] = {"type": "command", "command": STATUSLINE}
else:
    print("  [보류] statusLine 이 이미 설정돼 있어 건드리지 않았다 — 원하면 손으로 바꿔라:")
    print("         %s" % STATUSLINE)

after = json.dumps(cur, sort_keys=True, ensure_ascii=False)
if before == after:
    print("  [ok] settings.json 최신")
elif dry == "1":
    print("  [dry] settings.json 의 hooks/env/statusLine 을 병합할 것이다")
else:
    tmp = target + ".sdd-tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cur, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, target)
    print("  [ok] settings.json 병합 (hooks/env/statusLine)")
PYEOF

# --- 4. manifest ------------------------------------------------------------
if [ "$DRY" -eq 0 ]; then
  "$PY" - "$RECS" "$MANIFEST" "$HARNESS_VERSION" "$TEMPLATE_REF" "$INSTALLED_AT" "$SCOPE" <<'PYEOF'
import datetime, json, os, sys
recs, out, version, ref, installed_at, scope = sys.argv[1:7]
if not installed_at:
    installed_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
files = []
for line in open(recs, encoding="utf-8"):
    line = line.rstrip("\n")
    if not line:
        continue
    path, tsha, dsha, mode = line.split("\t")
    files.append({"path": path, "template_sha": tsha, "deployed_sha": dsha, "mode": mode})
doc = {"schema": 3, "scope": scope, "harness_version": version,
       "installed_at": installed_at, "template_ref": ref, "files": files,
       # 레포 안에서 **사용자가 소유**하는 경로. `sdd init` 이 만들되 이후 덮어쓰지 않고,
       # doctor 도 이 경로의 변경을 드리프트로 보지 않는다.
       "repo_user_zones": [".sdd/config.json", ".sdd/glossary.md", ".sdd/README.md",
                           "CLAUDE.md", "specs/**", ".claude/settings.json",
                           ".claude/agents/local/**", ".claude/skills/local/**",
                           ".claude/commands/local/**"]}
os.makedirs(os.path.dirname(out), exist_ok=True)
tmp = out + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=False)
    fh.write("\n")
os.replace(tmp, out)
print("  [ok] %s  (%d 파일)" % (out, len(files)))
PYEOF
else
  say "  [dry] manifest.json 을 생성할 것이다 ($(wc -l <"$RECS" | tr -d ' ') 파일)"
fi

say ""
say "요약: 신규 $n_install / 갱신 $n_update / 변경없음 $n_same / 보류 $n_side"
if [ "$n_side" -gt 0 ]; then
  say ""
  say "사용자 수정본이 있어 덮어쓰지 않은 파일 $n_side 개 — .sdd-new 를 비교한 뒤 손으로 병합하라:"
  while IFS= read -r r; do say "  - $r  ↔  $r.sdd-new"; done <"$SIDECARS"
fi
say ""
say "다음:"
say "  1. claude 를 재시작한다 (훅과 커맨드는 시작 시 로드된다)"
if [ "$SCOPE" = "project" ]; then
  say "  2. 이 레포 최상위에서:  .claude/hooks/sdd/sdd init"
else
  say "  2. SDD 로 개발할 레포 최상위에서:  $CFG/hooks/sdd/sdd init"
  say "     (유저 레벨이라 레포에 .claude/hooks/sdd/sdd 가 생기지 않는다 —"
  say "      커맨드 문서의 그 경로 대신 위 절대 경로를 써라)"
fi
say "  3. /sdd:doctor 로 설치를 검증한다"
exit 0
