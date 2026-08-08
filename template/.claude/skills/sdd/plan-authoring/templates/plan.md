# plan.md 4-Part 템플릿

아래 블록을 `specs/NNN-<slug>/plan.md` 로 복사해 채운다.
문법 규칙과 하드 룰은 `sdd:plan-authoring` SKILL.md 를 본다.

```markdown
---
feature: NNN-slug
title: {한 줄 제목}
status: plan
created: YYYY-MM-DD
branch: feat/NNN-slug
parts_reviewed: []
---

# {Feature Name}

## Part 1: Context & Requirements

### 한눈에

<!-- 하드 룰 12: 이 절이 없으면 컴파일이 거부한다.
     리뷰하는 사람이 **여기만 읽고** 범위를 알 수 있어야 한다. 근거는 아래에서 읽는다. -->

| | 무엇 | 왜 |
|---|---|---|
| **한다** | {이번에 만드는 것} | {왜 지금인가} |
| **나란히 한다** | {같이 하는 것 — 없으면 행을 지운다} | {왜 같이 하나} |
| **안 한다** | {의도적으로 제외한 것} | {왜 미루나} |

### 문제 정의
{지금 무엇이 깨져 있는가. 관측된 사실로 쓴다}

### 범위

**In-Scope**
- ...

**Out-of-Scope**
- ...

### Acceptance Criteria

#### AC-01: {제목}
- **WHEN** {조건/이벤트}
- **THE SYSTEM SHALL** {기대 동작}
- `verify:` {단일 쉘 명령}
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

#### AC-02: {제목}
- **WHEN** {조건/이벤트}
- **THE SYSTEM SHALL** {기대 동작}
- `verify:` {단일 쉘 명령}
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
|---|---|---|
| src/... | Create / Modify | ... |

### 아키텍처 결정

| 결정 | 근거 |
|---|---|
| ... | ... |

### 검토한 대안

| 대안 | 장점 | 단점 | 선택 |
|---|---|---|---|
| ... | ... | ... | 기각 |

## Part 3: Tasks

### Phase 1: {Phase 이름}
- [ ] [T001] {제목}
  - writes: src/{...}/**
  - verify: uv run pytest tests/{...} -q
  - ac: AC-01

- [ ] [T002] || {병렬 가능한 제목}
  - writes: tests/{...}/**
  - needs: T001
  - verify: uv run pytest tests/{...} -q
  - ac: AC-02

### Phase 2: {Phase 이름}
- [ ] [T003] {마이그레이션처럼 리포 전역을 건드리는 태스크}
  - writes: alembic/**, src/models/{...}.py
  - needs: T002
  - isolation: L3
  - verify: uv run pytest tests/db -q

## Part 4: Risks & Verification

### 위험

| 위험 | 영향 | 완화 | 도메인 |
|---|---|---|---|
| ... | ... | ... | global / security / external-api / — |

### 검증 기준

| 검증 항목 | 방법 | 기대 결과 |
|---|---|---|
| ... | uv run pytest -q | exit 0 |

### 무효화 신호 (롤백 트리거)
- {이것이 관측되면 이 계획은 틀린 것이다}
```

---

## 채울 때 자주 틀리는 곳

- AC 헤딩은 `####` **4단계**다. `###` 로 쓰면 AC 0개가 되어 컴파일이 멈춘다.
- 태스크 서브키 들여쓰기는 **2~4칸**. 5칸 이상이면 룰 10 에 걸린다.
- 제목에 파일 경로를 쓰지 않는다. 경로는 `writes:` 한 곳에만 쓴다.
- `||` 를 붙였으면 `writes:` 가 반드시 있어야 한다.
- Part 3 태스크가 15개를 넘거나 Part 4 위험이 8건을 넘으면 **네가 직접 세어** 분리 회귀
  트리거를 판정하고 그 결과를 본문에 적는다. 컴파일러는 Part 4 를 파싱하지 않는다 —
  세지 않으면 아무도 세지 않는다 (`sdd:review-cycle` §2).
