---
description: 기능 계획 수립 — 목표 합의, 리서치 팬아웃, 게이트 리뷰, 컴파일.
argument-hint: "<기능 설명> [--feature NNN-slug] [--adopt-branch <브랜치>]"
---

# /sdd:plan — P-1 ~ P7

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `<기능 설명>` | 자연어. 나머지 플래그를 뺀 전부 |
| `--feature NNN-slug` | feature 디렉토리 이름을 고정한다. 생략하면 P0 에서 정한다 |
| `--adopt-branch <br>` | 이미 진행 중인 브랜치를 인수한다 (§P0.5) |

산출물은 `specs/NNN-slug/plan.md` 하나이고, 승인 레코드는 `specs/NNN-slug/review/gate-<A|B>.json` 이다.
**승인 레코드는 절대 직접 쓰지 않는다** — PostToolUse 훅만 쓴다(D-12). 시도하면 write-guard 가 거부한다.

> 계획은 이 하네스에서 판단이 가장 무거운 단계다. 그래서 이 문단에 `ultrathink` 가 있다 —
> 커맨드 본문은 확장되어 사용자 메시지로 들어가고 그 텍스트가 스캔되므로, 이 명령이 돌 때마다
> 추론 깊이 요청이 붙는다(F-36 실측). **이 단어는 산문이 아니라 레버다. 정리하지 마라.**
> 사용자가 더 깊이 원하면 프롬프트 끝에 한 번 더 붙여도 된다.

---

## P-1 — 목표 합의 (대화)

**요청을 받자마자 파일을 만들지 않는다.** 먼저 대화로 애매한 곳을 좁힌다.
여기서 나온 답이 P0 골격의 시드다. 건너뛰면 P0 은 Part 1 을 추측으로 쓴다.

### 애매한 곳의 판별 기준

요청 문장을 아래 넷으로 훑는다. **하나라도 걸리면 애매하다.** 걸린 표현을 **그대로 인용해**
되묻는다 — "더 알려 주세요" 같은 빈 질문은 정보를 만들지 않는다. 되묻기는 여러 번 해도 된다.

| 신호 | 걸리는 예 |
|---|---|
| 문제 대신 해법만 있다 | "캐시를 넣어 줘" — 무엇이 느린지가 없다 |
| 관측할 수 없는 형용사 | "빠르게", "안정적으로", "깔끔하게" |
| 경계가 열려 있다 | "…등", "일단 전부", 대상 모듈이 지목되지 않았다 |
| 완료를 무엇으로 판정하는지 없다 | 통과 조건이 "잘 되면" 이다 |

**넷 다 걸리지 않으면 이 절 전체를 건너뛰고 P0 으로 간다.** 이미 구체적인 요구를 들고 온
사용자에게 형식으로 한 번 더 묻는 것은 마찰이고, 그러면 이 절은 의례가 된다.
`--adopt-branch` 도 건너뛴다 — 목표가 이미 코드로 나와 있어 P0.5 의 diff 가 답을 대신한다.

### 확정 질의 — `AskUserQuestion` 을 정확히 1회

되묻기가 끝나면 합의한 것을 3문항으로 못박는다. 세 문항은 Part 1 필수 섹션과 1:1 대응이고
(`sdd-plan-authoring` §3), 답이 곧 P0 골격의 시드로 들어간다.

| 문항 | 답이 들어가는 곳 |
|---|---|
| 무엇을 해결하는가 — 지금 무엇이 안 되는가 | `### 문제 정의` |
| 이번에 **하지 않을** 것은 무엇인가 | `### 범위` 의 Out-of-Scope |
| 성공을 무엇으로 관측하는가 (명령·수치·화면) | `### Acceptance Criteria` |

- 선택지는 사용자가 한 말에서 뽑는다. 없는 안을 지어내 고르게 하지 않는다.
- 1회다. P6 Kickoff 가 두 번째이자 마지막 질의이고, 그 사이에는 묻지 않는다.
- 세 답을 P0 직후 `specs/NNN-slug/session-log.md` 에 `## 계획` 절로 남긴다(아래 P1 규약).

---

## P0 — Boot

1. feature 번호와 슬러그를 정한다.
   ```bash
   ls -d specs/[0-9]* 2>/dev/null | sort | tail -5
   ```
   최대 번호 + 1 을 3자리로, 슬러그는 kebab-case 영어. `--feature` 가 있으면 그대로 쓴다.
   **같은 번호나 같은 슬러그가 이미 있으면 사용자에게 묻고 중단한다.** 자동으로 다음 번호를 잡지 않는다.

2. `specs/NNN-slug/` 를 만들고 `plan.md` 초안 골격을 쓴다.
   문법은 `sdd-plan-authoring` 스킬과 그 `templates/plan.md` 를 로드해 따른다. 여기 복제하지 않는다.

   **이 작업은 플랜모드 밖에서 한다.** 플랜모드에서 편집할 수 있는 파일은 런타임이 지정한 플랜
   파일 하나뿐이라 `specs/**` 를 쓸 수 없다. 플랜모드는 P7 의 승인 신호 전송로일 뿐이다.

3. `state.json` 은 **러너만 쓴다**(D-07). P5 의 `plan-compile` 이 처음 만들고, 그때까지
   `sdd status` 는 이 feature 를 모른다 — 정상이다.

### P0.5 — `--adopt-branch` (진행 중 작업 인수, D-17)

```bash
git merge-base HEAD <브랜치>
git log --oneline <merge-base>..<브랜치>
git diff --name-only <merge-base>..<브랜치>
```

바뀐 파일 목록과 커밋 제목을 P1 조사 입력에 포함하고, Part 3 태스크에는 이미 구현된 것으로 보이는 항목을 표시해 둔다.
실제 인수는 계획이 아니라 실행 단계에서 한다: `/sdd:build --adopt <TID> --evidence "<검증 명령>"` — **증거 명령의 exit 0 으로만** 인정된다.

---

## P1 — 렌즈 조사

계획을 세우기 전에 코드베이스를 **겹치지 않는 렌즈로 나눠** 조사한다.

```
Agent 도구로 subagent_type "Explore" 를 렌즈마다 하나씩, 한 메시지에 모아 띄운다(병렬).
```

**`Explore` 를 쓰는 이유는 도구 목록에 `Write`/`Edit` 가 아예 없기 때문이다.** 읽기 전용이
프롬프트의 부탁이 아니라 에이전트 정의로 보장된다 — 계획 단계에는 리스가 없어 write-guard 가
막아 주지 않으므로(D-09) 이것이 유일한 기계적 보장이고, 범용 에이전트를 쓰면 그것이 사라진다.

| 렌즈 | 초점 |
|---|---|
| `existing` | 같은 문제를 이미 푸는 코드 / 중복 구현 |
| `contracts` | 건드릴 모듈의 공개 계약과 호출자 |
| `tests` | 재사용 가능한 픽스처·테스트 자산, docker 의존 여부 |
| `history` | `specs/_memory/failure-patterns.md`, 과거 session-log |
| `constraints` | 외부 API·마이그레이션·설정·보안 제약 |

각 서브에이전트에게 요구하는 것: **발견 목록 + 확신도와 공백 + 근거 파일 경로**. `"NONE found"` 는 **1급 유효 답**이다 — 빈손을 실패로 취급하지 않는다.

- 조사 범위가 좁으면 렌즈를 줄인다. 5개를 채우려고 억지 렌즈를 만들지 않는다.
- 서브에이전트가 죽거나 빈손이면 **그 렌즈 이름을 그대로 말하고** 그 영역은 공백으로 남긴다.
- 2개 이상 죽었으면 커버리지 없는 계획이다. **계속할지 사용자에게 묻는다.**

결과를 1개 합성으로 접어 Part 1 초안의 입력으로만 쓴다. 원문을 plan.md 에 붙여넣지 않는다.
모순은 모순으로, **어느 렌즈가 말했는지 붙여서** 제시한다. 평균 내지 않는다.

합성에 못 들어간 것 — 곁가지 발견·해소되지 않은 모순·빈손으로 끝난 렌즈 이름 — 은
`specs/NNN-slug/session-log.md` 의 `## 계획` 절에 **덧붙인다.** plan.md 에 자리가 없다는 이유로
버리지 않는다. 이것이 다음 feature 의 `history` 렌즈가 읽을 유일한 조사 자산이다.
이 파일은 **덧붙이기 전용**이다 — 빌드가 태스크 한 줄씩을, `/sdd:close` 가 게이트 PASS 뒤에
결정을 그 뒤에 잇는다. 앞사람이 쓴 것을 고치거나 지우지 않는다.

---

## P2 ~ P3 — 게이트 리뷰 2회

이 커맨드가 하는 일은 게이트마다 `/sdd:review <A|B> --annotate` 를 한 번 부르는 것뿐이다.
본문 추출·주석 리뷰·렌더·플랜모드 제출은 그 커맨드가, 게이트 정의(A = Part 1 / B = Part 2+3+4
한 덩어리)와 Pre-Edit Checklist 5문항·안티패턴 목록은 `sdd-review-cycle` 스킬이 맡는다.
**둘 다 여기에 복제하지 않는다.** 라운드 제한은 없다. 사용자가 승인할 때까지 반복한다.

---

## P5 — Compile

```bash
.claude/hooks/sdd/sdd plan-compile --feature NNN-slug            # state 에 반영
.claude/hooks/sdd/sdd plan-compile --feature NNN-slug --no-write # 검증만
```

읽는 키: `ok`, `report`(사람이 읽는 요약), `errors[]`, `warnings[]`, `ignored_lines[]`,
`suggestions[]`, `summary`, `tasks[]`, `acs[]`, `exec_ac`, `written`, `state_path`.

- `ok:false` → **phase 전이 없음.** `report` 를 그대로 보여주고 고친 뒤 다시 컴파일한다. 하드 룰 위반의 의미는 `sdd-plan-authoring` 에 있다.
- `ignored_lines[]` 가 비어 있지 않으면 반드시 보여준다. "무시됐다" 는 조용히 지나갈 사건이 아니다.
- `suggestions[]`(`{tid, field, value, line}`) 는 컴파일러가 유도한 `writes`/`verify` 후보다.
  **한 번에 모아 사용자에게 확인 질의**한 뒤 plan.md 에 반영한다. 자동 반영하지 않는다.
- 이미 승인된 게이트의 본문을 고쳤다면 그 게이트는 `stale-approved` 가 된다(D-13). 재승인 대상이다.

`written:true` 면 `state.json` 이 만들어졌고, 이후 `sdd status` 가 이 feature 를 안다.

---

## P6 — Kickoff (단일 인간 결정 게이트)

`AskUserQuestion` 을 **메인 세션에서 정확히 1회** 호출한다. 서브에이전트는 사용자에게 물을 수 없으므로 이 질의를 위임하지 않는다.

묻는 것(최대 4문항):

1. 실행 순서 / 먼저 끝내야 하는 태스크
2. 감수할 위험과 감수하지 않을 위험 (Part 4 표 기준)
3. 동시성 상한 — 기본은 `.sdd/config.json` 의 `concurrency.max` 와 nproc clamp
4. TDD 예외를 둘 태스크가 있는가 (`tdd:false` 는 plan.md 에 근거와 함께 적힌다)

결정은 **plan.md Part 4** 와 `specs/NNN-slug/session-log.md` 에 기록한다.
`state.decisions` 는 러너 소유라 여기서 쓸 수 없다.

---

## P7 — 최종 승인 확인

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
```

`gates_table` 에서 게이트 A·B 가 둘 다 `approved` 인지 확인한다. 게이트별 제출 절차(플랜모드
진입, 플랜 파일 기록, 게이트 동작)는 **`/sdd:review` 가 전부 맡는다.** 여기 복제하지 않는다.

- `plan-gate` 훅이 승인 레코드 2개 + **본문 해시 일치**를 검사한다. 하나라도 어긋나면 deny 되고
  어느 게이트가 왜 막혔는지 메시지에 나온다. 그 표의 조치를 따른다.
- 게이트는 `state.json` 을 읽지 않는다. 권위는 `review/gate-<A|B>.json` 과 plan.md 실측 해시뿐이다.
- 통과 후 `phase: planned` 전이는 `plan-record` 훅이 **이벤트로 append** 하고 다음 러너 호출(`sdd status`/`sdd build`)이 흡수한다. 즉시 반영되지 않아도 정상이다.

---

## 불변식

- `specs/*/review/**`, `specs/*/verify/**`, `.sdd/**` 는 쓰지 않는다. 시도 자체가 기록된다.
- `parts_reviewed` 같은 프론트매터 파생값을 고쳐서 게이트를 통과시키려 하지 않는다. 아무도 읽지 않는다.
- 게이트 리뷰 대기 중에 다음 게이트의 Part 를 선행 작성하지 않는다(read-only 작업만).
- 계획 없이 구현으로 넘어가지 않는다. 구현은 `/sdd:build` 다.
