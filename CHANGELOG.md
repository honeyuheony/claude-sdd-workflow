# CHANGELOG

## 2.0.0 — SDD v2 (파괴적 변경)

v1 은 `~/.claude/` 에 파일을 손으로 복사해 넣는 산문 워크플로우였다. v2 는 **`install.sh` 로 설치하고
레포마다 `sdd init` 으로 준비하는 python3 하네스**다. 하네스(커맨드·스킬·에이전트·훅·러너)의 설치 위치는
두 갈래다 — **권장은 프로젝트 스코프 `<레포>/.claude/`**(`install.sh <레포>`)이고, 유저 레벨
`~/.claude/`(인자 없이 `install.sh`)도 지원한다. 런타임 상태(`.sdd/`)와 산출물(`specs/`)은 어느 쪽이든 레포 로컬이다.
설치 모드의 차이는 [`README.md`](README.md) §빠른 시작, 마이그레이션 절차는 [`docs/migration-from-v1.md`](docs/migration-from-v1.md) 에 있다.

### 파괴적 변경

| # | v1 | v2 | 이유 |
|---|---|---|---|
| 1 | `~/.claude/` 에 `cp` 설치 | `install.sh <레포>` (레포의 `.claude/` — 권장) 또는 `install.sh` (유저 레벨 `~/.claude/` 1회) + `sdd init` (레포마다) | 설치가 스크립트 한 번으로 끝나고 버전이 한 곳이다. 게이팅 훅은 `.sdd/.root` 가 없으면 조용히 통과하므로 SDD 를 안 쓰는 레포에 영향이 없다 |
| 2 | 항상 로딩 `rules/` 4개 (23 KB, 12.5 KB 가 3중 중복) | `CLAUDE.md` ≤4 KB + 필요할 때 읽는 스킬 | 항상 로딩 상한 10,500 B 를 `/sdd:doctor` 가 기계 검사한다(D-46). 현재 합계는 `sdd doctor` 가 인쇄한다 |
| 3 | `/start-session`, `/end-session` 2개 | `/sdd:*` 커맨드 | 계획·실행·검증·종료가 각자 커맨드를 갖는다 |
| 4 | Quick / Standard 2-tier + `tier: Quick` 키워드 우회 | 티어 없음. 자율성만 `assist`/`auto` 2등급 | 자기 신고로 게이트를 넘는 경로를 제거했다(반-목표 24) |
| 5 | 사이클 프로토콜이 README·`rules/04-integration.md`·`standard-plan-mode` 3곳에 중복 | 단일 소스 `sdd-review-cycle` 스킬 | 3중 사본은 이미 서로 드리프트해 있었다 |
| 6 | 승인 여부를 `parts_reviewed` 프론트매터로 자기 신고 | `specs/*/review/gate-<A\|B>.json` 을 **PostToolUse 훅만** 쓴다 | 모델이 자기 승인을 발급할 수 없다. 사람이 거부하면 레코드가 생기지 않는다(D-12) |
| 7 | 상태를 `find specs -name plan.md` + 프론트매터 grep 으로 추정 | `.sdd/features/<f>/state.json`(러너가 유일한 writer) | v1 은 `status = in-progress` 소문자 필터라 `In-Progress` 를 놓쳤다 |
| 8 | 병렬 실행 개념 없음 | write-lease + 워크트리 풀 + DAG 스케줄러 | 선언된 write-set 밖의 쓰기는 훅이 거부한다 |
| 9 | 검증 = 모델의 자기 신고 | 결정적 배치 + AC 러너 + 순수 python 집계 | `INCONCLUSIVE` 는 PASS 와 등가가 아니다 |
| 10 | 플러그인 4종(superpowers/context7/hookify/plannotator) 설치 전제 | 필수 플러그인 0개. plannotator 는 **선택** | 미설치 플러그인을 워크플로우 중심에 두지 않는다 |

### 삭제된 v1 파일과 이유

| 파일 | 이유 |
|---|---|
| `claude-config/hooks/exit-plan-mode-guard.sh` (238줄) | 6중 결함. ① L88·L108 의 `tr -d '"' "'"` 가 `tr: extra operand` 로 죽고 `set -euo pipefail` 하에서 exit 1 인데 **PreToolUse 의 exit 1 은 비차단**(F-22)이라 2026-04-29 이래 아무것도 막은 적이 없다. ② `jq` 하드 의존인데 이 머신에 `jq` 가 없어 deny 발행 자체가 불가능했다. ③ fail-open 4지점. ④ 트랜스크립트 JSONL grep. ⑤ `parts_reviewed` 부분문자열 파싱이라 `[1234]` 가 통과한다. ⑥ 이벤트가 아니라 자기 신고 상태를 검증한다. 대체: `events/plan_gate.py` + `events/plan_record.py` |
| `claude-config/rules/04-integration.md` (289줄) | 사이클 프로토콜의 세 번째 사본이며 이미 드리프트했다. 삭제된 우회 절차를 하드코딩하고 있었고, `"구현 (메인 Claude 직접 수행)"` 은 제거 대상인 직렬화 그 자체였다 |
| `claude-config/skills/oracle-consultation/SKILL.md` (72줄) | 존재하지 않는 에스컬레이션 대상을 가리켰고, 2-failure 트리거가 3-Failure Rule 과 정면으로 모순됐다. 대체: 3회 실패 → 격리된 상담(`sdd-engineering-discipline` 의 3-Failure Rule) |
| `claude-config/skills/steering-load/SKILL.md` (51줄) | `specs/_steering/` 개념을 v2 로 유예했다. "있으면 읽어라"에 스킬 1개와 phase 1개를 쓸 근거가 아직 없다 |

> 설계 매니페스트 §1 의 요약 줄은 `delete 5` 라고 적었지만 같은 절의 판정표에는 delete 가 **4건**이다.
> 표를 진실로 삼아 4건만 적는다. 다섯 번째 후보였을 `context-bar.sh` 는 삭제가 아니라 **기능을 덜어낸 재작성**이다:
> 200k 컨텍스트를 하드코딩해 1M 모델에서 ~5배 과소보고했고 애초에 **잔여 컨텍스트를 재는 네이티브 API 가 없다**.
> 대체물 `.claude/scripts/sdd-statusline.sh` 는 추정치를 폐지하고 실측 가능한 값만 낸다
> (`branch │ feature/phase │ tasks n/m │ leases k │ budget %` │ `residue n`).

이동·재작성된 나머지 v1 파일의 대응표는 [`docs/migration-from-v1.md`](docs/migration-from-v1.md) §2 에 있다.

> **현재 레포 상태**: `claude-config/` 트리는 커밋 `7df6c91`("chore: v1 Plan Mode 워크플로우 제거")에서
> 이미 삭제됐다 — 이 CHANGELOG 를 추가한 커밋(`819ab94`)보다 3커밋 앞이다.
> HEAD 트리에 `claude-config/` 경로는 **0건**이다(`git ls-tree -r HEAD --name-only | grep -c '^claude-config/'`).

### 추가

- **러너** `.claude/hooks/sdd/sdd` — 서브커맨드 14개. 출력은 항상 JSON 1개(예외: 문서화된 `status --line`).
  exit 0 성공 / 1 실패 / 2 사용법 / 3 PROJECT 미해석, `watch` 만 0=진행중 / 10=완료 / 20=실패.
- **훅 5개** — write-guard, bash-guard, plan-gate(PreToolUse) / plan-record(PostToolUse) /
  session-start(SessionStart). 계약은 [`docs/hooks.md`](docs/hooks.md).
  Stop / StopFailure / SessionEnd / PreCompact 는 배선하지 않는다 — 디스패처도 그 이벤트를 받지 않는다.
- **`.sdd/`** — 실행 상태 전부. **git 비추적**이고 `.gitignore` 는 `.sdd/` 한 줄이면 된다(D-05).
- **하네스 자가수정 금지 범위를 `.claude/**` 전체 + `.mcp.json` 으로 넓혔다.** `.claude/settings.json` 만
  막는 것은 구멍이었다 — `settings.local.json` 이 우선순위에서 이기므로 거기 `env.SDD_PROJECT_DIR` 한 줄이면
  가드가 통째로 무장해제된다. 대가: **모델이 `.claude/**/local/**` 에도 쓸 수 없다.** 사용자 커맨드·에이전트
  추가는 사람이 직접 한다. 그리고 bash-guard 가 도구 allowlist 를 버리고 세그먼트의 모든 비플래그 토큰을
  검사하므로 **`cat .sdd/…` 같은 읽기 전용 명령도 거부된다**(대체: `sdd status --json`).
  프로세스 치환 `<(…)` 과 인터프리터 인라인 스크립트(`python3 -c`)는 판정 불가라 전면 거부다.
- **`/sdd:build --skip TID --reason` / `--adopt TID --evidence`** — 막힌 태스크의 합법적 처분과 이미 구현된
  작업의 인수. v1 에는 둘 다 없어 태스크 1개가 최종 실패하면 feature 가 영구 교착이었다(D-16/D-17).
- **`docs/runtime-facts.md`** — 이 설계의 절반이 걸려 있는 실측 사실 F-01~F-23 을 재현 명령과 함께 보존한다.
  F-23 은 **설계 가정을 뒤집은 항목**이다(`--json-schema` 는 CLI 레벨 강제가 아니다).

### 알려진 한계 (2.0.0 시점)

- `sdd close` 의 **게이트 통과와 랜딩**(PR 생성·push)은 한 번도 완주한 적이 없다. `sdd build` 성공 완주는
  한 번 관측했으나 그 뒤 강제 평면·스케줄러를 크게 고쳐 **현재 코드로 재확인하지 않았다.**
  상세와 구분은 README 의 "검증된 것과 아직 아닌 것".
- ~~`writes:` 가 빈 태스크가 통합에서 항상 `lease-violation` 으로 실패한다~~ → **고쳤다.**
  `lib/schedule.py:_declared()` 는 빈 write-set 을 오류가 아니라 "읽기 전용 태스크" 로 본다.
  `subset(observed, [])` 는 관측 write-set 이 비었을 때만 True 이므로 fail-closed 는 유지된다
  (양방향 회귀 테스트: `test_readonly_task_with_empty_writes_can_integrate` /
  `test_readonly_task_that_wrote_anything_still_fails_closed`).
- 태스크의 `started_at`/`finished_at` 은 보존 대상 키에는 있지만 세터가 없다.
- `~/.claude/projects/<proj>/memory/` 미러(D-19)는 구현하지 않았다. 메모리 정본은 `specs/_memory/` 뿐이다.
- 자가진화는 **수집과 제안 스키마까지**다. 자동 적용 루프는 다음 버전으로 유예했다.
