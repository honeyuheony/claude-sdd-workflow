#!/usr/bin/env bash
# SDD v2 설치 스크립트. python3 표준 라이브러리만 사용하며 jq 에 의존하지 않는다.
set -euo pipefail

HARNESS_VERSION="2.0.0"
MARK_BEGIN="# >>> sdd v2 >>>"
MARK_END="# <<< sdd v2 <<<"

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TPL="$SRC/template"
TARGET=""; DRY=0; FORCE=0

usage() {
  cat <<'EOF'
사용법: install.sh [타깃_레포_루트] [--dry-run] [--force]

  타깃_레포_루트   생략하면 현재 디렉토리. git 레포의 최상위여야 한다.
  --dry-run        아무것도 쓰지 않고 무엇을 할지만 출력한다.
  --force          사용자가 수정한 관리 파일도 덮어쓴다 (사용자 소유 구역 제외).

종료 코드: 0 정상 / 2 git 레포 아님 / 3 python3 없음 / 4 claude 실행파일 없음
EOF
}
say()  { printf '%s\n' "$*"; }
err()  { printf '%s\n' "$*" >&2; }
die()  { err "오류: $1"; exit "$2"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --force)   FORCE=1 ;;
    -h|--help) usage; exit 0 ;;
    -*)        err "알 수 없는 옵션: $1"; usage >&2; exit 1 ;;
    *)         TARGET="$1" ;;
  esac
  shift
done
TARGET="${TARGET:-$PWD}"

# --- 사전 검사 (전부 통과해야 한 글자도 쓰지 않는다) -------------------------
[ -d "$TPL" ] || die "템플릿 트리를 찾을 수 없다: $TPL" 2
[ -d "$TARGET" ] || die "타깃 디렉토리가 없다: $TARGET" 2
ROOT="$(cd "$TARGET" && pwd)"

GITTOP="$(git -C "$ROOT" rev-parse --show-toplevel 2>/dev/null || true)"
[ -n "$GITTOP" ] || die "git 레포가 아니다: $ROOT  (먼저 git init 을 실행하라)" 2
[ "$GITTOP" = "$ROOT" ] || die "레포 최상위에서 실행하라. 최상위=$GITTOP, 지정=$ROOT" 2

command -v python3 >/dev/null 2>&1 || die "python3 가 없다. 훅과 러너 전체가 python3 로 동작한다." 3
PY=python3

command -v claude >/dev/null 2>&1 || die "claude 실행파일이 없다. 러너가 자식 프로세스를 띄울 수 없다." 4

if command -v sha256sum >/dev/null 2>&1; then
  sha256_of() { sha256sum "$1" | cut -d' ' -f1; }
else
  sha256_of() { "$PY" -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }
fi

TEMPLATE_REF="$(git -C "$SRC" describe --tags --always 2>/dev/null || true)"
[ -n "$TEMPLATE_REF" ] || TEMPLATE_REF="v$HARNESS_VERSION"

MANIFEST="$ROOT/.sdd/manifest.json"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PREV="$WORK/prev.tsv"; : >"$PREV"
RECS="$WORK/recs.tsv"; : >"$RECS"
SIDECARS="$WORK/sidecars.txt"; : >"$SIDECARS"

# 이전 manifest 의 deployed_sha 와 installed_at 를 꺼낸다 (D-43 판정의 기준값).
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

place() {  # place <src> <dest_rel> <mode> <zone>
  local src="$1" rel="$2" mode="$3" zone="$4"
  local dest="$ROOT/$rel" tsha csha psha action dsha
  tsha="$(sha256_of "$src")"
  dsha="$tsha"

  if [ ! -e "$dest" ]; then
    action="install"
  else
    csha="$(sha256_of "$dest")"
    if [ "$csha" = "$tsha" ]; then
      action="same"
    elif [ "$zone" = "user" ]; then
      # 사용자 소유 구역은 --force 로도 건드리지 않는다 (D-43).
      action="sidecar"; dsha="$(prev_sha "$rel")"
    else
      psha="$(prev_sha "$rel")"
      if [ -n "$psha" ] && [ "$psha" = "$csha" ]; then
        action="update"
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
        rm -f "$dest.sdd-new"   # 병합이 끝났으므로 지난 병기 파일은 남기지 않는다
      fi
      say "  [$action] $rel (mode $mode, $zone)"
      [ "$action" = install ] && n_install=$((n_install+1)) || n_update=$((n_update+1))
      ;;
    same)
      if [ "$DRY" -eq 0 ]; then
        chmod "$mode" "$dest"
        rm -f "$dest.sdd-new"
      fi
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
  printf '%s\t%s\t%s\t%s\t%s\n' "$rel" "$tsha" "$dsha" "$mode" "$zone" >>"$RECS"
}

say "SDD v2 설치 — 타깃: $ROOT"
[ "$DRY" -eq 1 ] && say "(--dry-run: 아무것도 쓰지 않는다)"

while IFS= read -r -d '' src; do
  rel="${src#"$TPL"/}"
  [ "$rel" = ".gitignore.fragment" ] && continue
  dest_rel="${rel%.tmpl}"
  case "$dest_rel" in
    CLAUDE.md|.sdd/config.json|.sdd/glossary.md) zone="user" ;;
    *)                          zone="managed" ;;
  esac
  base="$(basename "$dest_rel")"
  case "$base" in
    *.sh|sdd) mode="755" ;;   # D-45: 훅·러너·스크립트는 실행권한을 보장한다
    *)        mode="644" ;;
  esac
  place "$src" "$dest_rel" "$mode" "$zone"
done < <(find "$TPL" \( -name '__pycache__' -o -name '.pytest_cache' \) -prune -o \
              -type f ! -name '*.py[cod]' ! -name '.DS_Store' -print0 \
         | LC_ALL=C sort -z)

# --- .sdd/ 골격 + PROJECT 마커 ----------------------------------------------
if [ "$DRY" -eq 0 ]; then
  mkdir -p "$ROOT/.sdd/run" "$ROOT/.sdd/logs" "$ROOT/.sdd/leases" \
           "$ROOT/.sdd/features" "$ROOT/.sdd/evidence" "$ROOT/.sdd/verify" \
           "$ROOT/.sdd/worktrees" "$ROOT/specs/_memory"
  printf '%s\n' "$ROOT" >"$ROOT/.sdd/.root"
fi
say "  [ok] .sdd/.root = $ROOT"

# --- .gitignore 마커 블록 멱등 병합 -----------------------------------------
"$PY" - "$ROOT/.gitignore" "$TPL/.gitignore.fragment" "$MARK_BEGIN" "$MARK_END" "$DRY" <<'PYEOF'
import os, sys
target, frag_path, begin, end, dry = sys.argv[1:6]
frag = open(frag_path, encoding="utf-8").read().rstrip("\n") + "\n"
old = open(target, encoding="utf-8").read() if os.path.exists(target) else ""
lines = old.splitlines(keepends=True)
bi = ei = -1
for i, ln in enumerate(lines):
    if ln.rstrip("\n") == begin and bi < 0:
        bi = i
    elif ln.rstrip("\n") == end and bi >= 0:
        ei = i
        break
if bi >= 0 and ei > bi:
    new = "".join(lines[:bi]) + frag + "".join(lines[ei + 1:])
elif bi >= 0:
    print("  [경고] .gitignore 에 시작 마커만 있고 종료 마커가 없다 — 손으로 고쳐라")
    sys.exit(0)
else:
    sep = "" if (not old or old.endswith("\n")) else "\n"
    new = old + sep + ("\n" if old else "") + frag
if new == old:
    print("  [ok] .gitignore 마커 블록 최신")
elif dry == "1":
    print("  [dry] .gitignore 마커 블록을 병합할 것이다")
else:
    tmp = target + ".sdd-tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new)
    os.replace(tmp, target)
    print("  [ok] .gitignore 마커 블록 병합")
PYEOF

# --- manifest.json ----------------------------------------------------------
if [ "$DRY" -eq 0 ]; then
  "$PY" - "$RECS" "$MANIFEST" "$HARNESS_VERSION" "$TEMPLATE_REF" "$INSTALLED_AT" <<'PYEOF'
import datetime, json, os, sys
recs, out, version, ref, installed_at = sys.argv[1:6]
if not installed_at:
    installed_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
files = []
for line in open(recs, encoding="utf-8"):
    line = line.rstrip("\n")
    if not line:
        continue
    path, tsha, dsha, mode, zone = line.split("\t")
    files.append({"path": path, "template_sha": tsha, "deployed_sha": dsha,
                  "mode": mode, "zone": zone})
doc = {"schema": 2, "harness_version": version, "installed_at": installed_at,
       "template_ref": ref, "files": files,
       "user_zones": [".claude/agents/local/**", ".claude/skills/local/**",
                      ".claude/commands/local/**", ".sdd/config.json",
                      ".sdd/glossary.md", "specs/**", "CLAUDE.md"]}
os.makedirs(os.path.dirname(out), exist_ok=True)
tmp = out + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=False)
    fh.write("\n")
os.replace(tmp, out)
print("  [ok] .sdd/manifest.json  (%d 파일)" % len(files))
PYEOF
else
  say "  [dry] .sdd/manifest.json 을 생성할 것이다 ($(wc -l <"$RECS" | tr -d ' ') 파일)"
fi

say ""
say "요약: 신규 $n_install / 갱신 $n_update / 변경없음 $n_same / 보류 $n_side"
if [ "$n_side" -gt 0 ]; then
  say ""
  say "사용자 수정본이 있어 덮어쓰지 않은 파일 $n_side 개 — .sdd-new 를 비교한 뒤 손으로 병합하라:"
  while IFS= read -r r; do say "  - $r  ↔  $r.sdd-new"; done <"$SIDECARS"
fi
say ""
say "다음: claude 를 열고 /sdd:doctor 로 설치를 검증하라."
exit 0
