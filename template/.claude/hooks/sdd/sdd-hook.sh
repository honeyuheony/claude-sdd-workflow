#!/usr/bin/env bash
# SDD 훅 디스패처 (매니페스트 §4.2). **jq 를 쓰지 않는다** — 이 하네스는 jq 를 요구하지 않는다.
#
# 입력 : $1 = 이벤트명(9종), stdin = 훅 JSON.
# 동작 : SDD_AUTONOMY 를 python 해석 **이전에** 읽고, python3 → python 순으로 인터프리터를
#        찾은 뒤 **exec 하지 않고 자식으로** 실행해서 rc 와 stdout 을 직접 검사한다.
#
# 강화된 fail-closed (B16): 게이팅 이벤트(write-guard / bash-guard / plan-gate)에서
#   인터프리터 부재 / 스크립트 부재 / rc != 0 / stdout 비어 있음 / 타임아웃
# 중 하나라도 걸리면 **bash 가 직접** 하드코딩 deny JSON 을 출력하고 exit 0 한다.
# 그래서 게이팅 훅은 "통과" 를 침묵으로 표현할 수 없다. 통과는 아래 PASS_SENTINEL 을
# stdout 에 쓰는 것이고, 디스패처가 그것을 삼켜 런타임에는 빈 stdout 이 전달된다.
#
# exec 하지 않는 이유: exec 하면 자식의 rc/stdout 을 검사할 주체가 사라진다.
set -u

EVENT="${1:-}"
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd -P)" || HERE="."
PASS_SENTINEL='{"sddHookDecision":"pass"}'

: "${SDD_AUTONOMY:=assist}"   # ★ python 해석 이전에 읽는다
export SDD_AUTONOMY

# ★ 바이트코드를 **추적 트리 밖**에 쓴다. 훅은 자식의 워크트리 슬롯 안에서 실행되므로
# 기본 동작이면 `<slot>/.claude/hooks/sdd/**/__pycache__/*.pyc` 가 생기고, 통합 단계의
# 관측 write-set 검사가 그것을 "선언되지 않은 경로" 로 잡아 **모든 태스크가 lease-violation
# 으로 실패한다**(실측: T001·T002 둘 다). 캐시를 끄지 않고 자리만 옮긴다(3.8+).
: "${PYTHONPYCACHEPREFIX:=${TMPDIR:-/tmp}/sdd-pycache}"
export PYTHONPYCACHEPREFIX

# 인자에 따옴표·역슬래시·개행을 넣지 말 것 (JSON 문자열에 그대로 들어간다). `\n` 은 허용된다.
hard_deny() {
  printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"%s"}}' "$1"
  exit 0
}

case "$EVENT" in
  write-guard)   SCRIPT="events/write_guard.py"; GATING=1; LIMIT=6 ;;
  bash-guard)    SCRIPT="events/bash_guard.py";  GATING=1; LIMIT=6 ;;
  plan-gate)     SCRIPT="events/plan_gate.py";   GATING=1; LIMIT=20 ;;   # 리뷰 구동 경로가 있다
  plan-record)   SCRIPT="events/plan_record.py"; GATING=0; LIMIT=8 ;;
  # `stop`/`stop-failure` 는 goal 루프와 함께 걷어냈다. 스크립트가 없는 이벤트를 계속
  # 디스패치하면 GATING=0 이라 조용히 exit 0 하고, "배선돼 있는데 아무 일도 안 하는 훅" 이 된다.
  session-start)                          SCRIPT="events/session.py"; GATING=0; LIMIT=18 ;;
  *) printf 'sdd-hook: 미지 이벤트 %s\n' "${EVENT:-<없음>}" >&2; exit 0 ;;
esac

PY=""
for CAND in python3 python; do
  if command -v "$CAND" >/dev/null 2>&1; then PY="$CAND"; break; fi
done
if [ -z "$PY" ]; then
  printf 'sdd-hook: python3/python 을 찾을 수 없다 (event=%s)\n' "$EVENT" >&2
  if [ "$GATING" -eq 1 ]; then
    hard_deny "[SDD] 훅 인터프리터(python3)를 찾을 수 없어 게이트를 검사하지 못했다.\n검사 불가 = 거부다. python3 설치를 확인하고 sdd doctor 를 실행한다."
  fi
  exit 0
fi

TARGET="$HERE/$SCRIPT"
if [ ! -f "$TARGET" ]; then
  printf 'sdd-hook: 훅 스크립트 없음 %s\n' "$TARGET" >&2
  if [ "$GATING" -eq 1 ]; then
    hard_deny "[SDD] 훅 스크립트가 설치되어 있지 않아 게이트를 검사하지 못했다.\n검사 불가 = 거부다. sdd doctor --repair 로 재배치한다."
  fi
  exit 0
fi

# 설치 mode 는 644 이므로(D-45) 직접 exec 하지 않고 반드시 인터프리터로 호출한다.
if command -v timeout >/dev/null 2>&1; then
  OUT="$(timeout -k 2 "$LIMIT" "$PY" "$TARGET" "$EVENT")"
else
  OUT="$("$PY" "$TARGET" "$EVENT")"
fi
RC=$?

TRIMMED="$(printf '%s' "$OUT" | tr -d '[:space:]')"
SENTINEL_TRIMMED="$(printf '%s' "$PASS_SENTINEL" | tr -d '[:space:]')"

if [ "$GATING" -eq 1 ]; then
  if [ "$RC" -ne 0 ]; then
    printf 'sdd-hook: %s rc=%s\n' "$EVENT" "$RC" >&2
    hard_deny "[SDD] 게이팅 훅이 비정상 종료했다(rc 가 0 이 아니거나 타임아웃).\n검사 불가 = 거부다. .sdd/logs/hook.log 를 확인하고 sdd doctor 를 실행한다."
  fi
  if [ -z "$TRIMMED" ]; then
    printf 'sdd-hook: %s 가 빈 stdout 을 냈다\n' "$EVENT" >&2
    hard_deny "[SDD] 게이팅 훅이 판정을 내지 않았다(빈 stdout).\n검사 불가 = 거부다. .sdd/logs/hook.log 를 확인하고 sdd doctor 를 실행한다."
  fi
  if [ "$TRIMMED" = "$SENTINEL_TRIMMED" ]; then exit 0; fi
  printf '%s' "$OUT"
  exit 0
fi

# 관찰 이벤트는 조용히 exit 0. 판정 출력이 있으면 그대로 넘긴다.
if [ -n "$TRIMMED" ] && [ "$TRIMMED" != "$SENTINEL_TRIMMED" ]; then
  printf '%s' "$OUT"
fi
exit 0
