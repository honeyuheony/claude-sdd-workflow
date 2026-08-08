---
name: python-conventions
description: Python 코딩 컨벤션과 uv·FastAPI·pytest·alembic 관례. conftest 픽스처가 격리 티어를 정하는 규칙 포함.
---

# Python Conventions

## Core
- Formatter: Ruff | Linter: Ruff | Type checker: mypy
- Type hints: required
- Naming: `snake_case` (functions/vars), `PascalCase` (classes), `UPPER_SNAKE_CASE` (constants)
- 설정은 전부 `pyproject.toml` 한 곳: `[tool.ruff]`, `[tool.mypy]`, `[tool.pytest.ini_options]`

## Documentation
- Comments: explain WHY (not WHAT)
- Docstrings: complex functions only

## Error Handling
- Use specific exceptions (UserNotFoundError, ValidationError, etc.)
- Convert to HTTP exceptions at API layer

## Testing
- Pattern: `test_<what>_<condition>_<expected_result>`
- Structure: Arrange -> Act -> Assert

## Code Quality
- One function = one responsibility
- Minimize side effects, prefer pure functions
- YAGNI -- simplest solution; add complexity only when needed

---

## uv 워크플로

| 명령 | 상태 | 비고 |
|---|---|---|
| `uv run …` | allow | 모든 실행은 `uv run` 을 거친다 |
| `uv sync` | allow | 슬롯 부트스트랩. 러너가 슬롯당 1회 실행 |
| `uv add` / `uv remove` | **ask** | 의존성 추가는 사람 승인 사항 |
| `pip install` (전역) | **deny** | 안전 바닥이 거부한다 |

- 태스크가 의존성을 추가해야 한다고 판단하면 **직접 실행하지 말고** `blockers[]` 로 보고한다.
  `pyproject.toml` / `uv.lock` 은 `shared_build_paths` 라서 그 태스크는 L3 로 올라간다.
- 워크트리 슬롯은 각자 자기 `.venv` 를 갖는다(`UV_PROJECT_ENVIRONMENT` 슬롯 고정).
  `.venv` 를 심링크로 공유하지 않는다 — `uv run` 의 암묵 재동기화가 태스크끼리 서로 덮어쓴다.

## FastAPI

- 레이어: `routers/` → `services/` → `repositories/` → `models/` 단방향.
- 라우터는 요청/응답 스키마 변환과 예외 → HTTPException 변환만 한다. 비즈니스 로직 금지.
- 의존성 주입은 `Depends()` 로 표현하고 전역 싱글턴을 만들지 않는다.
- pydantic 모델은 요청/응답 전용. DB 모델과 같은 클래스를 재사용하지 않는다.
- async 라우트 안에서 blocking I/O 를 호출하지 않는다 (`run_in_threadpool` 또는 async 드라이버).

## pytest

- 파일 `tests/<layer>/test_<module>.py`, 함수 `test_<what>_<condition>_<expected_result>`.
- `-q` 를 기본으로 쓴다. AC 의 `verify:` 명령도 `-q` 로 통일한다.
- 마커는 `pyproject.toml` 에 등록한다. 미등록 마커는 ruff/pytest 경고를 만든다.
- 테스트를 skip/xfail 로 무력화해서 통과시키지 않는다. 그건 통과가 아니다.

### conftest 체인과 픽스처 스코프가 격리 티어를 정한다 (D-28)

**이것이 이 문서에서 가장 기계적으로 중요한 절이다.**

pytest 의 `conftest.py` 는 상위 디렉토리에서 하위로 **전이적으로** 적용된다.
따라서 `tests/auth/test_refresh.py` 한 파일만 실행해도
루트 `tests/conftest.py` 의 `db_session` 픽스처가 딸려 와 실제 DB 를 잡을 수 있다.

경로만 보고 "이건 유닛 테스트니 병렬 안전"이라고 판단하면
두 태스크가 같은 5432 를 동시에 truncate 한다.

티어 계산은 **경로 휴리스틱이 아니라 수집된 증거**로 한다. 판정 주체는
`plan.isolation_for(task, config, evidence)` 이고, 계산 시점은 **`plan-compile`** 이다
(빌드 시점이 아니다 — 사람이 `plan.md` 를 승인할 때 티어가 이미 보여야 한다):

```
0. plan.md 에 `isolation:` 이 명시되면 그것이 이긴다        → declared
1. writes 없음                                              → L1 + 경고
     computed:no-writes — **L0 가 아니다** (아래 주석)
2. writes ∩ config.isolation.shared_build_paths ≠ ∅          → L3 (단독 실행)
     computed:shared-build-path:<걸린 config 글롭>
3. 정적 픽스처 스캐너의 히트 경로 ∩ 태스크 소유 파일 ≠ ∅     → L2
     computed:docker-fixture:<픽스처 이름>
4. 루트 conftest.py (깊이 ≤2) 가 그 히트에 있으면
     config.isolation.docker_test_default = "L2"             → 증명 전까지 전부 L2
     computed:docker-default
5. 그 외                                                     → L1 (computed:default)
* 증거 없음(단위 테스트·`--no-write` 미리보기) → 3·4 건너뜀 + L1 + 경고 (computed:no-evidence)
* 증거 수집 실패(스캔 예외·truncated)         → L2 보수적 강등 + degradations 기록
                                                (computed:scan-failed)
* config.isolation.fixture_scan = false        → 3·4 끔 + L1 + 경고
                                                (computed:fixture-scan-off)
```

**규칙 3 의 증거는 pytest 수집이 아니라 정적 스캐너다.** `runner._docker_fixture_scan()` 이
`tests/` · `test/` · `src/` 를 걸으며 `.py/.ts/.js/.tsx` 본문에서 `docker_fixture_names` 를
`\b이름\b` 정규식으로 찾아 `{픽스처 이름: [경로]}` 를 돌려주고, 러너가 이것을 `evidence` 로
`plan.compile()` 에 넘긴다. 컴파일 시점에 `pytest --collect-only` 를 띄우지 않는 이유는
① 프로젝트 테스트 의존성 설치를 전제하고 ② 느리고 ③ collect 실패가 컴파일 실패로 번지기
때문이다. 대가는 **오탐**이다 — 주석·문자열에 이름이 있어도 히트한다. 보수적 방향이라
수용하고, 어느 이름이 걸렸는지는 `isolation_source` 에 남으므로 사람이 즉시 식별한다.

스캐너는 레포 전역 결과를 준다. 그것을 태스크에 귀속시키는 기준이 **태스크 소유 파일**이다:
`writes` 글롭 + `verify` 명령 안의 경로 토큰. `verify` 를 함께 보는 이유는 구현만 하고 기존
테스트를 돌리는 태스크(픽스처 사용 파일이 `writes` 밖)를 놓치지 않기 위해서다.

**규칙 1 이 L0 가 아닌 것은 의도다.** 스케줄러의 `_dispatch` 는 `L3` 만 특별 취급하고
L0/L1/L2 는 전부 같은 경로(풀 슬롯 + 리스)를 탄다. `writes` 없는 태스크에 L0 를 찍으면
**기록만 L0 이고 동작은 L1** 인 거짓 티어가 된다. L0 는 `isolation:` 으로 선언하거나
리서치 렌즈·크리틱처럼 리스를 아예 주지 않는 역할에서만 나온다 — 계산 결과로는 나오지 않는다.

기본 docker 픽스처 이름:
`db_session`, `engine`, `async_engine`, `docker_compose`, `testcontainer`, `postgres`, `redis`.
프로젝트에 다른 이름이 있으면 `.sdd/config.json` 의 `isolation.docker_fixture_names` 에 추가한다.

**그래서 실천 규칙**: DB/docker 를 쓰는 픽스처는 **이름을 위 목록에 맞추거나 config 에 등록한다.**
그러지 않으면 병렬 실행에서 서로를 깨뜨린다.

## alembic

- 마이그레이션은 항상 `alembic/**` 를 쓰므로 `shared_build_paths` 에 걸려 **L3 태스크**가 된다.
  같은 웨이브에서 다른 태스크와 병렬 실행되지 않는다 — 정상이다.
- `alembic upgrade` 는 `ask` 등급이고, 태스크 리스의 `forbidden_bash` 기본 목록에도 들어 있다.
  태스크가 직접 DB 를 올리지 않는다.
- 리비전 파일은 자동 생성 후 **반드시 사람이 읽는다**. autogenerate 의 drop 은 신뢰하지 않는다.
- downgrade 를 비워 두지 않는다. 롤백 불가한 마이그레이션은 Part 4 위험 표에 올린다.
