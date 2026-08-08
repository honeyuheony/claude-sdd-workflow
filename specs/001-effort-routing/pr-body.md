> ⚠️ `@DEBT` 8건이 아래에 게재되어 있다. **전부 스캐너가 자기 자신을 잡은 것이다** —
> `git grep @DEBT` 가 마커의 *구현과 문서*를 매칭한 결과이고, 실제 미해결 부채는 0건이다.
> `_debt_scan` 이 자기 참조를 걸러내지 못하는 것 자체가 별도의 개선 대상이다.

## 요약
feature: `001-effort-routing` — 

## 판정
PASS — 저지 패널 없이 AC 5건과 배치로만 판정했다 (must-pass 전부 통과)
증거: `specs/001-effort-routing/verify/r20260808-145246-1be0d3.json`

## 스킵된 태스크 (D-16)
- 없음

## adopted 태스크 (D-17)
- 없음

## 미검증 AC
- 없음

## 승인 고지 (D-12)
계획 승인은 `auto` 백엔드의 ExitPlanMode 레코드로 기록되었다 (`specs/001-effort-routing/review/part-N.json`).

## @DEBT
- `README.md:199` | `/moai mx`, `/moai clean`, `/moai codemaps` | `rg`(또는 `git grep`) | `@DEBT` 만 살아남아 PR 본문에 게재된다 |
- `docs/architecture.md:168` native 승인 고지(D-12), `@DEBT` 스캔 결과. **머지하지 않는다. main 에 push 하지 않는다.**
- `template/.claude/commands/sdd/close.md:79` | `@DEBT` | `git grep @DEBT` 결과 |
- `template/.claude/commands/sdd/close.md:81` `@DEBT` 항목이 있으면 PR 설명 맨 앞에도 **경고 1줄**을 추가한다.
- `template/.claude/commands/sdd/close.md:118` `snapshot` 경로 / PR URL 또는 수동 안내 / 스킵·adopted·미검증 AC 개수 / `@DEBT` 건수 /
- `template/.claude/hooks/sdd/lib/runner.py:783` res = gitq.run(["grep", "-n", "-I", "--", "@DEBT"], ctx.root)
- `template/.claude/hooks/sdd/lib/runner.py:853` "", "## @DEBT"]
- `template/.claude/skills/sdd/engineering-discipline/SKILL.md:193` - 시큐리티 지적은 `@DEBT` 로 미루지 않는다. 미루려면 사용자 승인이 필요하고, PR 본문에 남는다.

---

## 시큐리티 리뷰 (close 절차 §1-A)

돌렸다. 지적 **1건**이 나왔고 **고친 뒤 `/sdd:verify` 부터 다시 돌렸다** (미룬 것이 아니다).

| 항목 | 내용 |
|---|---|
| 지적 | 무장 중 `sdd config set verify.final <임의 셸>` 로 강제 구간 탈출 가능 (Medium) |
| 경로 | `bash_guard` 는 쓰기로 보지 않고, `write_guard` 는 러너 프로세스의 쓰기를 못 본다. 값은 부모가 `shell=True` 로 리스 없이 실행한다 |
| 수정 | `runner._assert_not_armed_for_exec_key()` — 무장 중 실행형 키 변경 거부, 무장 여부 불명이면 거부(fail-closed) |
| 커밋 | `7fd6bef` |
| 회귀 테스트 | 4건. RED 확인함 — 수정 전에는 무장 중에도 `verify.final → 'echo pwned'` 가 성공했다 |

범위 고지: 이 리뷰는 서브에이전트 팬아웃 없이 수행했고, 실행·권한 경계(`shell=True` 호출부 전수,
`sdd config` 검증 경로, 가드 우회 가능성)만 표적 검토했다. **전수 검토가 아니다.**

## 이 브랜치가 함께 고친 하네스 결함

feature 001 외에 실주행에서 드러난 결함 3건을 같은 브랜치에서 고쳤다.

| 결함 | 수정 |
|---|---|
| build 성공 경로가 phase 를 올리지 않아 어떤 feature 도 `closed` 에 도달할 수 없었다 | `7d5e6df` — `Scheduler.boot()` 에서 승격 |
| typed residue 에 소비 경로가 없어 해소된 잔여물이 영구히 미소비로 남았다 | `9be6f50` — `sdd residue --consume` |
| 무장 중 실행형 config 키 변경으로 강제 구간 탈출 가능 | `7fd6bef` — 위 참조 |

테스트: `bash tests/run-all.sh` → 17 + 588 passed, exit 0
