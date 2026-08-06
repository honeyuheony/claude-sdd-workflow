---
description: 현재 phase·태스크·리스·판정을 한 화면에 본다.
argument-hint: "[<TID|AC-id>] [--why] [--feature NNN-slug]"
---

# /sdd:status — 지금 어디에 있는가

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| (없음) | 전체 요약 |
| `<TID\|AC-id>` | 그 대상의 요약 + 이력 |
| `--why` | 대상의 **전체 이력을 시간순 한 화면**으로 덤프 |
| `--feature NNN-slug` | 대상 feature. 생략 시 유일 후보를 쓰고 모호하면 실패한다 |

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
.claude/hooks/sdd/sdd status T003 --why
```

## 1. 요약 화면

읽는 키와 표시 항목:

| 키 | 보여주는 것 |
|---|---|
| `feature`, `phase` | `plan / planned / implementing / verifying / closing / closed / abandoned` |
| `parts_table` | 파트별 승인 상태 + **다음 조치 문구**. 그대로 출력한다 |
| `tasks.total` / `tasks.done` / `tasks.list[]` | `status`, `attempts`, `last_error` 까지 |
| `tasks.blocked` | 무엇이 무엇을 막고 있는지 |
| `leases[]` | `tid`, `writes`, `expires_at`, `expired`, `budget_pct`, `malformed` |
| `armed` | 무장 여부. `run_id`·`pid` 포함 |
| `verify.last_run` | `verdict.verdict`, `at`, `report`(경로), `tree_key` |
| `goal` | 아래 §2 |
| `budget` | 달러 소비/상한: `spent_usd`, `run_usd`, `child_usd`, `children`, `unknown`, `exhausted`, `configured` |
| `preflight` | `sdd build` pre-flight **미리보기**(`--line` 에서는 생략). `checks[]` 4건 + `blocking[]` |
| `residue` | 미소비 residue 개수 |
| `counters` | `merges/conflicts/retries/l3_escalations/denied_writes/denied_bash` |
| `degradations[]` | **하나도 숨기지 않는다** |

`armed.unreadable` 이 있으면 "무장 여부를 판정할 수 없음" 이다. "무장 안 됨" 이 아니다.
`leases[].malformed` 는 손상된 리스다. 무시하지 말고 보고한다.
`budget.unknown > 0` 은 비용을 알 수 없었던 자식 수다 — 그만큼은 **예약분으로 보수 계상**된
값이라 실제 소비와 다를 수 있다는 뜻이다. `preflight.blocking[]` 이 비어 있지 않으면
지금 `sdd build` 를 걸면 중단된다는 뜻이므로 무엇을 먼저 처리해야 하는지 그대로 알린다.

## 2. goal 상태 표시 규칙 (D-42)

`goal.state` 값과 그 뜻:

| state | 뜻 |
|---|---|
| `none` | 무장한 적 없음 |
| `active` | 무장 중 |
| `interrupted` | 평가 도중 끊겼다(write-ahead partial residue 가 남아 있다) |
| `malformed` | goal.json 을 읽을 수 없다 |
| `unknown-exit` | **armed=false 인데 종료 사유가 없다** — 런타임 연속 block 캡에 걸려 강제 종료돼 우리 코드가 한 줄도 돌지 않은 경우다. residue 도 없다 |
| 그 밖 | `exit_kind` 값 그대로 (`success`, `stagnation`, `ceiling`, `abort` …) |

`unknown-exit` 를 "그냥 끝남" 으로 옮겨 적지 않는다. 무엇이 남지 않았는지가 정보다.
`goal.turns_used` / `effective_max_turns` 를 함께 보여준다.

## 3. `--why` — 시간순 이력

`why.timeline[]` 은 `{at, kind, detail}` 배열이다. `kind` 는
`task-start` / `task-end` / `task` / `ac` / `lease` / `hook-event` / `residue`.

`hook-event` 에는 `denied_write` / `denied_bash` / `review` / `phase` 가 섞여 들어온다.
막힌 이유를 찾을 때 **가장 먼저 볼 것**이다.

`why.found:false` 면 그 이름의 태스크·AC 가 없거나 이력이 아직 없다. 지어내지 않는다.

## 4. 막혔을 때

`sdd:troubleshooting` 스킬이 deny 메시지 → 원인 → 복구 명령 대응표를 갖고 있다.
자주 쓰는 것만:

```bash
.claude/hooks/sdd/sdd build --abort     # stale 무장 / 고아 리스 / 고아 워크트리 정리
.claude/hooks/sdd/sdd doctor            # 설치·훅·예산 진단
.claude/hooks/sdd/sdd testlease release --feature NNN-slug   # stale test-lease + teardown
```

## 5. `--line` 은 statusline 전용

```bash
.claude/hooks/sdd/sdd status --line
```

`branch │ feature/phase │ tasks n/m │ leases k │ budget 62% │ residue 2` 한 줄을 낸다.
비용 상한이 설정됐거나 실제로 돈을 쓴 런이면 `│ usd 0.42/5.00` 이 뒤에 붙는다
(상한 미설정이면 붙지 않는다 — 기본 설치의 한 줄 형식은 그대로다).
`budget 62%` 는 **리스 도구호출** 예산이고 `usd` 가 달러다. 둘은 다른 것이다.
문서화된 유일한 비-JSON 출력이다. 사람에게 보고할 때는 이 한 줄로 대신하지 않는다.

## 하지 않는 것

- state.json / goal.json / lease 파일을 직접 파싱하지 않는다. 러너 출력이 단일 소스다.
- 강등과 손상 항목을 요약에서 빼지 않는다.
