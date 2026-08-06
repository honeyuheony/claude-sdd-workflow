---
description: AC·배치·저지 3레이어 독립 검증.
argument-hint: "[--fresh] [--only-ac AC-01,AC-03] [--feature NNN-slug]"
---

# /sdd:verify — 3레이어 검증

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `--fresh` | 스냅샷 재사용을 끄고 전부 새로 실행한다. **최종 패스는 항상 이것으로 한다** |
| `--only-ac AC-01,AC-03` | 지정한 AC 만 실행한다. 부분 실행이므로 게이트 근거로 쓰지 않는다 |
| `--feature NNN-slug` | 대상 feature |
| `--dims a,b,c` | 저지 차원. 기본 `correctness,completeness,regression-risk` |
| `--no-judges` | 저지 팬아웃 생략. **판정은 INCONCLUSIVE 로 접힌다** — 통과가 아니다 |

## 1. 실행

```bash
.claude/hooks/sdd/sdd verify --feature NNN-slug --fresh --detach
.claude/hooks/sdd/sdd watch --run <run_id> --timeout 90
```

watch exit: `0` 진행 중(다시 호출) / `10` 완료 / `20` 실패. 완료 신호 없이 pid 가 사라지면 실패다.

## 2. 3레이어

| 레이어 | 내용 |
|---|---|
| 1. 결정적 배치 | `config.verify.batch` 항목을 병렬 서브프로세스로. `test_lease:true` 항목만 docker 리스 뒤로 직렬화. `config.verify.coverage.enabled` 면 커버리지 명령도 같은 페이즈에서 돈다 |
| 2. AC 러너 | 각 AC 의 `verify:` 실행 → `expect_exit` 비교. **매칭 0건·assertion 0건은 `INCONCLUSIVE`**, 절대 PASS 아님 |
| 3. 저지 패널 | 차원별 1인, 컨텍스트 격리(구현자 서술 미전달, diff + 파일 경로 + 루브릭만) |

집계는 순수 python 이다(전순서):
`null judge → INCONCLUSIVE` → `zero score → FAIL` → `must-pass AC 실패 → FAIL` →
`critical finding → FAIL` → 나머지 **조화평균 vs 임계**. LLM 산술은 없다.

## 3. 출력 — 5섹션 verdict 를 그대로 보여준다

읽는 키: `ok`, `verdict{verdict,reason,step,score,threshold,dimensions,blocking_findings,
optional_findings,critical_findings,must_pass_failures,must_pass_unresolved,conflicts}`,
`rendered`, `report_path`, `batch`, `acs`, `coverage`, `tree_key`, `degradations[]`.

`rendered` 는 **Claim / Evidence / Baseline-attribution / Gaps / Residual-risk** 5섹션이다.
Evidence 는 명령 원문 + exit + 로그 경로 + tail verbatim 이다. **요약으로 바꿔 옮기지 않는다.**

- `render_error` 가 있으면 증거 스키마 위반이다(`cmd`/`exit`/`path`/`tail` 중 하나라도 없거나
  Evidence 0건). 렌더 실패 = 판정 실패다. 그대로 보여주고 통과로 접지 않는다.
- `degradations[]` 에 `judges-skipped` / `judges-unavailable`(claude 실행파일 없음) 이 있으면
  판정은 INCONCLUSIVE 다. 이 사실을 판정보다 먼저 말한다.

보고서 원본은 `specs/NNN-slug/verify/<run_id>.json` 이다.

## 4. 게이트

```
PASS          → /sdd:close 가능
FAIL          → 지적을 고치고 다시 verify. blocking_findings 부터
INCONCLUSIVE  → 통과가 아니다. 판정하지 못한 차원·AC 를 해소한 뒤 다시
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
| verify 가 FAIL 이고 `blocking_findings` 의 원인이 불명확할 때 | `/code-review` 로 2차 의견 |
| PR 을 올린 다음 | `/review <PR>` (열린 PR 대상) |

```
/code-review
```

- 저지 패널(레이어 3)을 **대체하지 않는다.** 저지는 기계 집계에 들어가는 점수이고,
  `/code-review` 는 사람이 읽는 지적이다. 둘 다 통과해야 한다는 뜻이 아니라, 둘의 용도가 다르다.
- 리뷰 지적을 반영할 때는 `sdd:engineering-discipline` 의 **리뷰 피드백 재정렬** 절을 따른다.
  코멘트별 patch 를 바로 붙이지 않는다 — Pre-Edit Checklist 5문항을 먼저 답한다.
- 리뷰 결과를 판정으로 옮겨 적지 않는다. 판정은 `sdd verify` 의 `verdict` 뿐이다.

## 7. 실패 귀속

최종 패스가 실패하면 러너가 bisect 로 태스크에 귀속한다(D-32).
귀속되면 그 태스크는 requeue 되고, 귀속에 실패하면 `candidates[]` 가 residue 에 남는다.
후보를 손으로 확인해야 하며, 이때도 `git revert` 로 되돌린다. `reset --hard` 는 쓰지 않는다.

## 하지 않는 것

- 자기가 만든 증거로 자기를 통과시키지 않는다. 최종 패스는 `--fresh` 다.
- `--only-ac` 결과를 전체 판정으로 보고하지 않는다.
- INCONCLUSIVE 를 "사실상 통과" 로 옮기지 않는다.
