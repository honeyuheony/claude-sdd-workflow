#!/usr/bin/env bash
# 하네스 테스트 일괄 실행: 템플릿 트리 불변식 + 훅/러너 테스트 6개.
# pytest 가 있으면 pytest, 없으면 unittest 폴백. jq·서드파티 의존 없음.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOKS="$ROOT/template/.claude/hooks/sdd"
PY="${PYTHON:-python3}"

command -v "$PY" >/dev/null 2>&1 || { echo "오류: $PY 가 없다" >&2; exit 3; }
export PYTHONPATH="$HOOKS${PYTHONPATH:+:$PYTHONPATH}"

RUNNER=unittest
"$PY" -c 'import pytest' >/dev/null 2>&1 && RUNNER=pytest
echo "러너: $RUNNER  ($("$PY" -V 2>&1))"

fail=0
run_suite() {  # run_suite <이름> <디렉토리>
  local name="$1" dir="$2"
  if [ ! -d "$dir" ]; then
    echo "── $name: 디렉토리 없음, 건너뜀 ($dir)"
    return 0
  fi
  if ! ls "$dir"/test_*.py >/dev/null 2>&1; then
    echo "── $name: 테스트 파일 없음, 건너뜀"
    return 0
  fi
  echo "── $name"
  if [ "$RUNNER" = pytest ]; then
    "$PY" -m pytest -q "$dir" || fail=1
  else
    "$PY" -m unittest discover -s "$dir" -t "$dir" -p 'test_*.py' || fail=1
  fi
}

run_suite "템플릿 트리 불변식" "$ROOT/tests"
run_suite "훅·러너" "$HOOKS/tests"

echo
if [ "$fail" -eq 0 ]; then echo "전체 통과"; else echo "실패한 스위트가 있다" >&2; fi
exit "$fail"
