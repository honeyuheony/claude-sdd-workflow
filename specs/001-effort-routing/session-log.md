# 001-effort-routing — 세션 로그

러너가 태스크 결말마다 한 줄씩 덧붙인다. 사람이 지워도 된다.

- `T001` **done** · attempt 0 · 21c6e43d76e2  (2026-08-08T03:23:29Z)
- `T003` **failed** · attempt 0 · result 본문이 JSON 이 아니다 (스키마 위반)  (2026-08-08T03:27:30Z)
- `T002` **done** · attempt 0 · 73d800b07043  (2026-08-08T03:28:48Z)
- `T005` **failed** · attempt 0 · result 본문이 JSON 이 아니다 (스키마 위반)  (2026-08-08T03:34:34Z)
- `T003` **done** · attempt 0 · 52fcb14d56a0  (2026-08-08T04:42:15Z)
- `T005` **done** · attempt 0 · ef3520864767  (2026-08-08T04:43:47Z)
- `T004` **done** · attempt 0 · db707b5142d1  (2026-08-08T04:49:15Z)

## 세션 종료 메모 (2026-08-08)

- `/sdd:build` 완주: 5/5 통합, 충돌 0, `final_verify` exit 0 (573 passed).
- 남은 것: `/sdd:verify` → `/sdd:close`. 둘 다 이 feature 로는 미실행이다.
- T003·T005 는 1차 런에서 **하네스 파서 결함**으로 폐기됐다가 수정 후 `--retry` 로 통과했다.
  실패 이력은 위에 그대로 남아 있고 `counters.tasks_failed: 2` 도 지워지지 않았다.
- 전체 맥락과 결함 17건 정리는 `specs/_memory/handoff-2026-08-08.md`.
