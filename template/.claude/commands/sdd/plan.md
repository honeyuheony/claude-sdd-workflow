---
description: 기능 계획 수립 — 리서치 팬아웃, 3사이클 리뷰, 컴파일.
argument-hint: "<기능 설명> [--feature NNN-slug] [--cycles N] [--adopt-branch <브랜치>]"
---

# /sdd:plan — P0 ~ P7

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `<기능 설명>` | 자연어. 나머지 플래그를 뺀 전부 |
| `--feature NNN-slug` | feature 디렉토리 이름을 고정한다. 생략하면 P0 에서 정한다 |
| `--cycles N` | 리뷰 사이클 수. 기본 3 (`.sdd/config.json` 의 `review.cycles`) |
| `--adopt-branch <br>` | 이미 진행 중인 브랜치를 인수한다 (§P0.5) |

산출물은 `specs/NNN-slug/plan.md` 하나이고, 승인 레코드는 `specs/NNN-slug/review/part-N.json` 이다.
**승인 레코드는 절대 직접 쓰지 않는다** — PostToolUse 훅만 쓴다(D-12). 시도하면 write-guard 가 거부한다.

---

## P0 — Boot

1. feature 번호와 슬러그를 정한다.
   ```bash
   ls -d specs/[0-9]* 2>/dev/null | sort | tail -5
   ```
   최대 번호 + 1 을 3자리로, 슬러그는 kebab-case 영어. `--feature` 가 있으면 그대로 쓴다.
   **같은 번호나 같은 슬러그가 이미 있으면 사용자에게 묻고 중단한다.** 자동으로 다음 번호를 잡지 않는다.

2. `specs/NNN-slug/` 를 만들고 `plan.md` 초안 골격을 쓴다.
   문법은 `sdd:plan-authoring` 스킬과 그 `templates/plan.md` 를 로드해 따른다. 여기 복제하지 않는다.

3. `state.json` 은 **러너만 쓴다**(D-07). P0 에서는 만들 수 없고, P5 의 `plan-compile` 이 처음 만든다.
   그때까지 `sdd status` 는 이 feature 를 모른다 — 정상이다.

4. 세션 활성 feature 고지. 게이트(`plan-gate`/`plan-record`)는
   `.sdd/run/sessions/<session_id>/active-feature` 로 대상 feature 를 찾는다. 이 파일이 없으면
   두 훅은 "비-SDD plan" 으로 보고 **아무것도 검사하지 않고 아무것도 기록하지 않는다.**
   모델도 러너도 이 파일을 만들 수 없으므로(`.sdd/**` 무조건 deny),
   승인 레코드가 필요하면 사용자가 직접 만들어야 한다:
   ```
   # 사용자가 직접 실행 (세션 디렉토리는 SessionStart 훅이 이미 만들어 둔다)
   ls -t .sdd/run/sessions | head -1                       # 현재 세션 id
   echo NNN-slug > .sdd/run/sessions/<session_id>/active-feature
   ```
   만들지 않고 진행해도 되지만 **그때는 계획 승인이 기계적으로 보증되지 않는다.**
   이 사실을 화면에 그대로 말한다. 조용히 넘어가지 않는다.

### P0.5 — `--adopt-branch` (진행 중 작업 인수, D-17)

```bash
git merge-base HEAD <브랜치>
git log --oneline <merge-base>..<브랜치>
git diff --name-only <merge-base>..<브랜치>
```

바뀐 파일 목록과 커밋 제목을 P1 리서치 입력에 포함하고, Part 3 태스크에는 이미 구현된 것으로
보이는 항목을 표시해 둔다. 실제 인수는 계획이 아니라 실행 단계에서 한다:
`/sdd:build --adopt <TID> --evidence "<검증 명령>"` — **증거 명령의 exit 0 으로만** 인정된다.

---

## P1 — Research 팬아웃 (FO-1)

```bash
.claude/hooks/sdd/sdd research --feature NNN-slug "<조사 질문 한 문장>"
.claude/hooks/sdd/sdd research --feature NNN-slug --lenses existing,contracts,tests \
  --scope 'src/**,tests/**' "<질문>"          # 렌즈·범위를 좁힐 때
```

**`Task` 도구로 부르지 않는다.** `Task` 에는 `--json-schema` 인자가 없어 `LENS_RESULT` 계약이
아무것도 막지 못한다. 러너는 렌즈마다 `sdd-researcher` 자식을 `--json-schema` 로 띄우고,
**리스 없이(L0)** 띄우므로 렌즈의 모든 쓰기는 write-guard 가 기계적으로 거부한다.
동시 상한은 `.sdd/config.json` 의 `concurrency.l0_max` 다.

렌즈는 서로 겹치지 않게 준다(기본 5개, `review.lenses` 가 개수를 자른다):

| 렌즈 | 초점 |
|---|---|
| `existing` | 같은 문제를 이미 푸는 코드 / 중복 구현 |
| `contracts` | 건드릴 모듈의 공개 계약과 호출자 |
| `tests` | 재사용 가능한 픽스처·테스트 자산, docker 의존 여부 |
| `history` | `specs/_memory/failure-patterns.md`, 과거 session-log |
| `constraints` | 외부 API·마이그레이션·설정·보안 제약 |

읽는 키: `ok`, `status`, `results[]`(`{lens, ok, findings[], confidence_and_gaps, sources[], attempts, error}`),
`failed[]`, `empty[]`, `retried[]`, `report`(사람이 읽는 커버리지 회계), `path`, `budget`, `degradations[]`.

- `status: "ok"` 이고 `failed[]` 가 비었으면 그대로 Part 1 입력으로 접는다.
- `failed[]` 가 1개 → 러너가 이미 **그 렌즈만 1회 재시도**했다. 실패한 렌즈 **이름을 그대로 말하고**
  진행한다. 그 영역은 공백으로 남기며 추측으로 메우지 않는다.
- `status: "insufficient_coverage"` (2개 이상 사망, exit 1) → 커버리지 없는 계획을 밀어붙이지 않는다.
  죽은 렌즈 이름을 보이고 **계속할지 사용자에게 묻는다.**
- `empty[]` 는 실패가 아니다 — `"NONE found"` 는 **1급 유효 답**이다. 다만 이름은 그대로 보고한다.
- 런 비용 상한(`budget.run_usd`)이 소진돼 있으면 렌즈를 **띄우지 않는다**. 그 사실이 렌즈별
  `error` 와 `budget` 에 남는다 — 돈이 없다는 이유로 커버리지가 있는 척하지 않는다.
- 오래 걸리면 `--detach` 로 띄우고 `sdd watch --run <run_id> --timeout 90` 으로 폴링한다.

결과를 1개 합성으로 접어 Part 1 초안의 입력으로만 쓴다. 원문을 plan.md 에 붙여넣지 않는다.
모순은 모순으로, **어느 렌즈가 말했는지 붙여서** 제시한다. 평균 내지 않는다.

---

## P2 ~ P4 — 리뷰 사이클 3회

**`sdd:review-cycle` 스킬을 로드하고 그 절차를 그대로 따른다. 여기에 절차를 복제하지 않는다.**
사이클 정의(1: Part 1 / 2: Part 2 / 3: Part 3+4 통합), 분리 회귀 트리거, Pre-Edit Checklist 5문항,
안티패턴 목록의 단일 소스는 그 스킬이다.

각 사이클에서 이 커맨드가 하는 일은 두 가지뿐이다:

1. **크리틱 팬아웃(FO-2)** — Part 초안을 사람에게 보이기 **전에** 러너로 띄운다:

   ```bash
   .claude/hooks/sdd/sdd critique --feature NNN-slug --part <N>
   .claude/hooks/sdd/sdd critique --feature NNN-slug --part 3 --dims completeness,feasibility,risk
   ```

   러너가 차원마다 `sdd-critic` 자식을 `--json-schema CRITIC_RESULT` 로, 리스 없이(L0) 띄운다.
   `Task` 도구로 부르지 않는다 — 스키마 인자가 없어 계약이 강제되지 않는다.
   러너가 plan.md 에서 Part N 본문만 떼어내 파일로 주므로 크리틱은 **파일 경로와 루브릭만** 본다.
   작성자 서술을 넘길 인자가 러너에도 프롬프트에도 **존재하지 않는다**.

   읽는 키: `panel{recommendation, score, threshold, nulls[], conflicts[], suggestions[]}`,
   `critics[]`, `applied`, `path`, `budget`, `degradations[]`.

   - `applied` 는 **언제나 `false`** 다. 지적을 자동 반영하지 않는다. 사용자에게 보일 때
     "기계가 낸 제안" 이라고 밝히고, 무엇을 반영할지는 사람이 정한다.
   - `recommendation: "revise"` → blocking 지적을 반영한 뒤 제출한다.
   - `nulls[]` 는 판정 없음이다(`score: null`). 평균에 섞지 않는다 — 러너도 섞지 않는다.
   - `conflicts[]` 가 있으면 이견을 이견으로 보인다. 매끄럽게 만들지 않는다.
2. **제출** — `/sdd:review <N>`.

라운드 제한은 없다. 사용자가 승인할 때까지 반복한다.

---

## P5 — Compile

```bash
.claude/hooks/sdd/sdd plan-compile --feature NNN-slug            # state 에 반영
.claude/hooks/sdd/sdd plan-compile --feature NNN-slug --no-write # 검증만
```

읽는 키: `ok`, `report`(사람이 읽는 요약), `errors[]`, `warnings[]`, `ignored_lines[]`,
`suggestions[]`, `summary`, `tasks[]`, `acs[]`, `exec_ac`, `written`, `state_path`.

- `ok:false` → **phase 전이 없음.** `report` 를 그대로 보여주고 plan.md 를 고친 뒤 다시 컴파일한다.
  하드 룰 위반의 의미는 `sdd:plan-authoring` 에 있다.
- `ignored_lines[]` 가 비어 있지 않으면 반드시 보여준다. "무시됐다" 는 조용히 지나갈 사건이 아니다.
- `suggestions[]`(`{tid, field, value, line}`) 는 컴파일러가 유도한 `writes`/`verify` 후보다.
  **한 번에 모아 사용자에게 확인 질의**한 뒤 plan.md 에 반영한다. 자동 반영하지 않는다.
- 이미 승인된 Part 를 고쳤다면 그 파트는 `stale-approved` 가 된다(D-13). 재승인 대상이다.

`written:true` 면 `state.json` 이 만들어졌고, 이후 `sdd status` 가 이 feature 를 안다.

---

## P6 — Kickoff (단일 인간 결정 게이트)

`AskUserQuestion` 을 **메인 세션에서 정확히 1회** 호출한다.
서브에이전트는 사용자에게 물을 수 없으므로 이 질의를 위임하지 않는다.

묻는 것(최대 4문항):

1. 실행 순서 / 먼저 끝내야 하는 태스크
2. 감수할 위험과 감수하지 않을 위험 (Part 4 표 기준)
3. 동시성 상한 — 기본은 `.sdd/config.json` 의 `concurrency.max` 와 nproc clamp
4. TDD 예외를 둘 태스크가 있는가 (`tdd:false` 는 plan.md 에 근거와 함께 적힌다)

결정은 **plan.md Part 4** 와 `specs/NNN-slug/session-log.md` 에 기록한다.
`state.decisions` 는 러너 소유라 여기서 쓸 수 없다.

---

## P7 — 최종 ExitPlanMode

```bash
.claude/hooks/sdd/sdd status --feature NNN-slug
```

`parts_table` 에서 4파트가 전부 `approved` 인지 확인한 뒤 `ExitPlanMode` 를 호출한다.

- `plan-gate` 훅이 승인 레코드 4개 + **본문 해시 일치**를 검사한다. 하나라도 어긋나면 deny 되고
  어느 파트가 왜 막혔는지 메시지에 나온다. 그 표의 조치를 따른다.
- 게이트는 `state.json` 을 읽지 않는다. 권위는 `review/part-N.json` 과 plan.md 실측 해시뿐이다.
- 통과 후 `phase: planned` 전이는 `plan-record` 훅이 **이벤트로 append** 하고,
  다음 러너 호출(`sdd status` 또는 `sdd build`)이 흡수해 반영한다. 즉시 반영되지 않아도 정상이다.

---

## 불변식

- `specs/*/review/**`, `specs/*/verify/**`, `.sdd/**` 는 쓰지 않는다. 시도 자체가 기록된다.
- `parts_reviewed` 같은 프론트매터 파생값을 고쳐서 게이트를 통과시키려 하지 않는다. 아무도 읽지 않는다.
- 리뷰 대기 중에 다음 Part 를 선행 작성하지 않는다(read-only 작업만).
- 계획 없이 구현으로 넘어가지 않는다. 구현은 `/sdd:build` 다.
