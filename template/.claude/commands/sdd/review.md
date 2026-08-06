---
description: plan.md Part N 을 사람에게 제출해 승인받는다.
argument-hint: "<part-number> [--approve] [--annotate]"
---

# /sdd:review — Part N 리뷰 제출

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `<part-number>` | 1~4. 필수 |
| `--approve` | 렌더를 건너뛰고 곧바로 `ExitPlanMode` 를 호출한다. **승인을 뜻하지 않는다** — 승인은 사람이 다이얼로그에서 한다 |
| `--annotate` | 주석 백엔드(plannotator)로 제출한다. 백엔드가 없으면 강등을 명시하고 native 로 진행 |

## 이 커맨드가 쓰지 않는 것 — verdict (D-12)

**승인 레코드를 만들지 않는다.** `specs/*/review/part-N.json` 의 유일한 writer 는
PostToolUse `plan-record` 훅이다. 모델 도구로 그 경로를 쓰려는 시도는 write-guard 가 거부한다.
자기 승인을 발급할 방법은 구조적으로 없고, 그것이 이 설계의 요점이다.

사람이 ESC 로 거부하면 PostToolUse 가 아예 발화하지 않으므로 레코드도 생기지 않는다.

## 1. Part N 본문 추출

```bash
grep -n -E '^#{2,3}[[:space:]]*Part[[:space:]]*[0-9]' specs/NNN-slug/plan.md
sed -n '<시작줄>,<다음 파트 시작줄 - 1>p' specs/NNN-slug/plan.md
```

파서가 인정하는 헤딩은 `## Part N:` / `### Part N:` 두 형태이고, **코드펜스 안의 같은 문자열은
헤딩이 아니다**. 마지막 파트는 파일 끝까지다.

헤딩 줄을 **포함**한 본문이 승인 단위이고, 그 본문의 정규화 해시가 승인 레코드의
`content_sha256` 이 된다. 다이얼로그에 뜬 텍스트의 해시가 아니다.

본문이 없으면 여기서 중단한다. 없는 파트를 제출하지 않는다.

## 1-A. 기계 크리틱 패널 (FO-2) — 사람에게 보이기 전에

```bash
.claude/hooks/sdd/sdd critique --feature NNN-slug --part <N>
```

러너가 `sdd-critic` 을 차원마다 리스 없이(L0) `--json-schema CRITIC_RESULT` 로 띄운다.
`Task` 도구로 부르지 않는다 — 스키마 인자가 없어 반환 계약이 강제되지 않는다.
크리틱은 러너가 떼어낸 **Part N 본문 파일과 루브릭만** 본다. 작성자 서술을 넘길 인자가 없다.

- `panel.recommendation` 이 `revise` 면 `panel.suggestions[]` 의 `blocking` 지적을 먼저 반영한다.
- `applied` 는 **언제나 `false`** 다. 지적을 자동 반영하지 않는다. 렌더 화면에 실을 때는
  "기계가 낸 제안" 이라고 **출처를 밝혀** 사람 지적과 섞이지 않게 한다.
- `panel.nulls[]`(판정 없음)와 `panel.conflicts[]`(같은 차원 내 이견)는 그대로 보인다.
  평균으로 뭉개지 않는다.
- `claude` 가 없거나 크리틱이 전부 죽으면 exit 1 이다. **그 사실을 말하고** 사람 리뷰로 진행한다 —
  기계 크리틱 부재가 리뷰 생략의 사유가 되지는 않는다.

## 2. 렌더 — Artifact 우선, 터미널 폴백

`Artifact` 도구를 쓸 수 있으면 **자기완결 HTML** 한 장으로 렌더한다.

- 인라인 CSS 만. 외부 CDN·폰트·이미지·스크립트 요청 금지(전부 차단된다).
- 담는 것: Part 제목 / 본문 전체 / 이 파트의 AC 표 또는 태스크 표 / 현재 파트 상태표
  (`sdd status` 의 `parts_table`) / 이전 라운드 지적과 반영 여부.
- 표와 코드블록은 각자 가로 스크롤 컨테이너 안에 둔다. 라이트·다크 모두 읽히게 한다.

`Artifact` 도구가 없으면 **터미널에 그대로 출력한다.** 이때도 위 항목은 전부 보여준다.
렌더 실패가 리뷰 생략의 사유가 되지는 않는다.

## 3. 백엔드 확인

```bash
.claude/hooks/sdd/sdd doctor        # checks[] 에서 id="plannotator" 항목만 본다
```

- **plannotator 가 설치돼 있으면** `ExitPlanMode` 의 승인 요청을 그 플러그인 훅이 가로챈다.
  그 경로를 방해하지 않는다 — 자체 승인 질의를 만들지 말고, Artifact 를 띄운 뒤 곧바로
  `ExitPlanMode` 를 호출해 플러그인 UI 가 뜨게 둔다.
- **native 이면** 터미널/Artifact 렌더가 유일한 리뷰 화면이다. 이 경우 승인은
  하네스가 기계적으로 보증하지 않으며, 그 고지가 PR 본문과 `sdd doctor` 에 남는다.
- `permission_mode` 가 `bypassPermissions` 인 세션에서 plannotator 백엔드로 제출하면
  `plan-gate` 가 **거부**한다. 프롬프트가 뜨지 않는 모드에서는 리뷰 자체가 발생하지 않기 때문이다.
  대화형 세션에서 다시 실행한다.

## 4. 제출 티켓 확인 (D-15)

사이클 제출은 1회용 티켓 `.sdd/run/sessions/<session_id>/expect-part-<N>.json` 을 소비한다.
티켓은 **러너만 만든다.** ExitPlanMode 를 호출하기 직전에 발급한다:

```bash
.claude/hooks/sdd/sdd review --feature NNN-slug --part <N>
```

- 티켓이 있으면 `plan-gate` 가 통과시키고, 승인 후 `plan-record` 가 그것을 **원자적으로 소비**하며
  레코드를 쓴다. 발급은 승인이 아니다 — 사람이 ESC 로 거부하면 PostToolUse 가 발화하지 않아
  레코드는 생기지 않는다.
- 한 세션에 통과권은 하나뿐이다. `--part 2` 를 발급하면 남아 있던 다른 파트 티켓은 지워진다.
- 티켓이 없으면 게이트는 "4파트 전부 approved" 경로로만 통과한다. 즉 **사이클 중간 제출은
  기록되지 않는다.** 이 경우 사용자에게 그 사실을 그대로 말한다. 티켓을 흉내 내려 하지 않는다 —
  `.sdd/**` 는 모델이 쓸 수 없고, 위조는 애초에 불가능하다.

## 5. ExitPlanMode 호출

계획 본문으로 **Part N 본문 그대로**를 넘긴다. 요약본을 넘기지 않는다.
사람이 편집해 승인하면 `## Approved Plan (edited by user):` 마커가 남고, 훅이 그것을 기록한다.

## 6. 결과 확인

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
```

`parts` / `parts_table` 로 이 파트의 상태를 확인해 사용자에게 보고한다.

| 상태 | 다음 조치 |
|---|---|
| `approved` | 다음 사이클로 |
| `changes-requested` | `sdd:review-cycle` 의 Pre-Edit Checklist 5문항을 거쳐 수정 후 재제출 |
| `stale-approved` | 승인 이후 본문이 바뀌었다. 재승인 대상 |
| `pending` / `missing` | 레코드가 생기지 않았다. §4 의 티켓·활성 feature 조건을 확인한다 |

## 하지 않는 것

- `specs/*/review/*.json` 을 쓰지 않는다. 읽기만 한다.
- 승인을 "묵시적으로" 인정하지 않는다. 레코드가 없으면 승인이 아니다.
- 리뷰를 기다리는 동안 다음 Part 를 작성하지 않는다.
