---
description: AC·배치 2레이어 독립 검증.
argument-hint: "[--fresh] [--only-ac AC-01,AC-03] [--feature NNN-slug]"
---

# /sdd:verify — 2레이어 독립 검증

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `--fresh` | **지금은 관측 가능한 효과가 없다.** 재사용할 스냅샷 캐시가 없어 모든 실행이 이미 새 실행이다 — 리포트의 `fresh` 키에 의도만 남는다 |
| `--only-ac AC-01,AC-03` | 지정한 AC 만 실행한다. 부분 실행이므로 게이트 근거로 쓰지 않는다 |
| `--feature NNN-slug` | 대상 feature |

## 1. 실행

```bash
.claude/hooks/sdd/sdd verify --feature NNN-slug --detach
.claude/hooks/sdd/sdd watch --run <run_id> --timeout 90
```

watch exit: `0` 진행 중(다시 호출) / `10` 완료 / `20` 실패. 완료 신호 없이 pid 가 사라지면 실패다.

## 2. 레이어

| 레이어 | 내용 |
|---|---|
| 1. 결정적 배치 | `config.verify.batch` 항목을 병렬 서브프로세스로. `test_lease:true` 항목만 docker 리스 뒤로 직렬화. `config.verify.coverage.enabled` 면 커버리지 명령도 같은 페이즈에서 돈다 |
| 2. AC 러너 | 각 AC 의 `verify:` 실행 → `expect_exit` 비교. **매칭 0건·assertion 0건은 `INCONCLUSIVE`**, 절대 PASS 아님 |
| ~~3. 저지 패널~~ | **없다.** 판정은 AC 와 배치로만 이뤄지고 그 사실이 `verdict.judge_layer: "absent"` 와 `judge-layer-absent` 강등에 남는다 |

집계는 순수 python 이다(전순서):
`must-pass AC 실패 → FAIL` → `must-pass AC 무결론/미검증 → INCONCLUSIVE` → 나머지 **PASS**.
AC 가 0 건이면 PASS 가 아니라 INCONCLUSIVE 다 — `0 == 0` 은 공허한 비교다. LLM 산술은 없다.

## 3. 출력 — 5섹션 verdict 를 그대로 보여준다

읽는 키: `ok`, `verdict{verdict,reason,step,judge_layer,acs,must_pass_failures,
must_pass_unresolved}`, `rendered`, `report_path`, `batch`, `acs`, `coverage`, `degradations[]`.

`rendered` 는 **Claim / Evidence / Baseline-attribution / Gaps / Residual-risk** 5섹션이다.

- **Baseline-attribution 은 출처를 먼저 말한다.** 값은 구현 자식의 `TASK_RESULT.baseline_delta`
  에서 오고(`result_ref` 를 따라간다) 그래서 **자기 신고이지 git 관측이 아니다** — 렌더가 그
  사실을 숫자 앞에 붙인다. 참조할 빌드 회신이 없으면 `Resolved (0)` 을 내지 않고 "측정하지
  않았다" 를 명시한다. `(0)` 은 "셌는데 0" 이라는 뜻이므로 세지 않았을 때 쓰면 거짓이다.
- **Residual-risk 는 강등·미해결 AC·미측정 커버리지**를 싣는다. 비어 있으면 그것이 참이다.
Evidence 는 명령 원문 + exit + 로그 경로 + tail verbatim 이다. **요약으로 바꿔 옮기지 않는다.**

- `render_error` 가 있으면 증거 스키마 위반이다(`cmd`/`exit`/`path`/`tail` 중 하나라도 없거나
  Evidence 0건). 렌더 실패 = 판정 실패다. 그대로 보여주고 통과로 접지 않는다.
- `degradations[]` 의 `judge-layer-absent` 는 **항상 있다** — 루브릭 기반 품질 점수가 판정에 없다는 뜻이다. 그 밖에
  판정은 INCONCLUSIVE 다. 이 사실을 판정보다 먼저 말한다.

보고서 원본은 `specs/NNN-slug/verify/<run_id>.json` 이다.

## 4. 게이트

```
PASS          → /sdd:close 가능
FAIL          → must_pass_failures 의 AC 부터 고치고 다시 verify
INCONCLUSIVE  → 통과가 아니다. must_pass_unresolved 의 AC 를 해소한 뒤 다시
BYPASSED      → close 가 거부한다
```

`must_pass_unresolved` 는 스킵된 태스크(D-16)의 AC 강등에서 자주 나온다. Gaps 에 그대로 남는다.

## 5. 커버리지 게이트 (`config.verify.coverage`)

**기본은 `enabled: false`** 다. 커버리지 도구가 없는 프로젝트에서 조용히 실패하지 않기 위해서다.
켜면 배치 레이어가 `cmd` 를 돌리고 `regex`(기본은 pytest-cov 의 `TOTAL … NN%`)로 퍼센트를 뽑아
`min` 과 비교한다. 결과는 `id: "COVERAGE"` 인 **must-pass AC** 로 집계에 들어간다.

| 관측 | 판정 |
|---|---|
| 퍼센트 ≥ `min` | PASS |
| 퍼센트 < `min` | **FAIL** (must-pass 실패 — 판정 전체가 FAIL) |
| exit ≠ 0 | FAIL |
| 타임아웃·리스 실패·스폰 실패 | **INCONCLUSIVE** — 측정하지 못한 것은 승인이 아니다 |
| exit 0 인데 퍼센트를 못 읽음 | **INCONCLUSIVE**. 0% 로 접지 않는다 |

`coverage.status` 가 INCONCLUSIVE 면 `degradations[]` 에 사유가 남는다. 그 사유를 먼저 말한다.
"커버리지 못 쟀지만 통과" 는 존재하지 않는 결론이다.

## 6. 네이티브 코드 리뷰 — Phase 완료 시

하네스는 **자체 SAST 룰셋을 만들지 않는다.** 코드 품질 리뷰는 네이티브 `/code-review` 가 한다.

| 언제 | 무엇 |
|---|---|
| Phase(빌드 웨이브) 완료 직후, `/sdd:verify` 를 돌리기 **전** | `/code-review` — 작업 diff 전체 |
| verify 가 FAIL 이고 `must_pass_failures` 의 AC 가 왜 깨졌는지 불명확할 때 | `/code-review` 로 2차 의견 |
| PR 을 올린 다음 | `/review <PR>` (열린 PR 대상) |

```
/code-review
```

- 저지 패널은 이 하네스에 없다. `/code-review` 는 사람이 읽는 지적이지 판정이 아니다 —
  `sdd verify` 의 `verdict` 와 용도가 다르다.
- 리뷰 지적을 반영할 때는 `sdd:engineering-discipline` 의 **리뷰 피드백 재정렬** 절을 따른다.
  코멘트별 patch 를 바로 붙이지 않는다 — Pre-Edit Checklist 5문항을 먼저 답한다.
- 리뷰 결과를 판정으로 옮겨 적지 않는다. 판정은 `sdd verify` 의 `verdict` 뿐이다.

## 7. 실패 귀속

최종 패스가 실패하면 러너가 bisect 로 태스크에 귀속한다(D-32).
귀속되면 그 태스크는 requeue 되고, 귀속에 실패하면 `candidates[]` 가 residue 에 남는다.
후보를 손으로 확인해야 하며, 이때도 `git revert` 로 되돌린다. `reset --hard` 는 쓰지 않는다.

## 하지 않는 것

- 자기가 만든 증거로 자기를 통과시키지 않는다. 최종 독립 패스는 러너(`schedule.final_verify`)가 매번 실제로 돌린다.
- `--only-ac` 결과를 전체 판정으로 보고하지 않는다.
- INCONCLUSIVE 를 "사실상 통과" 로 옮기지 않는다.
