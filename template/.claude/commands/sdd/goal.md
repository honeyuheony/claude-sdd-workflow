---
description: 무인 goal 루프를 무장하거나 해제한다.
argument-hint: "\"<조건 명령>\" ... | --from-plan | --off"
---

# /sdd:goal — Stop 훅 기반 무인 루프

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `"<조건 명령>" …` | 위치 인자마다 조건 1개. **exit 0 이면 충족**이다 |
| `--from-plan` | `must_pass` AC 의 `verify:` 명령을 조건으로 삼는다 |
| `--off` | 무장을 해제한다 |
| `--feature NNN-slug` | 대상 feature |

조건은 **기계 판정만** 쓴다. 모델의 자기 신고는 조건이 아니다.

## 1. 자율성 등급 확인 — `assist` 면 무장 거부

```bash
printf '%s\n' "${SDD_AUTONOMY:-assist}"
```

`auto` 가 아니면 **경고하고 무장하지 않는다.** 러너도 exit 1 로 거부한다.

> 무인 루프는 사용자가 자리에 없는 동안 편집·커밋을 이어간다.
> 켜려면 `.claude/settings.json` 의 `env.SDD_AUTONOMY` 를 `"auto"` 로 바꿔야 하고,
> 그 파일은 하네스 소유라 **모델이 쓸 수 없다.** 사용자가 직접 바꿔야 한다.

바꾸겠다고 하면 정확히 어느 키를 어떤 값으로 바꿀지만 알려주고 끝낸다.

## 1-b. 비용 상한 확인 — 없으면 무장 거부 (안전 바닥)

```bash
.claude/hooks/sdd/sdd status          # `budget.configured` 를 본다
```

`auto` 인데 `.sdd/config.json` 의 `budget.run_usd`(런 전체) 와 `budget.child_usd`
(자식 1개당 → `claude -p --max-budget-usd`) 가 **둘 다 비어 있으면 러너가 exit 1 로 거부한다.**

> 무인 루프 × 병렬 자식에 달러 상한이 없으면 루프를 끊는 것은 벽시계와 턴 수뿐이고,
> 그 둘은 비용의 대리 지표가 아니다. `0` 은 상한이 아니다 — CLI 자체가 거부하는 값이다.

상한에 닿으면 러너는 **새 자식만 멈추고** 진행 중 자식은 끝까지 회수한 뒤,
`exit_kind: "budget-exhausted"` residue 를 남기고 정상 종료한다. 상한을 올려 다시 실행하면
남은 태스크부터 이어간다(소비는 run_id 별 원장에 누적된다).

## 2. 무장

```bash
.claude/hooks/sdd/sdd goal --feature NNN-slug "uv run pytest -q" "uv run ruff check ."
.claude/hooks/sdd/sdd goal --feature NNN-slug --from-plan
```

조건이 0건이면 러너가 거부한다. 조건 없는 루프는 무장하지 않는다.

읽는 키: `ok`, `armed`, `goal{goal_id,conditions,ceiling,effective_max_turns,ceiling_source,
stagnation_n,…}`, `effective_turns`, `degradations[]`.

## 3. 실효 턴 수 불일치를 화면에 표시한다 (D-39)

```
effective_max_turns = min(config.goal.max_turns, 런타임 연속 block 캡)
```

`effective_turns` 의 `config_max` / `runtime_cap` / `effective` / `source` / `mismatch` 를
**항상 표로 보여준다.** `mismatch:true` 면 `goal-cap-mismatch` 강등이 함께 나오고
`.sdd/run/<run_id>/degradations.json` 에도 남는다.

- `runtime_cap` 은 환경변수 `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` 이다(설정 파일이 아니다).
- `source: "runtime-cap"` 이면 config 값이 아니라 런타임 캡이 실효값이다.
  런타임 캡에 걸려 강제 종료되면 우리 코드가 한 줄도 돌지 않아 **residue 가 남지 않는다**
  (`sdd status` 에 `unknown-exit` 로 표시된다).
- 커맨드 인자로 턴 수를 바꿀 수는 없다. `.sdd/config.json` 의 `goal.max_turns` 와 위 환경변수가
  유일한 조정 지점이다.

## 4. 루프 동작 (Stop 훅이 한다)

- 매 Stop 마다 조건을 평가하고, 미충족이면 `decision: block` 으로 다음 턴을 만든다.
- 같은 결과가 `stagnation_n` 회 반복되면 **정체**로 보고 멈춘다. 같은 접근을 반복하지 않는다.
- `INCONCLUSIVE` 2연속, ceiling 도달, `goal-suspend` 마커(rate limit 등)도 종료 사유다.
- 종료 시 residue 가 `.sdd/` 에 남고 다음 세션이 그것을 소비한다.

`stop_hook_active` 는 판정에 쓰지 않는다(기록만). 이 값으로 루프가 1회 만에 끝나던 회귀는 고정돼 있다.

## 5. 해제

```bash
.claude/hooks/sdd/sdd goal --off
```

`exit_kind: "abort"` 로 닫는다. goal.json 이 손상됐으면 격리(quarantine)하고 그 사실을 보고한다.

## 6. 확인

```bash
.claude/hooks/sdd/sdd status
```

`goal{state,exit_kind,turns_used,effective_max_turns,residue,partial}` 로 상태를 본다.

## 하지 않는 것

- `assist` 등급에서 몰래 무장하지 않는다.
- 조건을 "테스트가 통과했다고 판단되면" 같은 서술로 바꾸지 않는다. 조건은 명령이다.
- `.claude/settings.json` 을 직접 고치지 않는다.
