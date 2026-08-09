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

**값은 러너 출력이 정본이다.** 아래 표는 각 키를 어떻게 **읽어야 하는지**만 적는다 —
키 안의 하위 값 목록을 여기에 옮겨 적지 않는다. 세부는 출력을 그대로 본다.

| 키 | 어떻게 읽는가 |
|---|---|
| `root`, `feature`, `phase` | 대상 레포·feature 와 현재 phase |
| `gates` / `gates_table` | 게이트별 승인 상태(A = Part 1, B = Part 2+3+4). `gates_table` 은 **다음 조치 문구**까지 담은 렌더 결과이므로 그대로 출력한다 |
| `tasks` | `total`·`done`·`blocked`·`list[]`. `blocked` 는 무엇이 무엇을 막고 있는지다 |
| `leases[]` | 활성 write-lease. `malformed` 인 항목은 손상된 리스다 |
| `armed` | 무장 여부 |
| `verify` | 마지막 verify 실행 기록. **판정은 `verify.verdict.verdict`** 다 (`verify.last_run` 이라는 키는 없다 — 러너가 한 단계 벗겨서 낸다) |
| `budget` | 달러 소비/상한 |
| `preflight` | `sdd build` pre-flight **미리보기**(`--line` 에서는 생략). `fetch` 는 하지 않는다 |
| `residue` | 객체다. **개수는 `residue.pending`**, 경로는 `residue.list[]` |
| `counters` | 머지·충돌·재시도·거부 누계 |
| `degradations[]` | **하나도 숨기지 않는다** |
| `line` | statusline 한 줄. 항상 실린다 (§4) |

`armed.unreadable` 이 있으면 "무장 여부를 판정할 수 없음" 이다. "무장 안 됨" 이 아니다.
`leases[].malformed` 는 손상된 리스다. 무시하지 말고 보고한다.
`budget.unknown > 0` 은 비용을 알 수 없었던 자식 수다 — 그만큼은 **예약분으로 보수 계상**된
값이라 실제 소비와 다를 수 있다는 뜻이다. `preflight.blocking[]` 이 비어 있지 않으면
지금 `sdd build` 를 걸면 중단된다는 뜻이므로 무엇을 먼저 처리해야 하는지 그대로 알린다.

## 2. `--why` — 시간순 이력

`why.timeline[]` 은 `{at, kind, detail}` 배열이다. `kind` 는
`task-start` / `task-end` / `task` / `ac` / `lease` / `hook-event` / `residue`.

`hook-event` 에는 `denied_write` / `denied_bash` / `review` / `phase` 가 섞여 들어온다.
막힌 이유를 찾을 때 **가장 먼저 볼 것**이다.

`why.found:false` 면 그 이름의 태스크·AC 가 없거나 이력이 아직 없다. 지어내지 않는다.

## 3. 막혔을 때

`sdd-troubleshooting` 스킬이 deny 메시지 → 원인 → 복구 명령 대응표를 갖고 있다.
자주 쓰는 것만:

```bash
.claude/hooks/sdd/sdd build --abort     # stale 무장 / 고아 리스 / 고아 워크트리 정리
.claude/hooks/sdd/sdd doctor            # 설치·훅·예산 진단
.claude/hooks/sdd/sdd testlease release --feature NNN-slug   # stale test-lease + teardown
```

## 4. `--line` 은 statusline 전용

```bash
.claude/hooks/sdd/sdd status --line
```

`branch │ feature/phase │ tasks n/m │ leases k │ budget 62% │ residue 2` 한 줄을 낸다.
비용 상한이 설정됐거나 실제로 돈을 쓴 런이면 `│ usd 0.42/5.00` 이 뒤에 붙는다
(상한 미설정이면 붙지 않는다 — 기본 설치의 한 줄 형식은 그대로다).
`budget 62%` 는 **리스 도구호출** 예산이고 `usd` 가 달러다. 둘은 다른 것이다.
문서화된 유일한 비-JSON 출력이다. 사람에게 보고할 때는 이 한 줄로 대신하지 않는다.

## 하지 않는 것

- state.json / lease 파일을 직접 파싱하지 않는다. 러너 출력이 단일 소스다.
- 강등과 손상 항목을 요약에서 빼지 않는다.
