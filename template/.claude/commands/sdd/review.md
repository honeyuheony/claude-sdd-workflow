---
description: plan.md Part N 을 사람에게 제출해 승인받는다.
argument-hint: "<part-number> [--approve] [--annotate]"
---

# /sdd:review — Part N 리뷰 제출

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `<part-number>` | 1~4. 필수 |
| `--approve` | 렌더를 건너뛰고 곧바로 제출한다. **승인을 뜻하지 않는다** — 승인은 사람이 한다 |
| `--annotate` | 제출 전에 `/plannotator-annotate` 로 주석 리뷰를 한 번 받는다 |

## 이 커맨드가 쓰지 않는 것 — verdict (D-12)

**승인 레코드를 만들지 않는다.** `specs/*/review/part-N.json` 의 유일한 writer 는
PostToolUse `plan-record` 훅이다. 모델 도구로 그 경로를 쓰려는 시도는 write-guard 가 거부한다.
자기 승인을 발급할 방법이 구조적으로 없고, 그것이 이 설계의 요점이다.

사람이 거부하면 PostToolUse 가 아예 발화하지 않으므로 레코드도 생기지 않는다.

---

## 1. Part N 본문 추출

```bash
grep -n -E '^#{2,3}[[:space:]]*Part[[:space:]]*[0-9]' specs/NNN-slug/plan.md
sed -n '<시작줄>,<다음 파트 시작줄 - 1>p' specs/NNN-slug/plan.md
```

파서가 인정하는 헤딩은 `## Part N:` / `### Part N:` 두 형태이고, **코드펜스 안의 같은 문자열은
헤딩이 아니다**. 마지막 파트는 파일 끝까지다.

헤딩 줄을 **포함**한 본문이 승인 단위이고, 그 본문의 정규화 해시가 승인 레코드의
`content_sha256` 이 된다. 본문이 없으면 여기서 중단한다. 없는 파트를 제출하지 않는다.

## 1-A. 주석 리뷰 — 사람에게 정식 제출하기 전에 (선택)

```
/plannotator-annotate specs/NNN-slug/plan.md
```

`plan.md` **파일 자체**를 주석 UI 로 연다. 여기서 받은 지적은 사람 지적이므로
`sdd:review-cycle` 의 Pre-Edit Checklist 5문항을 거쳐 반영한 뒤 §2 로 간다.

- 이 단계는 **승인이 아니다.** 결과가 대화로 돌아오므로 승인 신호로 쓸 수 없다.
  승인은 §4 의 ExitPlanMode 하나뿐이다.
- 브라우저가 자동으로 열리지 않으면 원격 환경이다. 출력에 나온 `http://localhost:<port>`
  주소를 사용자에게 그대로 보여주고 열어 달라고 한다. 링크를 삼키지 않는다.
- plannotator 가 없으면 이 절을 건너뛴다. **부재가 리뷰 생략의 사유는 아니다** — §2 로 간다.

## 2. 렌더 — Artifact 우선, 터미널 폴백

`Artifact` 도구를 쓸 수 있으면 **자기완결 HTML** 한 장으로 렌더한다.

- 인라인 CSS 만. 외부 CDN·폰트·이미지·스크립트 요청 금지(전부 차단된다).
- 담는 것: Part 제목 / 본문 전체 / 이 파트의 AC 표 또는 태스크 표 / 현재 파트 상태표
  (`sdd status` 의 `parts_table`) / 이전 라운드 지적과 반영 여부.
- 표와 코드블록은 각자 가로 스크롤 컨테이너 안에 둔다. 라이트·다크 모두 읽히게 한다.

**원격·Remote Control 에서는 이것이 주 화면이다.** Artifact 는 claude.ai 가 서빙하므로
폰에서도 열린다. `Artifact` 도구가 없으면 터미널에 그대로 출력한다 — 이때도 위 항목은 전부 보여준다.
렌더 실패가 리뷰 생략의 사유는 아니다.

## 3. 제출 티켓 발급 (D-15)

```bash
.claude/hooks/sdd/sdd review --feature NNN-slug --part <N> --session <session_id>
```

**`--session` 은 생략할 수 없다.** 런타임은 `CLAUDE_SESSION_ID` 를 Bash 환경에 내보내지
않으므로(실측) 러너가 스스로 알아낼 방법이 없고, 없으면 exit 2 로 끊긴다.
세션 id 는 **SessionStart 브리핑이 알려준다** — 이 세션 시작 시 주입된 컨텍스트에
`이 세션 id 는 …` 한 줄이 있다. 그 값을 그대로 쓴다.

브리핑이 없으면(진행 중 feature 가 없어 훅이 조용히 빠진 경우) 사용자에게 물어라.
`.sdd/**` 는 모델이 읽을 수도 쓸 수도 없으므로 디렉토리 이름으로 추측하지 마라.

이 명령이 **두 가지**를 한다. 둘 다 러너만 할 수 있다.

| 산출물 | 없으면 |
|---|---|
| `.sdd/run/sessions/<sid>/expect-part-<N>.json` (1회용 티켓) | 사이클 중간 제출이 기록되지 않는다 |
| `.sdd/run/sessions/<sid>/active-feature` | **게이트 전체가 잠든다** — 두 훅이 "비-SDD plan" 으로 보고 아무것도 검사·기록하지 않는다 |

- 한 세션에 통과권은 하나뿐이다. `--part 2` 를 발급하면 남아 있던 다른 파트 티켓은 지워진다.
- 발급은 승인이 아니다. 사람이 거부하면 레코드는 생기지 않는다.
- 티켓을 흉내 내려 하지 않는다 — `.sdd/**` 는 모델이 쓸 수 없어 위조가 애초에 불가능하다.
- 반환 JSON 의 `active_feature` 가 비어 있으면 게이트가 잠든 상태다. 그 사실을 그대로 말한다.

## 4. 제출 — `EnterPlanMode` → 플랜 파일 → `ExitPlanMode`

**사용자에게 Shift+Tab 을 요구하지 않는다.** 모델이 직접 진입한다.

1. **`EnterPlanMode` 를 호출한다.** 사용자 동의 프롬프트가 한 번 뜬다.
2. 진입하면 시스템 메시지가 **플랜 파일 경로**를 알려준다.
   플랜모드에서 편집할 수 있는 파일은 **그 하나뿐**이다.
3. 그 파일에 **§1 에서 뽑은 Part N 본문을 그대로** 쓴다. 요약하지 않는다.
   `ExitPlanMode` 는 계획 본문을 인자로 받지 않고 **이 파일을 읽는다.**
   본문이 그대로여야 승인 결과의 해시가 `content_sha256` 과 일치한다.
4. **`ExitPlanMode` 를 호출한다.**

### 리뷰 화면은 네가 고른다. 승인 신호는 하나다

| 환경 | 어떻게 보여주나 |
|---|---|
| 로컬 PC | `/plannotator-annotate` 주석 UI (§1-A) |
| 원격·모바일·Remote Control | §2 의 Artifact. claude.ai 가 서빙하므로 폰에서도 열린다 |

**어느 쪽을 쓰든 승인은 `ExitPlanMode` 다이얼로그 하나로 모인다.** 그 다이얼로그는 터미널에도
Remote Control 에도 뜨고, 사람이 승인해야만 `PostToolUse` 가 발화한다. 하네스가 받는 신호는
환경과 무관하게 동일하고, **사용자가 할 일은 "보고 승인한다" 뿐이다.**

- 게이트는 리뷰 화면을 띄우지 않는다. 화면 선택은 **이 커맨드의 판단**이다.
- 거부되면 레코드가 생기지 않는다. 사유를 받아 고치고 다시 제출한다 — 그것이 정상 경로다.
- `plannotator` 가 없거나 브라우저가 `localhost` 에 닿지 못하면 그냥 §2 로 간다.
  그때 승인 레코드는 `backend:"native"` 가 되고, "주석 리뷰가 있었다고 하네스가 보증하지
  않는다" 는 사유가 함께 박혀 PR 본문의 승인 고지로 간다. **승인 자체의 보증은 그대로다.**

## 5. 결과 확인

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
```

| 상태 | 다음 조치 |
|---|---|
| `approved` | 다음 사이클로 |
| `changes-requested` | `sdd:review-cycle` 의 Pre-Edit Checklist 5문항을 거쳐 수정 후 재제출 |
| `stale-approved` | 승인 이후 본문이 바뀌었다. 재승인 대상 |
| `pending` / `missing` | 레코드가 생기지 않았다. §3 의 티켓·활성 feature 를 확인한다 |

레코드의 `identified_by` 가 `content-hash` 면 **티켓 없이** 기록된 것이다(폴백 경로).
정상이지만 발급 절차를 건너뛴 제출이므로 사용자에게 한 줄로 알린다.

## 하지 않는 것

- `specs/*/review/*.json` 을 쓰지 않는다. 읽기만 한다.
- 승인을 "묵시적으로" 인정하지 않는다. 레코드가 없으면 승인이 아니다.
- 리뷰를 기다리는 동안 다음 Part 를 작성하지 않는다.
- 플랜 파일에 요약본을 넣지 않는다. 해시가 어긋나 레코드가 생기지 않는다.
- 리뷰 화면의 주소나 링크를 요약에서 빼지 않는다. 사용자가 열 수 없으면 리뷰가 성립하지 않는다.
