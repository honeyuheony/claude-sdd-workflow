---
description: 세션 시작 — 진행 중 작업과 맥락을 복원한다.
---

# /sdd:session-start — 복원 3단계

새 세션을 시작한다. 상태의 출처는 대화 이력이 아니라 **파일과 러너**다.
등재 기준과 형식의 단일 소스는 `sdd:session-protocol` 스킬이다.

## 0단계: 프로젝트 환경 감지

```bash
git rev-parse --is-inside-work-tree 2>/dev/null
.claude/hooks/sdd/sdd doctor
```

- git 레포가 아니면 하네스가 성립하지 않는다. 그 사실만 알리고 멈춘다.
- `doctor` 의 `summary.fail` 이 0 이 아니면 **복원보다 먼저** FAIL 항목을 보여준다.
  `self-test` 가 FAIL 이면 이 세션 동안 아무것도 강제되지 않는다.

## 1단계: 진행 중 작업 탐지

```bash
.claude/hooks/sdd/sdd status --json
```

`find specs -name plan.md` 로 프론트매터를 훑지 않는다.
`status: In-Progress` 같은 문자열 필터는 대소문자 하나에 조용히 실패한다.

읽는 것: `feature`, `phase`, `parts_table`, `tasks.total/done/list[]`, `verify.last_run`,
`residue`, `goal`, `armed`, `degradations[]`.

**진행 중 작업이 있으면** 이렇게 표시한다:

```
진행 중인 작업:
- [{feature}] phase={phase}, tasks {done}/{total} / 브랜치: {branch}
  계획: specs/{NNN-feature}/plan.md
```

여러 개면 전부 나열하고 묻는다. **자동 선택하지 않는다.**
> "어떤 작업을 이어서 할까요? (번호 입력 또는 '새 작업')"

`feature 를 해석할 수 없다` 로 실패하면 후보(`detail.candidates`)를 그대로 보여주고
`--feature NNN-slug` 로 다시 부른다.

**진행 중 작업이 없으면:**
> "오늘 어떤 작업을 할까요?"

## 2단계: 세션 컨텍스트 복원

선택된 feature 에 대해 순서대로 읽는다.

1. **`specs/NNN-*/session-log.md`** — 마지막 세션 항목
   ```
   마지막 세션 (YYYY-MM-DD):
   - 완료: T003 인증 서비스, T004 인증 테스트
   - 이월: T005 권한 관리 (사유: Redis 연결)
   - 다음 TODO: T005 재개, T006 시작
   ```
2. **`sdd status --json`** — 미완 태스크, 마지막 verify verdict(+증거 경로), 미소비 residue 수
   ```
   미완료 태스크: 8/20 (60% 완료)
   다음 태스크: [T005] 권한 관리 — src/services/auth.py
   마지막 판정: PASS (specs/NNN/verify/r_xxx.json)
   ```
3. **`specs/_memory/failure-patterns.md`** — **최근 3건**
   ```
   최근 실패 패턴:
   - plan.md 저장 전 구현 시작
   - pyproject.toml 직접 편집 후 uv.lock 미갱신
   ```

미소비 residue 가 있으면 최신순으로 보여준다. `exit_kind: stagnation` 이면
**같은 접근을 다시 시도하지 않는다** — 3-Failure Rule 경로로 간다.
`goal.state` 가 `unknown-exit` 면 이전 세션이 런타임 캡에 걸려 강제 종료된 것이고 residue 가 없다.

## 3단계: 브랜치 상태 확인

```bash
git branch --show-current
```

plan.md 프론트매터의 `branch` 와 비교한다. 불일치하면 **경고하고 묻는다. 자동 전환하지 않는다.**

> "plan.md는 `{plan_branch}`를 가리키지만 현재 `{current_branch}`에 있습니다. 브랜치를 전환할까요?"

## 4단계: active-context.md 복원

`specs/_memory/active-context.md` 에서 해당 feature 섹션(`## <feature>`)을 읽어 3섹션을 표시한다:

- **현재 초점**: 진행 중 plan / phase / 태스크
- **최근 변경**: 최근 의도 단위 변경 1~3건
- **다음 단계**: 후속 작업 체크리스트

기계가 쓴 `- 마지막 세션 종료:` / `- 진행:` 두 줄은 훅 소유다. 참고로만 읽는다.

**섹션이 없으면:**
> "active-context.md에 이 feature 섹션이 없습니다. 신규 생성하시겠습니까? (자동 생성 X — 사용자 명시 후 작성)"

## 하지 않는 것

- 사용자 서술 슬롯을 추측으로 채우지 않는다.
- 브랜치를 자동 전환하지 않는다.
- 복원했다고 곧바로 구현을 시작하지 않는다. 다음은 `/sdd:build` 또는 `/sdd:plan` 이다.
