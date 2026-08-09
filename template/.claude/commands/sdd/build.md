---
description: 계획된 태스크를 병렬 실행하고 통합한다.
argument-hint: "[--feature NNN-slug] [--only T003,T007] [--ceiling N] [--force] [--abort] [--skip TID --reason R] [--adopt TID --evidence CMD]"
---

# /sdd:build — DAG 스케줄러 실행

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `--feature NNN-slug` | 대상 feature. 생략하면 러너가 `$SDD_FEATURE` → 세션 활성 feature → 유일 후보 순으로 해석하고, 모호하면 실패한다 |
| `--only T003,T007` | 이 TID 만 실행한다 |
| `--ceiling N` | 동시 실행 상한. nproc·풀 크기로 clamp 된다 |
| `--force` | pre-flight 중단 사유를 **강등으로 낮춘다**(끄지 않는다). 우회 사실은 `degradations[]` 와 `preflight-forced` residue 에 남는다 |
| `--abort` | 진행 중인 런을 중단하고 정리한다 |
| `--skip <TID> --reason "<사유>"` | `failed → skipped` 합법화 (D-16) |
| `--adopt <TID> --evidence "<명령>"` | 이미 구현된 태스크 인수 (D-17) |

재개는 **같은 명령을 다시 실행**하면 된다. 완료된 태스크는 건너뛰고 pending 부터 이어간다.
재개의 근거는 플래그가 아니라 `state.json` + residue 파일이다(D-37).
`--resume` 은 그 사실을 명시하는 **별칭**이고 동작은 인자 없이 실행한 것과 **완전히 같다**.
러너는 보고서에 `resume` 을 되비치고, `build` 이외의 서브커맨드에 붙으면 exit 2 로 끊는다.
`--resume` 이 phase 게이트를 열어 주지 않는다 — 러너에는 phase 게이트 자체가 없다(아래 §1).

---

## 1. 선행 조건 — 미충족이면 "무엇이 부족한지" 를 출력하고 중단한다

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
git status --porcelain
```

| 조건 | 확인 | 미충족 시 안내 |
|---|---|---|
| phase == `planned` | `status` 의 `phase` | `plan` 이면 게이트 승인이 남았다 → `gates_table` 을 그대로 보여주고 `/sdd:review <A\|B>` 로 유도 |
| 게이트 A·B 가 `approved` | `status` 의 `gates_table` | `stale-approved` 는 승인 뒤 본문이 바뀐 것이다(D-13). **phase 는 `planned` 로 남으므로 위 조건만으로는 잡히지 않는다** → 그 게이트를 `/sdd:review <A\|B>` 로 다시 받는다 |
| 태스크 존재 | `tasks.total > 0` | 0 이면 `/sdd:plan` 의 P5 컴파일이 안 끝났다 → `sdd plan-compile` |
| 무장 잔재 없음 | `status` 의 `armed` | `armed` 가 남아 있고 pid 가 죽었으면 stale 이다 → `--abort` |
| 비용 상한 | `status` 의 `budget` | `SDD_AUTONOMY=auto` 인데 `configured:false` 면 빌드가 시작을 거부한다 → `.sdd/config.json` 의 `budget.run_usd`/`budget.child_usd` |

**둘 다 한 번에 모아** 보고한다. 하나씩 실패시키며 사용자를 왕복시키지 않는다.

> 러너는 phase 를 검사하지 않는다. 그 게이트만 이 커맨드의 책임이다.

### pre-flight 는 러너가 강제한다 (읽고 넘길 수 없다)

`sdd build` 는 시작 전에 `lib/preflight.py` 의 검사를 스스로 돌린다. `status` 의
`preflight` 키에 같은 결과가 미리보기로 실린다(단 `fetch` 는 하지 않는다).

**검사 목록과 그 사유를 여기에 옮겨 적지 않는다.** 각 메시지가 id·원인·복구 명령을 이미
담고 있으므로 러너가 낸 것을 그대로 읽는다.

`report.error` 에 중단 사유가 **전부** 한 번에 들어온다. 그대로 사용자에게 보여준다.
residue 는 **스스로 사라지지 않는다.** 세션 브리핑이 매번 "미소비 residue N건" 을 인쇄하므로
남겨 두면 경고가 쌓이기만 한다. 보려면 `sdd residue`, 처분하려면
`sdd residue --consume <선택자> --reason "<사유>"` 를 쓴다.

우회는 `--force` 뿐이고, 우회하면 `degradations[]` 와 `preflight-forced` residue 가 남는다 —
그 사실을 요약에서 빼지 않는다.

---

## 2. 실행 — detach + watch 폴링 (D-02)

```bash
.claude/hooks/sdd/sdd build --feature NNN-slug --detach
```

즉시 `{ok, detached, run_id, pid, progress, log, poll, protocol}` 이 돌아온다. 그다음:

```bash
.claude/hooks/sdd/sdd watch --run <run_id> --timeout 90
```

| exit | 의미 | 다음 |
|---:|---|---|
| 0 | 아직 진행 중 (`state: running`) | `progress` 를 사용자에게 요약하고 **다시 watch** |
| 10 | 완료 | `report` 를 읽어 §3 으로 |
| 20 | 실패 (`failed` / `crashed` / progress.json 부재) | `error` 와 `log` 경로를 그대로 보여준다 |

`state: running` 인데 pid 가 사라졌으면 **실패**다. 침묵 성공으로 접지 않는다.
폴링 사이에 다른 일을 하지 않는다. 빌드 중 메인 세션이 쓸 수 있는 것은
`specs/*/plan.md`, `specs/*/session-log.md`, `specs/_memory/**` 뿐이고 나머지는 훅이 거부한다.

---

## 3. 결과 회계 — 전부 보여준다

`report` 에서 읽는 키:

`succeeded[]` `failed[]` `skipped[]` `adopted[]` `retried[]` `integrated[]`
`counters{merges,conflicts,retries,l3_escalations,denied_writes,denied_bash,…}`
`residue[]` `degradations[]` `findings[]` `final_verify` `integration_sha` `deadlock?`
`budget{run_usd,child_usd,spent_usd,children,exhausted}` `budget_stopped` `preflight`

- `degradations[]` 를 하나도 숨기지 않는다. 특히 `ceiling-clamped`, `bootstrap`,
  `budget-exhausted`, `preflight-forced`.
- `budget_stopped:true` 면 **비용 상한 때문에 태스크를 남기고 멈춘 것**이다. 성공이 아니다.
  `budget.spent_usd`/`run_usd` 를 그대로 보여주고, 상한을 올린 뒤 같은 명령을 다시 실행하면
  이어서 진행된다고 안내한다. 진행 중이던 자식은 죽이지 않고 전부 회수한 상태다.
- `final_verify.ok is false` 면 빌드는 실패다. `attributed` 에 귀속 TID 가, 없으면 `candidates[]` 가 있다.
- `deadlock` 이 있으면 남은 태스크가 서로를 막고 있다. `blocking` 을 표로 보여준다.

---

## 4. 막힌 태스크의 처분

```bash
.claude/hooks/sdd/sdd status <TID> --why          # lease → 프롬프트 → 결과 → merge → residue 시간순
```

네 가지 선택지밖에 없다:

0. **다시 돌린다** — `sdd task <TID> --retry`. 실패가 태스크 자체가 아니라 **환경·경합·
   일시적 도구 실패** 때문일 때 쓴다. `failed` 는 종료 상태라 `sdd build` 재실행이 그 태스크를
   다시 집지 않으므로 **이것이 되살리는 유일한 경로다** (001 에서 T003·T005 를 실제로 살렸다).
   원인이 코드에 있으면 아래 1~3 으로 간다 — 같은 실패를 반복시키지 마라.
1. **고친다** — plan.md Part 3 의 해당 태스크를 고치고 `sdd plan-compile` 후 다시 build.
   (Part 3 을 고치면 그 파트는 `stale-approved` 다. 재승인 대상이다.)
2. **스킵** — `--skip <TID> --reason "<사유>"`. 사유는 필수다.
   바인딩된 AC 가 전부 `UNVERIFIED` 로 강등되고, `must_pass` 면 `/sdd:verify` 는 FAIL 이다.
   PR 본문에 스킵 목록이 **강제 게재**된다. 진행은 되되 은폐는 불가하다.
3. **인수** — `--adopt <TID> --evidence "<명령>"`. 증거 명령의 **exit 0 으로만** 인정된다.
   자기 신고는 인정되지 않는다. `adopted:true` 가 state 와 PR 본문에 남는다.

---

## 5. 중단

```bash
.claude/hooks/sdd/sdd build --abort
```

pid 종료 + `enforce.json` 해제 + 리스 전량 해제 + 워크트리 풀 gc + residue 기록을 한다.
`disarm-refused` 강등이 나오면 다른 런의 무장이라 건드리지 않은 것이다 — 그 run_id 를 보여준다.

## 하지 않는 것

- 스케줄러가 도는 동안 소스 파일을 직접 편집하지 않는다.
- 실패한 태스크를 사유 없이 스킵하지 않는다.
- `report.ok:false` 를 요약에서 빼고 "빌드 완료" 라고 말하지 않는다.
