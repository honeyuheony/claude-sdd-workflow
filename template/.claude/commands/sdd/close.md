---
description: 검증 통과분을 브랜치 push 하고 PR 을 연다.
argument-hint: "[--feature NNN-slug]"
---

# /sdd:close — 문서 정리 → 스냅샷 → push → PR

**머지하지 않는다. 기본 브랜치를 건드리지 않는다.** 하네스의 끝은 PR 생성이다.
`gh pr merge` 는 안전 바닥이 무조건 거부한다(등급 무관).

## 1. 게이트 확인

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
```

`verify.last_run.verdict.verdict == "PASS"` 여야 한다.
`INCONCLUSIVE`·`BYPASSED`·판정 없음은 통과가 아니다. 아니면 여기서 멈추고 `/sdd:verify` 로 보낸다.

## 1-A. 시큐리티 리뷰 — close 직전 1회

게이트가 열린 것을 확인한 **뒤**, 러너를 부르기 **전**에 네이티브 시큐리티 리뷰를 한 번 돌린다.
하네스는 자체 SAST 룰셋을 만들지 않는다(자체 룰셋은 유지비만 크고 아무것도 못 잡는다).

```
/security-review
```

- 대상은 이번 브랜치의 변경분이다. push 전에 돌린다 — PR 을 열고 나서가 아니다.
- 지적이 나오면 **close 하지 않는다.** 고치고 `/sdd:verify` 부터 다시 한다.
  코멘트별 patch 를 바로 붙이지 않는다: `sdd:engineering-discipline` 의 리뷰 피드백 재정렬 절
  (Pre-Edit Checklist 5문항)을 먼저 거친다.
- 지적이 없으면 그 사실을 §6 보고에 한 줄로 남긴다. **돌리지 않았으면 "없음" 이라고 쓰지 않는다** —
  돌리지 않은 것과 지적이 없는 것은 다른 사실이다.
- `/security-review` 를 쓸 수 없는 환경이면(커맨드 부재) 그것을 강등으로 명시하고 진행한다.
  `sdd doctor` 의 `native-review` 검사가 정보성으로 같은 사실을 보고한다.

## 2. 러너 호출 — 문서 드래프트(병렬) → 단일 어플라이어까지 한 번에

```bash
.claude/hooks/sdd/sdd close --feature NNN-slug --drafts
.claude/hooks/sdd/sdd close --feature NNN-slug --drafts=changelog,session-log   # 종류를 고를 때
.claude/hooks/sdd/sdd close --feature NNN-slug                                  # 드래프트 없이
```

**`Task` 로 부르지 않는다.** `Task` 에는 `--json-schema` 인자가 없어 `DRAFT_RESULT` 계약이
강제되지 않는다. 러너가 `sdd-drafter` 자식을 종류마다 리스 없이(L0) 띄우므로 드래프터는
**쓰기 자체가 불가능**하고, 파일에 닿는 것은 러너 안의 **어플라이어 하나**다.
동시 상한은 `concurrency.l0_max`. 드래프트는 게이트가 `PASS` 일 때만 돈다.

| 종류 | 대상 | 어플라이어 |
|---|---|---|
| changelog | `CHANGELOG.md` | 기존 파일 뒤에 덧붙인다 |
| docs-delta | `specs/NNN-slug/docs-delta.md` | 덧붙인다 |
| session-log | `specs/NNN-slug/session-log.md` | 덧붙인다 |
| memory | `specs/_memory/NNN-slug.md` | **쓰지 않는다** — 등재는 사용자 승인 후 |
| checkboxes | `specs/NNN-slug/plan.md` | **쓰지 않는다** — 본문 치환은 사람이 |

읽는 키: `ok`, `gate`, `verdict`, `skipped[]`, `adopted[]`, `unverified_acs[]`,
`pr_body`, `snapshot`, `branch`, `drafts{written[],skipped[],pending[],budget}`, `degradations[]`.

- `drafts.written[]` — 어플라이어가 실제로 쓴 파일. `mode` 가 `append` 면 기존 내용은 그대로다.
- `drafts.pending[]` — 사람 결정이 필요해 쓰지 않은 초안(`memory`/`checkboxes`).
  본문이 그대로 들어 있으니 사용자에게 보이고 승인받은 뒤 **메인 세션이 직접** 반영한다.
- `drafts.skipped[]` — 죽은 드래프터, 빈 본문, 금지 경로, **같은 대상을 두 드래프터가 주장한 경우**.
  마지막 경우는 양쪽 다 쓰지 않는다(부분 적용 금지). 사유를 그대로 보고한다.
- 기존 문서를 덮어쓰는 경로는 없다. 어플라이어는 만들거나 덧붙이기만 한다.
- `ok:false` 면 `state-snapshot.json` 을 쓰지 않고 끝난다. `gate` 사유를 그대로 보여준다.
- `ok:true` 면 `specs/NNN-slug/state-snapshot.json` 이 기록되고 phase 가 `closed` 로 간다.
  `phase 가 … 라 closed 로 전이하지 않았다` 강등이 나오면 그대로 보고한다(빌드가 phase 를
  옮기지 않는 현재 배선에서 흔히 나온다). 판정 게이트와는 무관하다.

## 3. PR 본문 — 러너가 만든 `pr_body` 를 그대로 쓴다

필수 절이 이미 들어 있다. **한 절도 지우지 않는다.**

| 절 | 근거 |
|---|---|
| 판정 + 증거 경로 | verify 레코드 |
| 스킵된 태스크 | D-16 — 사유와 함께 |
| adopted 태스크 | D-17 — 증거 명령과 함께 |
| 미검증 AC | `UNVERIFIED` 강등 목록 |
| 승인 고지 | D-12 — native 백엔드면 "하네스가 기계적으로 보증하지 않음" 이 그대로 남는다 |
| `@DEBT` | `git grep @DEBT` 결과 |

`@DEBT` 항목이 있으면 PR 설명 맨 앞에도 **경고 1줄**을 추가한다.

```bash
# 본문 파일로 저장 (.sdd/** 는 쓸 수 없으므로 specs 아래에 둔다)
# pr_body 값을 그대로 specs/NNN-slug/pr-body.md 에 Write 한다
```

## 4. 커밋 · push

```bash
git add -A && git commit -m "<제목>" -m "Task: T003
AC: AC-01,AC-03"
git push -u origin <branch>
```

- 커밋 트레일러는 `Task:` / `AC:` 두 줄이다. `@TAG` 체인은 쓰지 않는다.
- `<branch>` 는 러너가 돌려준 `branch` 값이다. 기본 브랜치로의 push·commit·merge 는 훅이 거부한다.
- force push 는 어떤 형태로도 거부된다(`-f`, `--force-with-lease`, `+refspec`).

## 5. PR 생성 — `gh` 가 없으면 우아하게 강등

```bash
command -v gh
gh pr create --base <config.project.pr_base> --head <branch> \
  --title "<제목>" --body-file specs/NNN-slug/pr-body.md
```

`gh` 가 없으면 **push 까지만 하고 멈춘다.** 그리고 다음을 출력한다:

1. push 된 브랜치 이름과 `git remote get-url origin`
2. PR 본문 파일 경로 (`specs/NNN-slug/pr-body.md`) — 그대로 복사해 붙이면 된다
3. 수동 절차 안내: 원격 호스트에서 `<branch>` → `<pr_base>` PR 을 열고 위 본문을 붙인다

이것은 실패가 아니라 강등이다. 강등이라고 명시하고, PR 이 열린 척하지 않는다.

## 6. 보고

`snapshot` 경로 / PR URL 또는 수동 안내 / 스킵·adopted·미검증 AC 개수 / `@DEBT` 건수 /
§1-A 시큐리티 리뷰 결과(돌렸는가 · 지적 건수)를 한 화면으로 정리한다.

## 하지 않는 것

- 머지하지 않는다. `gh pr merge`, `git merge` (기본 브랜치) 는 훅이 거부한다.
- PR 본문의 필수 절을 줄이거나 요약하지 않는다.
- verify 가 PASS 가 아닌데 push 하지 않는다.
- 시큐리티 리뷰를 건너뛰고 "지적 없음" 이라고 쓰지 않는다. 안 돌린 것은 안 돌린 것이다.
