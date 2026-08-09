---
name: sdd-troubleshooting
description: 훅 deny·교착·고아 리소스가 났을 때 원인과 복구 명령. 막혔으면 다른 것을 시도하기 전에 여기부터 읽는다.
---

# Troubleshooting

**막혔을 때의 단일 진입점.** 상태가 여러 파일에 흩어져 있다는 사실을 사용자에게 떠넘기지 않는다.
아래 세 명령이 거의 모든 것을 답한다.

```
sdd status                      지금 어디에 있는가
sdd status <TID|AC-01> --why    이 대상에게 무슨 일이 있었는가 (시간순 전체 이력)
sdd doctor                      환경이 정상인가
```

`--why` 는 대상의 lease → 프롬프트 → 결과 → merge → verify → residue 를 **한 화면에 시간순**으로 덤프한다.
파일을 뒤지기 전에 이것부터 실행한다.

---

## 1. 원칙 — deny 는 버그가 아니다

게이팅 훅은 **fail-closed** 다. 불확실하면 거부한다.
그러니 deny 를 봤을 때 할 일은 "우회 방법 찾기"가 아니라 **"어느 조건이 안 맞았는지 확인"** 이다.

deny 메시지에는 항상 **무엇이·왜·복구 명령**이 들어 있다. 먼저 끝까지 읽는다.

---

## 2. write-guard deny

| 메시지 머리 | 원인 | 복구 |
|---|---|---|
| `선언되지 않은 경로 쓰기` | 대상이 리스 `writes` glob 밖 | 범위 밖 작업이면 `blockers[]` 로 보고. 선언이 틀렸으면 plan.md Part 3 `writes:` 수정 → **Part 3 재승인** |
| `이 태스크는 자기 워크트리 밖을 쓸 수 없다` | 대상이 `lease.root` 밖 (절대경로/`../` 사용) | 소유 루트 상대 경로로 다시 쓴다. 프롬프트에 절대경로가 있으면 그것이 원인 |
| `무장 중에는 태스크만 쓴다` | 빌드 중인데 `SDD_LEASE` 없이 편집 시도 | 빌드가 끝나길 기다린다. 비정상 잔재면 `sdd build --abort` |
| `리스 해석 실패 — 리스 파일이 사라졌다` | 빌드가 중단됐거나 잔재가 정리됐다 | `sdd status --json` 으로 런 상태 확인 → 무장 잔재면 `sdd build --abort` |
| `리스 해석 실패 — 리스 TTL 이 지났다` | 리스 만료 | `sdd build --abort` 로 정리한 뒤 빌드를 다시 실행한다 |
| `리스 해석 실패 — 이 태스크에 선언된 write-set 이 없다` | `writes:` 가 비었다 | plan.md Part 3 의 해당 태스크에 `writes:` 를 채우거나 태스크를 지운다 → **Part 3 재승인** |
| `budget 초과 (tool_calls / edits_per_file)` | 예산 소진 | **한 번 더 고치면 되는 상황이 아니다.** `blockers[]` 로 보고하고 접근을 바꾼다 |
| `하네스 자가수정 금지` | `.claude/**` **전체**, `.mcp.json`/`.mcp/**`, `.sdd/**` 쓰기 시도. `local/**` 도 포함이다 | 하네스는 하네스 레포에서 고치고 `sdd doctor --update` 로 배포한다. **사용자 커맨드·에이전트 추가는 사람이 직접 한다** — 모델에게 시킬 수 없다 |
| `승인 레코드는 모델이 쓸 수 없다 (D-12)` | `specs/*/review/**`, `specs/*/verify/**`, `specs/*/state-snapshot.json` 쓰기 시도 | 승인은 ExitPlanMode 를 거쳐야 한다. `/sdd:review <A\|B>` |
| `enforce.json 을 읽을 수 없음 — 무장 여부를 판정할 수 없다` | `.sdd/run/enforce.json` 손상 | "읽을 수 없음"은 "무장 안 됨"이 아니다. `sdd build --abort` 로 정리한다 |
| `리스 writes glob 문법 오류 — 검사 불가 = 거부` | `writes:` 에 `[]` 문자클래스 등 미지원 문법 | plan.md Part 3 의 glob 을 `src/auth/**` 형태로 고친다 → **Part 3 재승인** |
| `워크트리 안을 프로젝트 루트로 해석함` | 슬롯 안에서 `.sdd/.root` 를 잘못 찾음 | `sdd doctor` → `.sdd/.root` 존재/내용 확인. `.gitignore` 에 `.sdd/` 가 있어야 한다 |
| `malformed hook payload` | 훅 stdin JSON 파싱 실패, `tool_input` 이 객체가 아님, 편집 대상 경로 부재 | `.sdd/logs/hook.log` 확인 후 `sdd doctor` (합성 자기시험 항목) |
| `sdd write-guard internal error: …` | 훅 내부 예외 | 메시지의 예외를 그대로 이슈로 남긴다. 우회하지 않는다 |

---

## 3. bash-guard deny

| 메시지 머리 | 원인 | 복구 |
|---|---|---|
| `기본 브랜치 보호` | `git push` 목적지가 default branch, 또는 default branch 에서 commit/merge | feature 브랜치에서 작업한다. main 으로의 경로는 어떤 등급에서도 열리지 않는다 |
| `force push 금지` | `-f` / `--force` / `--force-with-lease` / `+refspec` | 되돌림은 `git revert` 로 한다 |
| `git reset --hard 금지` | 메인 체크아웃에서 시도 | `git revert -m 1 <merge_sha>` 를 쓴다 |
| `ref 직접 조작 금지` | `update-ref` / `symbolic-ref` / `filter-branch` / `filter-repo` | 필요하면 사람이 하네스 밖에서 한다 |
| `PR 자동 머지 금지` | `gh pr merge`, `gh api … /merge` | 머지는 사람이 한다. 하네스는 PR 생성까지만 |
| `토큰화 실패` | 따옴표 불균형, **프로세스 치환 `<(…)`/`>(…)`**, 토큰 **내부**의 명령 치환(`HEAD:$(…)`·백틱) | 명령을 다시 쓴다. 검사 불가 = 거부다. 프로세스 치환은 임시 파일로 나눈다 |
| `토큰화 실패: 모델링할 수 없는 구문` | bash 를 충실히 **흉내 낼 수 없는** 구문 — `$'…'` ANSI-C 인용, `env -S`/`--split-string`, 모르는 `env` 옵션 | **§3.2 의 "다시 쓰는 법" 대로 고친다.** 표기만 바꾸는 우회는 없다 |
| `검사 불가한 refspec` | refspec 에 `{}` `$` 백틱 역슬래시 개행이 남았다 (`HEAD:{m,x}ain`) | 브랜치 이름을 그대로 적는다 |
| `git alias 주입 금지` | `git -c alias.x=… x` — 서브커맨드 판정을 우회한다 | 실행하려는 git 명령을 그대로 쓴다 |
| `검사 불가한 git 스코프` | `--git-dir` / `--work-tree` 가 판정 대상 레포를 바꾼다 | 해당 레포에서 직접 실행한다. `-C <경로>` 는 허용되고 그 경로 기준으로 판정된다 |
| `기본 브랜치 보호: 현재 브랜치를 확인할 수 없다` | 브랜치를 못 읽는 곳에서의 push/commit/merge | 검사 불가 = 거부다. refspec 을 명시하거나 정상 레포에서 실행한다 |
| `SDD_PROJECT_DIR 이 cwd 에서 도달하는 PROJECT 와 다르다` | `.claude/settings.local.json` 의 `env` 등으로 주입된 값 | 그 항목을 지운다. 불일치는 검사 불가 = 거부다 |
| `검사 불가한 래퍼` | `eval` / `exec` / `base64` / `source` / `xargs` / `sh -c` / `bash -c` 로 감쌈, 또는 `curl \| sh`·`curl \| python3` | 명령을 그대로 쓴다. 감싸면 무조건 거부다 |
| `파괴적 명령 금지` | `rm` 대상이 **해석 후** `/`·홈·PROJECT 또는 그 조상(`rm -rf $HOME/` 포함), `git clean -x`, 전역 패키지 설치(`npm -g`, `pip --user` …), 시스템 패키지 조작(`apt install` …), `DROP DATABASE`/`DROP SCHEMA` | 되돌릴 수 없는 명령은 하네스가 대신 하지 않는다. 정말 필요하면 사람이 하네스 밖에서 한다 |
| `알 수 없는 SDD_AUTONOMY 등급` | `SDD_AUTONOMY` 가 `assist`/`auto` 가 아닌 값 | `.claude/settings.json` 의 `env.SDD_AUTONOMY` 를 `assist` 또는 `auto` 로 고친다 |
| `쓰기형 셸 구문 금지` | `>` `>>` `tee` `sed -i` `cp` `mv` `install` `dd` `truncate`, 그리고 인터프리터 인라인 스크립트 `python3 -c` / `perl -e` / `node -e` (`-uc` 처럼 뭉친 플래그도 풀어서 본다) | **파일 쓰기는 Write/Edit 도구로만.** 인라인 스크립트는 **무장 여부와 무관하게** 거부된다. 예외는 `$SDD_EVIDENCE_DIR` 하위 리다이렉션 |
| `forbidden_bash` | plan.md 실행 경로 AC 가 금지한 명령 | 정말 필요하면 Part 1 의 `forbidden_bash:` 를 고쳐야 하고 재승인 대상이다 |
| `시크릿 경로 접근` | `.env*`, `id_rsa*`, `id_ed25519*`, `*.pem`, `*.p12`, `*.key`, `.ssh/`, `.aws/`, `.kube/`, `.gnupg/` 를 **어떤 도구로든** 건드림(도구가 아니라 경로로 판정한다) | 값이 필요하면 사용자에게 요청한다 |
| `tool_calls 예산 초과` | 리스 예산 소진 | `blockers[]` 로 보고한다 |

**`SDD_AUTONOMY=auto` 여도 위 항목은 전부 거부된다.** 안전 바닥은 등급과 무관하고, **무장 여부와도 무관하다.**

### 3.1 버그로 오해하기 쉬운 거부 3가지

가드가 도구 allowlist 를 버리고 **세그먼트의 모든 비플래그 토큰**을 검사하도록 바뀌었다.
도구를 열거하는 방향으로는 이길 수 없었기 때문이다(`python3 -c`·`awk`·`rsync`·`tar -C`·`find -exec cp`
가 전부 목록 밖으로 빠져나갔다). 그 결과 아래 셋은 **의도된 거부**다. 우회를 찾지 마라.

| 거부되는 것 | 예 | 대신 이렇게 |
|---|---|---|
| 하네스 경로를 **읽기만** 하는 명령 | `cat .sdd/features/f/state.json`, `grep -r x .claude/hooks`, `ls .sdd` | `sdd status --json` · `sdd status <TID> --why`. 러너가 같은 내용을 계약된 JSON 으로 준다 |
| 프로세스 치환·인라인 스크립트 | `bash <(cat x.sh)`, `diff <(a) <(b)`, `python3 -c "…"` | 임시 파일로 나눠 쓰고 그 파일을 실행한다. 파일 쓰기는 Write/Edit 도구로 한다 |
| `.claude/**` 아래 아무 쓰기 | `.claude/commands/local/mine.md`, `.claude/settings.local.json`, `.mcp.json` | **사람이 직접 편집한다.** `settings.local.json` 이 `settings.json` 을 우선순위에서 이기므로 여기가 열리면 가드가 통째로 무장해제된다 |

읽기 전용 오탐은 **허용되는 방향**이다 — 거부 사유가 인쇄되므로 다른 방법을 고르면 된다.

### 3.2 `모델링할 수 없는 구문` — 흉내 낼 수 없어서 접은 것

`토큰화 실패: 모델링할 수 없는 구문: …` 은 파서가 **틀렸다는 뜻이 아니라 모른다고 말한 것**이다.
bash 를 충실히 흉내 낼 수 없는 구문이라 틀릴 바에는 막는 쪽을 골랐다(D-24a).
**표기만 바꾸는 우회는 없다** — 아래대로 다시 쓰면 즉시 통과한다.

| 인쇄되는 문구 | 막히는 것 | 다시 쓰는 법 |
|---|---|---|
| `ANSI-C 인용 $'…' 은 셸이 무엇으로 펼지 알 수 없다` | `printf $'\n'`, `cat $'\x2econf'` | 평문 따옴표로 쓴다 — `printf 'a\nb'`, `cat .conf`. 이스케이프가 정말 필요하면 `printf` 의 **포맷 문자열**에 맡긴다 |
| `env -S/--split-string 은 문자열을 명령으로 다시 파싱한다` | `env -S 'git status'`, `env -vS '…'` | `env` 를 빼고 명령을 그대로 쓴다. 환경변수가 필요하면 `FOO=1 git status` 접두사로 |
| `모르는 env 옵션 --foo 는 값을 받는지 알 수 없다` (단문자는 `-x`) | 옵션 표 밖의 `env` 플래그 | 아는 옵션만 쓴다 — **값 받음**: `-u` `-C` `-a`, `--unset` `--chdir` `--argv0` / **값 없음**: `-i` `-0` `-v`, `--ignore-environment` `--null` `--debug` `--block-signal[=SIG]` `--default-signal` `--ignore-signal`. 애매하면 `env` 없이 쓴다 |

**왜 해석해 주지 않는가.** `$'…'` 를 펴려면 `\x`·`\u`·`\0` 이스케이프 전체를 구현해야 하고,
그 구현이 한 곳이라도 틀리면 **다시 통과**가 된다 — 이 거부가 닫으려는 결함과 정확히 같은 종류다.
`.claude/settings.local.json` 은 project settings 를 이기므로 그 경로 하나가 가드 전체의 해제 수단이다.
거부는 구현이 틀릴 여지가 없고, 대가는 "평문으로 다시 쓴다" 한 번의 마찰이다.

- **`env` 접두로 가려지던 명령이 이제 막힌다.** `env -u FOO git push origin main` 은 예전에
  `tool='FOO'` 로 읽혀 통과했다. 지금은 `git push` 로 판정되므로 `기본 브랜치 보호` 가 정상 작동한다.
  거부가 늘어난 것이 아니라 **원래 막혔어야 할 것이 막히는 것**이다.
- **주석·여러 줄 인용 뒤의 명령도 이제 검사된다.** `# 주석 \` 다음 줄, 여러 줄 문자열 안의
  `<<"E"` 뒤 줄은 예전에 세그먼트에서 사라져 판정자에게 도달조차 하지 않았다.
- 정당한 명령이 이 거부로 **하루에 두 번 이상** 막히면 거부 범위가 넓은 것이다. 우회를 찾지 말고
  그 명령을 그대로 기록해 보고한다 — 설계를 다시 보는 무효화 신호다.

---

## 4. plan-gate deny (ExitPlanMode 가 막힐 때)

거부 메시지 머리는 `[SDD plan-gate] 거부: 계획 승인 게이트` 이고, 이어서 게이트별 상태를 나열한다.
게이트는 **A = Part 1**, **B = Part 2+3+4** 둘뿐이고 상태는 6종이며 각각의 다음 행동이
메시지에 함께 인쇄된다.

| 게이트 상태 | 뜻 | 행동 |
|---|---|---|
| `missing` | plan.md 에 이 게이트의 Part **본문이 없다** | 그 Part 를 먼저 작성한다. 레코드가 없다는 뜻이 아니다 |
| `pending` | 본문은 있으나 승인 레코드가 아직 없다 | `/sdd:review <A\|B>` 로 그 게이트를 제출한다 |
| `changes-requested` | 레코드의 `verdict` 가 `approved` 가 아니다 | 지적사항을 반영한 뒤 다시 제출한다 (`/sdd:review <A\|B>`) |
| `stale-approved` | 승인 후 **본문이 바뀌었다** (해시 불일치, D-13) | 그 게이트를 다시 승인받는다. 게이트 B 는 Part 2·3·4 중 하나만 고쳐도 전체가 대상이다. **phase 는 그대로다** — 롤백하는 코드는 없다(D-13) |
| `malformed` | 승인 레코드가 손상돼 읽을 수 없다 | 그 `review/gate-<id>.json` 을 지우고 다시 리뷰한다 |
| `approved` | 정상 | — |

그 밖의 plan-gate 하위 사유: `malformed hook payload: …` · `활성 feature 를 읽을 수 없다: …` ·
`plan.md 를 읽을 수 없다: …` · `승인 레코드를 판정할 수 없다: …` · `sdd plan-gate internal error: …`.
정본은 `events/plan_gate.py` 의 `io.deny` 호출부다 — 여기 목록이 어긋나면 코드를 믿는다.

- 티켓(`expect-gate-<A|B>`)이 만료되면 제출도 막힌다 → `/sdd:review <A|B>` 를 다시 실행한다.
- **`parts_reviewed` 프론트매터를 고쳐도 열리지 않는다.** 파생값이고 게이트가 읽지 않는다.
- 비-SDD 계획(활성 feature 없음)에서는 게이트가 아예 관여하지 않는다.

---

## 5. 무장(enforce) 관련

`enforce.json` 이 존재하면 가드가 무장 상태다. 빌드가 비정상 종료하면 잔재가 남을 수 있다.

```
sdd status                  # armed 여부와 run_id/pid 표시
sdd build --abort           # ★ 무장 해제 + 리스 해제 + 풀 정리
```

- **stale 판정**: `expires_at` 경과 **그리고** 기록된 PID 부재 → 훅이 자동 회수한다.
  PID 가 살아 있으면 회수하지 않는다(진행 중인 빌드를 죽이지 않기 위해).
- `enforce.json` 이 존재하는데 **읽을 수 없으면 DENY** 다. "읽을 수 없음"은 "무장 안 됨"이 아니다.
  파일이 깨졌으면 `sdd build --abort` 로 정리한다.
- `enforce.json` 을 손으로 지우지 않는다 — 리스와 풀 슬롯이 정리되지 않은 채 남는다.

---

## 6. 리스가 모호할 때

리스 바인딩 키는 **`SDD_LEASE` 환경변수**다. cwd 도, agent_id 도 아니다.

| 증상 | 확인 |
|---|---|
| 태스크인데 "리스 없음" deny | 자식 프로세스에 `SDD_LEASE` 가 주입됐는가. `sdd status <TID> --why` |
| 셸에서 `cd` 한 뒤 권한이 바뀐 것 같다 | 바뀌지 않는다. 셸 상태는 툴 호출 간 유지되지 않고 훅은 셸의 자식이 아니다 |
| 리스 파일을 고치면 되지 않을까 | `.sdd/**` 는 무조건 deny 다. 고치는 곳은 plan.md 다 |
| 만료된 리스가 쌓임 | `sdd build --abort` 또는 세션 재시작 시 자동 회수 |

---

## 7. 스케줄러 교착 / 태스크가 영원히 안 끝남

| 증상 | 원인 | 복구 |
|---|---|---|
| `SchedulerDeadlock` | 남은 태스크가 전부 서로를 기다린다 (`needs` 사이클은 컴파일에서 걸리므로 보통 write-set 중첩) | 메시지의 blocking set 을 보고 `writes` 를 좁힌다 |
| `브랜치 <b> 가 이미 <path> 에 매여 있다. 슬롯 고정이 깨졌다` | 태스크 브랜치가 다른 워크트리에 이미 매여 있다 (`pool.BranchBusy`, D-29) | `git worktree list` 로 확인 → `sdd build --abort` (내부에서 `git worktree prune`) 후 재개 |
| `빈 슬롯이 없다 (슬롯 N개 전부 점유)` | 동시성 상한 계산과 실제 슬롯 점유가 어긋났다 (`pool.PoolExhausted`) | `sdd doctor` 로 고아 슬롯을 확인하고 `sdd build --abort` 후 **같은 build 명령을 다시 실행**한다 |
| 태스크 3회 실패 후 `failed` | L3 승격 후에도 실패 | `sdd status <TID> --why` → 고치거나 `--skip <TID> --reason "…"` |
| 전 태스크 done 인데 최종 verify FAIL | 교차 파손 (A 가 시그니처를 바꾸고 B 가 그것을 import) | 러너가 `git bisect run` 으로 귀속한다. 무결정이면 residue `final-verify-unattributed` 로 후보를 전부 나열한다 |
| `unknown-exit` 로 표시됨 | 런타임 캡에 걸려 강제 종료돼 residue 가 없다 | `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` 과 `goal.max_turns` 를 맞춘다. `/sdd:doctor` 가 불일치를 보고한다 |
| goal 루프가 1회 만에 끝난다 | 예전 구현의 `stop_hook_active` 조기 종료 | 현재 구현은 이것을 판정에 쓰지 않는다. `sdd doctor` 로 훅 버전을 확인한다 |

---

## 8. 고아 리소스

| 리소스 | 탐지 | 정리 |
|---|---|---|
| 고아 워크트리 | `sdd doctor`, `git worktree list` | `sdd build --abort` (내부에서 `git worktree prune`) |
| 고아 `sdd_*` compose 스택 | `sdd doctor`, `docker compose ls` | `docker compose -p sdd_<feature> down -v --remove-orphans` |
| stale test-lease | `sdd doctor` | `sdd testlease release` (teardown 도 함께 실행된다) |
| 미소비 residue | `sdd status`, SessionStart 브리핑의 `미소비 residue N건` | `sdd residue` 로 목록을 본 뒤 `sdd residue --consume <goal_id\|파일명\|all> --reason R`. **빌드는 소비하지 않는다** — `/sdd:build` 도 `--resume` 도 `consumed_at` 을 채우지 않으므로 처분하지 않으면 경고가 영구히 남는다. `--reason` 은 필수다 |

---

## 9. 설치·환경 문제

| 증상 | 원인 | 복구 |
|---|---|---|
| 훅이 아무것도 안 막는다 | 훅 미등록 또는 실행 권한 없음 | `sdd doctor` — 훅 배선과 각 command 의 `-x` 를 단언한다. 기대 개수는 `hooks` 항목의 `detail.expected` 가 정본이다(이벤트별 개수를 여기 옮겨 적지 않는다). `sdd doctor --update` |
| 모든 편집이 deny 된다 | 인터프리터 부재 → 디스패처가 하드코딩 deny 로 fail-closed | `python3` 설치 확인. `sdd doctor` 첫 항목 |
| `sdd` 를 못 찾는다 | `SDD_PROJECT_DIR` 미해석 또는 `.sdd/.root` 부재 | 프로젝트 루트에서 실행한다. 없으면 재설치 |
| `gh` / `docker` 가 없다 | 선택 도구 부재 | crash 하지 않는다. `sdd doctor` 의 `bin:gh`·`bin:docker` 가 WARN 으로 보고한다 |
| `uv` 가 없다 | **검증 전면 실패**다. 기본 `config.verify.*` 가 전부 `uv run …` 이라 배치·AC·최종 독립 패스가 exit 127 로 죽는다 | `sdd doctor` 의 `bin:uv` WARN 을 보고 uv 를 설치하거나 `.sdd/config.json` 의 verify 명령을 자기 프로젝트 것으로 바꾼다 |
| 자식 stderr 에 `Ignoring N permissions.allow entries from .claude/settings.json: this workspace has not been trusted` | 이 레포에서 신뢰 대화를 아직 수락하지 않았다 | 그 레포에서 Claude Code 를 한 번 대화형으로 열어 신뢰 대화를 수락한다(또는 `~/.claude.json` 의 `projects["<repo>"].hasTrustDialogAccepted: true`). 자식은 `bypassPermissions` 로 뜨므로 강제력에는 영향이 없다 — **무시해도 되지만 원인은 이것이다** |
| plannotator 가 없다 | 플러그인 미설치 | native 백엔드로 자동 강등. 승인 레코드에 `backend:"native"` 가 박히고 PR 에 고지된다 |
| `.gitignore` 에 `.sdd/` 가 없다 | 설치 시 병합 실패 | `sdd doctor --repair` 가 마커 블록을 삽입한다 |

---

## 10. 하지 말아야 할 복구

- 훅 파일을 고쳐 게이트를 끄는 것 — 무조건 deny 경로다. 그리고 그 시도 자체가 기록된다.
- `git reset --hard` 로 상태를 되돌리는 것 — 추적 파일 수정분이 사라진다. `revert` 를 쓴다.
- `.sdd/` 를 통째로 지우는 것 — 진행 중 리스·풀·residue 가 함께 사라진다. `sdd build --abort` 를 쓴다.
- `parts_reviewed` / `status` 프론트매터를 고쳐 게이트를 여는 것 — 파생값이라 효과가 없다.
- deny 를 우회하는 다른 명령을 찾는 것 — 안전 바닥은 파싱 후 판정이라 표기만 바꿔서는 통과하지 않는다.
