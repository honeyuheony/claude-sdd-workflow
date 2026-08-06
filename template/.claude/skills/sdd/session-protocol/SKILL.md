---
name: session-protocol
description: 세션 복원·종료 절차와 specs/_memory 등재 기준. /sdd:session-start · session-end 에서 참조한다.
---

# Session Protocol

세션 사이에 무엇을 넘기고 무엇을 남기지 않을지의 규칙.
메모리는 **`specs/_memory/` 가 정본**이다(레포 안, git 추적).

```
specs/_memory/
├── active-context.md      ← feature별 섹션 배열. 단일 스냅샷이 아니다
├── failure-patterns.md    ← 교훈만
└── success-patterns.md    ← 교훈만
```

`~/.claude/projects/<proj>/memory/` 는 미러일 뿐이다. 정본이 아니다.

---

## 1. 복원 (세션 시작)

상태의 출처는 대화 이력이 아니라 **파일과 러너**다. 순서대로 3단계.

### 1단계 — 진행 중 작업 탐지

```
sdd status --json
```

`find specs -name plan.md` 로 프론트매터를 훑지 않는다.
`status: In-Progress` 같은 문자열 필터는 대소문자 하나에 조용히 실패한다.
러너가 state.json 을 읽어 정규화된 JSON 을 준다.

여러 feature 가 있으면 전부 나열하고 사용자에게 묻는다. 자동 선택하지 않는다.

### 2단계 — 컨텍스트 복원

| 소스 | 읽는 것 |
|---|---|
| `specs/NNN-*/session-log.md` | 마지막 세션 항목 (완료 / 이월 / 발견사항 / 다음 TODO) |
| `sdd status --json` | 미완 태스크 목록, 마지막 verify verdict, 미소비 residue 수 |
| `specs/_memory/failure-patterns.md` | 최근 3건 |
| `specs/_memory/active-context.md` | 해당 feature 섹션의 3슬롯 |

### 3단계 — 브랜치 일치 확인

```
현재 브랜치: $(git branch --show-current)
plan.md 브랜치: {frontmatter.branch}
```

불일치하면 **경고하고 사용자에게 묻는다.** 자동으로 전환하지 않는다.

> "plan.md 는 `{plan_branch}` 를 가리키지만 현재 `{current_branch}` 에 있습니다. 전환할까요?"

### 미소비 residue

`consumed_at == null` 인 residue 가 있으면 최신순으로 보여준다.
`blocking` 항목 상위 몇 개가 작업 큐로 주입된다. `optional` 은 자동 라우팅되지 않는다.
`exit_kind: stagnation` 이면 **같은 접근을 다시 시도하지 않는다** — 3-Failure Rule 경로로 간다.

---

## 2. 종료 (세션 끝)

### 2A — 상태 동기화

- plan.md Part 3 의 완료 태스크를 `[x]` 로 표시한다.
- `session-log.md` 에 이번 세션을 **append** 한다(덮어쓰지 않는다).

```markdown
## Session: YYYY-MM-DD HH:MM

### 완료
- [T003] 인증 서비스 구현 — 테스트 5/5 통과

### 미완료/이월
- [T005] 권한 관리 — 사유: Redis 연결 이슈

### 발견사항
- {중요한 기술적 발견이나 의사결정}

### 다음 세션 TODO
- [ ] T005 재개
```

프론트매터 `status` 는 파생값이다. 손으로 맞추더라도 게이트에는 영향이 없다.

### 2B — AC 기반 완료 평가 (증거 동반)

plan.md Part 1 의 각 AC 를 순회해 판정한다. **판정마다 증거를 붙인다.**

```
AC-01: 만료 토큰 자동 갱신 — PASS
       uv run pytest tests/auth/test_refresh.py -q → exit 0
       .sdd/evidence/r_9a1c/ac-01.log (tail 12줄 인라인)
AC-02: 재발급 실패 시 401 — PARTIAL (T005 미완료)
AC-03: 감사 로그 기록 — NOT STARTED
전체: 1/3 AC
```

증거 없는 PASS 는 PASS 가 아니다. `UNVERIFIED` 로 적는다.

### 2C-1 — active-context.md 갱신 (사용자 입력 기반)

사용자에게 **3 슬롯** 입력을 요구한다:

- **현재 초점**: 진행 중 plan / Phase / 태스크
- **최근 변경**: 본 세션 의도 단위 변경 1~3건
- **다음 단계**: 후속 작업 체크리스트

해당 feature 섹션이 없으면 추가하고, 있으면 그 섹션만 갱신한다.
**자동 채움 금지** — 사용자 명시 입력 후에 쓴다.

### 2C-2 — Reflect 수집

사용자에게 3 슬롯 입력을 요구한 뒤 분류를 제안한다:

- **잘된 것** → `success-patterns.md` append 후보 (사용자 명시 승인 후 기록)
- **개선할 것** → `failure-patterns.md` append 후보 (사용자 명시 승인 후 기록)
- **다음 작업에 가져갈 것** → `active-context.md` "다음 단계" 갱신 (2C-1 결과와 통합)

자동 기록 X. **형식적 산출물 방지를 위해 빈 슬롯 허용** (실 인사이트가 없으면 그대로 비운다).

### 2D — Final Review (Part 3 전 태스크 완료 시에만)

1. Part 1 AC 전체 pass/fail 판정
2. 각 항목의 증거(테스트 결과, 빌드 출력) 함께 제시
3. 전체 PASS → `/sdd:verify` 로 독립 검증
4. 실패 항목이 있으면 해당 태스크 재실행 제안
5. 결과 요약을 `session-log.md` 에 기록

---

## 3. 메모리 등재 기준

### Failure — 언제 기록하는가

아래 **모두** 충족 시에만 기록:
- 3회 이상 시도 후 실패한 접근법
- **다른 프로젝트에서도 재발 가능한** 범용 패턴
- 코드 수정만으로 방지할 수 없는 판단/사고방식 오류

기록하지 않는 것:
- 일회성 환경 설정 문제 (이미 코드에 반영)
- 특정 외부 API/도구의 quirk (해당 코드에 주석으로 충분)
- CLAUDE.md 규칙 위반 (규칙 자체가 방지 역할)

**이 부정 목록이 핵심이다.** 세 가지 중 하나라도 해당하면 `failure-patterns.md` 에 쓰지 않는다.
쓰면 파일이 로그가 되고, 로그가 된 파일은 아무도 읽지 않는다.

### Success — 언제 기록하는가

의미 있는 성공 패턴을 기록한다:
- 복잡한 문제를 1회 시도에 해결한 접근법
- TDD로 버그를 효과적으로 재현/수정한 사례
- 아키텍처 결정이 올바르게 작동한 경우

---

## 4. 2단 저장 분리 — 상세는 로그, 교훈은 패턴

상세 실패 기록은 **`session-log.md`** 에 쓴다:

```markdown
### Failure: {title}
- **Date**: YYYY-MM-DD
- **Attempted**: 시도한 방법
- **Expected**: 예상했던 결과
- **Actual**: 실제 결과
- **Root Cause**: 실패 원인
- **Lesson**: 재사용 가능한 통찰
```

`failure-patterns.md` 에는 **교훈만** 간결하게:

```markdown
### {title}
- {교훈 1줄}
- **Why:** {근본 원인 1줄}
```

`success-patterns.md` 도 같은 형식으로 짧게 유지한다.
파일이 없으면 기록 시점에 생성한다(미리 만들지 않는다).

---

## 5. 3-Failure Rule 과의 접점

3회 실패하면: `session-log.md` 에 상세 기록 → `failure-patterns.md` 에 교훈 1줄 →
컨텍스트 격리된 `sdd-critic` (effort: max) 으로 escalation.
상세는 `sdd:engineering-discipline`.
