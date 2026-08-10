---
name: sdd-task-execution
description: 워커가 돌려준 TASK_RESULT 를 판정하는 형식 — 증거 사다리, baseline 3집합, 필드 계약, blockers.
---

# Task Execution

**이 문서는 메인 세션이 읽는다.** `/sdd:build` 가 띄운 구현 워커가 무엇을 지켜야 하는지가
아니라, **워커가 돌려준 것을 네가 어떻게 판정하는지**를 정의한다.

> 워커 자신은 이 문서를 읽지 않는다 — 읽을 수단이 없다. `agents/sdd/implementer.md` 의
> `tools` 에 `Skill` 이 없고, `lib/spawn.py` 의 `build_argv` 에 스킬을 주입하는 플래그도 없다.
> 워커에게 가는 규율은 `implementer.md` 와 `lib/prompts.py` 의 `task()` 프롬프트에 있다.
> **여기에 워커용 지시를 추가하지 마라.** 도달하지 않는다.

CLAUDE.md 절대규칙 5("완료 주장에는 실행한 명령·exit code·출력 tail 이 붙어야 한다")의
구체적 형식이 아래 §1 과 §2 다. 그것이 이 문서가 존재하는 이유다.

---

## 1. 증거 사다리

모든 검증 명령은 3단계다. 요약된 보고는 증거가 아니다.

```bash
<cmd> > "$SDD_EVIDENCE_DIR/<id>.log" 2>&1; echo "exit=$?"
tail -50 "$SDD_EVIDENCE_DIR/<id>.log"
```

1. **실행** — 출력 전체를 파일로 남긴다.
2. **exit code** — 반드시 인쇄한다. "통과했다"는 문장은 증거가 아니다.
3. **tail** — 최대 50줄을 결과에 인라인한다.

증거 디렉토리는 git 비추적이므로 **경로만 인용하면 무근거 주장이다.**
`exit` 과 `tail` 이 본문에 함께 있어야 한다.

**판정 기준**: 셋 중 하나라도 없으면 그 검증은 없었던 것으로 센다. `lib/verify.py` 의
`assert_evidence` 가 같은 규칙을 코드로 강제한다 — `cmd`·`exit`·`path`·`tail` 중 하나라도
비면 렌더를 거부하고, 이 하네스에서 **렌더 실패는 곧 판정 실패**다.

---

## 2. baseline-attribution 3집합

| 집합 | 정의 |
|---|---|
| `resolved` | 베이스라인에서 실패했고 지금 통과하는 것 |
| `persisting` | 베이스라인에서도 실패했고 지금도 실패하는 것 (**워커 책임이 아니다. 숨기지도 않는다**) |
| `regressions` | 베이스라인에서 통과했는데 지금 실패하는 것 (**즉시 중단 사유**) |

`regressions` 가 비어 있지 않은데 `status: "done"` 이면 통합 게이트가 되돌린다.

이 3집합은 워커 회신에서 `.sdd/run/<run_id>/results/<TID>.json` 으로, 다시
`/sdd:verify` 의 **Baseline-attribution 섹션**으로 흘러간다(`verify.baseline_from_tasks`).
그 섹션은 **자기 신고임을 라벨로 밝힌다** — git 으로 관측한 값이 아니다. 회귀 주장을
근거로 삼을 때 그 사실을 함께 말해라.

---

## 3. `TASK_RESULT` 가 보증하는 것 — 그리고 보증하지 않는 것

스키마 정본은 `lib/prompts.py` 의 `TASK_RESULT` 다(여기에 복사하지 않는다 — 갈라진다).
**CLI 가 스키마를 강제해 주지 않는다**: `--json-schema` 를 넘겨도 봉투에 `structured_output`
은 오지 않고 구조화 결과는 `result` 문자열 안 ```` ```json ```` 펜스로 온다(F-23).
실제 방어선은 러너가 파싱 후 검증하는 것이고, 파싱 실패 = 태스크 실패다.

| 필드 | 판정할 때 무엇을 보나 |
|---|---|
| `red_evidence` | 태스크가 `tdd: true` 면 **required**. 실제 assertion 실패 출력이어야 한다 |
| `tests_run` | **최소 1건**. 비면 실행 경로 AC 의 `required_verification` 이 채워지지 않아 거부된다 |
| `files_written` | **표시용이다. 게이트 근거가 아니다**(D-31) — 판정은 git 관측 write-set 이 한다. 둘이 다르면 finding 으로 남는다 |
| `gaps` | 빈 배열은 "검증 못 한 것이 없다"는 **강한 주장**이다. 비어 있으면 그 자체를 의심해라 |
| `status: "blocked"` | `blockers[]` 가 비어 있으면 안 된다 |

---

## 4. blockers — 워커가 막혔다고 보내온 것

막힌 워커는 우회하지 않고 **파라미터 하나를 지목해서** 반환한다. 받은 쪽이 할 일은
그 파라미터를 고칠지 정하는 것이다.

| 필드 | 의미 |
|---|---|
| `parameter` | 무엇이 바뀌어야 하는가 (`"writes"`, `"dependency"`, `"AC-0N.verify"`, `"budget.edits_per_file"`) |
| `expected` | 어떤 값이어야 하는가 |
| `rationale` | 왜 그렇게 판단했는가 — **관측 사실**이어야 한다 |

`parameter: "writes"` 는 plan.md Part 3 의 `writes:` 를 고쳐야 한다는 뜻이고,
그것은 **게이트 B 재승인 대상**이다. 조용히 리스를 넓히는 경로는 없다.

---

## 5. 완료 판정 체크리스트

- [ ] 베이스라인을 먼저 캡처했는가?
- [ ] `tdd: true` 인데 `red_evidence` 가 비어 있지 않은가?
- [ ] 모든 검증에 `exit=` 과 tail 50줄이 붙어 있는가?
- [ ] `regressions` 가 비어 있는가? 아니면 `status` 가 `done` 이 아닌가?
- [ ] 쓴 파일이 전부 `writes` glob 안인가? (관측은 `git status --porcelain -uall`)
- [ ] `gaps` 가 정직하게 채워졌는가?
