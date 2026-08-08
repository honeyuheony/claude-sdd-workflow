---
feature: 002-isolation-tiers
title: 격리 티어(L0~L3) 계산을 구현한다
status: plan
created: 2026-08-08
branch: feat/002-isolation-tiers
parts_reviewed: []
---

# 격리 티어 계산

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | 태스크의 격리 티어를 `plan-compile` 시점에 계산해 `isolation`/`isolation_source` 에 채운다 | 티어의 **효과는 이미 배선돼 있는데 계산만 없다.** 지금은 모든 태스크가 조용히 L1 이고, 그래서 `uv.lock`·`alembic/**` 를 건드리는 태스크가 병렬로 머지되고 docker 태스크가 test-lease 를 안 잡는다 |
| **나란히 한다** | 죽은 config 키 3개(`shared_build_paths`·`fixture_scan`·`docker_test_default`)에 소비자를 붙인다 | 계산 함수의 입력이 정확히 그 셋이다. 같은 변경의 앞뒷면이다 |
| **안 한다** | L0 의 런타임 동작 배선, `verify.scope_markers` 살리기, config↔코드 파리티 검사 | 각각 별개 결정이다. 특히 L0 는 배선 없이 내보내면 L1 과 동작이 같아 **거짓 티어**가 된다 — Part 2 에서 다룬다 |

### 문제 정의

관측된 사실만 적는다.

**1. 계산 함수가 존재하지 않는다.** `lib/plan.py:544` 가 컴파일 끝에 이렇게 쓴다:

```python
task["isolation_source"] = "declared" if task["isolation"] else "computed:pending"
```

`"computed:pending"` 은 계산을 기다린다는 표식인데, **이 값을 바꾸는 코드가 레포 어디에도 없다.**
`grep -rn "computed:" lib/` 의 결과는 이 한 줄과 `escalated:` 뿐이다.

**2. 그래서 전부 조용히 L1 이 된다.** 소비자들이 `or "L1"` 로 접는다:

| 위치 | 코드 | 결과 |
|---|---|---|
| `schedule.py:137` | `iso = str(task.get("isolation") or "L1")` | 웨이브 편성에서 L3 단독 실행이 발동하지 않는다 |
| `schedule.py:648` | 같은 폴백 | 디스패치가 L3 분기를 타지 않는다 |
| `schedule.py:891,1320` | `test_lease=(iso == "L2")` | docker 태스크가 test-lease 를 **잡지 않는다** |
| `leases.py:302` | `task.get("isolation") or "L1"` | 리스 레코드에 사실과 다른 티어가 박힌다 |

**3. 효과는 살아 있고 테스트도 있다.** `test_schedule.py` 에 L2/L3 **효과** 테스트가
7건 있다(196·201·546·555·566·576·1118). 즉 티어가 붙기만 하면 동작은 이미 검증된 채로 작동한다.
없는 것은 오직 입력→티어 매핑이다.

**4. 규칙은 문서에 이미 있다.** `python-conventions/SKILL.md:76-84` 에 0~5단계로:

```
0. plan.md 에 isolation: 이 명시되면 그것이 이긴다
1. writes 없음                                     → L0
2. writes ∩ config.isolation.shared_build_paths ≠ ∅ → L3
3. 수집된 픽스처 ∩ config.isolation.docker_fixture_names ≠ ∅ → L2
4. 루트 conftest 에 DB/docker 심볼 → config.isolation.docker_test_default
5. 그 외                                            → L1
* 3단계 실행 실패 → L2 로 보수적 강등 + degradations 기록
```

**5. 입력 config 의 소비자가 0개다.** 실측:

| 키 | 소비자 |
|---|---|
| `isolation.shared_build_paths` | **0** (`project.py:38` 의 기본값 정의뿐) |
| `isolation.fixture_scan` | **0** |
| `isolation.docker_test_default` | **0** — `runner.py:543` 이 `init detect` 의 *제안값*으로 쓸 뿐, 티어 계산과 무관 |
| `isolation.docker_fixture_names` | 1 (`runner._docker_fixture_scan`, 역시 `init detect` 전용) |

**같은 병의 다른 사례**: `verify.scope_markers` 도 소비자 0개다. 이 계획은 그것까지 고치지
않지만, 문서와 config 가 코드보다 앞서가는 것이 단발 사고가 아니라는 근거로 적어 둔다.

**6. 001 에서 안 터진 것은 운이다.** 태스크 5개가 전부 순수 파이썬이라 공유 빌드 경로도
docker 픽스처도 건드리지 않았다. 다음 feature 가 `pyproject.toml` 을 건드리는 순간 터진다.

### 범위

**In-Scope**

- 티어 계산 함수 — 문서된 0~5단계를 코드로. 순수 함수로 만들어 단위 테스트가 가능해야 한다.
- `plan-compile` 에서의 호출 — `isolation_source` 를 `computed:<근거>` 로 채운다.
  근거 문자열이 **어느 규칙이 발동했는지** 말해야 한다. `computed:` 하나로 뭉뚱그리지 않는다.
- 선언 우선 규칙(0단계) 보존 — `plan.md` 의 `isolation:` 은 계산을 이긴다.
- 판정 불가 시의 보수적 강등과 그 사실의 `degradations` 기록.
- `computed:pending` 이 컴파일 산출물에 **1건도 남지 않는다**는 회귀 가드.

**Out-of-Scope**

- **L0 의 런타임 동작.** `_dispatch` 는 `L3` 만 특별 취급하고 나머지는 전부 같은 경로
  (풀 슬롯 + 리스)를 탄다. 지금 L0 를 내보내면 L1 과 동작이 완전히 같다 — 즉 **기록만
  다르고 실제로는 거짓인 티어**가 된다. 내보낼지 말지는 Part 2 의 결정 사항이고,
  L0 의 "리스 없음 / 모든 Write DENY" 배선 자체는 이 feature 에서 하지 않는다.
- `verify.scope_markers` 부활.
- config↔코드 파리티 검사(코드가 읽는 config 경로를 AST 로 훑어 대조). 별개 feature 다.
- 런타임 승격 경로(`requeue` 의 `escalated:`) 변경. 이미 동작하고 이번 변경과 독립이다.
- 기존 `plan.md` 들의 소급 재계산.

### Acceptance Criteria

#### AC-01: 티어 계산은 문서된 순서대로 판정한다
- **WHEN** 태스크의 `writes`·수집된 픽스처 이름·`config.isolation` 이 주어지면
- **THE SYSTEM SHALL** `python-conventions/SKILL.md:76-84` 의 0~5단계를 **그 순서대로** 적용해
  `L0`~`L3` 중 하나와 그 근거를 돌려준다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k isolation_tier
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

#### AC-02: 공유 빌드 경로를 쓰는 태스크는 L3 가 된다
- **WHEN** 태스크의 `writes` 가 `config.isolation.shared_build_paths` 와 교집합을 가지면
- **THE SYSTEM SHALL** 그 태스크를 `L3` 로 판정하고 `isolation_source` 에 **어느 경로가
  걸렸는지** 남긴다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k shared_build_path
- `expect_exit:` 0
- `class:` functionality
- `must_pass:` true

#### AC-03: 선언이 계산을 이긴다
- **WHEN** `plan.md` 태스크에 `isolation:` 이 명시되어 있으면
- **THE SYSTEM SHALL** 계산을 하지 않고 선언값을 그대로 두며 `isolation_source` 를
  `declared` 로 유지한다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k declared_beats_computed
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-04: `computed:pending` 이 산출물에 남지 않는다
- **WHEN** `plan-compile` 이 정상 종료하면
- **THE SYSTEM SHALL** 모든 태스크의 `isolation_source` 가 `declared` · `computed:*` ·
  `escalated:*` 중 하나이며 `computed:pending` 은 **0건**이다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k no_pending_isolation_source
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-05: 기존 티어 효과와 하네스 전체가 그대로다
- **WHEN** 하네스 테스트 전체를 돌리면
- **THE SYSTEM SHALL** 기존 L2/L3 효과 테스트 7건을 포함해 전부 통과한다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` regression
- `must_pass:` true

### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 120
- `edits_per_file_max:` 6
- `forbidden_bash:` git push, rm -rf, uv add, uv remove, alembic upgrade
- `required_verification:` bash tests/run-all.sh

## Part 2: Technical Design

### 지배적 제약

`plan.compile(md, config)` 은 **순수 함수**다 — 마크다운과 config 를 받아 dict 를 돌려주고
파일시스템에 접근하지 않는다. 그런데 문서된 규칙 3·4 는 픽스처 스캔이라는 **파일시스템 증거**를
요구한다. 이 긴장이 이 설계의 전부이고, 아래 결정들은 전부 여기서 파생된다.

해법은 **증거 수집과 판정을 분리**하는 것이다. 판정은 순수 함수로 `plan.py` 에 남고,
증거는 러너(`cmd_plan_compile`)가 모아 인자로 넘긴다. 그래야 AC-01 이 요구하는
"순수 함수 단위 테스트"가 성립한다.

### 영향 파일/모듈

| 파일 | 변경 유형 | 설명 |
|---|---|---|
| `template/.claude/hooks/sdd/lib/plan.py` | Modify | 순수 판정 함수 `isolation_for()` 추가. `compile()` 에 `evidence` 선택 인자를 받아 `:544` 의 `computed:pending` 을 실제 계산으로 교체 |
| `template/.claude/hooks/sdd/lib/runner.py` | Modify | `_docker_fixture_scan` 을 `cmd_plan_compile` 에서도 호출해 증거를 모아 `compile()` 에 넘긴다. `init detect` 전용이던 것을 재사용한다 |
| `template/.claude/hooks/sdd/tests/test_plan.py` | Modify | AC-01~04 의 단위 테스트. 현재 이 파일에 isolation 테스트는 **0건**이다 |
| `template/.claude/skills/sdd/python-conventions/SKILL.md` | Modify | 규칙 1(L0)과 규칙 3의 증거 출처를 구현 사실에 맞춘다 |
| `docs/architecture.md` | Modify | 티어 계산 시점과 증거 흐름을 1개 절로 |

### 아키텍처 결정

| 결정 | 근거 |
|---|---|
| **판정은 `plan.py` 의 순수 함수, 증거 수집은 `runner.py`** | `compile()` 의 순수성이 이 모듈의 유일한 테스트 가능성이다. FS 접근을 들이면 `test_plan.py` 전체가 tmpdir 픽스처를 요구하게 된다 |
| **`isolation_for()` 는 `(level, source)` 튜플을 돌려준다** | `source` 가 어느 규칙이 발동했는지 말해야 한다(Part 1 In-Scope). `computed:` 하나로 뭉개면 지금과 같은 불투명이 재발한다 |
| **규칙 3의 증거는 `pytest --collect-only` 가 아니라 기존 정적 스캐너** | `runner._docker_fixture_scan()` 이 이미 픽스처 이름을 정적으로 훑는다(`{name: [paths]}` 반환). 컴파일 시점에 pytest 를 띄우면 ① 프로젝트 테스트 의존성 설치를 전제하고 ② 느리고 ③ collect 실패가 컴파일 실패로 번진다. **문서를 코드에 맞춰 고친다** |
| **태스크↔픽스처 매핑은 `writes` 글롭과 `verify` 경로로 한다** | 스캐너는 레포 전역 결과를 준다. 태스크에 귀속시키려면 그 태스크가 소유한 파일과 교차해야 한다 |
| **규칙 4는 같은 스캔 결과를 재사용한다** | 스캐너가 이미 `tests/` 를 걷으므로 루트 `conftest.py` 히트는 그 결과 안에 있다. 별도 스캐너를 만들지 않는다 |
| **L0 를 내보내지 않는다.** `writes` 없음 → `L1` + `computed:no-writes` + 경고 | `_dispatch` 는 `L3` 만 특별 취급하고 L0/L1/L2 는 전부 같은 경로(풀 슬롯 + 리스)를 탄다. L0 를 내보내면 **기록만 L0 이고 동작은 L1** 인 거짓 티어가 된다. 거짓 기록보다 정직한 L1 + 경고가 낫다. L0 배선은 별개 feature |
| **증거 부재와 증거 실패를 구분한다** | 증거 **없음**(단위 테스트, `--no-write` 미리보기) → 규칙 3·4 건너뛰고 L1 + 경고. 증거 수집 **실패**(스캔 예외·truncated) → 문서대로 **L2 로 보수적 강등** + `degradations` 기록. 둘을 같게 처리하면 미리보기 한 번에 전 태스크가 L2 가 된다 |
| **`fixture_scan: false` 면 규칙 3·4 를 끈다** | 이 키에 소비자를 주는 가장 단순하고 정직한 의미다. 끄면 L1 로 떨어지고 그 사실이 경고에 남는다 |

### 검토한 대안

| 대안 | 장점 | 단점 | 선택 |
|---|---|---|---|
| `compile()` 안에서 직접 FS 스캔 | 호출부 변경 없음, 코드 한 곳 | `compile()` 의 순수성 파괴 → `test_plan.py` 전부가 tmpdir 을 요구. AC-01 의 "순수 함수" 요건과 충돌 | 기각 |
| 새 모듈 `lib/isolation.py` | 관심사 분리가 선명 | 판정 규칙이 `plan.py` 의 태스크 스키마에 밀착돼 있어 순환 의존이 생긴다. AC 들도 `test_plan.py` 를 가리킨다 | 기각 |
| 문서대로 `pytest --collect-only --fixtures-per-test` 실행 | 문서와 100% 일치, 실제 수집 결과라 정확 | 컴파일이 프로젝트 테스트 의존성 설치를 전제하게 된다. `uv` 부재 환경에서 컴파일 자체가 죽는다. 정적 스캐너가 이미 있는데 새 실행 경로를 만든다 | 기각 — **문서를 고친다** |
| L0 를 계산해서 내보내되 동작은 L1 | 문서와 일치 | 기록과 동작이 어긋난다. 이 하네스가 반복해서 고쳐 온 결함 유형(⑬ `backend: plannotator` 거짓 기록)과 같은 종류다 | 기각 |
| 티어를 `build` 시점에 계산 | 증거가 최신 | 계획 검토 시점에 티어를 볼 수 없다. 사람이 `plan.md` 를 승인할 때 병렬성을 모른 채 승인하게 된다 | 기각 |

### 증거 흐름

```
cmd_plan_compile (runner.py)
  └─ _docker_fixture_scan(ctx)          기존 함수 재사용
       → {"fixtures": {이름: [경로]}, "truncated": bool, "docker_suite": bool}
  └─ evidence = {"docker_fixtures": …, "truncated": …, "scanned": True}
  └─ plan.compile(md, config, evidence=evidence)
       └─ 태스크마다 isolation_for(task, config=cfg, evidence=evidence)
            0. task["isolation"] 있음        → (그 값, "declared")
            1. writes 없음                   → ("L1", "computed:no-writes") + 경고
            2. writes ∩ shared_build_paths   → ("L3", "computed:shared-build-path:<걸린 글롭>")
            3. 태스크 소유 파일 ∩ docker 픽스처 → ("L2", "computed:docker-fixture:<이름>")
            4. 루트 conftest 히트            → (docker_test_default, "computed:docker-default")
            5. 그 외                         → ("L1", "computed:default")
            * evidence 없음     → 3·4 건너뜀 + 경고
            * evidence 실패     → ("L2", "computed:scan-failed") + degradations
```

## Part 3: Tasks

### Phase 1: 판정

- [ ] [T001] 격리 티어 판정을 순수 함수로 구현한다
  - writes: template/.claude/hooks/sdd/lib/plan.py, template/.claude/hooks/sdd/tests/test_plan.py
  - verify: PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k "isolation_tier or shared_build_path or declared_beats_computed"
  - ac: AC-01, AC-02, AC-03
  - tdd: true

- [ ] [T002] 컴파일 호출부를 붙여 `computed:pending` 을 없앤다
  - writes: template/.claude/hooks/sdd/lib/plan.py, template/.claude/hooks/sdd/tests/test_plan.py
  - needs: T001
  - verify: PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_plan.py -k no_pending_isolation_source
  - ac: AC-04
  - tdd: true

### Phase 2: 배선과 문서

- [ ] [T003] 러너가 픽스처 증거를 모아 컴파일러에 넘긴다
  - writes: template/.claude/hooks/sdd/lib/runner.py, template/.claude/hooks/sdd/tests/test_runner.py
  - needs: T002
  - verify: bash tests/run-all.sh
  - ac: AC-04, AC-05
  - tdd: true

- [ ] [T004] || 문서를 구현 사실에 맞춘다
  - writes: template/.claude/skills/sdd/python-conventions/SKILL.md, docs/architecture.md
  - needs: T002
  - verify: bash tests/run-all.sh
  - ac: AC-05
  - tdd: false

`T004` 는 `tdd:false` 다 — 문서 변경이라 실패하는 테스트를 먼저 쓸 대상이 없다.
근거를 여기 적어 둔다(plan-authoring §5.2 요구).

`T001`·`T002` 는 같은 파일을 쓰므로 `||` 를 붙이지 않았다. `T003`·`T004` 는 write-set 이
겹치지 않아 병렬이 가능하고, `T004` 에만 `||` 를 붙였다.

## Part 4: Risks & Verification

### 위험

| 위험 | 영향 | 완화 | 도메인 |
|---|---|---|---|
| 정적 스캐너 **미탐** — 픽스처를 간접 참조(재수출·동적 이름·다른 파일의 헬퍼 경유)하면 못 잡는다. 그 태스크는 L1 로 남는다 | L2 여야 할 두 태스크가 병렬로 돌아 **같은 포트·같은 DB 를 동시에 친다.** 하네스가 막으려던 바로 그 사고이고, 실패가 조용하다 | `docker_test_default` 규칙 4 가 그물이다 — 루트 conftest 에 docker 심볼이 있으면 증명 전까지 전부 L2. 이 그물이 실제로 작동하는지 T003 에서 실측한다. 그래도 남는 구멍은 `isolation:` 명시로 사람이 덮는다 | global |
| 정적 스캐너 **오탐** — 픽스처 이름이 주석·문자열·무관한 식별자로 등장해도 히트한다(현재 구현은 `\b이름\b` 정규식이다) | 불필요한 L2 가 늘어 test-lease 경합으로 빌드가 직렬화된다. 느려질 뿐 틀리지는 않는다 | 보수적 방향의 오차라 수용한다. `isolation_source` 에 **어느 이름이 걸렸는지** 남기므로 사람이 오탐을 즉시 식별할 수 있다 | — |
| L3 증가 — `pyproject.toml`·`uv.lock` 은 흔한 write 라 예상보다 많은 태스크가 L3 가 될 수 있다 | L3 는 빈 필드를 요구하므로 병렬성이 통째로 사라진다. 4-way 빌드가 사실상 직렬이 된다 | 컴파일 요약에 티어 분포를 인쇄해 **승인 전에** 보이게 한다. 과하면 `shared_build_paths` 를 좁히는 것이 정답이고 그 판단은 사람이 한다 | — |
| `writes` 글롭과 스캔 결과 경로의 매칭 규칙 불일치 — 글롭 의미론(§5.4)과 `project.rel` 경로 표기가 어긋나면 교차가 언제나 공집합이 된다 | 규칙 3 이 **항상 거짓**이 되어 아무도 L2 가 안 된다. 조용한 무효화라 테스트 없이는 안 보인다 | T001 에 "히트가 실제로 잡히는" 양성 케이스와 "안 걸려야 하는" 음성 케이스를 **둘 다** 넣는다. 양성 케이스가 없으면 이 위험이 그대로 남는다 | — |
| 기존 `001-effort-routing` 의 `plan.md` 를 재컴파일하면 티어가 바뀐다 | 001 은 이미 closed 라 실해는 없지만, 재컴파일 시 `state.json` 의 티어가 달라져 기록이 어긋난다 | Part 1 Out-of-Scope 에 소급 재계산을 명시적으로 제외했다. 001 을 재컴파일하지 않는다 | — |
| 문서를 코드에 맞추면서 `python-conventions` 의 다른 서술과 어긋난다 | SKILL 이 자기모순을 갖게 되고, 다음 사람이 어느 쪽을 믿을지 모른다 | T004 에서 규칙 1·3 만 고치고 그 두 곳이 SKILL 안의 다른 언급(43줄 alembic, 96줄)과 충돌하지 않는지 확인한다 | — |

### 검증 기준

| 검증 항목 | 방법 | 기대 결과 |
|---|---|---|
| 판정 순서가 문서와 같다 | `pytest -k isolation_tier` | exit 0 |
| 공유 빌드 경로 → L3, 근거 문자열에 걸린 글롭이 남는다 | `pytest -k shared_build_path` | exit 0 |
| 선언이 계산을 이긴다 | `pytest -k declared_beats_computed` | exit 0 |
| `computed:pending` 0건 | `pytest -k no_pending_isolation_source` | exit 0 |
| 기존 티어 효과 7건 무손상 | `bash tests/run-all.sh` | exit 0 |
| docker 픽스처 양성 케이스가 **실제로** L2 를 만든다 | T001 의 양성 케이스 | exit 0 |

### 무효화 신호 (롤백 트리거)

- 규칙 3 이 어떤 입력으로도 발동하지 않는다 → 경로 매칭이 깨진 것이다. 이 계획의 규칙 3 은 무효다.
- 컴파일 요약의 티어 분포가 **전부 L3** 다 → `shared_build_paths` 기본값이 이 레포에 과하다.
  계산이 아니라 config 기본값을 다시 봐야 한다.
- `plan-compile` 이 픽스처 스캔 때문에 눈에 띄게 느려진다(체감 1초 이상) → 컴파일 시점 스캔이
  틀린 선택이다. 증거 수집을 build 시점으로 옮기는 설계로 되돌아간다.
