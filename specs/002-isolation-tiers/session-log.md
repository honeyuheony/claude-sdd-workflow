# 002-isolation-tiers — 세션 로그

## 2026-08-08 · 계획 (P0~P7)

### 조사에서 나온 것

`②` 는 핸드오프가 "격리 티어 계산 부재"로 적어 둔 항목이다. 실측해 보니 진단이 맞았고
범위가 더 정확해졌다 — **효과·입력·규칙은 전부 있고 그 셋을 잇는 함수만 없다.**

- `plan.py:544` 가 `isolation_source` 를 `"computed:pending"` 으로 두는데 그 값을 바꾸는
  코드가 레포에 없다. 계산을 기다린다는 표식만 있고 계산이 없다.
- 소비자들이 `or "L1"` 로 접는다(`schedule.py:137,648`, `leases.py:302`) → 전부 조용히 L1.
- 반면 효과 테스트는 `test_schedule.py` 에 7건 있다. 티어만 붙으면 동작은 검증된 채로 작동한다.
- `isolation.shared_build_paths`·`fixture_scan`·`docker_test_default` 소비자 **0개**.

**곁가지 발견**: `verify.scope_markers` 도 소비자 0개다. config·문서가 코드보다 앞서가는 것이
단발 사고가 아니라는 증거라, Part 1 문제 정의에 근거로만 적고 수정은 범위 밖으로 뒀다.

### 리뷰 사이클

| 사이클 | 단위 | 라운드 | 결과 |
|---|---|:--:|---|
| 1 | Part 1 | 1 | approved (`70a8f0b0…`) |
| 2 | Part 2 | 1 | approved (`b25497eb…`) |
| 3a | Part 3 단독 | 1 | approved (`4f8a91e8…`) |
| 3b | Part 4 단독 | 1 | approved (`6f3624bd…`) |

**분리 회귀 트리거가 발동했다.** 태스크 4(<15)·위험 6(<8)은 통과했지만 Part 4 위험에
`global` 태그 1건(스캐너 미탐 → 두 docker 스위트가 같은 포트를 동시에 침)이 있어
사이클 3 을 [Part 3 단독] / [Part 4 단독] 으로 되돌렸다.

plannotator 주석 리뷰(§1-A)는 **돌리지 않았다** — 이 세션에 커맨드가 노출돼 있지 않다.
그래서 승인 레코드 backend 는 전부 `native` 다. 하네스가 주석 리뷰가 있었다고 보증하지 않는다.

### 설계에서 다툰 것

지배적 제약은 `plan.compile()` 이 순수 함수라는 것이었다(md + config → dict, FS 접근 0).
규칙 3·4 는 파일시스템 증거를 요구하므로 정면충돌한다. **증거 수집(러너)과 판정(순수 함수)을
분리**하는 것으로 풀었다. 대안 5개는 Part 2 표에 기각 사유와 함께 남겼다.

가장 중요한 결정 둘:

1. **문서를 코드에 맞춘다.** 규칙 3 의 증거를 `pytest --collect-only` 실행이 아니라 이미 있는
   정적 스캐너(`runner._docker_fixture_scan`)로 한다. 컴파일이 프로젝트 테스트 의존성 설치를
   전제하게 되면 `uv` 없는 환경에서 컴파일 자체가 죽는다.
2. **L0 를 내보내지 않는다.** `_dispatch` 가 L3 만 특별 취급하므로 L0 는 동작이 L1 과 같다.
   내보내면 기록만 L0 인 거짓 티어가 된다 — ⑬(`backend: plannotator` 거짓 기록)과 같은 유형이다.
   `writes` 없음 → `L1` + `computed:no-writes` + 경고.

### 컴파일 (P5)

`{tasks: 4, acs: 5, ignored_lines: 0, warnings: 0}`, 에러 0, 제안 0.

컴파일 출력의 네 태스크가 전부 `isolation_source: "computed:pending"` 으로 나왔다 —
**이 feature 가 고치려는 결함이 자기 계획의 산출물에 그대로 찍혔다.** AC-04 가 잡을 대상이다.

강등 1건: `hook-events-skipped` — 해석하지 못한 훅 이벤트 5건(적용 25건). 리뷰 4회의
plan-record 이벤트가 중복 흡수된 것으로 보이나 확인하지 않았다. 남겨 둔다.

### Kickoff 결정 (P6)

| 질문 | 결정 |
|---|---|
| 미탐 그물 강도 | **계획대로** — 규칙 4(루트 conftest 에 docker 심볼 → 증명 전까지 전부 L2)를 그물로 |
| 동시성 상한 | **config 기본값 4 그대로.** DAG 가 `T001→T002→{T003, T004}` 라 실제 동시 실행은 마지막 2개뿐 |
| TDD 예외 | **T004(문서)만 `tdd:false`.** 나머지 셋은 RED 를 먼저 만든다 |

셋 다 Part 4 에 이미 적힌 쪽이라 Part 4 는 수정하지 않았다 — 고치면 `stale-approved` 가
되어 재승인 대상이 되고, 새로 담을 내용도 없다.

### AC 설계에서 001 의 반성을 반영했다

001 은 AC 5건이 **전부 같은 명령**(`bash tests/run-all.sh`)이라 AC 별 판별력이 0이었다.
002 는 AC-01~04 가 각각 다른 `-k` 선택자를 쓰고 AC-05 만 전체 스위트다.
- `T001` **done** · attempt 0 · 27fa1eba3a36  (2026-08-08T06:41:16Z)
- `T002` **done** · attempt 0 · 764a033593f3  (2026-08-08T06:48:50Z)
- `T003` **failed** · attempt 0 · 선언되지 않은 경로가 관측되었다 (머지하지 않는다): specs/002-isolation-tiers/session-log.md  (2026-08-08T07:21:02Z)
- `T004` **failed** · attempt 0 · 선언되지 않은 경로가 관측되었다 (머지하지 않는다): specs/002-isolation-tiers/session-log.md, template/.claude/hooks/sdd/lib/runner.py, template/.claude/hooks/sdd/tests/test_runner.p  (2026-08-08T07:25:13Z)
- `T003` **done** · attempt 0 · 09b2e2d342bd  (2026-08-08T08:17:53Z)
- `T004` **done** · attempt 0 · 7dea43382048  (2026-08-08T08:22:52Z)
