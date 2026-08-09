# SDD v2 — Claude Code 네이티브 SDD 하네스

계획을 사람이 승인하고, 그 계획을 기계가 병렬로 실행하고, 통과 여부를 사람이 아니라 **파일과 exit code** 가 결정하게 하는 하네스다.

- 제어 평면은 **python3 표준 라이브러리 러너 1개**(`.claude/hooks/sdd/sdd`)다. `jq`·`node`·Go 바이너리·컴파일 산출물이 없다.
- 강제 평면은 **훅 5개**다(`PreToolUse` 3 = write/bash/plan-gate, `PostToolUse` 1 = plan-record,
  `SessionStart` 1 = session-start). 산문이 아니라 훅이 거부한다. 거부하는 것은 앞의 셋뿐이고
  나머지 둘은 관측·기록이다. Stop/StopFailure/SessionEnd/PreCompact 는 배선하지 않는다 — 값보다 배선 비용이 컸다.
- 설치 단위는 **프로젝트 스코프 `.claude/`** 다. `~/.claude/` 전역 설치를 전제하지 않는다.
- 에이전트는 워크트리 슬롯 안에서 도는 **자식 `claude -p` 프로세스**이고, 쓰기 권한은 write-lease 로 제한된다.

설계 결정의 전문은 [`docs/architecture.md`](docs/architecture.md), 그 근거가 되는 실측 사실은 [`docs/runtime-facts.md`](docs/runtime-facts.md) 에 있다.

**실제로 어떻게 쓰는가**는 [`docs/workflow.html`](docs/workflow.html) 이 한 장으로 보여준다 —
자연어 요청부터 PR 까지, 어디가 자동이고 어디가 사람 손이며 **훅이 강제하는 두 곳**이 어디인지.
브라우저로 열면 된다(외부 요청 없는 단일 파일).

**무엇을 위해 만드는가**는 [`specs/_memory/goals.md`](specs/_memory/goals.md) 가 정본이다.
목표·판정 기준·현재 달성도가 거기 있고, 이 레포에서 작업한다면 **거기부터 읽어라.**
한 줄로 줄이면: *브레인스토밍 → 계획·리뷰 → 구현 → 검증*이 **명시적 커맨드 호출 없이도
맥락으로** 이어지되 **가벼울 것**, 그리고 **세션을 지워도 이어갈 수 있을 것**.

---

## 무엇을 강제하고, 무엇을 강제하지 않는가

> **강제되는 구간은 `/sdd:build` 실행 중과 ExitPlanMode 시점 두 곳뿐이다.** (D-09)

그 밖의 대화형 편집은 막지 않는다. 아래 흐름도는 **권장 순서**이지 전 구간 강제가 아니다.

```
/sdd:init    (레포당 1회)   설치 · 프로젝트 탐지 · .gitignore 병합
   ↓
/sdd:plan                   리서치 팬아웃 → 사람 리뷰 사이클 → 컴파일
   ↓  ■ 강제: ExitPlanMode 시점 — 게이트 A·B 승인 레코드 + 해시 일치 (fail-closed)
/sdd:build                  DAG 스케줄러 (병렬 자식 프로세스 + 직렬 머지)
   ↓  ■ 강제: 실행 중 내내 — write-lease · bash 안전 바닥 · 하네스 자가수정 금지
/sdd:verify                 결정적 배치 + AC 러너 → 5섹션 verdict
   ↓  □ 게이트(러너 판정): verdict 가 PASS 가 아니면 close 거부
/sdd:close                  브랜치 push + PR 생성. 머지하지 않는다.

```

■ = 훅이 툴 호출을 거부한다. □ = 러너가 커맨드를 거부한다(훅이 아니므로 셸에서 우회 가능하다).

---

## 빠른 시작

### 0. 사전 요구사항

| 필요 | 없으면 |
|---|---|
| `git` 레포(최상위에서 실행) | `install.sh` 는 검사하지 않는다. 2단계인 `sdd init` 이 exit 1(레포 아님) / exit 2(최상위 아님) 로 중단 |
| `python3` (3.9+) | 설치가 exit 3 로 중단. 훅·러너 전체가 python3 다 |
| `claude` 실행파일 | 설치가 exit 4 로 중단. 러너가 자식 프로세스를 못 띄운다 |
| `uv` / `gh` / `docker` | 없어도 설치된다. `/sdd:doctor` 의 `bin:*` 검사가 셋 다 **WARN** 으로 보고한다. 단 `uv` 부재는 관련 기능 강등이 아니라 **검증 전면 실패**다 — 기본 `config.verify.*` 가 전부 `uv run …` 이라 exit 127 이 된다. uv 를 설치하거나 `.sdd/config.json` 의 verify 명령을 자기 프로젝트 것으로 바꿔라 |
| **이 레포를 clone 한 경우** | `.claude/settings.json` 만 추적되고 `hooks/`·`scripts/` 는 추적되지 않는다(설치 산출물이라 `.gitignore` 가 뺀다). 즉 clone 직후에는 **훅 배선만 있고 실체가 없다** — 첫 세션의 모든 `PreToolUse` 가 오류를 낸다. 아래 1단계를 먼저 돌려라. 이 레포에서 개발할 때만 해당한다 |
| **워크스페이스 신뢰 1회 수락** | 설치한 레포에서 Claude Code 를 한 번 대화형으로 열어 신뢰 대화를 수락한다. 안 하면 자식이 뜰 때마다 stderr 에 `Ignoring N permissions.allow entries … this workspace has not been trusted` 가 뜬다. 자식은 `bypassPermissions` 로 뜨므로 치명적이진 않지만 첫 실행 로그의 유일한 붉은 줄이 이것이다 |

### 1. 설치 — **2단계다.** `install.sh` 하나로는 끝나지 않는다

```bash
git clone <이 레포> ~/tools/claude-sdd-workflow
cd /path/to/your-repo                                     # git 레포 최상위
bash ~/tools/claude-sdd-workflow/install.sh . --dry-run   # ① 무엇을 쓸지 먼저 본다
bash ~/tools/claude-sdd-workflow/install.sh .             # ① 위치 인자 = 레포 경로
.claude/hooks/sdd/sdd init                                # ② 이걸 빼면 아무것도 강제되지 않는다
```

둘 다 **멱등**이다. 무엇이 어디에 생기는지:

| 단계 | 배치되는 것 |
|---|---|
| ① `install.sh <레포>` | 전부 `.claude/` 아래다 — `.claude/{hooks,agents,skills,commands}/sdd/` · `.claude/scripts/sdd-statusline.sh` · `.claude/hooks/sdd/{repo-template/,manifest.json}` · `.claude/settings.json` 의 **hooks/env/statusLine 절만 병합**. 레포의 다른 곳은 한 글자도 건드리지 않는다 |
| ② `sdd init` | 레포 쪽 전부 — `.sdd/.root`(D-18 프로젝트 마커) · `.sdd/{config.json,glossary.md,README.md}` · `.sdd/{run,logs,leases,features,evidence,worktrees}/` · `specs/_memory/` · 루트 `CLAUDE.md` · `.claude/settings.json` 의 **permissions 절** · 타깃 `.gitignore` 에 병합되는 마커 블록(`# >>> sdd v2 >>>` … `# <<< sdd v2 <<<`, 실질 내용은 `.sdd/` 와 `*.sdd-new` 두 줄) |

**사용자가 수정한 파일은 절대 덮어쓰지 않는다.** 충돌하면 `<path>.sdd-new` 로 병기하고 리포트한다(D-43).
`CLAUDE.md` 와 `.sdd/config.json` 은 사용자 소유 구역이라 `--force` 로도 건드리지 않는다.

<details>
<summary>유저 레벨(<code>~/.claude/</code>)에 한 번만 설치하고 싶다면</summary>

위치 인자 없이 `bash install.sh` 를 돌리면 `$CLAUDE_CONFIG_DIR`(없으면 `~/.claude`)에 배치한다.
`/sdd:` 커맨드가 어느 레포에서나 보이는 대신, **이 문서와 커맨드 파일이 부르는 프로젝트 상대 경로
`.claude/hooks/sdd/sdd` 가 생기지 않는다.** 그 자리에 `~/.claude/hooks/sdd/sdd` 절대 경로를 써야 한다.
`/sdd:doctor` 는 설치 config 디렉토리를 찾아 검사하므로 이 모드에서도 `fail` 0 이다(id 는 정본 경로 표기를
유지하고 실물은 `detail.path` 에 싣는다). 권장 경로는 그래도 위의 프로젝트 스코프다.
</details>

### 2. 확인

Claude Code 를 그 레포에서 열고:

```
/sdd:doctor
```

설치 검사를 한 번에 돈다 — `bin:` 5종, 훅 배선, 실행 권한, 합성 자기시험, 항상 로딩 예산, 채택 비용, 매니페스트
드리프트, `sdd` 이름 충돌, stale enforce, 고아 compose 스택, CEILING clamp 등. **항목 수는 그 출력이 정본이다.**
**합성 자기시험**은 실제 payload 를 `sdd-hook.sh write-guard` 의 stdin 에 먹여 deny JSON 이 나오는지 본다 —
"훅이 등록되어 있다"가 아니라 "훅이 실제로 거부한다"를 확인하는 항목이다.

> **깨끗한 설치는 `summary.fail` 이 0 이다 — 알려진 FAIL 은 없다.** 하나라도 있으면 진짜 실패다.
> 무엇이 FAIL 인지는 `/sdd:doctor` 출력이 정본이고, 이 절은 판정 개수를 복사하지 않는다.

### 3. 첫 기능

```
/sdd:plan "만료된 액세스 토큰을 refresh 로 1회 재발급한다"
```

리서치 팬아웃 → 사람이 게이트 2개(**A = Part 1**, **B = Part 2+3+4**)를 승인하는 리뷰 사이클 → 컴파일 순으로 진행한다.
**사이클 프로토콜의 단일 소스는 `sdd-review-cycle` 스킬이다** — 이 README 는 그것을 설명하지 않는다(사본이 생기면 드리프트한다).

승인이 끝나면 `phase` 가 `planned` 로 올라가고, 그 다음은 셋뿐이다:

```
/sdd:build      # 계획된 태스크를 병렬 실행 → 통합 브랜치에 머지
/sdd:verify     # 배치 검증 + AC 러너 → 5섹션 verdict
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

거부 메시지는 항상 **원인 + 복구 명령**을 함께 인쇄한다. 메시지별 원인·복구 표는 `sdd-troubleshooting` 스킬에 있다.
비정상 종료로 무장(`enforce.json`)이 남았을 때의 복구는 `/sdd:build --abort` 다.

---

## 커맨드 8개

| 커맨드 | 하는 일 | 게이트 |
|---|---|---|
| `/sdd:init` | 설치 + 프로젝트 탐지(기본 브랜치·부트스트랩·테스트 명령·docker 픽스처 스캔·`.env`·nproc) | git 레포/`claude` 부재면 중단 |
| `/sdd:plan` | 리서치 팬아웃 → 리뷰 사이클 → 컴파일. `--adopt-branch` 로 진행 중 브랜치 인수 | ExitPlanMode 훅(fail-closed) |
| `/sdd:review` | 게이트 `<A\|B>` 본문을 사람에게 제출한다(native 백엔드). **승인 레코드는 훅이 쓴다** | — |
| `/sdd:build` | DAG 스케줄러. `--only` `--ceiling` `--skip` `--adopt` `--abort` `--resume`(명시적 재개 별칭) | pre-flight 4건(워킹트리 clean · fetch · behind 아님 · 외래 리스 0). `--force` 는 중단을 강등으로 낮출 뿐 끄지 않는다 |
| `/sdd:verify` | 결정적 배치 + AC 러너 → 5섹션 verdict | — |
| `/sdd:close` | 문서 정리 → 상태 스냅샷 → push → PR. **머지·main push 없음** | 마지막 verdict == PASS |
| `/sdd:status` | 지금 어디에 있는가. `<TID\|AC-id> --why` | — |
| `/sdd:doctor` | 설치 진단(항목 수는 출력이 정본) + `--repair` + `--update`(D-43) | — |

**재개는 같은 명령을 다시 실행하면 된다.** 완료된 태스크는 건너뛰고 pending 부터 이어간다 —
재개의 근거는 플래그가 아니라 `.sdd/features/<f>/state.json` 과 `.sdd/residue/*.json` 파일이다(D-37).
`sdd build --resume` 은 그 사실을 명시하는 **별칭**이고 동작은 인자 없이 실행한 것과 같다.
러너는 보고서에 `resume` 을 되비치며, `build` 이외의 서브커맨드에 붙이면 exit 2 로 끊는다.

러너를 직접 부를 때의 표기는 항상 `.claude/hooks/sdd/sdd <서브커맨드>` 리터럴이다.
`settings.json` 의 `Bash(.claude/hooks/sdd/sdd:*)` 가 **접두사 일치** 규칙이라 셸 변수로 축약하면 허용 규칙을 벗어난다.

---

## 강제력

훅 5개의 계약·발화 조건·fail 정책은 [`docs/hooks.md`](docs/hooks.md) 에 있다. 요점만:

- **write-guard** — 무장 중 `Write/Edit/MultiEdit/NotebookEdit` 은 리스가 선언한 glob 안에서만 허용된다.
  리스 바인딩 키는 `cwd` 도 `agent_id` 도 아닌 **`SDD_LEASE` 환경변수**다(모델이 셸에서 위조할 수 없다).
- **bash-guard** — 리터럴 매칭이 아니라 **파싱 후 판정**이다. 세그먼트 분할 → `shlex` → git 전역 플래그 소비 →
  refspec 해석. `git push -f origin HEAD:main`, `PAGER=cat git push`, `git -C . push`, `gh pr merge --admin`,
  `gh api -X PUT …/merge`, `git -c alias.x=… x`, `git update-ref refs/heads/main` 이 전부 잡힌다.
  안전 바닥 6항은 `SDD_AUTONOMY` 등급과 무관하게, **무장 여부와도 무관하게** 항상 돈다.
- **plan-gate / plan-record** — 승인 레코드(`specs/*/review/gate-<id>.json`, A = Part 1 · B = Part 2+3+4)의
  유일한 writer 는 PostToolUse 훅이다.
  모델은 자기 승인을 발급할 수 없고, 사람이 ESC 로 거부하면 레코드 자체가 생기지 않는다.
- **하네스 자가수정 금지** — `.claude/**` **전체**, `.mcp.json`/`.mcp/**`, `.sdd/**`,
  `specs/*/{review,verify}/**`, `specs/*/state-snapshot.json` 은 무장 여부와 무관하게 무조건 거부다.

### 이건 버그가 아니다 — 알고 있어야 할 거부 3가지

가드가 도구 allowlist 를 버리고 **세그먼트의 모든 비플래그 토큰**을 검사하도록 바뀌면서
"읽기만 하는데 왜 거부되지?" 로 보이는 경로가 셋 생겼다. 전부 의도된 것이다.

| 거부되는 것 | 예 | 왜 | 대신 |
|---|---|---|---|
| 하네스 경로를 **읽는** 명령까지 거부 | `cat .sdd/features/f/state.json`, `grep -r x .claude/hooks`, `ls .sdd` | 도구를 열거하는 방향으로는 이길 수 없어서 방향을 뒤집었다(`python3 -c`·`awk`·`rsync`·`tar -C` 가 전부 allowlist 밖으로 빠져나갔다). 읽기 전용 오탐은 **허용되는 방향**이다 | `sdd status --json` / `sdd status <TID> --why`. 러너가 같은 내용을 계약된 JSON 으로 준다 |
| 프로세스 치환 전면 거부 | `bash <(cat x.sh)`, `diff <(a) <(b)` | `<(…)` 는 `/dev/fd/N` 이라는 **실인자**가 되어 인자 개수 자체가 달라진다. 무엇을 실행하는지 판정할 방법이 없다 | 임시 파일로 나눠 쓴다. 인라인 스크립트(`python3 -c`/`perl -e`)도 같은 이유로 거부된다 |
| `.claude/**` 는 모델이 못 쓴다 | `.claude/commands/local/mine.md`, `.claude/settings.local.json`, `.mcp.json` | `settings.local.json` 이 `settings.json` 을 이기므로 거기 `env.SDD_PROJECT_DIR` 한 줄이면 가드가 통째로 무장해제된다. 모델이 스스로 도구·훅·에이전트를 늘릴 수 있으면 하네스는 없는 것과 같다 | **사람이 직접 편집한다.** 사용자 커맨드·에이전트 추가는 모델에게 시킬 수 없다 |

`.claude/settings.json` 의 `permissions.deny` 는 **강제력이 아니다**(접두사 규칙이고 `bypassPermissions` 에서 무력화된다).
실제 보장은 전부 가드 훅에 있다. 근거와 재현은 `docs/hooks.md` §4.

---

## 저장 위치

| 무엇 | 어디 | git |
|---|---|---|
| 계획 · 승인 레코드 · verdict · 세션 로그 · 상태 스냅샷 | `specs/NNN-<slug>/` | 추적 |
| 목표 정본과 세션 인수인계 (`goals.md`, `handoff-<날짜>.md`) | `specs/_memory/` | 추적 |
| 실행 상태 전부(state, 리스, 워크트리 풀, 증거, 런 로그) | `.sdd/**` | **전부 비추적** |
| 하네스 자산 | `.claude/{hooks,agents,skills,commands,scripts}/sdd/` | 추적 |
| 사용자 자산 | `.claude/{agents,skills,commands}/local/**` | 추적. 하네스가 절대 안 건드리고 **모델도 쓸 수 없다**(`.claude/**` 무조건 deny). 사람이 직접 편집한다 |

`.sdd/` 를 git 에 넣지 않는 이유는 취향이 아니라 실측이다 — 추적하면 워크트리 슬롯마다 `.sdd/` 사본이 생겨
프로젝트 루트 해석이 오염되고(F-17), 작업 트리 해시가 매 태스크 전이마다 깨진다(F-15).
`docs/runtime-facts.md` 참조.

---

## MoAI 명령 → v2 대응 / 의도적 폐기

| MoAI | v2 | 비고 |
|---|---|---|
| `moai init`, `/moai project` | `/sdd:init` | 프로젝트 스코프 `.claude/` 벤더링. 코드맵 인덱스는 폐기(`rg` + 네이티브 메모리로 충분) |
| `/moai plan` (15 phase, 6 산출물) | `/sdd:plan` | 산출물은 `plan.md` **1개**. feature 당 다중 파일 SPEC 코퍼스를 만들지 않는다 |
| `/moai run` (20 phase) | `/sdd:build` | 번호 파이프라인 폐기. 제어 흐름은 산문이 아니라 러너에 있다 |
| `/moai sync` (14 phase) | `/sdd:close` | 드래프터 병렬 → 단일 어플라이어 → PR |
| `/moai gate` | `/sdd:verify` | 결정적 배치 + AC 러너, 그리고 `--fresh` 최종 패스 |
| `/moai loop`, `/moai goal` | **없음 (의도적)** | 무인 루프는 값이 증명되기 전에 넣지 않는다. 축소판에서 뺐다 |
| `/moai fix` | **없음 (의도적)** | 계획 없는 수정 경로는 대화형 편집으로 충분하다. 축소판에서 뺐다 |
| `/moai review`, `/moai e2e` | 네이티브 `/code-review`, `/security-review` + verify 배치 | 자체 SAST 룰셋을 만들지 않는다. 호출 시점이 커맨드에 배선돼 있다: Phase 완료 시 `/code-review`(`/sdd:verify` §6), close 직전 `/security-review`(`/sdd:close` §1-A) |
| `/moai mx`, `/moai clean`, `/moai codemaps` | `rg`(또는 `git grep`) | `@DEBT` 만 살아남아 PR 본문에 게재된다 |
| `moai update` | `/sdd:doctor --update` | 독립 커맨드를 만들지 않고 doctor 에 흡수 |
| `/moai session`, `/moai worktree`, `/moai verify` | 리스 + 워크트리 풀 (하네스 내부) | 사용자 커맨드 표면에서 사라졌다 |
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
- 게이팅 훅 3개의 거부 경로(write-guard / bash-guard / plan-gate)와 plan-record 의 기록 경로,
  디스패처의 fail-closed 5분기, 합성 자기시험.
- 리스 바인딩이 `SDD_LEASE` 환경변수라는 것 — 같은 cwd 에서 환경변수 유무만 바꿔 통과/거부가 갈리는 것을 E2E 로 관측.
- 권위 분리: plan-gate 는 `state.json` 을 읽지도 쓰지도 않고, 전이는 PostToolUse 훅 → `hook-events.jsonl` → 러너 순으로 일어난다.
- 러너 서브커맨드 14개의 디스패치, `--detach`/`watch` 폴링(0/10/20), `doctor --update` 3분기, `abort` 복구 경로.
- **병렬 자식 2개가 실제로 겹쳐 돌았다.** 한 런의 spawn 산출물 타임스탬프로 관측:
  `T001` 10:06:17.14→10:07:33.59, `T002` 10:06:17.20→10:07:37.05 — **겹침 76.4초**.
  `needs:` 가 걸린 `T003` 은 `T001` 종료 1.0초 뒤에 시작했다(슬롯 재사용). 워크트리 슬롯 격리도 같은 런에서 관측.
- 자식 `claude -p` 의 `total_cost_usd` 가 봉투에 **실제로 온다**(T001 $0.295261 등). 비용 회계는 추정이 아니라 실측 기반이다.
- 모델이 `red_evidence` 를 유효한 RED 로 채워 반환하는 것, write-guard 가 자식의 범위 밖 쓰기를 실제로 거부하는 것
  (`counters.denied_writes: 4`, `denied_bash: 3`).
- plan-gate 왕복: 승인 → 본문 수정 → `stale-approved` 로 재거부.
- 자동 테스트가 pytest 경로와 unittest 폴백 경로 양쪽에서 같은 결과로 통과한다.
  **개수와 통과 여부는 `bash tests/run-all.sh` 의 출력이 정본이다** — 여기에 수치를 복사하면 다음 커밋에 낡는다.
- 빈 git 레포에 `install.sh` → `sdd doctor` 클린 설치 E2E, 재실행 멱등성(신규 0 / 갱신 0 / 전부 변경없음),
  사용자 수정본 충돌 시 `.sdd-new` 병기, `install.sh` 의 exit 2/4 실측.
  **설치 파일 수와 검사 판정은 `install.sh` 의 요약 줄과 `/sdd:doctor` 출력이 정본이다** —
  현재 남아 있는 FAIL 은 위 §2 의 "알려진 FAIL" 절이 정본이고, 이 부록은 수치를 복사하지 않는다.
- **안전 바닥 4건을 새 임시 레포에서 실제로 관측했다** (단위 테스트가 아니라 러너 종료코드로):
  - `SDD_AUTONOMY=auto` + `budget.run_usd`/`child_usd` 미설정 → `sdd build` 가 exit 1 로 **시작 거부**,
    goal 상태 파일이 생기지 않는다. 상한을 넣으면 이 검사를 통과해 다음 단계(feature 해석)로 넘어간다.
  - 추적 파일 수정분이 있는 상태 → `sdd build` 가 `[worktree-dirty]` 로 중단(exit 1). 되돌리면 통과.
  - upstream 보다 1 커밋 뒤진 상태 → `[behind]` 로 중단. pre-flight 의 `git fetch` 가 원격 참조를
    갱신한 **뒤에** 판정하는 것까지 확인했다(fetch 전 로컬 계산은 `0 0` 이었다).
  - 다른 `run_id` 의 만료 전 리스 1건 → `[foreign-lease]` 로 중단.
  - `--force` 는 넷 다 **끄지 않고 강등**한다: 같은 조건에서 `degradations[]` 에 `preflight-forced` 가
    남고 스케줄러가 진행하는 것을 관측했다.

**한 번 관측했지만 현재 코드로는 재확인하지 않음**

이 두 줄은 "실증됨" 과 "미실증" 사이다. 실제로 일어난 것을 봤지만, 그 뒤에 **강제 평면 12건 + 스케줄러
16건**을 고쳤고 같은 시나리오를 다시 돌리지는 않았다. 관측 시점의 `lib/schedule.py` 는 53,348 B,
지금은 68,901 B 다. **"지금도 된다" 고 읽지 마라.**

- `sdd build` **성공 완주** — 한 런에서 자식 3개가 전부 성공하고, 3건이 통합 브랜치에 머지되고
  (`merged_sha` 3개), 최종 독립 검증 `python3 -m pytest -q` 가 exit 0 으로 끝나 `report.ok: true` 가 나왔다.
- `verify` 의 **PASS 경로** — 관측 당시에는 저지 패널이 판정했고, 집계가 조화평균 0.7500 ≥ 임계 0.7500 으로
  `PASS` 를 냈다. **그 경로는 지금 존재하지 않는다** — 저지 패널은 `a52bfee` 에서 제거됐고 판정은 AC 러너가 한다.
  이 항목은 "지금도 이렇게 통과한다" 가 아니라 "그때 이렇게 통과했다" 로만 읽어라.

**아직 실증되지 않음 — 단위 테스트로만 덮여 있음**
- `close` **게이트 통과와 랜딩**. 위 런은 verify PASS 까지 갔고 그 다음에서 멈췄다 —
  close 런은 리포트를 남기지 않았다. PR 생성·push 경로는 한 번도 완주한 적이 없다.
- 판정이 FAIL 로 갈리는 경로 (must-pass AC 실패).
- test-lease(docker 스위트 직렬화)의 실제 경합·teardown. 이 머신에 compose 스위트가 없어 코드 검토까지만 했다.
- `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` — **미실증이 아니라 실증 불가다.** 이 하네스에 Stop 훅이 0개라
  (`settings.json` 의 hooks 는 PreToolUse·PostToolUse·SessionStart 뿐) 발동 경로 자체가 없다.
  Stop 훅을 되살리면 그때 실증 대상이 된다 — 근거는 `docs/runtime-facts.md` 의 F-12~F-14 에 있다.
- plannotator 탐지의 **참(true) 경로**. 이 머신에 설치되어 있지 않아 거짓 경로만 실행했다. 미탐의 결과는 네이티브 리뷰이고 게이트가 열리지는 않는다.
- 커버리지 전용 게이트는 **제거했다.** 진짜 커버리지 도구로 돌린 적이 한 번도 없었고(이 머신에
  `pytest-cov`·`coverage` 가 없어 출력 형식을 합성해 검증했다) 3 feature 6회 실행 전부 SKIPPED 였다.
  임계는 `verify.batch` 의 `pytest --cov --cov-fail-under=N` 으로 건다 — 그 경로는 실런에서 실제로
  돌았다. 남은 옛 config 키는 `sdd doctor` 가 경고한다.
- 네이티브 `/code-review`·`/security-review` 를 **실제로 호출한 적은 없다.** 배선된 것은 호출 시점(커맨드 산문)과
  `sdd doctor` 의 정보성 검사뿐이다. 두 커맨드는 CLI 내장이라 파일로는 존재 확인이 불가능하다.

미해결 gap 의 파일 단위 목록은 각 그룹의 계약 노트에 있고, 요약은 `docs/architecture.md` 말미에 있다.

---

## 문서 지도

| 문서 | 언제 읽나 |
|---|---|
| [`docs/workflow.html`](docs/workflow.html) | **먼저 볼 것.** 실제 개발 흐름 한 장 — 자동/수동, 강제 구간, 사람만 할 수 있는 일 |
| 이 README 의 **빠른 시작** | 설치부터 첫 PR 까지. 이것 + `/sdd:` 커맨드 파일이면 시작할 수 있다 |
| [`docs/architecture.md`](docs/architecture.md) | 왜 이렇게 만들었는지. 결정 `D-nn` 번호로 참조 가능 |
| [`docs/hooks.md`](docs/hooks.md) | 훅을 고치거나 매처를 바꾸기 전에 |
| [`docs/runtime-facts.md`](docs/runtime-facts.md) | 설계를 되돌리기 전에. `F-nn` 은 전부 재현 명령이 붙어 있다 |
| [`docs/migration-from-v1.md`](docs/migration-from-v1.md) | v1(`~/.claude/` 사본) 또는 `.moai/` 프로젝트에서 넘어올 때 |
| `sdd-*` 스킬 | 작업 중. 사이클 프로토콜·태스크 실행·문제 해결의 단일 소스. **모델이 맥락에 따라 스스로 집어든다** — 이름을 외울 필요는 없다 |
| [`specs/_memory/goals.md`](specs/_memory/goals.md) | **이 레포에서 작업하기 전에.** 목표와 현재 달성도의 정본 |
| `specs/_memory/handoff-*.md` | 세션을 이어받을 때. 최신 것부터 읽는다 |

**채택 비용(D-47)**: `/sdd:init` 부터 첫 PR 까지 읽어야 하는 줄 수. 상한 400줄, 초과하면 WARN 이다.
계산식은 `README.md` 의 Quickstart 절 + `<!-- sdd:required-reading -->` 마커가 있는 `docs/*.md` 전체 + 커맨드 파일 개수다.
현재 `docs/` 에는 그 마커를 단 파일이 없다 — **필독은 Quickstart 하나뿐이고 나머지 docs 는 필요할 때 찾아보는 레퍼런스**라는 뜻이다.
docs 를 필독으로 승격하려면 그 파일 앞 20줄 안에 마커를 넣으면 되고, 그 순간 전체 줄 수가 예산에 더해진다.

**어디서 재느냐에 따라 숫자가 다르고, 그 차이는 버그가 아니다.**

| 재는 곳 | 값 | 왜 |
|---|---|---|
| 하네스 레포 — `tests/test_template_tree.py` | **104줄** (Quickstart 96 + 필독 docs 0 + 커맨드 8) | 여기에는 `README.md`·`docs/` 가 있다. **이것이 예산의 권위 있는 수치**다 |
| 설치된 타깃 레포 — `/sdd:doctor` | **8줄** (Quickstart 0 + docs 0 + 커맨드 8) | `install.sh` 는 `README.md`·`docs/` 를 벤더링하지 않는다. 못 잰 항목은 doctor 가 `unmeasured` 로 명시한다 |

즉 타깃 레포의 값은 "읽을 것이 그만큼"이 아니라 **"여기서 잴 수 있는 것이 그것뿐"**이다. 오해를 막으려고
doctor 메시지에 `— 부분 측정: …` 이 붙는다. `커맨드` 항은 **파일 개수**이지 줄 수가 아니다 —
커맨드 본문(합계 1,095줄)은 사람이 아니라 모델이 읽으므로 사람의 읽기 비용에 넣지 않는다.
사람이 실제로 읽는 것은 Quickstart 96줄 + 커맨드 표 1개다.

**항상 로딩 예산(D-46)**: `CLAUDE.md` 바이트 + 스킬·커맨드·에이전트의 `description` 바이트 +
SessionStart 주입 예약 2,000 B 의 합이고 **상한은 10,500 B** 다. 상한은 `doctor.ALWAYS_LOADED_MAX` 와
`tests/test_template_tree.py` 에 하드코딩돼 있으므로 여기 적어도 썩지 않는다.
**현재 합계는 `sdd doctor` 의 `budget:always-loaded` 검사가 인쇄한다** — 이 문서는 수치를 복사하지 않는다.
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

**표기 규칙**(문서가 갈라지지 않게 고정한다):

| 표기 | 언제 | 반대편 |
|---|---|---|
| `pre-flight` | 산문에서 `sdd build` 시작 전 검사 4건을 가리킬 때 | `preflight` 는 **코드 식별자 전용**이다 — `lib/preflight.py`, `status` 의 `preflight` 키, `preflight-forced` residue kind |
| `residue` | `.sdd/residue/*.json` 이라는 **타입 있는 파일**을 가리킬 때 | `잔재` 는 일반적인 찌꺼기(무장 잔재 `enforce.json`, 런타임 잔재, `~/.claude/` 잔재). 서로 다른 것이므로 통일하지 않는다 |
