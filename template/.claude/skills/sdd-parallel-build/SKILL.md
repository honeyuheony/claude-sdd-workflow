---
name: sdd-parallel-build
description: 워크트리 풀 슬롯 운용, 슬롯 고정, test-lease 직렬화, 태스크 프롬프트 경로 규율.
---

# Parallel Build

`/sdd:build` 가 태스크를 병렬로 돌리는 메커니즘. 러너가 전부 결정적으로 수행하고,
LLM 은 이 층에 개입하지 않는다. 이 문서는 **무슨 일이 일어나는지**와
**사람이 손댈 때 지켜야 할 것**을 적는다.

---

## 1. 무엇이 병렬인가

| 층 | 병렬성 |
|---|---|
| 태스크 실행 | 병렬. 자식 `claude -p` 프로세스 K 개 |
| 통합(머지) | **직렬. 인라인.** 절대 겹치지 않는다 |
| 검증 배치 | 병렬 서브프로세스 (`&&` 단축 평가 금지) |
| docker 의존 스위트 | **직렬.** test-lease 뒤로 묶인다 |

동시 실행 수:

```
CEILING = min(config.concurrency.max, pool.size, nproc - 2, rate_headroom)
```

**`SDD_AUTONOMY` 는 CEILING 에 들어가지 않는다.** `assist` 여도 병렬로 돈다 — 직렬로
돌리려면 `config.concurrency.max` 를 1 로 둔다(`sdd config set concurrency.max 1`).
등급이 실제로 바꾸는 것은 예산 게이트(`auto` + 예산 미설정 → build 거부)와 bash-guard 다.
clamp 가 걸리면 `degradations.json` 과 화면 양쪽에 기록된다 — 침묵 강등은 없다.

---

## 2. 격리 티어

| 티어 | 실행 위치 | 쓰기 | 테스트 | 용도 |
|---|---|---|---|---|
| **L0** | 메인 체크아웃, 리스 없음 | **불가** (모든 Write 가 DENY) | 없음 | **미배선** — 컴파일러가 내보내지 않는다 |
| **L1** | 전용 pool 슬롯 | 리스 강제 | 병렬 안전 스위트만 | 구현 태스크 **기본값** |
| **L2** | 전용 pool 슬롯 | 리스 강제 | test-lease 뒤로 직렬화 | docker/DB 의존 스위트 |
| **L3** | 메인 체크아웃, 단독 | 리스 강제 | 자유 | 락파일/의존성, 마이그레이션, 리포 전역 리네임 |

L0 는 `isolation: L0` 로 **선언**할 때만 나온다 — 문법은 통과하지만(`plan.py` 의
`ISOLATION_LEVELS`) 배선이 없어 아래대로 된다.

L0 를 배선하면 그 읽기 전용 성질은 **프롬프트가 아니라 리스 부재로** 강제될 것이다 —
리스가 없으면 훅이 쓰기를 전부 거부한다. 다만 지금 그 배선이 없다: `schedule._dispatch`
는 `L3` 만 특별 취급하고 L0/L1/L2 는 전부 같은 경로(풀 슬롯 claim + `leases.write`)를 탄다.
그래서 L0 로 선언한 태스크도 슬롯과 리스를 받아 그대로 쓴다 — **기록만 L0 이고 동작은 L1**
인 거짓 티어다. 계획에 L0 가 적혀 있다고 "이 태스크는 아무것도 안 쓴다"고 읽지 않는다.

티어를 무엇이 정하는지는 `sdd-python-conventions` 의 conftest 절을 본다.

---

## 3. 슬롯 생성과 재활용

슬롯은 `.sdd/worktrees/pool-<i>` (`i ∈ 1..CEILING`).

**생성**
```
git worktree add -f -B sdd/pool-<i> <slot> <integration_sha>
```
항상 `integration_sha` 에서 분기한다 — 앞선 태스크의 통합 커밋이 보인다.

**시크릿 복사**: `config.worktree.copy_files` (기본 `[".env", ".env.local", ".env.test"]`) 를
PROJECT → 슬롯으로 복사한다. 원본 권한을 보존하고, 없으면 skip + 로그.

**부트스트랩**: `config.bootstrap.command` (기본 `uv sync`) 를 **슬롯당 1회**.
락파일 해시가 바뀌면 재실행한다. `UV_CACHE_DIR` 는 공유, `UV_PROJECT_ENVIRONMENT` 는 슬롯 로컬 고정.
**`.venv` 를 심링크로 공유하지 않는다** — `uv run` 의 암묵 재동기화가 태스크끼리 의존성을 덮어쓴다.

**재활용** (태스크 사이)
```
git -C <slot> checkout --detach                       # ★ 먼저 브랜치 참조를 놓는다
git -C <slot> checkout -B task/<feature>/<TID> <base_sha>
git -C <slot> clean -xdf -e .venv -e .env -e .env.local -e <config.worktree.preserve...>
```

`clean -xdf` 의 `-e` 목록에 없는 것은 전부 지워진다.
**슬롯 안에 증거 로그나 메모를 남기지 않는다.** `$SDD_EVIDENCE_DIR` 를 쓴다(PROJECT 절대경로).

---

## 4. 슬롯 고정 규칙 (D-29)

`git checkout -B` 는 "already checked out at" 가드를 **우회한다.**
두 워크트리가 같은 브랜치를 가리키게 만들 수 있고, 그러면 한쪽의 커밋이 다른 쪽에서 사라진다.

확정 규칙 3개:

1. **슬롯은 태스크 생애 동안 고정된다.** 재시도해도 같은 슬롯으로 돌아온다.
   권위는 `state.tasks[].slot` 이다.
2. `free(tid)` 는 반드시 `git -C <slot> checkout --detach` 를 **먼저** 한다.
3. `claim` 은 `checkout -B` 직전에 `git worktree list --porcelain` 을 파싱해
   목표 브랜치가 다른 워크트리에 매여 있으면 **하드 에러**를 낸다.

손으로 슬롯에 들어가 브랜치를 바꾸지 않는다. 바꿨으면 `/sdd:build --abort` 후 다시 시작한다.

---

## 5. test-lease (docker 스위트 직렬화)

docker/DB 를 잡는 스위트가 둘 이상 동시에 돌면 같은 포트와 같은 테이블을 서로 부순다.
그래서 **배타 리스** 하나로 묶는다.

```
sdd testlease run -- uv run pytest tests/db -q
```

- `_test.json` 을 `O_EXCL` 로 만든다. 경합하면 `config.test_lease.wait_s`(기본 900s)까지 폴링한다.
- 명령을 실행하고 **무조건 release** 한다(`try/finally`). exit code 를 그대로 전파한다.
- 리스 경로는 **PROJECT 절대경로**로 해석한다. 슬롯 상대 경로를 쓰면
  슬롯마다 자기 `_test.json` 이 생겨 배타 리스가 아무것도 배타하지 못한다.

### COMPOSE_PROJECT_NAME 고정 (D-30)

`run` 은 항상 `COMPOSE_PROJECT_NAME=sdd_<feature>` 를 주입한다.

이유: 슬롯마다 다른 compose 프로젝트가 되면 두 번째 스택이 `port is already allocated` 로 죽는다.
모든 슬롯이 **동일한 단일 스택**을 공유하고, 배타 리스가 동시성을 1로 묶으므로 안전하다.

teardown 은 release 경로(`finally`)와 stale 회수 양쪽에서 실행된다:
```
docker compose -p sdd_<feature> down -v --remove-orphans
```

고아 `sdd_*` 스택은 `/sdd:doctor` 가 검사한다. 복구는 `sdd-troubleshooting`.

`config.test_lease.enabled=false` 면 리스 없이 그대로 실행한다(오버헤드 0).

---

## 6. 통합은 관측값으로 판정한다 (D-31)

머지 전에 러너가 관측 write-set 을 만든다:

```
git diff --name-only -z <base_sha> <task_branch>
  ∪ git status --porcelain -uall -z --ignored=matching
```

gitignore 된 경로는 관측은 하되 **게이트에는 넣지 않는다** — `.venv/` 같은 정상 잔재까지
위반이 되면 아무 태스크도 통합되지 않는다. 별도 사유로만 보고된다.

**`--diff-filter` 를 붙이지 않는 것은 의도다.** `ACMRD` 는 `T`(typechange)를 빠뜨린다 —
자식이 추적 파일을 `/etc/passwd` 심링크로 바꾼 커밋이 **관측 집합에서 통째로 사라졌다**(실측).
필터를 되살리면 `tests/test_pool.py` 의 `test_typechange_to_a_symlink_is_observed` 가
즉시 깨진다. 이 문서에 맞춰 `lib/gitq.py` 를 고치려 들지 말고, 필터 없는 쪽이 정답이다.

이 **관측 집합**이 리스의 `writes` 부분집합이 아니면 **머지하지 않는다.**
`TASK_RESULT.files_written` 은 표시용이고 게이트 근거가 아니다.
자기 신고와 관측이 다르면 그 자체가 finding 으로 기록된다.

머지 후 실패하면 되돌림은 **`git revert -m 1 <merge_sha>`** 다.
`git reset --hard` 는 메인 체크아웃에서 금지이고 bash-guard 가 거부한다 —
추적 파일의 워킹트리 수정분을 정의상 폐기하기 때문이다.

충돌은 **LLM 이 해결하지 않는다.** `merge --abort` 하고 새 베이스에서 태스크를 재실행한다.
리스가 강제되므로 텍스트 충돌은 곧 "선언된 write-set 이 불충분했다"는 신호다.

---

## 7. 프롬프트 경로 규율 (기계 강제)

태스크 프롬프트에:

- **프로젝트 절대경로를 넣지 않는다.**
- **`cd /abs/path &&` 를 넣지 않는다.**
- write 대상은 **소유 루트 상대 경로**로만 표기한다.

프롬프트 생성기가 절대경로 접두사를 발견하면 **예외를 던진다.** 문서화가 아니라 기계 강제다.

이유: 자식 세션은 슬롯 안에서 뜨고, `CLAUDE_PROJECT_DIR` 도 슬롯으로 해석된다.
프롬프트에 메인 체크아웃 절대경로가 들어가면 태스크가 자기 슬롯 밖을 건드리려 하고,
write-guard 가 전부 거부하는 시간 낭비가 된다.

---

## 8. 실패 처분

| 상황 | 처분 |
|---|---|
| 1~2회 실패 | 같은 슬롯으로 재디스패치, base 를 최신 통합 HEAD 로 갱신 |
| 3회째 | L3 로 승격(단독 실행), attempts 리셋 |
| L3 에서도 실패 | `failed` + residue. **DAG 의 나머지는 계속 진행한다** |
| 영구히 막힘 | `/sdd:build --skip <TID> --reason "…"` — 사유 필수, PR 본문에 강제 게재, 바인딩된 AC 는 `UNVERIFIED` 로 강등 |
| 이미 손으로 구현됨 | `/sdd:build --adopt <TID> --evidence "<cmd>"` — 증거 명령의 exit 0 으로만 인정 |

진행은 되되 은폐는 불가능하다.
