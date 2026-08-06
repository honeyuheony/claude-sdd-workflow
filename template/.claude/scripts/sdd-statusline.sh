#!/usr/bin/env bash
# SDD 상태줄 (매니페스트 #11 · D-04). **jq 를 쓰지 않는다** — 이 하네스는 jq 를 요구하지 않는다.
#
# 입력 : stdin = statusLine JSON. 이 스크립트가 읽는 필드는 `.model.display_name` 과 `.cwd` 뿐이다.
# 출력 : `<모델> │ <branch> │ <feature>/<phase> │ tasks n/m │ leases k │ budget 62% │ residue 2`
#        앞의 모델명만 이 스크립트가 붙이고, `│` 뒤는 전부 `sdd status --line` 의 출력 그대로다.
#        (`status --line` 은 러너의 **문서화된 유일한 비-JSON stdout** 이다.)
#
# ★ 잔여 컨텍스트 퍼센트를 표시하지 않는다.
#   v1 의 context-bar.sh 는 200k 를 하드코딩해 1M 컨텍스트 모델에서 약 5배 과소보고했다.
#   훅/상태줄 입력에는 잔여 컨텍스트가 들어오지 않는다 — 측정할 수 없는 값은 지어내지 않는다.
#
# 실패 정책: 상태줄은 게이팅 경로가 아니다. python 부재·러너 부재·러너 실패·타임아웃·
#   에러 JSON 반환은 전부 "모델명만 출력" 으로 접히고 exit 0 한다. 상태줄이 세션을 죽이면 안 된다.
#   (이 fail-open 은 게이팅 훅의 fail-closed 와 별개다 — 여기서 막을 것이 아무것도 없다.)
set -u

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd -P)" || HERE="."
PAYLOAD="$(cat 2>/dev/null || true)"

PY=""
for CAND in python3 python; do
  if command -v "$CAND" >/dev/null 2>&1; then PY="$CAND"; break; fi
done

# stdin JSON → "<model>\t<cwd>". 파싱 실패는 빈 문자열이고, 그래도 죽지 않는다.
FIELDS=""
if [ -n "$PY" ]; then
  FIELDS="$(printf '%s' "$PAYLOAD" | "$PY" -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
model = data.get("model") if isinstance(data.get("model"), dict) else {}
name = model.get("display_name") or model.get("id") or ""
workspace = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
cwd = data.get("cwd") or workspace.get("current_dir") or ""
clean = lambda s: str(s).replace("\t", " ").replace("\n", " ").strip()
sys.stdout.write("%s\t%s" % (clean(name), clean(cwd)))
' 2>/dev/null || true)"
fi

MODEL="${FIELDS%%$'\t'*}"
CWD=""
case "$FIELDS" in *$'\t'*) CWD="${FIELDS#*$'\t'}" ;; esac
[ -n "$MODEL" ] || MODEL="Claude"          # display_name 이 없어도 한 줄은 낸다

only_model() { printf '%s\n' "$MODEL"; exit 0; }

# 러너 위치: 이 스크립트 기준 상대경로가 1순위다. `$CLAUDE_PROJECT_DIR` 는 자식 세션에서
# 워크트리 슬롯을 가리킬 수 있어(F-09) 2순위로만 쓴다.
RUNNER="$HERE/../hooks/sdd/sdd"
if [ ! -f "$RUNNER" ] && [ -n "${CLAUDE_PROJECT_DIR:-}" ]; then
  RUNNER="$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd"
fi
[ -f "$RUNNER" ] || only_model
[ -n "$PY" ] || only_model

# 상태를 물을 위치는 세션의 cwd 다. 러너가 거기서 `.sdd/.root` 를 위로 찾아 PROJECT 를 해석한다(D-18).
if [ -n "$CWD" ] && [ -d "$CWD" ]; then cd "$CWD" 2>/dev/null || true; fi

# 실행권한이 없어도(설치 중 mode 유실) 동작하도록 인터프리터로 되돌린다.
if [ -x "$RUNNER" ]; then RUN=("$RUNNER"); else RUN=("$PY" "$RUNNER"); fi
RUN+=(status --line)
if command -v timeout >/dev/null 2>&1; then RUN=(timeout 5 "${RUN[@]}"); fi

LINE="$("${RUN[@]}" 2>/dev/null)" || only_model
LINE="${LINE%%$'\n'*}"                     # 첫 줄만 쓴다
case "$LINE" in
  '{'*) only_model ;;                      # 러너가 에러 JSON 을 냈다 → 상태가 없는 것이다
esac
[ -n "$LINE" ] || only_model

printf '%s │ %s\n' "$MODEL" "$LINE"
exit 0
