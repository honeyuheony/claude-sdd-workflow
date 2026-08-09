---
feature: 001-effort-routing
title: 자식 프로세스 추론 강도·모델 라우팅
status: plan
created: 2026-08-08
branch: feat/001-effort-routing
parts_reviewed: []
---

# 자식 프로세스 추론 강도·모델 라우팅

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 이미 있는 `--model`/`--effort` 배선의 **끊긴 양 끝을 잇는다** — config `agents` 노드와 태스크 서브키 | 배선은 있는데 값이 도달할 수 없어 항상 `None` 이다. 자식의 추론 강도를 조절할 방법이 지금 하나도 없다 |
| **나란히 한다** | 선택된 셀을 원장·보고서에 남긴다 | 어느 태스크가 왜 비쌌는지 추적할 수 없으면 라우팅은 조율할 수 없는 손잡이다 |
| **안 한다** | 격리 티어(L0~L3)를 라우팅 축으로 쓰는 것 | **티어 계산 코드가 존재하지 않는다**(`shared_build_paths` 소비자 0개). 전부 조용히 L1 이므로 티어로 라우팅하면 상수로 라우팅하는 것이다 |
| **안 한다** | 프롬프트에 `ultrathink` 를 박아 강도를 올리는 것 | F-35: 예산을 세우지 않는다. 자식에는 `--effort` 가 명시적이고 5단계다 |

### 문제 정의

`lib/spawn.py:281-284` 가 `--model`/`--effort` 토큰을 이미 방출하고,
`lib/schedule.py:271-278` 의 `model_for`/`effort_for` 가 `task → config.agents → None` 폴백까지
구현하고 있다. 그런데 두 입력 모두 도달 불가능하다:

- `config.agents` 는 `lib/project.py` 의 `DEFAULT_CONFIG` 에도 `template/.sdd/config.json.tmpl`
  에도 **없다**. 사용자가 써 넣어도 스키마 밖 키다.
- `model` / `effort` 는 `lib/plan.py:19` 의 `ALLOWED_TASK_KEYS` 에 없어 하드 룰 11 로 거부된다.

결과: 두 함수는 항상 `None` 을 돌려주고 argv 에 플래그가 붙지 않는다. 자식은 언제나
세션 기본 강도로 돈다. 이것은 `lib/project.py:17-20` 주석이 금지한 "조용히 비활성화된 기능"이며,
파리티 테스트는 **두 정의를 서로만** 대조하므로 "코드가 읽는데 양쪽 다 없는" 이 부류를 못 잡는다.

### 범위

**In-Scope**
- `config.agents.{implementer_model, implementer_effort}` 기본값 정의 (양쪽 트리)
- 태스크 서브키 `model` / `effort` 와 그 검증
- 선택된 셀을 `Proc` 과 빌드 보고서에 기록
- 위 셋의 회귀 테스트

**Out-of-Scope**
- 격리 티어 계산 구현 (별도 feature)
- 모델 이름 유효성 검사 — 런타임이 거부하게 둔다. 우리가 목록을 들면 낡는다
- `--fallback-model` — 값이 증명되기 전에 넣지 않는다

### Acceptance Criteria

#### AC-01: config 기본값이 양쪽 트리에 존재한다
- **WHEN** 파리티 테스트를 실행하면
- **THE SYSTEM SHALL** `agents` 노드가 `DEFAULT_CONFIG` 와 `config.json.tmpl` 양쪽에 같은 경로로 있어 통과한다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-02: 태스크가 강도를 정하면 자식 argv 에 도달한다
- **WHEN** plan.md 태스크에 `effort:` 또는 `model:` 을 적고 컴파일하면
- **THE SYSTEM SHALL** 그 값이 `build_argv` 가 만든 argv 의 `--effort`/`--model` 로 나타난다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

#### AC-03: 잘못된 강도 값은 컴파일 에러다
- **WHEN** `effort: ultrahigh` 처럼 닫힌 집합 밖의 값을 적으면
- **THE SYSTEM SHALL** `plan-compile` 이 에러로 거부하고 허용값을 인쇄한다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-04: 선택된 셀이 기록에 남는다
- **WHEN** 태스크가 디스패치되면
- **THE SYSTEM SHALL** 그 태스크의 `{model, effort}` 를 `Proc.record()` 결과에 담는다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` regression
- `must_pass:` true

#### AC-05: 미지정이면 기존 동작이 그대로다
- **WHEN** config 와 태스크 어디에도 값이 없으면
- **THE SYSTEM SHALL** argv 에 `--model`/`--effort` 를 붙이지 않는다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` regression
- `must_pass:` true

### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 120
- `edits_per_file_max:` 6
- `forbidden_bash:` git push, rm -rf, uv add, uv remove
- `required_verification:` bash tests/run-all.sh

## Part 2: Technical Design

### 영향 파일/모듈

| 파일 | 변경 유형 | 설명 |
|---|---|---|
| template/.claude/hooks/sdd/lib/project.py | Modify | `DEFAULT_CONFIG` 에 `agents` 노드 |
| template/.sdd/config.json.tmpl | Modify | 같은 경로로 미러 (파리티 테스트) |
| template/.claude/hooks/sdd/lib/plan.py | Modify | `ALLOWED_TASK_KEYS` + `_apply_task_key` 명시 분기 + 초기 dict |
| template/.claude/hooks/sdd/lib/spawn.py | Modify | `Proc` 에 model/effort 필드와 `record()` 반영 |
| template/.claude/hooks/sdd/tests/test_spawn_routing.py | Create | argv·컴파일·기록 회귀 |
| template/.claude/skills/sdd-plan-authoring/SKILL.md | Modify | §5.2 서브키 표에 2행 추가, 룰 개수 정정 |

### 아키텍처 결정

| 결정 | 근거 |
|---|---|
| 축은 **태스크와 config 둘뿐**. 티어는 쓰지 않는다 | 티어 계산이 존재하지 않아 항상 L1 이다. 상수로 라우팅하면 손잡이가 아니다 |
| 닫힌 집합을 **컴파일 시점에** 검증한다 | 오타가 조용히 무시되면 사용자는 강도를 올렸다고 믿는다. 하드 룰 11 의 기존 규율과 같다 |
| 모델 이름은 검증하지 않는다 | 목록을 우리가 들면 낡는다. 런타임이 거부하는 편이 정확하다 |
| `_apply_task_key` 에 **명시 `elif`** 를 앞에 넣는다 | 현재 마지막 `else` 가 `isolation` 전용이라 새 키가 그리로 흘러 오파싱된다 |
| `Proc` 에 필드로 넣는다 | `meta` 에만 넣으면 `record()` 계약이 흔들린다. 원장 추적이 목적이다 |

### 검토한 대안

| 대안 | 장점 | 단점 | 선택 |
|---|---|---|---|
| MoAI 식 `{agent × 프로파일}` 행렬 | 표현력 | 이 하네스의 에이전트는 1종이라 행렬이 1×N 으로 붕괴한다 | 기각 |
| 티어(L0~L3)를 축으로 | 개념이 이미 있다 | 티어 계산 코드가 없다 — 전부 L1 | 기각 |
| 커맨드 본문에 `ultrathink` | 무료 | 자식에는 `--effort` 가 명시적·5단계. F-35 | 기각(사람용으로는 유지) |

## Part 3: Tasks

### Phase 1: 양 끝 연결
- [ ] [T001] config agents 노드를 양쪽 트리에 정의한다
  - writes: template/.claude/hooks/sdd/lib/project.py, template/.sdd/config.json.tmpl
  - verify: bash tests/run-all.sh
  - ac: AC-01

- [ ] [T002] 태스크 서브키 model/effort 를 받고 닫힌 집합을 검증한다
  - writes: template/.claude/hooks/sdd/lib/plan.py
  - needs: T001
  - verify: bash tests/run-all.sh
  - ac: AC-02, AC-03

- [ ] [T003] 선택된 셀을 Proc 에 기록한다
  - writes: template/.claude/hooks/sdd/lib/spawn.py
  - needs: T001
  - verify: bash tests/run-all.sh
  - ac: AC-04

### Phase 2: 회귀와 문서
- [ ] [T004] argv·컴파일·기록 회귀 테스트를 추가한다
  - writes: template/.claude/hooks/sdd/tests/test_spawn_routing.py
  - needs: T002, T003
  - verify: bash tests/run-all.sh
  - ac: AC-02, AC-05

- [ ] [T005] plan-authoring 서브키 표와 하드 룰 개수를 사실에 맞춘다
  - writes: template/.claude/skills/sdd-plan-authoring/SKILL.md
  - needs: T002
  - verify: bash tests/run-all.sh
  - ac: AC-03

## Part 4: Risks & Verification

### 위험

| 위험 | 영향 | 완화 | 도메인 |
|---|---|---|---|
| `_apply_task_key` 의 마지막 `else` 가 isolation 전용이라 새 키가 오파싱된다 | 값이 조용히 isolation 으로 들어가 컴파일이 엉뚱한 에러를 낸다 | 명시 `elif` 를 그 앞에 넣고 T004 가 회귀로 잠근다 | — |
| 파리티 테스트가 "양쪽 다 없는" 부류를 못 잡는다 | 같은 사고가 재발한다 | 이 feature 범위 밖. 별도로 기록한다 | global |
| `--effort` 가 `-p` 와 함께 안 먹는 런타임이 나온다 | 자식이 기동 실패 | F-31 로 실측 확인됨. 재확인 명령이 runtime-facts 에 있다 | external-api |
| 강도를 올려 비용이 늘어난다 | 예산 소진 | `--max-budget-usd` 상한이 이미 자식마다 걸린다. 기본값은 미지정으로 둔다 | — |

### 검증 기준

| 검증 항목 | 방법 | 기대 결과 |
|---|---|---|
| 전체 회귀 | bash tests/run-all.sh | exit 0 |
| 파리티 | test_default_config_matches_template | 통과 |
| argv 반영 | test_spawn_routing | `--effort`/`--model` 존재·부재 양쪽 |

### 무효화 신호 (롤백 트리거)
- `--effort` 를 붙였는데 자식이 기동에 실패한다 (F-31 이 뒤집힌 것이다)
- 기본값 미지정인데 argv 에 플래그가 붙는다 (AC-05 위반 — 기존 동작을 깼다)
