---
name: sdd-plan-authoring
description: plan.md 4-Part 문법 — AC 바인딩, 태스크 라인, 컴파일 하드 룰 12개. 계획을 쓰거나 컴파일 에러를 고칠 때 읽는다.
---

# Plan Authoring

`specs/NNN-<slug>/plan.md` 는 기능당 **단 하나의 SPEC 문서**다. spec.md / tasks.md / requirements.md 를
따로 만들지 않는다. Part 1 이 AC 역할, Part 3 이 태스크 DAG 역할을 한다.

이 문법은 **기계가 소비한다.** `sdd plan-compile` 이 파싱하고, 위반은 에러로 phase 전이를 막는다.
"사람이 읽으면 아는 표기"는 여기서 통하지 않는다.

---

## 0. 절대 규칙 — Plan Mode 원문 그대로

**Plan Mode 에서 작성된 4-Part 계획을 요약하거나 재작성하지 않는다.**

- ExitPlanMode 직후 → 프론트매터만 붙여 **원문 그대로** 저장한다.
- PRD/계획 원문을 받으면 → Plan Mode 에서 4-Part 로 구조화한 뒤 저장한다.
- "더 낫게" 재구성하는 것은 금지. 리뷰된 본문의 해시가 승인 레코드에 박혀 있고,
  본문을 손대면 그 파트는 `stale-approved` 가 되어 게이트가 다시 닫힌다(D-13).

---

## 1. 저장 위치

```
{project_root}/specs/NNN-<slug>/
├── plan.md              ← 4-Part 통합 계획 (SSOT)
├── review/gate-A.json   ← 승인 레코드(A = Part 1). 훅이 쓴다. 손으로 만들지 않는다
├── review/gate-B.json   ← 승인 레코드(B = Part 2+3+4). 훅이 쓴다
├── verify/<runId>.json  ← 검증 verdict. 러너가 쓴다
├── session-log.md       ← 세션 추적
└── state-snapshot.json  ← /sdd:close 가 1회 기록
```

`review/**`, `verify/**`, `state-snapshot.json` 은 **모델 도구가 쓸 수 없다**(무조건 deny).
쓰려고 하면 write-guard 가 거부한다.

---

## 2. 프론트매터 (축소판)

```yaml
---
feature: 007-token-refresh
title: 만료 토큰 자동 갱신
status: planned            # state.json 의 phase 미러. 파생값이고 게이트 근거가 아니다
created: 2026-08-06
branch: feat/007-token-refresh
parts_reviewed: [1, 2, 3, 4]   # 인간 가독용 파생값 (D-14). 어떤 게이트도 읽지 않는다
---
```

삭제된 필드 — 쓰면 안 된다: `type`, `tier`, `master_plan_path`, `cycle`,
`target_save_path`, `current_phase`, `current_step`, `steering`.

`parts_reviewed` 를 손으로 고쳐도 게이트는 열리지 않는다. 권위는 `review/gate-<id>.json` 파일이다.
승인 입도는 파트가 아니라 **게이트 2개**다 — A = Part 1, B = Part 2+3+4 (`sdd-review-cycle` §2).

---

## 3. Part 1 — Context & Requirements (완료의 SSOT)

필수 섹션: `### 문제 정의` / `### 범위` (In-Scope · Out-of-Scope) / `### Acceptance Criteria`.

### 3.1 AC 바인딩 문법 (D-48)

```markdown
#### AC-01: 만료 토큰 자동 갱신
- **WHEN** access token 이 만료된 상태로 보호 API 를 호출하면
- **THE SYSTEM SHALL** refresh token 으로 1회 재발급 후 원 요청을 재시도한다
- `verify:` uv run pytest tests/auth/test_refresh.py -q
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true
```

- 헤딩은 `#### AC-<두 자리>: <제목>`. ID 는 `AC-01` 형식.
- 조건/동작은 **WHEN / THE SYSTEM SHALL** 두 줄로만 쓴다. Given/When/Then 은 폐기됐다.
- `verify:` — 단일 쉘 명령. **없으면 그 AC 는 `UNVERIFIED`** 이고,
  `must_pass: true` + `UNVERIFIED` 조합은 검증 결과가 **FAIL** 이다.
- `expect_exit:` — 정수, 기본 `0`. `verify:` 가 있는데 파싱 불가면 컴파일 에러(룰 7).
- `class:` — `functionality | contract | regression | security | performance | ux`.
  존재하는 클래스마다 최소 1개 AC 가 falsification 프로브 대상이 된다.
- `must_pass:` — 기본 `true`.
- **AC 가 0건이면 컴파일 하드 에러**(룰 6). 완료를 정의하지 않은 계획은 계획이 아니다.

### 3.2 실행 경로 Acceptance Criteria

```markdown
### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 120
- `edits_per_file_max:` 6
- `forbidden_bash:` git push, rm -rf, uv add, uv remove, alembic upgrade
- `required_verification:` uv run pytest
```

이 5줄은 장식이 아니라 **기계 소비된다**:

| 줄 | 소비처 |
|---|---|
| `tool_calls_max` / `edits_per_file_max` | 리스 `budget` → 초과하면 write-guard 가 DENY |
| `forbidden_bash` | bash-guard 추가 denylist (토큰 규칙으로 검사) |
| `required_verification` | `TASK_RESULT.tests_run[]` 이 비면 결과 거부 |

미기재는 에러가 아니라 **경고**(룰 9)이고 `config.defaults.budget` 이 적용된다.

---

## 4. Part 2 — Technical Design

필수: 영향 파일/모듈 표, 아키텍처 결정 + 근거, 검토한 대안 표.

기계 소비는 **1개뿐**: 영향 파일 표가 `writes:` 유도 후보가 된다(D-50).
blast-radius / uncertainty 같은 계산 값은 이 버전에 없다 — 쓰지 않는다.

---

## 5. Part 3 — Tasks (실행 가능한 DAG)

```markdown
## Part 3: Tasks
### Phase 2: Auth
- [ ] [T003] || refresh 로테이션 구현
  - writes: src/auth/**, tests/auth/test_refresh.py
  - needs: T001
  - verify: uv run pytest tests/auth/test_refresh.py -q
  - ac: AC-01, AC-03
- [ ] [T005] 마이그레이션 추가
  - writes: alembic/**, src/models/token.py
  - needs: T003, T004
  - verify: uv run pytest tests/db -q
```

### 5.1 태스크 라인 문법 (확정 정규식)

```
^\s*-\s*\[[ xX]\]\s*\[(T\d{2,4})\]\s*(\|\|\s*)?(.+?)\s*$
```

- 체크박스는 `[ ]` / `[x]` / `[X]` 전부 허용.
- TID 는 `T` + 숫자 2~4자리. 대괄호로 감싼다.
- `||` 는 **컴파일 린트용 마커**. 제목 앞에 온다. **스케줄러는 이것을 읽지 않는다** —
  실제 동시 실행은 `needs:` DAG · `writes:` 겹침 · CEILING 이 정한다. 마커가 하는 일은
  룰 2(에러)와 룰 8(경고)의 입력이 되는 것뿐이다.
- **제목에 경로를 쓰지 않는다**(D-50). 정보원은 `writes:` 하나뿐이다.
  `— \`src/auth/refresh.py\`` 같은 꼬리표는 문법에서 삭제됐다.

### 5.2 서브키 (태스크 라인 직후, **2~4칸 들여쓴 `- key: value`**)

| 키 | 타입 | 필수 | 기본 | 의미 |
|---|---|:--:|---|---|
| `writes` | glob 콤마목록 | `\|\|` 또는 write 태스크면 **필수** | 유도 | 선언 write-set. OWNER_ROOT 상대 |
| `needs` | TID 콤마목록 | — | `[]` | 선행 태스크 |
| `verify` | 쉘 명령 1줄 | — | 유도 | 없으면 통합 후 `done-unverified` |
| `ac` | AC-id 콤마목록 | — | `[]` | 커밋 트레일러 + 추적성 |
| `tdd` | bool | — | `config.defaults.tdd` | `true` 면 `red_evidence` 필수 |
| `isolation` | `L0\|L1\|L2\|L3` | — | 계산 | 명시하면 계산값을 덮어쓴다 |
| `model` | 모델 별칭 1개 | — | `config.agents.implementer_model` | 이 태스크의 자식 argv 에 `--model` 로 붙는다 |
| `effort` | `low\|medium\|high\|xhigh\|max` | — | `config.agents.implementer_effort` | 이 태스크의 자식 argv 에 `--effort` 로 붙는다 |

**표에 없는 키는 전부 에러다**(룰 11). `write:` `need:` `verifies:` 같은 오타가 조용히 무시되는 일은 없다.

**표에 있는 키라도 값이 닫힌 집합 밖이면 에러다.** `effort`(위 5단계) · `isolation`(`L0`~`L3`) ·
`tdd`(`true|false`) 가 그렇고, 에러 메시지는 허용값을 그대로 인쇄한다. 이 값 검증 에러에는
룰 번호가 붙지 않지만 판정은 하드 룰과 같다 — phase 전이가 없다.
`model` 만 예외로 **검증하지 않는다**: 모델 이름 목록을 문서와 컴파일러가 들면 낡는다. 런타임이 거부하게 둔다.
`effort` 허용값의 단일 출처는 `lib/plan.py` 의 `EFFORT_LEVELS` 다 (F-31 실측).

### 5.3 유도 규칙 (D-50) — 손으로 쓰는 비용을 낮춘다

- `writes:` 미기재 → 컴파일러가 `verify:` 의 테스트 경로와 Part 2 영향 파일 표에서 후보를 유도해
  **컴파일 시점에 1회 확인 질의**한다. 에러가 아니라 제안이고, 승인하면 plan.md 에 써 넣는다.
- `verify:` 미기재 → `config.verify.default_for` 의 경로→명령 매핑에서 유도한다.
- `tdd:` 는 config 기본값을 쓰고 **예외일 때만** 기재한다.

→ 대다수 태스크는 `- [ ] [T003] || 제목` + `- writes:` + `- needs:` **3줄**로 끝난다.

### 5.4 glob 의미론 (`writes:` 가 따르는 규칙)

- 구분자는 `/`, 대소문자를 구분한다. 경로는 태스크 소유 루트 상대다.
- `*` = 한 세그먼트 안(구분자 미포함), `**` = 0개 이상 세그먼트, `?` = 한 글자.
- 문자클래스 `[]` 는 **미지원**이고 쓰면 에러다.
- `src/auth/**` 는 `src/auth/` 하위 전부에 매치한다. `src/auth` 라는 **파일 자체에는 매치하지 않는다.**

---

## 6. Part 4 — Risks & Verification

필수: 위험/영향/완화 표, 검증 기준 표, 무효화 신호(롤백 트리거).

기계 소비: **없다.** 컴파일러는 Part 4 를 파싱하지 않는다 — 위험 표를 읽는 함수가
`lib/plan.py` 에 존재하지 않는다. 이 절은 **사람이 읽는 자리**다. 위험 개수도
도메인 태그(`global | security | external-api`)도 어떤 임계값에 걸리지 않는다 —
태그는 게이트 B 리뷰어에게 "여기를 먼저 보라" 고 알리는 표시일 뿐이다.
기계가 잡아 주지 않으므로, 빠뜨리면 아무도 잡아 주지 않는다.

---

## 7. 컴파일러 하드 룰 12개 (D-49)

1~7·10~12 는 **에러**(phase 전이 없음). 8·9 는 **경고**.

| # | 조건 | 판정 |
|:--:|---|:--:|
| 1 | 파싱된 태스크가 **0개** | 에러 |
| 2 | `\|\|` 마커가 있는데 `writes:` 가 없고 유도도 실패 | 에러 |
| 3 | `needs:` 사이클 (사이클 경로 전체를 출력한다) | 에러 |
| 4 | `needs:` 가 존재하지 않는 TID 를 참조 | 에러 |
| 5 | TID 중복 | 에러 |
| 6 | AC 가 **0개** | 에러 |
| 7 | `verify:` 가 있는데 `expect_exit:` 파싱 불가 | 에러 |
| 8 | 같은 Phase 의 `\|\|` 두 태스크 `writes` 가 겹침 | 경고 + 런타임 자동 직렬화 |
| 9 | 실행 경로 AC 미기재 | 경고 + `config.defaults.budget` 적용 |
| 10 | Part 3 본문의 어떤 줄이 `^\s*-\s*\[` 로 시작하거나 `[T` 를 포함하는데 **확정 정규식에 무매치** | 에러 |
| 11 | 인식된 태스크 라인 직후의 들여쓴 `- key:` 중 §5.2 표에 없는 키 | 에러 |
| 12 | Part 1 에 `### 한눈에` 절이 없음 (§11) | 에러 |

룰 2 를 다시 읽어라: **선언되지 않은 write-set 에 병렬성은 부여되지 않는다.**
룰 10 은 줄 번호 + 원문 + 기대 형식을 출력한다. 조용히 사라지는 태스크는 없다.

이 12개 외에 **번호 없는 값 검증 에러**가 있다 (§5.2 끝 참고): `effort` / `isolation` / `tdd` 의
값이 닫힌 집합 밖이면 같은 무게로 거부된다.

---

## 8. 컴파일 요약은 항상 인쇄된다 (D-51)

```
{tasks: 12, acs: 5, ignored_lines: 0, warnings: ["T007/T009 writes 중복"]}
```

**`tasks` 를 plan.md 의 태스크 수와 눈으로 대조하라.** 룰 1 은 0개일 때만 발동하므로,
한 줄이 조용히 사라지고 아무도 그 태스크를 `needs:` 로 참조하지 않으면
마이그레이션이 빠진 PR 이 만들어진다. `ignored_lines: 0` 이 아니면 멈추고 원인을 본다.

---

## 9. 자주 나는 컴파일 에러와 고치는 법

| 증상 | 원인 | 고치는 법 |
|---|---|---|
| `룰 10: 무매치 라인 L128` | 들여쓰기 5칸 이상, TID 대괄호 누락, 전각 대시 | 정규식(§5.1)에 맞춘다 |
| `룰 11: 미지 서브키 'write'` | `writes` 오타 | §5.2 표의 키만 쓴다 |
| `룰 2: T003 writes 없음` | `\|\|` 만 붙이고 write-set 미선언 | `- writes:` 를 추가한다 |
| `룰 4: needs T012 없음` | 태스크 삭제 후 참조 잔존 | 참조를 지우거나 태스크를 되살린다 |
| `룰 6: AC 0개` | AC 헤딩이 `###` 3단계 | `#### AC-01: …` 4단계로 |
| `룰 7: expect_exit 파싱 불가` | `expect_exit: 0 (성공)` 처럼 주석 혼입 | 정수만 쓴다 |
| `룰 12: 「한눈에」 절 없음` | Part 1 이 배경 문단으로 시작 | `### 한눈에` 표를 맨 앞에 놓는다(§11) |
| `T003: 알 수 없는 effort: ultrahigh` | 5단계 밖의 값 | `low\|medium\|high\|xhigh\|max` 중 하나로 |

---

## 10. 템플릿

빈 4-Part 골격은 `templates/plan.md` 에 있다. 복사해서 채운다.

## 11. 룰 12 상세 — 「한눈에」

Part 1 은 반드시 `### 한눈에` 절로 시작한다. 없으면 `sdd plan-compile` 이 거부한다.

표는 「한다 / 나란히 한다 / 안 한다」 세 행이고, **안 한다가 가장 중요하다** —
범위를 좁히는 문장이 없으면 리뷰하는 사람이 무엇이 빠졌는지 알 수 없다.

이 절의 목적은 하나다: **리뷰하는 사람이 여기까지만 읽고 승인/거부를 판단할 수 있게 하는 것.**
근거·대안·위험은 Part 2~4 에 있고, 필요할 때만 내려가서 읽는다.

용어는 `sdd-terminology` 를 따른다 — 없는 한국어를 지어내지 않는다.
