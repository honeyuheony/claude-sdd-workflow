# SDD v2 아키텍처 — 결정 목록

이 문서는 **결정 목록**이다. 각 결정은 `D-nn` 으로 참조 가능하고, 그 근거가 되는 실측 사실은
[`runtime-facts.md`](runtime-facts.md) 의 `F-nn` 이다. **F 를 다시 재지 않고 D 를 되돌리지 말 것.**

대상: Python / FastAPI / uv 프로젝트, 프로젝트 스코프 `.claude/` 벤더링.
순수 Claude Code 네이티브. 컴파일 산출물 없음. **제어·강제 모두 python3 표준 라이브러리.**

§14 는 **문서와 실제 코드가 어긋난 지점**을 모아 둔 절이다. 문서와 코드가 다르면 코드가 진실이다.

---

## 1. 이름과 네임스페이스

| 항목 | 값 |
|---|---|
| 관리 자산 | `.claude/{agents,skills,commands}/sdd/`, `.claude/hooks/sdd/` |
| 사용자 자산 | `.claude/{agents,skills,commands}/local/**` (하네스가 절대 안 건드림. **모델도 못 쓴다** — §6.3) |
| 런타임 상태 | 프로젝트 루트 `.sdd/` — **전부 git 비추적** |
| 인간용 산출물 | `specs/NNN-<slug>/`, `specs/_memory/` — git 추적 |
| 커맨드 | `/sdd:*` (`.claude/commands/sdd/` 의 파일이 정본) |
| 환경 변수 | `SDD_AUTONOMY`, `SDD_PROJECT_DIR`, `SDD_LEASE`, `SDD_ROOT`, `SDD_RUN_ID`, `SDD_TID`, `SDD_EVIDENCE_DIR` |

**D-01.** 네임스페이스 토큰은 `sdd`. 충돌 확인은 `/sdd:doctor` 의 검사 항목이다 —
`shutil.which("sdd")` 가 우리 러너가 아닌 다른 실행파일을 가리키는가, 그리고
`.claude/{commands,agents,skills}/sdd.md` 가 존재하는가 두 가지다(`rg` 에 의존하지 않는다).

---

## 2. 2-Plane 경계

초안은 control / state / enforcement 3평면이었고 control 은 Workflow JS 였다. F-01(`agent()` 에 `cwd` 없음)과
F-02(워크플로우 스크립트에 fs·동적 import 없음)로 폐기했다 — 그 설계는 첫 줄에서 죽는다.

### Control plane — 러너 (`.claude/hooks/sdd/sdd`)

**D-02.** 결정적인 것은 전부 python3 프로세스 하나가 한다: DAG 스케줄링, git, 워크트리 풀, 리스 발급, 머지,
검증 배치, 집계 산술, 리포트 렌더. **LLM 왕복 0회.**
- `/sdd:*` 커맨드(마크다운)가 Bash 로 러너를 호출하고 반환 JSON 을 읽는다.
- 장시간 작업은 **detach + poll**: `sdd build --detach` → `{run_id, poll}` → `sdd watch --run <id> --timeout 90`
  반복. exit 0=진행 중 / 10=완료 / 20=실패. Bash 툴 타임아웃(최대 600s)을 구조적으로 넘지 않는다.
- 러너와 훅은 **같은 `lib/` 를 import 한다.** glob·리스·state 해석의 이중 구현이 존재하지 않는다.

**D-03.** 에이전트를 띄우는 유일한 방법은 **자식 `claude -p` 프로세스**다(F-07~F-10).
`--agent sdd-<type> --json-schema <schema> --output-format json --permission-mode bypassPermissions --max-turns N`.
동시성은 러너가 직접 관리한다. `--json-schema` 파싱 실패는 태스크 실패이며 `null` 로 접지 않는다.
**주의(F-23, 실증):** 봉투에 `structured_output` 이 오지 않는다 — 구조화 결과는 `result` 문자열 안 ```json``` 펜스로 온다. 스키마는 CLI 가 강제하는 것이 아니라 **러너가 파싱 후 검증**한다.

**D-04 (침묵 강등 금지).** 능력 탐지(`nproc`, `gh`, `docker`, `git`, plannotator, `claude` 실행 가능)는
SessionStart 1회 → `caps.json` + `degradations.json` + 표준 출력. 강등은 반드시 **파일과 화면 양쪽에** 남는다.

`sdd doctor` 의 `bin:` 검사는 여기에 **`uv` 를 하나 더 본다**(총 5종: claude·git = fail, uv·gh·docker = warn).
`uv` 부재는 "관련 기능 강등" 이 아니라 **검증 전면 실패**이기 때문이다 — 이 하네스의 기본
`config.verify.{batch,default_for,final}` 이 전부 `uv run …` 이라 부재하면 exit 127 이 되고,
그러면 사용자는 첫 build 의 verify 실패를 하네스 버그로 읽는다. `caps.json` 은 `uv` 를 담지 않는다 —
소비자가 없기 때문이고, 소비자가 생기면 그때 `detect_caps` 에 추가한다.

### State plane — `specs/`(추적) + `.sdd/`(전부 비추적)

**D-05.** `.sdd/` 는 전부 git 비추적이다. `.gitignore` 는 `.sdd/` 한 줄이면 되고 negation 규칙이 없다.
근거: F-17(슬롯마다 `.sdd/` 사본이 생겨 프로젝트 루트 해석이 오염), F-16(reset 이 런 상태를 파괴),
F-19(untracked 열거 오염), F-15(추적하면 작업 트리 해시가 매 태스크 전이마다 깨진다).

PR 에서 리뷰되어야 하는 것은 `specs/` 로 옮긴다: 계획 / 승인 레코드 / verdict / 세션 로그 / 상태 스냅샷 / 메모리.

**D-06.** 증거 파일(`.sdd/evidence/`)은 비추적이므로 **증거를 인용하는 주장은 exit code + 최대 50줄 tail 을
본문에 인라인해야 한다.** 경로만 인용하고 파일이 없으면 그것은 무근거 주장이다.
증거 디렉토리는 항상 PROJECT 절대경로(`SDD_EVIDENCE_DIR`)다 — 슬롯 안에 쓰면 풀 재활용의 `git clean` 이 지운다.

### Enforcement plane — 훅 (`.claude/hooks/sdd/events/`)

**D-07.** 훅은 **거부만 한다. `state.json` 을 쓰지 않는다.** 훅의 부작용은 append-only 이벤트 1줄
(`.sdd/run/<runId>/hook-events.jsonl`, `O_APPEND`)이고, 러너가 매 패스에서 tail-consume 해 state 에 접합한다.
예외 1개(자기 파일의 단독 소유자): `events/plan_record.py` → `specs/*/review/gate-<id>.json`.

**D-08.** fail 정책은 이벤트별로 다르다. 게이팅(`write-guard`/`bash-guard`/`plan-gate`)은 **모든 불확실성 = DENY**.
관찰(`plan-record`/`session-start`)은 예외를 삼키고 exit 0, 단 stderr 로그 필수.

---

## 3. 사용자 여정

**D-09 (강제 구간의 정직한 표기).** 기계적으로 강제되는 구간은 **두 곳뿐**이다:
(1) `/sdd:build` 실행 중(=`enforce` 무장), (2) ExitPlanMode 시점.
그 밖의 대화형 편집은 막지 않는다. **여정도가 전 구간 강제처럼 읽히면 안 된다.**

### 3.1 `/sdd:plan`

P0 Boot → P1 리서치 팬아웃(5렌즈 → 1합성) → P2~P4 리뷰 사이클 → P5 컴파일 → P6 킥오프 결정 →
P7 최종 ExitPlanMode(`phase: planned`). 사이클 프로토콜의 단일 소스는 `sdd-review-cycle` 스킬이다.

**D-10.** 리뷰 사이클의 근거는 **ExitPlanMode 자체가 리뷰 게이트**라는 것이다. 삭제: master/temp 2파일 분리,
`~/.claude/plans/` 스테이징, 우회 프로토콜 전체, `tier: Quick` 키워드 우회.

**D-11 (load-bearing).** ExitPlanMode 의 PreToolUse 훅은 **절대 `permissionDecision:"allow"` 를 내지 않는다.**
명시 allow 는 permission request 를 건너뛰므로 리뷰 UI 훅이 발동하지 못한다. 허용은 통과 센티널로만 표현한다.

**D-12 (승인 레코드는 모델이 쓰지 않는다).** 유일한 writer 는 `PostToolUse` matcher `ExitPlanMode` 훅이다.
PostToolUse 는 툴이 실제로 실행된 뒤에만 발화하므로 사람이 ESC 로 거부하면 레코드가 생기지 않는다.
훅은 `tool_response` 의 `## Approved Plan:` / `## Approved Plan (edited by user):` / `[Plan Rejected]` 마커로 판정한다(F-21).
`specs/*/review/**` 는 모델 도구가 쓸 수 없는 경로다(§6.3).
native 백엔드일 때는 verdict 에 `backend:"native"` 를 박고 `/sdd:doctor` 와 PR 본문이 **"이 계획의 승인을
하네스가 기계적으로 보증하지 않음"** 을 명시한다 — 못 지킬 보증을 주장하지 않는다.

**D-13 (drift 무료 감지).** `content_sha256` ≠ 현재 plan.md 의 게이트 본문 해시 → 그 게이트는
`stale-approved` 가 되고 **그 게이트만 다시 닫힌다. phase 는 그대로다** — 롤백하는 코드는 없다
(`state.py` 의 `review` 분기는 `gates` 만 갱신하고, 목표 phase 가 `"plan"` 인 `transition()` 호출은 0건이다).
막는 것은 phase 가 아니라 ExitPlanMode 훅이다 — 게이트가 닫혀 있으면 `plan_gate` 가 DENY 한다.
`phase` 만 보는 소비자(예: `/sdd:build` 의 선행 조건)는 이 드리프트를 보지 못하므로 게이트 상태를 함께 봐야 한다.
승인 입도는 게이트 2개다 — **A = Part 1, B = Part 2+3+4**. 게이트 B 는 구성 파트 중 하나만
고쳐도 게이트 전체가 재승인 대상이 된다(본문이 한 덩어리이므로 해시도 하나다).
**D-14.** `parts_reviewed` 프론트매터는 인간 가독용 파생값이다. 어떤 게이트도 읽지 않는다.
**D-15 (제출 티켓 — 1회용).** `.sdd/run/sessions/<sid>/expect-gate-<A|B>.json`. 러너만 만들고
(`.sdd/**` 는 모델이 못 쓴다 → 위조 불가), `plan_gate` 는 검사만, **`plan_record` 가 원자적으로 소비(unlink)한다.**

### 3.2 `/sdd:build`

선행 — **누가 강제하는지가 두 갈래다. 섞어 적지 않는다.**

| 조건 | 강제 주체 | 실제 동작 |
|---|---|---|
| `phase == "planned"` | **커맨드 산문뿐**(`commands/sdd/build.md` §1) | 러너는 phase 를 **검사하지 않는다.** 모델이 읽고 넘기면 그대로 진행된다 |
| 워킹트리 clean · fetch · behind 아님 · 외래 리스 0 | **러너**(`lib/preflight.py`, `Scheduler.boot()`) | 읽고 넘길 수 없다. `--force` 는 중단을 강등으로 낮출 뿐 끄지 않는다 |

스케줄러 시작 시 `.sdd/run/enforce.json` 생성(가드 무장), 종료 시 `finally` 로 제거.

**재개는 파일로만 일어난다(D-37).** 같은 명령을 다시 실행하면 완료된 태스크를 건너뛰고 이어간다 —
근거는 `state.json` + residue 이지 플래그가 아니다. `--resume` 은 그 사실을 명시하는 **별칭**이며
러너는 이것을 보고서에 `resume` 으로 되비치고 `build` 이외의 서브커맨드에 붙으면 exit 2 로 끊는다.
`--resume` 이 phase 게이트를 열어 주는 일은 없다 — 열어 줄 phase 게이트가 러너에 없다.

**D-16 (막힌 태스크의 합법적 처분).** `--skip <TID> --reason "<사유>"` 가 `failed → skipped` 를 합법화한다. 대가:
사유 필수 기록 / 그 태스크에 바인딩된 AC 를 전부 `UNVERIFIED` 로 강등(`must_pass:true` 면 verify FAIL) /
PR 본문에 스킵 목록 강제 게재. **진행은 되되 은폐는 불가.**

**D-17 (진행 중 작업 인수).** `/sdd:plan --adopt-branch <br>` 가 기존 브랜치를 `integration_branch` 로 채택하고
`base_sha` 를 merge-base 로 잡는다. 이미 구현된 태스크는 `/sdd:build --adopt <TID> --evidence "<cmd>"` 로 처리하며
**증거 명령의 exit 0 으로만** 인정한다(자기 신고 금지). `adopted:true` 를 state 와 PR 본문에 남긴다.

### 3.3 `/sdd:verify`

- **레이어 1 (결정적 배치)** — 독립 read-only 명령을 병렬 서브프로세스로. `&&` 단축 평가 금지.
  `config.verify.batch` 항목마다 `test_lease: bool` — docker 를 건드리는 항목은 test-lease 뒤로 직렬화.
- **커버리지 임계는 `verify.batch` 가 건다.** 전용 게이트(`config.verify.coverage`, 약 270줄)는
  제거했다 — 3 feature 6회 실행 전부 SKIPPED 였고 **진짜 pytest-cov 출력으로 돌린 적이 없다**
  (테스트가 덮은 것은 합성 문자열이었다). 동작 보장이 없는 fail-closed 는 fail-closed 가 아니다.
  `pytest --cov --cov-fail-under=N` 은 미달 시 exit≠0 이므로 `batch_ac_records` 가 must-pass AC
  FAIL 로 바꾼다. 잃은 것은 라벨 입도뿐이다(미달·타임아웃·측정 실패가 FAIL 로 모인다).
  남아 있는 옛 키는 `doctor` 의 `config:retired` 가 경고한다 — `project._merge` 가 미지 키를
  보존만 하므로 조용히 강제를 잃는 것을 막아야 한다.
- **코드 리뷰는 네이티브 `/code-review`** 다(Phase 완료 시). 자체 SAST 룰셋을 만들지 않는다.
  저지 패널은 이 하네스에 없다(아래 레이어 3). 리뷰는 사람이 읽는 지적이다.
  리뷰 지적을 반영할 때는 Pre-Edit Checklist 5문항을 다시 적용한다(`sdd-engineering-discipline`).
- **레이어 2 (AC 러너)** — `verify:` 실행 → `expect_exit` 비교. **assertion 0건 또는 매칭 파일 0건이면
  `INCONCLUSIVE`, 절대 PASS 아님.**
- **레이어 3 (저지 패널)** — **없다.** `a52bfee` 가 걷어냈고 호출부만 남아 정상 경로에서
  `AttributeError` 였다. 그 뒤로 호출부는 `judges=[]` 를 넘겼고 집계는 저지 산술(조화평균·임계·
  차원 점수·null/zero 단계·findings 정책·`is_binding`)을 통째로 갖고 있으면서 **한 번도 평가하지
  않았다.** 지금은 그 산술도, 그것이 채우던 항상 비어 있는 출력 키들도 없다. 판정은 AC 와 배치가
  하고, 그 사실은 `verdict.judge_layer: "absent"`, `step: "ac-only"`, 그리고 항상 붙는
  `judge-layer-absent` 강등으로 PR 본문까지 간다. **조용히 PASS 로 만들지 않는다.**
- **집계 전순서** — `must-pass AC 실패 → FAIL` → `must-pass INCONCLUSIVE/UNVERIFIED → INCONCLUSIVE`
  → 나머지 **PASS**. AC 가 0 건이면 PASS 가 아니라 INCONCLUSIVE 다(`0 == 0` 은 공허한 비교다).
  LLM 산술 없음, 메타 저지 없음. must-pass AC 방화벽과 공허성 가드가 판정의 전부이며
  **저지가 없다고 AC 검사가 느슨해지지 않는다** — 그 둘은 처음부터 저지와 무관했다.
- **최종 패스는 매번 실제로 실행한다(`--fresh`).** 자기가 만든 증거로 자기를 통과시킬 수 없다.
  캐시가 없으므로 "재사용해서 건너뛴다" 는 경로 자체가 없다(§10).
- 출력은 5섹션 verdict(Claim / Evidence / Baseline-attribution / Gaps / Residual-risk). Evidence 는 verbatim(bounded).
  Baseline-attribution 은 자식의 `TASK_RESULT.baseline_delta` 합집합이고 **자기 신고임을 라벨로 밝힌다**
  (git 관측이 아니다 — `schedule` 이 write-set 에서 세운 것과 같은 기준). 회신이 없으면 `0건` 을 주장하지 않고
  "측정하지 않았다" 를 낸다. Residual-risk 는 강등과 미해결 AC 에서 온다.
- `INCONCLUSIVE` 는 PASS 와 등가가 아니다. PASS 아니면 `/sdd:close` 거부.

### 3.4 `/sdd:close`

게이트 확인 직후, push 전에 네이티브 **`/security-review` 1회**(자체 SAST 룰셋 없음). 지적이 나오면
close 하지 않고 `/sdd:verify` 부터 다시 간다. **돌리지 않은 것을 "지적 없음" 으로 적지 않는다.**

문서 갱신(CHANGELOG·session-log·memory)은 **메인 세션이 직접** 한다 — 러너는 문서를 쓰지 않는다.
`specs/NNN/state-snapshot.json` 을 이 시점 1회 기록.
커밋 트레일러 `Task: T003` / `AC: AC-01,AC-03`. PR 본문 필수 절: 스킵 태스크(D-16), adopted 태스크(D-17),
native 승인 고지(D-12), `@DEBT` 스캔 결과. **머지하지 않는다. main 에 push 하지 않는다.**

> **`/sdd:fix` 는 없다.** `a52bfee` 에서 걷어냈다 — 계획 없는 수정은 대화형 편집으로 충분하고,
> 그것을 위해 별도 경로를 유지할 값이 증명되지 않았다.

---

## 4. 디렉토리 레이아웃과 PROJECT 해석

**D-18 (PROJECT 해석).** 상향 `.sdd/` **디렉토리** 탐색을 금지한다. 순서 고정:

```
1. $SDD_PROJECT_DIR (러너가 자식에 주입) — 있으면 이것
2. cwd 에서 위로 `.sdd/.root` **파일** 탐색 → 그 파일이 담은 절대경로
   (.sdd/.root 는 gitignore 대상이므로 워크트리 슬롯에는 절대 나타나지 않는다)
3. 못 찾음 → exit 0  (하네스 미설치 스코프. 문서화된 유일한 fail-open)
```

추가 불변식: 해석된 PROJECT 가 `config.worktree.root` 하위이면 **즉시 DENY**.
`$CLAUDE_PROJECT_DIR` 는 자식 세션에서 슬롯을 가리키므로(F-09) **훅이 절대 신뢰하지 않는다.**

**D-19.** 메모리는 `specs/_memory/`(레포 안, git 추적)가 정본이다. 실제 파일은 둘이다 —
`goals.md`(목표·판정 기준·달성도의 정본)와 `handoff-<날짜>.md`(세션 인수인계).
**파일명을 새로 약속하지 마라.** 예전 설계는 `active-context.md`·`failure-patterns.md`·
`success-patterns.md` 를 이름으로 못박았고 문서 8곳이 그것을 참조했는데 **셋 다 한 번도
존재한 적이 없다** — `/sdd:plan` 의 `history` 렌즈는 없는 파일을 읽고 있었다. 이름을 고정하면
그 이름을 만들 절차가 없을 때 유령 참조가 남는다. 이어받을 것을 가리킬 때는 `handoff-*.md`
중 **마지막**을 쓴다(`events/session.py` 의 `_latest_handoff` 가 그렇게 한다).

---

## 5. `state.json`

경로 `.sdd/features/<feature>/state.json`. **writer 는 러너 1개**(D-20). 쓰기는 `tmp → rename` + `flock`.
훅은 읽기만 하고 `plan_gate` 는 읽지도 않는다.

주요 필드: `schema, feature, slug, title, phase, phase_history[], plan_path, plan_sha256,
review{backend,gates{}}, integration_branch, base_sha, integration_sha,
tasks[], acs[], exec_ac, verify{last_run}, counters{}`.
정본은 `lib/state.py:new_state()` 다 — 이 목록이 코드와 어긋나면 코드가 진실이다.

`phase_history` / `plan_path` / `plan_sha256` 은 **읽는 코드가 없다.** 지워도 게이트는 그대로 돌지만,
close 스냅샷에 커밋되는 유일한 페이즈 전이 증거이자 "어떤 plan.md 본문으로 컴파일했는가" 의 유일한
사후 증거라서 남긴다. **게이트 근거가 아니라 감사용 스냅샷 값**이다.
residue 는 state 에 실리지 않는다 — 정본은 `.sdd/residue/*.json` 파일이고 조회는 그 디렉토리 글롭이다.

태스크 레코드: `tid, title, phase_label, needs[], writes[], verify, tdd, isolation, isolation_source, ac[],
parallel_marked, status, attempts, escalated, lease, slot, task_branch, base_sha, result_ref, merged_sha,
skipped_reason, adopted, tdd_exempt, adopted_evidence, last_error`.
`status ∈ pending|ready|running|needs-rebase|integrating|done|done-unverified|blocked|failed|skipped|adopted`.

AC 레코드: `id, title, class, verify, expect_exit, must_pass, status, evidence, unverified_reason`.

**D-20.** 훅은 `state.json` 을 쓰지 않는다. 이것이 "3 writer"/"5 writer" 모순과, 스케줄러가 메모리 `st` 로
훅 갱신분을 덮어쓰는 lost-update 를 함께 제거한다. `review.*` 는 전부 **파생 캐시**이며 권위는
`specs/*/review/gate-<id>.json` 파일과 plan.md 실측 해시다.

**합법 전이(§5.2)** — `state.TRANSITIONS` 가 정본이다. 아래는 그것을 **누가 실제로 발화하는가**까지 적은 표다.
합법한 것과 실제로 일어나는 것은 다르다.

| 전이 | 합법 | 실제 writer | 비고 |
|---|---|---|---|
| `plan → planned` | ✔ | `events/plan_record.py` (훅 이벤트) | 게이트 A·B approved & 해시 일치 |
| `plan → abandoned` | ✔ | (명시 요청) | |
| `planned → implementing` | ✔ | **아무도 하지 않는다** | `/sdd:build` 는 phase 를 옮기지 않는다. 실측: 성공 완주한 런 뒤에도 phase 가 `planned` 로 남아 있었다 |
| `planned → plan` | ✔ | **아무도 하지 않는다** | stale-approved 는 게이트만 닫고 phase 는 두 채로 남긴다(D-13). 자동 롤백은 합법이지만 발화하는 코드가 없다 |
| `implementing → plan` | ✔ | **아무도 하지 않는다** | 동상 |
| `implementing → verifying` | ✔ | `runner.cmd_verify` — **단 `phase == "implementing"` 일 때만** | 위 칸 때문에 실제로는 거의 발화하지 않는다 |
| `implementing → implementing` | ✔ | `schedule.final_verify()` | `--resume` 이 아니다. **최종 검증 실패를 특정 태스크에 귀속하지 못했을 때**의 되돌림이다(D-32) |
| `verifying → implementing` | ✔ | (verdict FAIL + actionable residue) | |
| `verifying → closing` / `closing → closed` | ✔ | `runner.cmd_close` | |
| `* → abandoned` | ✔ | (명시 요청) | |

> ⚠ `planned → implementing` 을 아무도 발화하지 않는다는 것은 **알려진 gap** 이다(§14). 그 결과
> `implementing → verifying` 도 사실상 죽어 있고, verify 는 phase 를 옮기지 않은 채 verdict 만 기록한다.
> 이것을 "설계대로 돈다" 고 적지 않는다.
>
> ⚠ `planned → plan` 을 아무도 발화하지 않는 것도 같은 등급의 **알려진 gap** 이다. 승인 뒤 plan.md 를
> 고쳐 게이트가 `stale-approved` 가 되어도 phase 는 `planned` 로 남는다. `/sdd:build` 는 그래서
> 선행 조건 표에 `gates_table` 검사를 따로 갖고 있다(`commands/sdd/build.md` §1) — **커맨드 문서의
> 지시일 뿐 훅도 러너도 아니다.** 기계가 막는 것은 **다음 ExitPlanMode** 뿐이고, 셸에서 러너를 직접
> 부르면 stale 인 채로 build 가 돈다. phase 만 보는 다른 소비자도 게이트 상태를 함께 봐야 한다.

---

## 5A. plan.md 4-Part

프론트매터는 `feature / title / status / created / branch / parts_reviewed` 6키다.
삭제된 필드: `type`, `tier`, `master_plan_path`, `cycle`, `target_save_path`, `current_phase`, `current_step`, `steering`.

- **Part 1 — Context & Requirements**: 완료의 SSOT. AC 와 실행 경로 AC.
- **Part 2 — Technical Design**: 영향 파일 표(→ `writes:` 유도 후보), 결정 + 근거, 검토한 대안.
- **Part 3 — Tasks**: 실행 가능한 DAG.
- **Part 4 — Risks & Verification**: 위험/완화/무효화 신호.

**D-48 (AC 바인딩 문법).** `verify:` 단일 쉘 명령(없으면 그 AC 는 `UNVERIFIED`; `must_pass:true` + `UNVERIFIED` = **FAIL**),
`expect_exit:` 정수(기본 0), `class: functionality|contract|regression|security|performance|ux`, `must_pass:`(기본 true).
실행 경로 AC 5줄은 기계 소비된다: `tool_calls_max`/`edits_per_file_max` → 리스 `budget`,
`forbidden_bash` → bash-guard 추가 denylist, `required_verification` → `TASK_RESULT.tests_run[]` 이 비면 결과 거부.

**태스크 라인 문법**: `^\s*-\s*\[[ xX]\]\s*\[(T\d{2,4})\]\s*(\|\|\s*)?(.+?)\s*$`
직후에 2~4칸 들여쓴 `- key: value` 서브키만 허용(`writes` / `needs` / `verify` / `ac` / `tdd` / `isolation`).

**D-50 (문법 축소).** 제목의 경로 표기를 문법에서 삭제했다(정보원은 `writes:` 하나). `writes:` 미기재 시
컴파일러가 `verify:` 의 테스트 경로 + Part 2 영향 파일 표에서 후보를 유도해 **에러가 아니라 확인 질의**를 낸다.
`verify:` 미기재 시 `config.verify.default_for` 의 경로→명령 매핑에서 유도한다.
→ 대다수 태스크가 `- [ ] [T003] || 제목` + `- writes:` + `- needs:` **3줄**로 끝난다.

**D-49. 컴파일러 하드 룰 11개** (8·9 만 경고, 나머지는 에러 = phase 전이 없음):
① 태스크 0개 · ② `||` 마커가 있는데 `writes:` 없고 유도도 실패(**선언되지 않은 write-set 에 병렬성은
부여되지 않는다**) · ③ `needs:` 사이클(경로 전체 출력) · ④ 없는 TID 참조 · ⑤ TID 중복 · ⑥ AC 0개 ·
⑦ `verify:` 가 있는데 `expect_exit:` 파싱 불가 · ⑧ 같은 Phase 의 `||` 두 태스크 `writes` 겹침(**경고** +
런타임 자동 직렬화) · ⑨ 실행 경로 AC 미기재(**경고** + config 기본 budget) · ⑩ Part 3 본문의 어떤 줄이
`^\s*-\s*\[` 로 시작하거나 `[T` 를 포함하는데 확정 정규식에 무매치(줄 번호 + 원문 + 기대 형식 출력) ·
⑪ 인식된 태스크 라인 직후의 들여쓴 `- key:` 중 허용 표에 없는 키(`write:`/`need:`/`verifies:` 오타).

**D-51 (컴파일 요약 강제 출력).** 컴파일은 항상 `{tasks, acs, ignored_lines, warnings[]}` 를 인쇄한다.
하드 룰 1(0개)은 1개만 파싱되면 발동하지 않는다 — 사람이 고친 한 줄이 조용히 사라지고 아무도 그 태스크를
`needs:` 로 참조하지 않으면 **마이그레이션 없는 PR** 이 만들어진다.

---

## 6. Write-set 리스

`.sdd/leases/<feature>__<tid>.json` (원자 쓰기). 필드: `tid, feature, run_id, root(realpath), kind, branch,
base_sha, writes[], isolation, budget{tool_calls, edits_per_file, tool_calls_used, edits{}}, forbidden_bash[],
started_at, heartbeat_at, expires_at`. 시간 필드는 전부 python 이 찍는다.
`heartbeat_at` 은 write-guard 가 budget 카운터를 원자 증가시킬 때 **같은 쓰기에 묶어** 갱신한다.

**D-21 (리스 바인딩 키).** 키는 `cwd` 도 `agent_id` 도 아닌 **`SDD_LEASE` 환경변수**다.
`cwd` 키는 셋이 동시에 깨진다: 팬아웃 에이전트들이 같은 cwd 를 보고하고, Bash `cd` 한 번으로 태스크가
ambient 권한을 훔칠 수 있고, L3 와 ambient 가 항상 모호하다. `agent_id` 는 자식 세션 메인 스레드에 없다(F-11).
셸 상태는 툴 호출 간 유지되지 않고 훅은 셸의 자식이 아니므로 모델이 환경변수를 위조할 수 없다.

**glob 의미론**(러너와 훅이 같은 `lib/leases.py` 를 import 하므로 이중 구현 없음): 구분자 `/`, 대소문자 구분,
OWNER_ROOT 상대. `*` = 한 세그먼트 내, `**` = 0개 이상 세그먼트, `?` = 한 글자, 문자클래스 `[]` 미지원(에러).
`src/auth/**` 는 하위 전부에 매치하고 `src/auth` 파일 자체에는 매치하지 않는다.

write-guard 판정 순서는 [`hooks.md`](hooks.md) §2 에 10단계 그대로 있다.

### 6.3 무조건 deny 목록 (무장 여부·리스 종류와 무관)

```
.claude/**                    ← 전체. 하위를 열거하지 않는다 (아래 이유)
.mcp.json, .mcp/**            ← MCP 서버 정의 = 도구 표면 추가
.sdd/**                       ← state, 리스, 티켓, enforce, config, manifest 전부
specs/*/review/**             ← 승인 레코드 (D-12)
specs/*/verify/**             ← verdict
specs/*/state-snapshot.json
```

**`.sdd/**` 차단에는 구멍이 하나 있었다.** write-guard 가 후킹하는 것은 Write/Edit **도구**라
러너 프로세스가 파이썬으로 직접 쓰는 것은 보이지 않는다. `sdd config set` 이 바로 그 경로다.
그리고 settable 키 중 `bootstrap.command`·`verify.batch`·`verify.final` 은 값이
`subprocess.run(..., shell=True)` 로 **그대로 실행된다**(`schedule.run_verify`).

즉 무장 중인 자식이 `sdd config set verify.final <임의 셸>` 한 줄이면, 그 값을 잠시 뒤
**부모가** 리스 없이 레포 루트에서 실행했다 — 리스 범위·리다이렉션 금지·인라인 스크립트
금지가 한 홉에 우회됐다. `bash_guard` 는 이것을 쓰기로 보지 않는다.

지금은 `runner._assert_not_armed_for_exec_key()` 가 **무장 중 실행형 키 변경을 거부**한다.
키를 뺏지는 않는다 — `sdd init` 이 쓴 config 를 모델이 고칠 수 있어야 한다는 요구가
그대로 있기 때문이다. 무장 여부의 근거는 `.sdd/enforce.json` 이라 자식이 지울 수 없고,
읽지 못하면 거부한다(fail-closed).
그리고 `.claude` / `.sdd` / `.mcp` **디렉토리 자체**를 겨냥한 명령도 거부한다
(`**` 는 1세그먼트 이상을 요구하므로 `rsync -a evil/ .claude/`, `tar -C .claude` 가 glob 을 빠져나갔다).

**하위 열거에서 `.claude/**` 전체로 넓힌 이유.** 런타임 설정 우선순위는
`userSettings < projectSettings < localSettings < flagSettings < policySettings` 라서
`.claude/settings.local.json` 이 `.claude/settings.json` 을 **이긴다.** 거기 `env.SDD_PROJECT_DIR`
한 줄만 넣으면 가드가 엉뚱한 루트를 PROJECT 로 잡아 이 절이 통째로 무력화된다.
`.claude/agents/**`·`.claude/plugins/**`·`.mcp.json` 도 같은 등급의 실행 표면이다 —
**모델이 스스로 도구·훅·에이전트를 늘릴 수 있으면 하네스는 없는 것과 같다.**

대가를 정직하게 적는다: `.claude/{agents,skills,commands}/local/**` 도 **모델이 쓸 수 없다.**
사용자 커맨드·에이전트 추가는 사람이 직접 해야 한다. 이것은 부작용이 아니라 받아들인 비용이다.

같은 이유로 `SDD_PROJECT_DIR` 은 무조건 신뢰되지 않는다: cwd 상향으로 도달하는 `.sdd/.root` 가 있으면
그것과 **일치할 때만** 채택하고, 불일치는 예외 → 게이팅 경로에서 DENY 다.

이 경로들의 유일한 writer 는 러너와 훅이다. `install.sh` / `/sdd:doctor --update` 도 셸에서 직접 쓰므로
이 목록에 걸리지 않는다 — **따라서 예외 규칙이 필요 없다.**

**D-22 (plan-gate 는 순수 판정자).** 초안은 PreToolUse plan_gate 가 `phase: planned` 를 **썼다**. PreToolUse 는
툴 실행 전이므로 사용자가 승인 프롬프트를 거부해도 상태가 넘어갔다. 확정: 전이는 PostToolUse `plan_record` 가 한다.

거부 메시지는 항상 대상·선언 writes·복구 선택지 2개를 인쇄하고, 무장 오탐 메시지는 반드시 **`sdd build --abort`** 를 인쇄한다.

---

## 7. 안전 바닥과 bash-guard

**D-23 (등급 불변 안전 바닥).** `SDD_AUTONOMY` 를 **읽지 않으며** 등급 분기 **이후에** 무조건 실행된다.
테스트가 소스 순서를 단언한다.

**D-24 (파싱 후 판정 — 리터럴 매칭 폐기).** 리터럴 목록은 `git push -f origin HEAD:main`, `git push origin +feat:main`,
`git -C . push`, `PAGER=cat git push`, `gh pr merge --admin`, `git update-ref refs/heads/main` 을 전부 통과시켰다. 확정:
세그먼트 분할(`;` `&&` `||` `|` 개행 `$(` 백틱) → `shlex.split`(실패 = DENY) → `VAR=value`/`env` 접두사 소비 →
base64/eval/exec/`sh -c` 로 감싸인 세그먼트는 DENY(검사 불가 = 거부) → 세그먼트별 판정
(git 전역 플래그 소비 후 서브커맨드·refspec 해석, `gh pr merge`, `rm -rf`, `curl|sh`, 시크릿 경로 읽기 …).

**검사 불가 = 거부**를 파서 단계까지 밀어 넣었다: 프로세스 치환 `<(…)`/`>(…)` 은 `/dev/fd/N` 이라는
**실인자**가 되어 인자 개수 자체를 바꾸므로 토큰화 단계에서 끊고, 토큰 **내부**의 명령 치환
(`HEAD:$(echo main)`, 백틱)도 같다. 셸이 나중에 펼칠 것이 남은 refspec(`{}` `$` 백틱 역슬래시 개행),
`git -c alias.x=…`(서브커맨드 판정 우회), `--git-dir`/`--work-tree`(판정 대상 레포 교체)도 전부 거부다.

**D-24a (모델링 불가 = 거부 — 흉내의 backstop).** 안전 바닥은 전부 `shparse` 의 `segments()` 결과와
`classify()["tool"]` 에 키잉된다. **파서가 bash 를 잘못 흉내 내면 바닥 전체가 무력화된다** — 실측으로
두 가지 실패 방식이 확인됐다: 명령이 세그먼트에서 **사라지거나**(줄 단위 전처리가 인용·주석 상태를
줄 사이로 잇지 않았다), 명령이 **다른 도구로 보이거나**(`env -u FOO git push` → `tool='FOO'`).
개별 흉내 결함을 다 고쳐도 bash 흉내는 끝나지 않는다. 끝낼 수 없다면 **틀리는 방향이라도 안전해야**
한다. 확정: 흉내 낼 수 있는 것은 흉내 내고, **못 하는 것은 해석하지 않고 거부한다.**

`shparse.UnmodelledSyntax` 는 `TokenizeError` 의 서브클래스다 — 호출자의 기존 `except TokenizeError`
가 수정 없이 이것을 잡아 DENY 로 접으므로 **배선 변경이 0이고 회귀 위험이 없다.** 현재 접는 구문 3종:

| 구문 | 왜 흉내 낼 수 없나 | 다시 쓰는 법 |
|---|---|---|
| `$'…'` ANSI-C 인용 | 셸은 `$'\x2eclaude'` 를 `.claude` 로 펴는데 파서는 `$\x2eclaude` 리터럴로 읽어 §6.3 경로 매칭을 통째로 놓친다. `.claude/settings.local.json` 은 project settings 를 이기므로 그 한 경로가 가드 전체의 해제 수단이다 | 평문 따옴표 |
| `env -S` / `--split-string` | 문자열을 **명령으로 다시 파싱**한다. 충실히 흉내 내려면 파서를 그 문자열에 재귀 호출해야 하고 그 경계에서 또 틀린다 (`bash -c` 를 `wrapped` 로 접는 것과 같은 종류) | `env` 없이 명령을 그대로 |
| 모르는 `env` 옵션 | 값을 받는지 알 수 없다. 어느 쪽으로 가정해도 도구를 한 칸 틀리게 찾고, 그러면 바닥이 키로 삼는 `tool` 이 틀린다 | 알려진 옵션(`-u -C -a --unset --chdir --argv0` / `-i -0 -v --ignore-environment …`)만 쓴다 |

**해석하지 않는 것이 결정의 핵심이다.** `$'…'` 를 펴려면 `\x`·`\u`·`\0` 이스케이프 전체를 구현해야
하고, 그 구현이 틀리는 순간 **다시 fail-open** 이다 — 지금 닫는 결함과 정확히 같은 종류의 위험을
새로 만든다. 거부는 틀릴 여지가 없고 대가는 "평문으로 다시 쓴다" 한 번의 마찰뿐이다.

**한계를 정직하게 적는다.** backstop 은 **자기가 모른다는 것을 아는** 구문만 막는다. "모르는 줄도
모르는" 구문은 여전히 통과한다 — 이 위험은 줄어들 뿐 사라지지 않는다. 무효화 신호는 정당한 명령이
하루에 두 번 이상 막히는 것이고, 그때는 `$'…'` 를 해석하는 쪽으로 설계를 다시 본다.
복구 경로는 `sdd-troubleshooting` §3.2 에 있다.

**D-25 (Bash 쓰기 우회 차단 — 도구 열거에서 경로 판정으로).** write-guard 는
`Write|Edit|MultiEdit|NotebookEdit` 만 매칭하므로 `printf … > path`, `sed -i`, `tee`,
`python -c "open(...,'w')"` 는 애초에 가드를 거치지 않는다.

초안은 "쓰기 도구 allowlist"(`tee`/`cp`/`mv`/`dd`/…)로 대상 경로를 골랐다. **그 방향으로는 이길 수 없다** —
`python3 -c`, `perl -e`, `node -e`, `awk 'BEGIN{…>file}'`, `find -exec cp`, `rsync`, `tar -C`, `patch`, `ed`,
`git checkout -- <path>` 가 전부 목록 밖으로 빠져나갔다. 확정: **세그먼트의 모든 비플래그 토큰**(+ 리다이렉션
대상 + 인용부호 안에 박힌 하네스 경로 조각)을 경로 후보로 보고 §6.3 에 걸리면 거부한다.

- 결과로 **읽기 전용 명령도 거부된다**: `cat .sdd/features/f/state.json`, `grep -r x .claude/hooks`, `ls .sdd`.
  이것은 허용되는 방향의 오탐이다(거부 사유가 인쇄되므로 모델은 `sdd status --json` 을 고른다).
- 인터프리터 인라인 스크립트(`-c`/`-e`)는 **무장 여부와 무관하게** 안전 바닥에서 접는다.
  예전에는 ④쓰기형 셸 구문에 있어 무장 중에만 막히는 약한 계약이었다.
- 시크릿 경로도 도구가 아니라 **경로**로 판정한다(`openssl rsa -in ~/.ssh/id_rsa` 가 READERS 밖이었다).
- 예외는 `SDD_EVIDENCE_DIR` 하위로의 리다이렉션(증거 사다리)뿐이다.

**D-26 (자율성 2등급).** `SDD_AUTONOMY ∈ assist | auto`. `semi` 삭제.
차이는 CEILING(1 vs config), goal 루프 무장 허용, L3 에스컬레이션 확인, PR 생성 확인뿐이다.
**PR 머지는 양쪽 다 없고, 안전 바닥 6항은 양쪽 다 전부 적용된다.**

---

## 8. 격리 티어와 워크트리 풀

**D-27 (티어 재정의).**

| 티어 | 실행 위치 / 쓰기 | 테스트 | 용도 |
|---|---|---|---|
| **L0** | 메인 체크아웃, `SDD_LEASE` 미주입 → **모든 Write DENY** | 없음 | 쓰기가 없는 조사·요약 (P1 리서치 렌즈 등) |
| **L1** | 전용 pool 슬롯, 리스 강제 | 병렬 안전 스위트만 | 구현 태스크 **기본값** |
| **L2** | 전용 pool 슬롯, 리스 강제 | `_test.json` 배타 리스 뒤로 직렬화 | docker/DB 의존 스위트 |
| **L3** | 메인 체크아웃(통합 브랜치), 단독, `root` = PROJECT | 자유 | 락파일·의존성, 마이그레이션, 리포 전역 리네임, 3회 충돌 에스컬레이션 |

L0 의 read-only 성질이 **프롬프트가 아니라 리스 부재로** 강제된다.
→ 그 결과 **L0 태스크에는 `||` 를 달 수 없다**(하드 룰 2: writes 가 없으면 유도도 실패). '읽기 전용이니 당연히
병렬 안전'이라는 직관과 반대다. writes 없는 태스크는 항상 경고 1건을 동반한다.

**D-28 (티어 계산 — 경로 휴리스틱 → 수집 증거).** `isolation:` 명시 → 그것이 이김 / writes 없음 → **L1 + 경고** /
`shared_build_paths` 교집합 → L3 / **픽스처 스캔**(정적 스캐너 결과 ∩ `docker_fixture_names` ∩ 태스크 소유 파일)
→ L2 / 히트 경로에 루트 `conftest.py`(깊이 ≤2) 가 있으면 `docker_test_default`(기본 L2) / 그 외 L1.
스캔 실행 실패는 **L2 로 보수적 강등 + `degradations` 기록**이다.

**D-28a (계산 시점과 증거 흐름 — 002 실측 정정).** 티어는 **`plan-compile` 시점**에 계산돼 태스크의
`isolation` 과 `isolation_source` 에 박힌다. build 시점이 아니다 — 사람이 계획을 승인할 때 병렬성이 보여야 한다.
계산은 순수 함수와 파일시스템 증거로 **분리**돼 있다:

```
cmd_plan_compile (lib/runner.py)
  └─ _isolation_evidence(ctx)            파일시스템을 보는 유일한 지점
       └─ _docker_fixture_scan(ctx, per_name=200)   tests/·test/·src/ 를 걷고 `\b이름\b` 로 매칭
       → {"scanned": bool, "docker_fixtures": {이름: [rel 경로]}, "truncated": bool, "error": str|None}
  └─ plan.compile(md, config, evidence=…)          여전히 순수 함수 (FS 접근 없음)
       └─ plan.isolation_for(task, cfg, evidence) → (level, source)
            declared / computed:no-writes / computed:shared-build-path:<글롭> /
            computed:docker-fixture:<이름> / computed:docker-default / computed:default /
            computed:no-evidence / computed:fixture-scan-off / computed:scan-failed
```

세 가지를 **구분한다**. ① `fixture_scan: false` → 규칙 3·4 를 끔 → L1 + 경고, ② 증거 부재(`--no-write`
미리보기는 트리를 걷지 않는다, 단위 테스트) → 규칙 3·4 건너뜀 → L1 + 경고, ③ 증거 수집 **실패**(예외·truncated)
→ L2 강등 + `degradations`. 부재와 실패를 뭉개면 미리보기 한 번에 전 태스크가 L2 가 된다.

**계산은 `L0` 를 내보내지 않는다.** `_dispatch` 는 `L3` 만 특별 취급하고 L0/L1/L2 는 전부 같은 경로(풀 슬롯 +
리스)를 타므로, `writes` 없음을 L0 로 적으면 **기록만 L0 이고 동작은 L1** 인 거짓 티어가 된다(반-목표 "자기 신고
티어" 와 같은 결함 유형). L0 는 `isolation:` 으로 **선언**할 때만 나오고, L0 의 런타임 배선(리스 부재 → 모든
Write DENY)은 아직 별개 feature 다 — 위 D-27 표의 L0 행은 **선언된 L0 의 목표 동작**이지 계산 결과가 아니다.

**D-29 (슬롯 고정).** `git checkout -B` 는 "already checked out" 가드를 우회해 두 슬롯이 같은 브랜치를
가리키게 만든다(F-18). 확정: ① 슬롯은 태스크 생애 동안 고정(`state.tasks[].slot` 이 권위),
② `pool.free(tid)` 는 반드시 `checkout --detach` 를 먼저, ③ `claim` 은 `worktree list --porcelain` 을 파싱해
목표 브랜치가 다른 워크트리에 매여 있으면 **하드 에러**.

슬롯 재활용은 `checkout --detach` → `checkout -B task/<feature>/<TID> <base_sha>` →
`clean -xdf -e .venv -e .env …` → 락파일 해시 불일치 시 부트스트랩 재실행이다.
`UV_CACHE_DIR` 는 공유하고 `UV_PROJECT_ENVIRONMENT` 는 **슬롯 로컬 고정**이며 `.venv` 를 심링크하지 않는다.

**D-30 (compose 스택 정체성 고정).** 배타 리스만으로는 슬롯 간 스택 정체성·호스트 포트를 조정하지 못해
두 번째 스택이 `port is already allocated` 로 죽는다. 확정: test-lease `run` 이 항상
`COMPOSE_PROJECT_NAME=sdd_<feature>` 를 주입해 모든 슬롯이 동일 단일 스택을 공유하고(동시성이 1로 묶여 안전),
release 경로와 stale 회수 **양쪽**에서 `teardown_cmd` 를 실행하며, `/sdd:doctor` 가 고아 `sdd_*` 스택을 검사한다.
test-lease 경로는 전부 PROJECT 절대경로로 해석한다 — 슬롯 상대 경로를 쓰면 슬롯마다 자기 `_test.json` 을 만들어
배타 리스가 아무것도 배타하지 못한다.

---

## 9. DAG 스케줄러

`lib/schedule.py`. 배리어 최소화가 유일한 설계 목표다. 루프: admission(결정적 `(round, TID)` 순서, CEILING 상한,
L3 배타, write-set disjoint) → **첫 완료를 기다림**(웨이브 배리어 아님) → 직렬 통합(인라인) → 반복 →
마지막에 최종 독립 검증. `finally` 에서 disarm + 리스 전량 해제 + 풀 GC.

**D-31 (통합 게이트는 관측값으로 판정한다).** `result.files_written` 은 **에이전트 자기 신고**이고 Bash 로 쓴
파일은 신고에서 빠진다. 확정: `git diff --name-only`(+`status --porcelain -uall`)로 만든 **관측 집합**만
판정 근거이며, `files_written` 은 표시용으로 남기되 관측값과 다르면 그 자체를 finding 으로 기록한다.

**D-32 (최종 검증 실패의 귀속).** import 그래프를 통한 교차 파손(두 writes 는 disjoint 이고 각 슬롯의 verify 는
통과하는데 통합 후에만 깨지는 경우)은 최종 패스에서만 드러난다. 확정: 최종 `--fresh` 실패 → 머지 커밋 범위에서
`git bisect run` → 특정되면 그 태스크를 requeue → 불가/무결정이면 residue `final-verify-unattributed` +
후보 태스크 전부 나열 + `phase → implementing`.

**D-33 (되돌림은 revert, `reset --hard` 금지).** `reset --hard` 는 메인 체크아웃의 추적 파일 수정분을 정의상
폐기한다(F-16). 되돌림은 `git revert -m 1 <merge_sha> --no-edit` 뿐이고, `/sdd:build` Boot 는 워킹트리 clean 을
하드 요구하며, bash-guard 도 메인 체크아웃의 `git reset --hard` 를 DENY 한다.

**D-34.** 충돌은 **LLM 이 해결하지 않는다.** 리스가 강제되므로 텍스트 충돌은 곧 "선언된 write-set 이
불충분했다"는 신호다. AC 로 경계 지어진 작은 태스크를 새 베이스에서 재실행하는 편이 더 신뢰·감사 가능하다.
`requeue` 는 attempts ≤2 면 같은 슬롯 재디스패치, 3회에서 **L3 승격 1회**, 그 뒤에도 실패하면 `failed` + residue —
그리고 **DAG 의 나머지는 계속 진행한다**(전체 중단 아님).

**D-35.** 통합 후 검증은 태스크 자기 `verify:` 스코프, 페이즈 끝에 1회 전체 독립 패스(`--fresh`).
매 머지마다 풀 스위트를 도는 것은 처리량 킬러다.
**D-36 (CEILING).** `min(config.concurrency.max, pool.size, nproc-2, rate_headroom)`. clamp 되면
`degradations.json` 과 화면 양쪽에 남긴다.
**D-37 (재개는 파일로만).** 세션 간 재개는 `state.json` + residue 로만 이루어진다. admission 순서가 결정적이므로
재개가 같은 순서를 재현한다.

---

## 10. 검증 스냅샷 — **없다**

`tree_key` 로 배치 결과를 캐시해 재사용하는 서브시스템(D-38)은 **설계 문서에만 있었고 코드에 들어온 적이 없다.**
`lib/snapshot.py` 는 존재하지 않고, `.sdd/verify/<tree_key>/` 도 만들어지지 않으며, 리포트의 `tree_key` 는
writer 가 없어 항상 `null` 이었다(specs/001·002·003 의 verify 리포트 6건 전부 `"tree_key": null`).
그 `tree_key` 키는 리포트·`verify.last_run`·baseline 에서 제거했고, `sdd init` 이 만들던 빈
`.sdd/verify/` 디렉토리도 걷어냈다 — 항상 `null` 인 키와 아무도 쓰지 않는 디렉토리가
"캐시가 있다"는 오해의 유일한 근거였다.

**검증은 매번 실제로 실행한다.** 재사용 판정도, 신선도 조건도, 인용 의무도 없다 —
있지도 않은 캐시의 규약을 여기 적어 두면 다음 사람이 그 캐시가 있다고 믿는다.

되살릴 때 다시 읽어야 할 근거는 F-15(연속 편집 시 `porcelain=v2` 가 바이트 동일해진다)와
F-19(미추적 디렉토리 엔트리)다. 그때 `git diff HEAD` 레그와 미추적 레그가 왜 필수인지도 거기 있다.

---

## 11. Goal 루프 — **없다**

`a52bfee` 에서 무인 goal 루프와 Stop/StopFailure 훅을 통째로 걷어냈다.
자율 실행은 값을 보기 전에 넣을 것이 아니라는 판단이었고, 그 판단은 유지된다.

여기 있던 D-39 ~ D-42(`stop_hook_active` 미사용, `stopReason` 부재, 컨텍스트 주입,
완료 문장의 무권한)는 **Stop 훅이 존재할 때의 결정**이었다. 되살릴 때 다시 읽어라 —
근거가 된 실측은 `runtime-facts.md` 의 F-12 · F-13 · F-14 에 그대로 남아 있다.

무인 실행의 안전 바닥(비용 상한 없이 자식을 띄우지 않는다)은 사라지지 않았다.
실제로 자식을 여럿 띄우는 것은 `build` 이므로 그 검사는 `cmd_build` 맨 앞으로 옮겼다.

---

## 12. 소유권 / 업데이트 / 예산

**D-43. 업데이트 규칙**(`/sdd:doctor --update`), 파일 단위:

```
current_sha == deployed_sha  → 사용자가 안 건드림 → 덮어쓰고 두 sha 갱신, mode 재적용
current_sha != deployed_sha  → 사용자 수정본 → 절대 안 건드림. <path>.sdd-new 로 병기 후 리포트
템플릿에서 사라진 managed 파일 → deployed_sha 일치할 때만 삭제. 불일치면 남기고 보고
user_zones 하위 → 어떤 경우에도 삭제/수정 금지
```

**이 규칙의 마지막 줄은 오늘 발동하지 않는다.** `install.sh` 는 매니페스트에 `repo_user_zones`
(레포 상대: `.sdd/config.json`·`CLAUDE.md`·`specs/**` 등)를 쓰는데 `doctor._manifest_drift`/`cmd_update`
는 `user_zones` 를 읽는다 — **키 이름이 다르다.** 게다가 `files[]` 는 전부 config 디렉토리 상대의
관리 파일이라 어느 zone 목록과도 겹치지 않는다(실측 `user_modified` 0건). 즉 사용자 소유 경로는
zone 규칙이 아니라 "매니페스트에 애초에 들어가지 않는다" 로 보호되고 있다. 두 이름을 하나로
합치는 것은 매니페스트 스키마 변경이므로 schema 를 올릴 때 함께 정한다.

**D-44.** 소유권은 접두사가 아니라 **디렉토리**로 표현한다(`sdd/` vs `local/`). 배포 템플릿 트리는 `local/`
경로를 **포함해서도 안 된다** — `tests/test_template_tree.py` 가 단언한다.
**D-45.** `install.sh` 는 mode 비트를 보장하고(`chmod 755` on 훅 디스패처·러너·스크립트) manifest 에 기록한다.
v1 에는 이 항목이 없었고, 실제로 `context-bar.sh` 가 `-rw-r--r--` 인 채 command 로 등록되어 있었다.

**D-46 (항상 로딩 예산, 기계 검사).** `CLAUDE.md` 4,000 B + 스킬 description 합 2,000 B + 커맨드 description 합
1,500 B + 에이전트 description 합 700 B + SessionStart 주입 2,000 B = **상한 10,500 B**.
초안의 24,000 B 상한은 실측 추정 11,000 에 2.2배 여유가 있었다 — **한 번도 FAIL 하지 않는 게이트는 장식이다.**

**D-47 (채택 비용 게이트).** `/sdd:doctor` 가 두 번째 수를 계산한다: `/sdd:init` 부터 첫 PR 까지 사용자가 읽어야
하는 줄 수 ≤ **400**(README Quickstart 절 + `<!-- sdd:required-reading -->` 마커가 있는 `docs/*.md` + 커맨드 파일 수).
초과 시 WARN. **MoAI 가 버려진 이유는 토큰이 아니라 이해 비용이었고, 토큰만 줄이는 것은 같은 실패의 반복이다.**

---

## 13. 절대 하지 않는 것 (반-목표 26)

SPEC/EARS/GEARS/`@TAG` 추적성 체계 · TRUST-5 같은 니모닉 묶음 게이트 · 다중 파일 SPEC 코퍼스 ·
Go 바이너리/컴파일 산출물 · Workflow JS 제어 평면 · 20단계 번호 파이프라인 · `[HARD]` 반복과 grep 으로 찾는 산문 ·
fail-open 게이트(유일 예외: `.sdd/.root` 부재) · 트랜스크립트 고고학 · `jq` 의존 · `~/.claude/` 전역 설치 전제 ·
미설치 플러그인을 중심에 두기 · LLM 3-way 충돌 해결/LLM 산술/5번째 메타 저지 · 태스크마다 의존성 새로 설치 ·
main 직접 push 와 티어별 머지 특권 · 자가진화 자동 적용 루프 · `.moai/` 자동 임포트 컨버터 ·
Part N 리뷰 대기 중 Part N+1 선행 작성 · 모델의 완료 문장을 제어 신호로 쓰기 · 모델이 자기 승인 레코드 쓰기 ·
`git reset --hard` · 자기 신고 write-set 을 통합 게이트 근거로 쓰기 · 항상 로딩 `rules/` 디렉토리 ·
자기 신고 티어로 게이트 우회 · 계산된 세리머니 티어링 · `specs/_steering/`.

---

## 14. 문서와 실제 코드가 어긋난 지점 (실측 정정)

이 절은 **문서를 코드에 맞추기 위해** 존재한다. 각 항목은 웨이브 0~6 구현 중 실측으로 확인됐다.

**규모 수치는 여기 적지 않는다.** 파일 수·줄 수·검사 건수는 커밋마다 바뀌므로 문서에 복사하면 즉시 썩는다
(실제로 전부 썩어 있었다). 세고 싶으면 `git ls-files | wc -l` · `wc -l` 로 직접 세고,
예산·채택 비용은 `sdd doctor` 가 인쇄하는 값이 정본이다.

| 항목 | 설계 문서 | 실제 코드 |
|---|---|---|
| `verify.last_run.verdict` | `"PASS"` 문자열 + `fresh: true` | **aggregate 판정 dict 전체**. `fresh` 키는 없다. `aggregate.gate_allows_close` 는 dict 가 아니면 즉시 False |
| `state.exec_ac` | 스키마에 없음 | `plan-compile` 이 추가한다 |
| 태스크 `base_sha` / `tdd_exempt` / `adopted_evidence` | §5 예시에 없음 | 스케줄러 requeue(D-34)와 D-17 이 요구해 추가됐다. AC 에는 `unverified_reason` 이 추가됐다 |
| `planned → implementing` 전이 | `/sdd:build` 시작 시 발화 | **어떤 코드도 발화하지 않는다.** `implementing` 을 쓰는 유일한 지점은 `schedule.final_verify()` 의 귀속 실패 되돌림이다. 그 결과 `cmd_verify` 의 `implementing → verifying` 도 사실상 죽어 있다 (§5 표 참조) |
| `/sdd:build` 의 phase 게이트 | 러너 선행 조건 | **러너에 없다.** phase 검사는 `commands/sdd/build.md` 산문뿐이고, 러너가 강제하는 것은 pre-flight 4건이다 |
| 태스크 `started_at` / `finished_at` | 있음 | `_merge_tasks` 의 보존 키 목록에는 있지만 **세터가 없다** |
| CEILING 계산 시점 | `pool.ensure` 이전 1회 | 첫 런은 `pool.size == 0` 이라 CEILING 이 0(교착)이다. **2단계**로 계산한다: pool 항 없이 1차 → `ensure` → 실제 슬롯 수로 2차 |
| 집계 전순서 | 5단계 | **3단계**. 저지 유래 단계(null-judge·zero-score·critical-finding·harmonic-mean)는 저지 패널과 함께 걷어냈다 — `judges=[]` 아래서 도달하지 못하는 코드였다. 남은 것은 `must-pass-fail` · `must-pass-inconclusive` · `ac-only`. 정본은 `aggregate.PRECEDENCE` |
| `config.verify.final` | 스키마에만 존재 | `DEFAULT_CONFIG` 와 `config.json.tmpl` 양쪽에 실재한다. 기본값 `"uv run pytest -q"`. 러너 경로에서는 `verify.final` → 배치 첫 항목 순으로 결정된다 |
| 러너 파일 구성 | `sdd` 단일 파일 | `sdd`(인자 파싱·루트 해석·detach/watch·디스패치) + `lib/runner.py`(`cmd_*` 조립) + `lib/doctor.py`(설치 검사 + D-43) 셋으로 나뉜다. 분할 이유는 의존 방향이 다르기 때문이다 — `cmd_*` 는 프로젝트 **상태**를, doctor 는 **설치 자체**를 본다 |
| `_ambient.json` 리스 | 초안에 존재 | 삭제됐다. 환경변수 키를 쓰므로 "메인 세션의 리스" 개념이 필요 없다 |

**새 공개 API 3개** — `project.default_config() -> dict`(DEFAULT_CONFIG 깊은 복사. `dict(project.DEFAULT_CONFIG)`
는 얕은 복사라 중첩 절이 전역 상수와 같은 객체가 되어 호출자가 한 번만 mutate 해도 프로세스 전역 기본값이
오염된다 — 회귀 테스트로 고정됨), `project.rel(root, path) -> str`, `project.plannotator(root) -> bool`
(plannotator 판정의 유일한 진입점. 이전에는 러너 쪽과 세션 쪽 두 구현이 실제로 갈려 `SDD_PLANNOTATOR=0` 에서
서로 다른 답을 냈다).

**설계상 확인된 fail-open 3곳** — ① `.sdd/.root` 부재(하네스 미설치) → 모든 게이트 통과,
② `enforce.json` 부재(비무장) → write-guard 가 리스 검사 없이 통과(D-09 그 자체),
③ 세션 active-feature 부재 → plan-gate 가 '비-SDD plan' 으로 통과.
`/sdd:doctor` 는 ②를 잡지만 ③은 잡지 않는다.

**실증 상태의 정본은 README 의 「검증된 것과 아직 아닌 것」 절 하나다.** 3단계 구분(① 실행으로
확인됨 / ② 한 번 관측했으나 현재 코드로 재확인하지 않음 / ③ 미실증)과 각 단계에 무엇이 들어가는지는
거기서 읽어라 — **여기에 복사하지 마라.** 예전에는 이 자리가 3단계를 통째로 다시 나열했고, 그것은
"정본은 저기" 라고 말하면서 사본을 드는 형태였다. 그 사본이 실제로 낡았다(제거된 저지 패널을
계속 설명하고 있었다).

`**②를 ①로 옮겨 적지 마라.**` 는 규칙만 여기 남긴다 — 재실행하고 그 출력을 근거로 옮겨야 한다.
