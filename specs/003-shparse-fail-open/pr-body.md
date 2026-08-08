> ⚠️ 러너의 `@DEBT` 스캔이 잡는 항목은 **전부 스캐너가 자기 자신을 잡은 것이다.**
> `git grep @DEBT` 가 마커의 구현·문서·이전 PR 본문까지 매칭한 결과이고 실제 미해결
> 부채는 0건이다. PR 본문을 커밋할 때마다 다음 PR 의 잡음이 늘어나는 되먹임이라
> `_debt_scan` 의 자기 참조 제외가 별도 개선 대상이다.

## 요약
feature: `003-shparse-fail-open` — shparse 의 fail-open 4건을 닫는다

## 판정
PASS — 저지 패널 없이 **AC 6건**과 배치로만 판정했다 (must-pass 전부 통과)
증거: `specs/003-shparse-fail-open/verify/r20260808-225124-225363.json`

> AC 가 5건이 아니라 6건인 것은 이 브랜치의 `83a59e0` 때문이다. 그전까지 `cmd_verify` 는
> 배치 레이어를 판정에 넣지 않았고, 지금은 `BATCH:batch-00` 이 must-pass 레코드로 들어온다.

## 스킵된 태스크 (D-16)
- 없음

## adopted 태스크 (D-17)
- 없음

## 미검증 AC
- 없음

## 승인 고지 (D-12)
계획 승인은 `native` 백엔드의 ExitPlanMode 레코드로 기록되었다 (`specs/003-shparse-fail-open/review/part-N.json`).
plannotator 주석 리뷰는 **돌리지 않았다** — 이 세션에 커맨드가 노출되지 않았다.
하네스는 주석 리뷰가 있었다고 보증하지 않는다.

## @DEBT
러너 스캔 결과. 위 경고 참조 — 전부 자기 참조이고 실제 부채 0건이다.

---

## 무엇을 닫았나

`shparse` 는 bash 를 흉내 내는데, 흉내가 틀리는 지점마다 **명령이 가드의 시야에서
사라지거나 다른 도구로 보였다.** 넷 다 fail-open 이고, 이 모듈이 선언한 계약(D-24 —
"토큰화 실패는 DENY")과 정반대 방향이다.

계획 전에 **명령을 하나도 실행하지 않고** 분류만 시켜 넷을 재현했고, 완료 후 같은
프로브로 다시 쟀다:

| 입력 | 이전 | 이후 |
|---|---|---|
| `env -u FOO git push origin main` | `tool='FOO'` | `tool='git'`, subcmd=`push` |
| `env -C /tmp git push origin main` | `tool='tmp'` | `tool='git'`, subcmd=`push` |
| 인용 안 `<<"E"` + 뒤 명령 | segs **1개** (명령 소멸) | segs 2개 — 명령 보존 |
| `> $'\x2eclaude/settings.local.json'` | 리터럴로 통과 | **DENY** |
| `# 주석 \` + `rm -rf ~` | segs 1개 (명령 소멸) | segs 2개 — `tool='rm'` |
| `> $".claude/settings.local.json"` | 리터럴로 통과 | **DENY** (아래 참조) |

정상 경로는 그대로 통과한다 — 줄 연속, `git commit -F - <<'EOF'`, 주석 있는 명령,
파이프라인. `strip_continuations`·`strip_quoted_heredocs` 는 원래 **실측 마찰을 없애려고**
만든 함수라, 이번 수정이 그 마찰을 되살렸으면 실패였다.

## backstop — 개별 수정보다 중요한 것

개별 버그를 다 고쳐도 bash 흉내는 끝나지 않는다. 끝낼 수 없다면 **틀리는 방향이라도
안전해야** 한다. `UnmodelledSyntax(TokenizeError)` 서브클래스를 만들어 흉내 낼 수 없는
구문을 거부한다 — 기존 `except TokenizeError → _deny` 두 곳이 **수정 없이** 잡으므로
배선 변경이 0이다.

정직하게 적어 둔다: backstop 은 **자기가 모른다는 것을 아는** 구문만 막는다.
"모르는 줄도 모르는" 구문은 여전히 통과한다.

## 시큐리티 리뷰 (close 절차 §1-A) — 이 브랜치의 새 코드에서 1건 나왔다

돌렸다. 지적 **1건**, **고친 뒤 `/sdd:verify` 부터 다시 돌렸다**.

지적 대상은 **방금 이 feature 가 만든 코드**였다. `$'…'` 를 막고 `$"…"`(로케일 인용)를
두어 같은 모양의 우회가 남아 있었다:

```
echo hi > $".claude/settings.local.json"
  → redirects=[('>', '$.claude/settings.local.json')]   ← 앞의 `$` 때문에 무매치
```

셸은 보호 경로에 쓰고 가드는 다른 경로를 본다. 번역 결과는 메시지 카탈로그에 달려 있어
파서가 원리적으로 알 수 없으므로 `$'…'` 와 같은 이유로 거부한다 (`f8656e9`).

**이것이 Part 4 의 "다섯 번째 구멍" 위험이 계획 안에서 현실이 된 첫 사례다.** 그리고
backstop 을 T001 로 먼저 놓은 덕에 수정이 분기 하나 추가로 끝났다.

범위 고지: 서브에이전트 팬아웃 없이 수행했고 파서·가드 경계만 표적 검토했다. 전수 검토가 아니다.

## 알려진 결함 (이 PR 밖)

- `test_pid_reuse_does_not_kill_an_unrelated_process` 가 **플레이키**다. 전체 스위트에서
  1회 실패, 단독 2회·전체 재실행 통과. 검증 경로의 플레이키는 빌드를 무작위로 떨어뜨린다.
- `_debt_scan` 자기 참조 (위 경고).
- `hook-events-skipped` 강등이 누적된다 (002 때 5건 → 003 때 10건).

## 테스트

`bash tests/run-all.sh` → 17 + 657 passed, exit 0 (이 브랜치 시작 시점 573)
