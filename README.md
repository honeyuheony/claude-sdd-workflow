# SDD v2 — Claude Code 네이티브 SDD 하네스

계획을 사람이 승인하고, 그 계획을 기계가 병렬로 실행하고, 통과 여부를 사람이 아니라 **파일과 exit code** 가 결정하게 하는 하네스다.

- 제어 평면은 **python3 표준 라이브러리 러너 1개**(`.claude/hooks/sdd/sdd`)다. `jq`·`node`·Go 바이너리·컴파일 산출물이 없다.
- 강제 평면은 **PreToolUse/PostToolUse/Stop 훅 9개**다. 산문이 아니라 훅이 거부한다.
- 설치 단위는 **프로젝트 스코프 `.claude/`** 다. `~/.claude/` 전역 설치를 전제하지 않는다.
- 에이전트는 워크트리 슬롯 안에서 도는 **자식 `claude -p` 프로세스**이고, 쓰기 권한은 write-lease 로 제한된다.

설계 결정의 전문은 [`docs/architecture.md`](docs/architecture.md), 그 근거가 되는 실측 사실은 [`docs/runtime-facts.md`](docs/runtime-facts.md) 에 있다.

---

## 무엇을 강제하고, 무엇을 강제하지 않는가

> **강제되는 구간은 `/sdd:build`·`/sdd:fix` 실행 중과 ExitPlanMode 시점 두 곳뿐이다.** (D-09)

그 밖의 대화형 편집은 막지 않는다. 아래 흐름도는 **권장 순서**이지 전 구간 강제가 아니다.

```
/sdd:init    (레포당 1회)   설치 · 프로젝트 탐지 · .gitignore 병합
   ↓
/sdd:plan                   리서치 팬아웃 → 사람 리뷰 사이클 → 컴파일
   ↓  ■ 강제: ExitPlanMode 시점 — 4파트 승인 레코드 + 해시 일치 (fail-closed)
/sdd:build                  DAG 스케줄러 (병렬 자식 프로세스 + 직렬 머지)
   ↓  ■ 강제: 실행 중 내내 — write-lease · bash 안전 바닥 · 하네스 자가수정 금지
/sdd:verify                 결정적 배치 + AC 러너 + 저지 패널 (최종 패스는 항상 --fresh)
   ↓  □ 게이트(러너 판정): verdict 가 PASS 가 아니면 close 거부
/sdd:close                  브랜치 push + PR 생성. 머지하지 않는다.

곁가지: /sdd:fix             계획 사이클 없는 유한 큐 수정 (강제 구간에 포함된다)
```

■ = 훅이 툴 호출을 거부한다. □ = 러너가 커맨드를 거부한다(훅이 아니므로 셸에서 우회 가능하다).

---

## 빠른 시작

### 0. 사전 요구사항

| 필요 | 없으면 |
|---|---|
| `git` 레포(최상위에서 실행) | 설치가 exit 2 로 중단 |
| `python3` (3.9+) | 설치가 exit 3 로 중단. 훅·러너 전체가 python3 다 |
| `claude` 실행파일 | 설치가 exit 4 로 중단. 러너가 자식 프로세스를 못 띄운다 |
| `gh` / `docker` / `uv` | 없어도 설치된다. 관련 기능만 **명시적으로 강등**된다(`degradations.json` + 화면) |

### 1. 설치

```bash
git clone <이 레포> ~/tools/claude-sdd-workflow
cd /path/to/your-repo                    # git 레포 최상위
bash ~/tools/claude-sdd-workflow/install.sh . --dry-run   # 무엇을 쓸지 먼저 본다
bash ~/tools/claude-sdd-workflow/install.sh .
```

배치되는 것: `.claude/{hooks,agents,skills,commands}/sdd/` + `.claude/settings.json` +
`.claude/scripts/sdd-statusline.sh`, 루트 `CLAUDE.md`, `.sdd/{config.json,manifest.json,.root}` 와 런타임
디렉토리들, `specs/`, 그리고 타깃 `.gitignore` 에 **멱등 병합**되는 마커 블록
(`# >>> sdd v2 >>>` … `# <<< sdd v2 <<<`, 실질 내용은 `.sdd/` 와 `*.sdd-new` 두 줄).

**사용자가 수정한 파일은 절대 덮어쓰지 않는다.** 충돌하면 `<path>.sdd-new` 로 병기하고 리포트한다(D-43).
`CLAUDE.md` 와 `.sdd/config.json` 은 사용자 소유 구역이라 `--force` 로도 건드리지 않는다.

### 2. 확인

Claude Code 를 그 레포에서 열고:

```
/sdd:doctor
```

검사 22건(훅 배선 9개, 실행 권한, 합성 자기시험, 항상 로딩 예산, 채택 비용, 매니페스트 드리프트,
`sdd` 이름 충돌, stale enforce, 고아 compose 스택, CEILING clamp …)을 한 번에 돈다.
**합성 자기시험**은 실제 payload 를 `sdd-hook.sh write-guard` 의 stdin 에 먹여 deny JSON 이 나오는지 본다 —
"훅이 등록되어 있다"가 아니라 "훅이 실제로 거부한다"를 확인하는 항목이다.

### 3. 첫 기능

```
/sdd:plan "만료된 액세스 토큰을 refresh 로 1회 재발급한다"
```

리서치 팬아웃 → Part 1~4 를 사람이 승인하는 리뷰 사이클 → 컴파일 순으로 진행한다.
**사이클 프로토콜의 단일 소스는 `sdd:review-cycle` 스킬이다** — 이 README 는 그것을 설명하지 않는다(사본이 생기면 드리프트한다).

승인이 끝나면 `phase` 가 `planned` 로 올라가고, 그 다음은 셋뿐이다:

```
/sdd:build      # 계획된 태스크를 병렬 실행 → 통합 브랜치에 머지
/sdd:verify     # 3레이어 독립 검증 → 5섹션 verdict
/sdd:close      # PASS 일 때만. 브랜치 push + PR. 머지는 하지 않는다
```

`build`/`verify` 는 오래 걸리므로 **detach + poll** 로 돈다. 커맨드가 자동으로 하지만, 손으로 하면 이렇다:

```bash
.claude/hooks/sdd/sdd build --feature 001-token-refresh --detach   # → {"run_id":…,"poll":…}
.claude/hooks/sdd/sdd watch --run <run_id> --timeout 90            # exit 0=진행중 10=완료 20=실패
```

`state=running` 인데 pid 가 죽어 있으면 **실패(20)** 다. 침묵 성공으로 접지 않는다.

### 4. 막혔을 때

```
/sdd:status              # phase · 태스크 · 리스 · 마지막 verdict · 미소비 residue
/sdd:status T003 --why   # 그 태스크의 전 이력을 시간순 한 화면으로
```

거부 메시지는 항상 **원인 + 복구 명령**을 함께 인쇄한다. 메시지별 원인·복구 표는 `sdd:troubleshooting` 스킬에 있다.
비정상 종료로 무장(`enforce.json`)이 남았을 때의 복구는 `/sdd:build --abort` 다.

---

## 커맨드 12개

| 커맨드 | 하는 일 | 게이트 |
|---|---|---|
| `/sdd:init` | 설치 + 프로젝트 탐지(기본 브랜치·부트스트랩·테스트 명령·docker 픽스처 스캔·`.env`·nproc) | git 레포/`claude` 부재면 중단 |
| `/sdd:plan` | 리서치 팬아웃 → 리뷰 사이클 → 컴파일. `--adopt-branch` 로 진행 중 브랜치 인수 | ExitPlanMode 훅(fail-closed) |
| `/sdd:review` | Part N 을 사람에게 제출한다(native 백엔드). **승인 레코드는 훅이 쓴다** | — |
| `/sdd:build` | DAG 스케줄러. `--only` `--ceiling` `--resume` `--skip` `--adopt` `--abort` | pre-flight 4건(워킹트리 clean · fetch · behind 아님 · 외래 리스 0). `--force` 는 중단을 강등으로 낮출 뿐 끄지 않는다 |
| `/sdd:verify` | 배치 + AC 러너 + 저지 패널 → 5섹션 verdict | — |
| `/sdd:close` | 문서 정리 → 상태 스냅샷 → push → PR. **머지·main push 없음** | 마지막 verdict == PASS |
| `/sdd:fix` | 계획 사이클 없는 유한 큐 수정(`--from ruff\|mypy\|pytest`) | 스캔 큐가 비면 즉시 종료 |
| `/sdd:goal` | Stop 훅 기반 무인 루프 무장/해제 | `SDD_AUTONOMY=auto` 아니면 거부. auto 여도 `budget.run_usd`/`child_usd` 중 하나가 0 초과가 아니면 **무장 거부**(무인 루프는 벽시계·턴 수만으로는 비용이 잠기지 않는다) |
| `/sdd:status` | 지금 어디에 있는가. `<TID\|AC-id> --why` | — |
| `/sdd:doctor` | 설치 진단 22건 + `--repair` + `--update`(D-43) | — |
| `/sdd:session-start` | 진행 중 작업·맥락 복원 | — |
| `/sdd:session-end` | 상태 동기화 · AC 기반 완료 평가 · 학습 추출 | — |

러너를 직접 부를 때의 표기는 항상 `.claude/hooks/sdd/sdd <서브커맨드>` 리터럴이다.
`settings.json` 의 `Bash(.claude/hooks/sdd/sdd:*)` 가 **접두사 일치** 규칙이라 셸 변수로 축약하면 허용 규칙을 벗어난다.

---

## 강제력

훅 9개의 계약·발화 조건·fail 정책은 [`docs/hooks.md`](docs/hooks.md) 에 있다. 요점만:

- **write-guard** — 무장 중 `Write/Edit/MultiEdit/NotebookEdit` 은 리스가 선언한 glob 안에서만 허용된다.
  리스 바인딩 키는 `cwd` 도 `agent_id` 도 아닌 **`SDD_LEASE` 환경변수**다(모델이 셸에서 위조할 수 없다).
- **bash-guard** — 리터럴 매칭이 아니라 **파싱 후 판정**이다. 세그먼트 분할 → `shlex` → git 전역 플래그 소비 →
  refspec 해석. `git push -f origin HEAD:main`, `PAGER=cat git push`, `git -C . push`, `gh pr merge --admin`,
  `git update-ref refs/heads/main` 이 전부 잡힌다. 안전 바닥 6항은 `SDD_AUTONOMY` 등급과 무관하게 항상 돈다.
- **plan-gate / plan-record** — 승인 레코드(`specs/*/review/part-N.json`)의 유일한 writer 는 PostToolUse 훅이다.
  모델은 자기 승인을 발급할 수 없고, 사람이 ESC 로 거부하면 레코드 자체가 생기지 않는다.
- **하네스 자가수정 금지** — `.claude/hooks/**`, `.sdd/**`, `specs/*/review/**` 는 무장 여부와 무관하게 무조건 거부다.

`.claude/settings.json` 의 `permissions.deny` 는 **강제력이 아니다**(접두사 규칙이고 `bypassPermissions` 에서 무력화된다).
실제 보장은 전부 가드 훅에 있다. 근거와 재현은 `docs/hooks.md` §4.

---

## 저장 위치

| 무엇 | 어디 | git |
|---|---|---|
| 계획 · 승인 레코드 · verdict · 세션 로그 · 상태 스냅샷 | `specs/NNN-<slug>/` | 추적 |
| 메모리(실패/성공 패턴, active-context) | `specs/_memory/` | 추적 |
| 실행 상태 전부(state, 리스, 워크트리 풀, 증거, 런 로그) | `.sdd/**` | **전부 비추적** |
| 하네스 자산 | `.claude/{hooks,agents,skills,commands,scripts}/sdd/` | 추적 |
| 사용자 자산 | `.claude/{agents,skills,commands}/local/**` | 추적. 하네스가 절대 안 건드림 |

`.sdd/` 를 git 에 넣지 않는 이유는 취향이 아니라 실측이다 — 추적하면 `tree_key` 가 매 태스크 전이마다 깨지고(F-15),
워크트리 슬롯마다 `.sdd/` 사본이 생겨 프로젝트 루트 해석이 오염된다(F-17). `docs/runtime-facts.md` 참조.

---

## MoAI 명령 → v2 대응 / 의도적 폐기

| MoAI | v2 | 비고 |
|---|---|---|
| `moai init`, `/moai project` | `/sdd:init` | 프로젝트 스코프 `.claude/` 벤더링. 코드맵 인덱스는 폐기(`rg` + 네이티브 메모리로 충분) |
| `/moai plan` (15 phase, 6 산출물) | `/sdd:plan` | 산출물은 `plan.md` **1개**. feature 당 다중 파일 SPEC 코퍼스를 만들지 않는다 |
| `/moai run` (20 phase) | `/sdd:build` | 번호 파이프라인 폐기. 제어 흐름은 산문이 아니라 러너에 있다 |
| `/moai sync` (14 phase) | `/sdd:close` | 드래프터 병렬 → 단일 어플라이어 → PR |
| `/moai gate` | `/sdd:verify` | 스냅샷 재사용 + `--fresh` 최종 패스를 그대로 계승 |
| `/moai loop`, `/moai goal` | `/sdd:goal` | Stop 훅 기계 판정식. 모델의 완료 문장에는 종료 권한이 없다 |
| `/moai fix` | `/sdd:fix` | "agentless fixed pipeline" 이라는 판단을 계승. 스캔이 만든 유한 큐만 고친다 |
| `/moai review`, `/moai e2e` | 네이티브 `/code-review`, `/security-review` + verify 배치 | 자체 SAST 룰셋을 만들지 않는다. 호출 시점이 커맨드에 배선돼 있다: Phase 완료 시 `/code-review`(`/sdd:verify` §6), close 직전 `/security-review`(`/sdd:close` §1-A) |
| `/moai mx`, `/moai clean`, `/moai codemaps` | `rg`(또는 `git grep`) | `@DEBT` 만 살아남아 PR 본문에 게재된다 |
| `moai update` | `/sdd:doctor --update` | 독립 커맨드를 만들지 않고 doctor 에 흡수 |
| `/moai session`, `/moai worktree`, `/moai verify` | 리스 + 워크트리 풀 + 스냅샷 (하네스 내부) | 사용자 커맨드 표면에서 사라졌다 |
| `/moai harness`, `/moai web`, `/moai doctor`, `moai cc/glm/cg` | 폐기 | 프로필은 환경변수 1개. 진단은 `/sdd:doctor` + `claude doctor` |
| `/moai spec …` (audit/lint/status/drift/close/archive) | **폐기** | SPEC 체계와 함께 사라졌다. 상태는 `state.json`, 드리프트는 승인 해시 불일치로 무료 감지 |
| `/moai feedback` | 폐기 | `gh issue create` 를 감쌀 이유가 없다 |

**의도적으로 폐기한 개념** — 각각 한 줄 이유:

| 폐기 | 왜 |
|---|---|
| **SPEC / EARS 요구사항 문법** | 사용자가 "읽기 복잡하고 검증이 느리고 실패가 잦다"고 판정해 뺐다. 대체물은 Part 1 의 AC 이고, `verify:` + `expect_exit:` 로 **실제로 실행된다** |
| **TRUST-5 니모닉 게이트 묶음** | 같은 판정. 니모닉 하나에 5개 게이트를 묶으면 어느 게이트가 왜 실패했는지 귀속되지 않는다. v2 는 이름 있는 독립 게이트 + 소유자로만 표현한다 |
| **`@TAG` 추적성 체인** | 추적성은 AC-id ↔ TID ↔ 커밋 트레일러(`Task: T003` / `AC: AC-01,AC-03`) 세 줄로 끝낸다 |
| **tier 기반 direct-to-main** | 자기 신고 크기 등급 + 강제 없음 + main 직접 push 기본값은 MoAI 의 가장 날카로운 안전 결함이었다. **어떤 등급도 main 을 열지 않는다** |
| **`tier: Quick` 키워드 우회** | 자기 신고로 게이트를 넘는 경로는 존재하지 않는다 |
| **다중 파일 SPEC 코퍼스 / `progress.md` 스키마 없는 원장** | feature 당 `plan.md` 1개 + 스키마 있는 `state.json` |
| **`.moai/` 자동 임포트 컨버터** | 만들지 않는다. `.moai/` 는 동결·아카이브다. 절차는 [`docs/migration-from-v1.md`](docs/migration-from-v1.md) |

---

## 검증된 것과 아직 아닌 것

정직하게 구분해 적는다. "동작한다"는 단정은 실제로 돌려본 것에만 쓴다.

**실행으로 확인됨**
- 훅 9개의 거부 경로(write-guard / bash-guard / plan-gate), 디스패처의 fail-closed 5분기, 합성 자기시험.
- 리스 바인딩이 `SDD_LEASE` 환경변수라는 것 — 같은 cwd 에서 환경변수 유무만 바꿔 통과/거부가 갈리는 것을 E2E 로 관측.
- 권위 분리: plan-gate 는 `state.json` 을 읽지도 쓰지도 않고, 전이는 PostToolUse 훅 → `hook-events.jsonl` → 러너 순으로 일어난다.
- 러너 서브커맨드 14개의 디스패치, `--detach`/`watch` 폴링(0/10/20), `doctor --update` 3분기, `abort` 복구 경로.
- 자식 `claude -p` 를 **1회** 실제 기동해 `--add-dir` 인자 결함을 잡아 고쳤다(그 전에는 모든 구현자 자식이 즉사했다).
- 자동 테스트 **560 passed / 0 skipped**(+ subtest 139건). `sdd doctor` 실측: fail 0 / warn 1(`gh` 부재 — 환경 사실) / info 0.
  pytest 경로와 unittest 폴백 경로 양쪽으로 돌렸고 결과가 같다.
- 커버리지 게이트의 판정 경로: 합성 pytest-cov `TOTAL … 85%` 출력을 **실제 서브프로세스로** 돌려
  임계 미달 → must-pass FAIL, 파싱 불가·타임아웃 → INCONCLUSIVE 로 집계까지 이어지는 것을 확인했다.
- 빈 git 레포에 `install.sh` → `sdd doctor` 클린 설치 E2E(신규 73 / fail 0), 재실행 멱등성(신규 0 / 갱신 0 / 변경없음 73),
  사용자 수정본 충돌 시 `.sdd-new` 병기 + manifest WARN, `install.sh` 의 exit 2/4 실측.
- **안전 바닥 4건을 새 임시 레포에서 실제로 관측했다** (단위 테스트가 아니라 러너 종료코드로):
  - `SDD_AUTONOMY=auto` + `budget.run_usd`/`child_usd` 미설정 → `sdd goal` 이 exit 1 로 **무장 거부**,
    goal 상태 파일이 생기지 않는다. 상한을 넣으면 이 검사를 통과해 다음 단계(feature 해석)로 넘어간다.
  - 추적 파일 수정분이 있는 상태 → `sdd build` 가 `[worktree-dirty]` 로 중단(exit 1). 되돌리면 통과.
  - upstream 보다 1 커밋 뒤진 상태 → `[behind]` 로 중단. pre-flight 의 `git fetch` 가 원격 참조를
    갱신한 **뒤에** 판정하는 것까지 확인했다(fetch 전 로컬 계산은 `0 0` 이었다).
  - 다른 `run_id` 의 만료 전 리스 1건 → `[foreign-lease]` 로 중단.
  - `--force` 는 넷 다 **끄지 않고 강등**한다: 같은 조건에서 `degradations[]` 에 `preflight-forced` 가
    남고 스케줄러가 진행하는 것을 관측했다.

**아직 실증되지 않음 — 단위 테스트로만 덮여 있음**
- `sdd build` 의 **성공 경로 전체**(자식이 TASK_RESULT 를 반환 → 머지 → 통합 검증 → 랜딩). 실패 회계·residue·최종 검증 귀속까지는 관통했지만 성공 완주는 API 비용 때문에 멈췄다.
- ⚠ **알려진 결함(실증됨)**: `writes:` 가 비어 있는 태스크는 통합에서 **항상** `lease-violation` 으로 실패한다.
  `lib/plan.py` 는 그 경우를 경고로만 통과시키고("`writes:` 없음 → 관측 write-set 으로만 검증된다"),
  write-guard 훅도 `leases.match(rel, [])` = False 라 모든 쓰기를 이미 거부하는데,
  `lib/schedule.py:_declared()` 가 빈 선언을 하드 실패로 접는다. 두 모듈의 계약이 어긋나 있다.
  실측: `examples/specs/001-token-refresh` 를 그대로 컴파일해 `sdd build` 를 돌리면 L0 읽기전용 태스크
  `T001` 이 `failed / 리스에 선언된 쓰기 경로가 없다` 로 죽고, `needs: [T001]` 인 나머지 5건이
  "선행 미완" 으로 영구 교착한다. **아직 고치지 않았다** — fail-closed 게이트의 의미를 바꾸는 변경이라
  사용자 판단이 필요하다.
- 저지 패널을 실제 자식으로 돌린 적이 없다. 따라서 `verify` 의 **PASS 경로**와 `close` 게이트 통과는 미검증이다(fail-closed 쪽 — 저지 부재 시 INCONCLUSIVE 로 접히고 close 가 거부되는 것 — 은 확인됨).
- test-lease(docker 스위트 직렬화)의 실제 경합·teardown. 이 머신에 compose 스위트가 없어 코드 검토까지만 했다.
- 진짜 동시 실행의 타이밍(슬롯 2개가 실제로 겹쳐 도는가)은 구조로만 보장되고 관측되지 않았다.
- `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` 을 올리면 실제로 먹는지. 가정이 틀리면 방향은 항상 '더 일찍 멈춤'(안전)이다.
- plannotator 탐지의 **참(true) 경로**. 이 머신에 설치되어 있지 않아 거짓 경로만 실행했다. 미탐의 결과는 네이티브 리뷰이고 게이트가 열리지는 않는다.
- 커버리지 게이트를 **진짜 커버리지 도구로** 돌린 적은 없다. 이 머신에 `pytest-cov`·`coverage` 가 없어
  출력 형식을 합성해 검증했다. 그래서 기본값은 `enabled: false` 다 — 켜는 순간 `cmd`/`regex` 가
  당신 프로젝트에서 맞는지는 당신이 한 번 확인해야 한다(틀리면 PASS 가 아니라 INCONCLUSIVE 로 떨어진다).
- 네이티브 `/code-review`·`/security-review` 를 **실제로 호출한 적은 없다.** 배선된 것은 호출 시점(커맨드 산문)과
  `sdd doctor` 의 정보성 검사뿐이다. 두 커맨드는 CLI 내장이라 파일로는 존재 확인이 불가능하다.

미해결 gap 의 파일 단위 목록은 각 그룹의 계약 노트에 있고, 요약은 `docs/architecture.md` 말미에 있다.

---

## 문서 지도

| 문서 | 언제 읽나 |
|---|---|
| 이 README 의 **빠른 시작** | 설치부터 첫 PR 까지. 이것 + 커맨드 12개면 시작할 수 있다 |
| [`docs/architecture.md`](docs/architecture.md) | 왜 이렇게 만들었는지. 결정 `D-nn` 번호로 참조 가능 |
| [`docs/hooks.md`](docs/hooks.md) | 훅을 고치거나 매처를 바꾸기 전에 |
| [`docs/runtime-facts.md`](docs/runtime-facts.md) | 설계를 되돌리기 전에. `F-nn` 은 전부 재현 명령이 붙어 있다 |
| [`docs/migration-from-v1.md`](docs/migration-from-v1.md) | v1(`~/.claude/` 사본) 또는 `.moai/` 프로젝트에서 넘어올 때 |
| `sdd:*` 스킬 9개 | 작업 중. 사이클 프로토콜·태스크 실행·문제 해결의 단일 소스 |

**채택 비용(D-47)**: `/sdd:init` 부터 첫 PR 까지 읽어야 하는 줄 수. 상한 400줄, 초과하면 WARN 이다.
계산식은 `README.md` 의 Quickstart 절 + `<!-- sdd:required-reading -->` 마커가 있는 `docs/*.md` 전체 + 커맨드 파일 개수다.
현재 `docs/` 에는 그 마커를 단 파일이 없다 — **필독은 Quickstart 하나뿐이고 나머지 docs 는 필요할 때 찾아보는 레퍼런스**라는 뜻이다.
docs 를 필독으로 승격하려면 그 파일 앞 20줄 안에 마커를 넣으면 되고, 그 순간 전체 줄 수가 예산에 더해진다.

**어디서 재느냐에 따라 숫자가 다르고, 그 차이는 버그가 아니다.**

| 재는 곳 | 값 | 왜 |
|---|---|---|
| 하네스 레포 — `tests/test_template_tree.py` | **90줄** (Quickstart 78 + 필독 docs 0 + 커맨드 12) | 여기에는 `README.md`·`docs/` 가 있다. **이것이 예산의 권위 있는 수치**다 |
| 설치된 타깃 레포 — `/sdd:doctor` | **12줄** (Quickstart 0 + docs 0 + 커맨드 12) | `install.sh` 는 `README.md`·`docs/` 를 벤더링하지 않는다. 못 잰 항목은 doctor 가 `unmeasured` 로 명시한다 |

즉 타깃 레포의 `12줄` 은 "읽을 것이 12줄"이 아니라 **"여기서 잴 수 있는 것이 그것뿐"**이다. 오해를 막으려고
doctor 메시지에 `— 부분 측정: …` 이 붙는다. `커맨드 12` 항은 **파일 개수**이지 줄 수가 아니다 —
커맨드 본문(합계 1,331줄)은 사람이 아니라 모델이 읽으므로 사람의 읽기 비용에 넣지 않는다.
사람이 실제로 읽는 것은 Quickstart 78줄 + 커맨드 표 1개다.

**항상 로딩 예산(D-46)**: `CLAUDE.md` 2,234 B + 스킬 description 1,153 B + 커맨드 description 689 B +
에이전트 description 493 B + SessionStart 주입 예약 2,000 B = **6,569 B / 상한 10,500 B**.
v1 은 이 레이어가 23 KB(항상 로딩 `rules/` 4개, 그중 12.5 KB 가 3중 중복)였다.

---

## 개발

```bash
python3 -m pytest template/.claude/hooks/sdd/tests tests -q   # 전체
bash tests/run-all.sh                                          # 동일 + 폴백
```

- 하네스 코드는 **python3 표준 라이브러리만** 쓴다. 의존성을 추가하지 않는다.
- `template/` 트리에 `local/` 경로가 하나라도 생기면 `tests/test_template_tree.py` 가 실패한다(D-44).
- `lib/project.py:DEFAULT_CONFIG` 와 `template/.sdd/config.json.tmpl` 은 **키 집합이 같아야** 한다.
  한쪽에만 있는 키는 고아이거나 조용한 기능 비활성화다 — 테스트가 재귀 대조로 고정한다.
- 변경 이력과 v1 대비 파괴적 변경은 [`CHANGELOG.md`](CHANGELOG.md).
