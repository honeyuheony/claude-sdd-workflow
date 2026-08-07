---
feature: 001-token-refresh
title: 만료 액세스 토큰 자동 갱신
status: planned
created: 2026-08-06
branch: feat/001-token-refresh
parts_reviewed: [1, 2, 3, 4]
---

<!--
  이 파일은 §5A 문법의 **참조 예시**다. 실제 기능이 아니다.
  `sdd plan-compile --feature 001-token-refresh` 로 errors 0 을 확인한 상태를 유지한다
  (요약 실측: tasks 6, acs 4, ignored_lines 0, warnings 1 — 경고 1건의 정체는 Part 3 끝의 주석 참조).
  프론트매터의 `status` / `parts_reviewed` 는 사람이 읽는 파생값이고 어떤 게이트도 읽지 않는다(D-14).
-->

# 만료 액세스 토큰 자동 갱신

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 만료된 access token 을 refresh token 으로 1회 재발급 | 만료마다 사용자가 다시 로그인한다 |
| **나란히 한다** | 갱신 실패 로깅 | 재발급 경로와 파일이 겹치지 않는다 |
| **안 한다** | refresh token 회전·폐기 정책 | 재발급이 먼저 돌아야 정책을 정할 근거가 생긴다 |

### 문제 정의

액세스 토큰(TTL 15분)이 만료되면 보호 API 가 401 을 돌려주고, 클라이언트는 사용자를
로그아웃시킨다. 리프레시 토큰은 이미 발급되고 있으나 이를 사용하는 경로가 서버에 없다.
결과적으로 15분마다 재로그인이 발생한다.

### 범위

**In-Scope**
- 만료된 액세스 토큰에 대한 서버측 1회 자동 재발급과 원 요청 재시도
- 리프레시 토큰 회전(rotation)과 재사용 감지(reuse detection)
- 회전 이력을 담는 테이블 1개와 그 마이그레이션

**Out-of-Scope**
- 인증 경계 자체의 변경(스코프·권한 모델·비밀 저장 위치는 불변)
- 외부 IdP 연동, 소셜 로그인
- 클라이언트(웹/앱) 코드 변경 — 서버가 계약을 유지하므로 필요 없다

### Acceptance Criteria

#### AC-01: 만료 토큰 자동 갱신
- **WHEN** 액세스 토큰이 만료된 상태로 보호 API 를 호출하면
- **THE SYSTEM SHALL** 유효한 리프레시 토큰으로 1회 재발급한 뒤 원 요청을 재시도한다
- `verify:` uv run pytest tests/auth/test_refresh.py -q
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

#### AC-02: 갱신 불가 시 401 계약 유지
- **WHEN** 리프레시 토큰도 만료·부재·무효이면
- **THE SYSTEM SHALL** 재시도하지 않고 기존과 동일한 401 본문(`{"detail": "..."}`)을 돌려준다
- `verify:` uv run pytest tests/api/test_retry.py -q
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-03: 재사용된 리프레시 토큰 거부
- **WHEN** 이미 회전되어 폐기된 리프레시 토큰이 다시 제시되면
- **THE SYSTEM SHALL** 재발급을 거부하고 해당 토큰 체인 전체를 무효화한다
- `verify:` uv run pytest tests/auth/test_store.py -q -k reuse
- `expect_exit:` 0
- `class:` security
- `must_pass:` true

#### AC-04: 기존 세션 회귀 없음
- **WHEN** 유효한 액세스 토큰으로 기존 엔드포인트를 호출하면
- **THE SYSTEM SHALL** 갱신 경로를 타지 않고 이전과 동일한 응답과 지연을 유지한다
- `verify:` uv run pytest tests/regression -q
- `expect_exit:` 0
- `class:` regression
- `must_pass:` true

### 실행 경로 Acceptance Criteria

- `tool_calls_max:` 120
- `edits_per_file_max:` 6
- `forbidden_bash:` git push, rm -rf, uv add, uv remove, alembic upgrade
- `required_verification:` uv run pytest

## Part 2: Technical Design

### 영향 파일/모듈

| 파일 | 변경 유형 | 설명 |
|------|----------|------|
| `src/auth/refresh.py` | Create | 회전 로직. 발급·폐기·체인 무효화 |
| `src/auth/store.py` | Create | 회전 이력 저장소. 재사용 감지 질의 |
| `src/api/middleware/retry.py` | Create | 401 감지 → 1회 갱신 → 원 요청 재실행 |
| `src/models/token.py` | Modify | `refresh_tokens` 모델에 `rotated_from` 추가 |
| `alembic/` | Create | 회전 이력 테이블 마이그레이션 1개 |

### 아키텍처 결정

1. **재시도는 미들웨어에서 한 번만 한다.** 라우터마다 갱신을 넣으면 신규 라우터가 규율에서
   빠진다. 미들웨어 1개가 강제 지점이 되고, 재시도 횟수는 요청당 1로 하드코딩한다
   (무한 재시도 루프를 코드 구조로 불가능하게 만든다).
2. **회전은 항상 새 토큰을 발급하고 이전 토큰을 즉시 폐기한다.** 폐기된 토큰의 재제시는
   탈취 신호로 간주해 체인 전체를 무효화한다(AC-03).
3. **회전 이력은 DB 에 남긴다.** 인메모리 캐시는 프로세스 재시작으로 사라져 재사용 감지가
   조용히 무력화된다 — 감지 실패가 무증상이면 그 방어는 없는 것과 같다.

### 검토한 대안

| 대안 | 장점 | 단점 | 선택 여부 |
|------|------|------|----------|
| 클라이언트가 401 을 보고 갱신 | 서버 변경 최소 | 클라이언트 3종 동시 수정, 앱 배포 주기에 묶임 | 기각 |
| 액세스 토큰 TTL 을 24시간으로 연장 | 구현 0줄 | 탈취 시 노출창이 96배로 늘어남 | 기각 |
| 리프레시 토큰 회전 없이 재사용 허용 | 구현 단순 | 탈취 감지 수단이 사라짐 | 기각 |

## Part 3: Tasks

### Phase 1: 계약 확인 (읽기 전용)

- [ ] [T001] 현행 인증 경로와 401 응답 계약 스캔
  - verify: uv run pytest -q --collect-only
  - isolation: L0
  - ac: AC-02

### Phase 2: 구현

- [ ] [T002] || 리프레시 토큰 회전 구현
  - writes: src/auth/refresh.py, tests/auth/test_refresh.py
  - needs: T001
  - verify: uv run pytest tests/auth/test_refresh.py -q
  - ac: AC-01
  - isolation: L1
- [ ] [T003] || 401 재시도 미들웨어 추가
  - writes: src/api/middleware/**, tests/api/test_retry.py
  - needs: T001
  - verify: uv run pytest tests/api/test_retry.py -q
  - ac: AC-02

### Phase 3: 저장소와 스키마

- [ ] [T004] 회전 이력 저장소와 재사용 감지
  - writes: src/auth/store.py, tests/auth/test_store.py
  - needs: T002
  - verify: uv run pytest tests/auth/test_store.py -q
  - ac: AC-03
  - isolation: L2
- [ ] [T005] 회전 이력 테이블 마이그레이션
  - writes: alembic/**, src/models/token.py
  - needs: T004
  - verify: uv run pytest tests/db -q
  - ac: AC-03
  - isolation: L3
  - tdd: false

### Phase 4: 회귀

- [ ] [T006] || 기존 세션 회귀 스위트 보강
  - writes: tests/regression/test_session.py
  - needs: T003, T005
  - verify: uv run pytest tests/regression -q
  - ac: AC-04

<!--
  격리 티어 읽는 법 (D-27/D-28):
    T001 = L0  쓰기 없음. 리스가 발급되지 않으므로 모든 Write 가 DENY 된다 — read-only 가
               프롬프트가 아니라 리스 부재로 강제된다. 산출물은 태스크 결과 JSON 의 findings 뿐이다.
               `writes:` 가 없으므로 컴파일러가 경고 1건을 낸다. 그것이 L0 의 정의다.
               같은 이유로 L0 태스크에 `||` 를 달면 하드 룰 2 에러다
               ("선언되지 않은 write-set 에 병렬성은 부여되지 않는다").
    T002 = L1  전용 워크트리 슬롯. 구현 태스크의 기본값이다.
    T004 = L2  postgres 픽스처를 끌어오므로 `_test.json` 배타 test-lease 뒤로 직렬화된다.
    T005 = L3  `alembic/**` 가 config.isolation.shared_build_paths 에 걸린다 → 메인 체크아웃 단독 실행.
               마이그레이션은 red 를 먼저 만들기 어려워 `tdd: false` 를 명시했다(기본값은 true).
    T003 / T006 은 티어를 적지 않았다 — 컴파일 시 픽스처 스캔이 계산한다(isolation_source=computed).
-->

## Part 4: Risks & Verification

### 위험

| # | 위험 | 도메인 태그 | 영향 | 완화 |
|---|------|------------|------|------|
| R1 | 동시 요청 2건이 같은 리프레시 토큰으로 회전 | concurrency | 한쪽이 재사용으로 오탐되어 강제 로그아웃 | 회전을 단일 트랜잭션 + 행 잠금으로 처리, 동시성 테스트 추가 |
| R2 | 마이그레이션이 운영 테이블에 잠금을 건다 | migration | 배포 중 쓰기 지연 | 신규 테이블만 추가, 기존 테이블 ALTER 는 nullable 컬럼 1개 |
| R3 | 서버-클라이언트 시계 차로 만료 판정이 엇갈림 | time | 불필요한 갱신 또는 갱신 누락 | 만료 비교를 서버 시계로 단일화, 30초 유예 |
| R4 | 회전 이력 테이블이 무한히 증가 | ops | 디스크·질의 성능 저하 | 90일 보존 배치, 인덱스 1개 |
| R5 | 재사용 감지 테스트가 postgres 를 요구해 병렬 실행에서 흔들림 | test-infra | 위양성 실패로 신뢰 하락 | 해당 스위트를 L2 로 고정해 test-lease 뒤로 직렬화 |

### 검증 기준

| 검증 항목 | 방법 | 기대 결과 |
|----------|------|----------|
| 자동 갱신 | `uv run pytest tests/auth/test_refresh.py -q` | exit 0, AC-01 PASS |
| 401 계약 | `uv run pytest tests/api/test_retry.py -q` | exit 0, 본문 스키마 불변 |
| 재사용 거부 | `uv run pytest tests/auth/test_store.py -q -k reuse` | exit 0, 체인 무효화 확인 |
| 회귀 | `uv run pytest tests/regression -q` | exit 0, 기존 응답 불변 |
| 최종 판정 | `sdd verify --fresh` | verdict PASS (자기 증거 재사용 금지) |

### 무효화 신호 (롤백 트리거)

- 갱신 성공률이 99% 미만이거나 401 비율이 배포 전 대비 상승하면 미들웨어를 비활성화한다.
- 재사용 감지가 하루 10건 이상 발화하면 오탐을 먼저 의심하고 회전을 중단한다.

### 분리 회귀 판정 (미발동)

사이클 3 진입 직후 기계 판정 결과다. 세 조건 전부 거짓이라 사이클 3 을 `[Part 3]` / `[Part 4]` 로
쪼개지 않았다.

| 조건 | 임계 | 실측 | 발동 |
|------|------|------|------|
| Part 3 태스크 수 | ≥ 15 | 6 | 아니오 |
| Part 4 위험 항목 수 | ≥ 8 | 5 | 아니오 |
| 위험 도메인에 global / security / external-api 포함 | 포함 시 | {concurrency, migration, time, ops, test-infra} | 아니오 |

앞의 두 수치는 컴파일러가 센다(자가 신고가 아니다). 세 번째만 사람이 태그를 단다.

세 번째 조건에 대한 주의: 이 기능은 **인증 경계를 바꾸지 않는다**(스코프·권한 모델·비밀 저장
위치 불변). 그래서 위험 도메인에 `security` 를 달지 않았다. AC-03 의 `class: security` 와
모순이 아니다 — `class:` 는 검증 프로브의 종류이고, 도메인 태그는 실패했을 때의 파급 범위다.
범위에 새 비밀 저장소나 스코프 확대가 들어오는 순간 이 판정은 뒤집히고, 사이클 3 은 분리해야 한다.
T005 가 L3 인 것도 여기에 영향을 주지 않는다 — 격리 티어는 write-set 이 결정하고(D-28 규칙 2),
분리 회귀는 위험 도메인이 결정한다. 두 판정은 별개다.
