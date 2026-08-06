---
description: 세션 종료 — 상태 동기화, 완료 평가, 학습 추출.
---

# /sdd:session-end — 정리 · 평가 · 학습

세션을 종료하고 진행 상태를 정리한다. 등재 기준의 단일 소스는 `sdd:session-protocol` 스킬이다.

## 1단계: 작업 요약

- **완료된 작업** — 구현/수정/삭제한 내용
- **변경된 파일** — 주요 파일 목록 (`git status --porcelain`, `git log --oneline`)
- **커밋 내역** — 이번 세션에서 만든 커밋

## 2단계: 상태 동기화

```bash
.claude/hooks/sdd/sdd status --json
```

### 2A: plan.md Part 3 업데이트
완료된 태스크를 `[x]` 로 표시한다. 진행률: `{완료}/{전체} tasks ({퍼센트}%)`.
판정 근거는 `status` 의 `tasks.list[].status` 다. 기억이 아니다.

### 2B: session-log.md 작성
해당 `specs/NNN-slug/session-log.md` 에 현재 세션 기록을 **추가**(append)한다. 덮어쓰지 않는다.

```markdown
## Session: {현재 날짜와 시간}

### 완료
- [T{ID}] {태스크 제목} — {결과/테스트 통과 여부}

### 미완료/이월
- [T{ID}] {태스크 제목} — 사유: {이유}

### 발견사항
- {중요한 기술적 발견이나 의사결정}

### 다음 세션 TODO
- [ ] {다음에 할 작업}
```

### 2C: 프론트매터
plan.md 프론트매터의 `status`/진행 필드는 **파생값**이다. 사람이 읽기 좋게 맞추되,
어떤 게이트도 이 값을 읽지 않는다. 여기를 고쳐서 상태를 바꾸려 하지 않는다.

## 3단계: Completion Assessment

### 3A: AC 기반 진행도 — **증거를 반드시 동반한다**

plan.md Part 1 의 각 AC 를 순회해 판정한다. 판정마다 명령·exit·로그 경로를 붙인다.

```
AC-01: 만료 토큰 자동 갱신 — PASS
       uv run pytest tests/auth/test_refresh.py -q → exit 0
       .sdd/evidence/<run>/ac-01.log (tail 12줄 인라인)
AC-02: 재발급 실패 시 401 — PARTIAL (T005 미완료)
AC-03: 감사 로그 기록 — NOT STARTED
전체: {PASS}/{전체} AC
```

**증거 없는 PASS 는 PASS 가 아니다. `UNVERIFIED` 로 적는다.**
`sdd status` 의 `verify.last_run` 이 있으면 그 판정과 보고서 경로를 함께 인용한다.

### 3B: Part 3 진행도

```
완료: {n}/{total} ({percent}%)
스킵: {n} (사유 포함)  /  인수(adopted): {n}
```

스킵·adopted 는 PR 본문에 강제 게재되는 항목이다. 여기서도 숨기지 않는다.

### 3C-1: active-context.md 갱신

`specs/_memory/active-context.md` 의 `## <feature>` 섹션을 갱신한다.
사용자에게 다음 3 슬롯 입력을 요구한다:

- **현재 초점**: 진행 중 plan / phase / 태스크
- **최근 변경**: 본 세션 의도 단위 변경 1~3건
- **다음 단계**: 후속 작업 체크리스트 → `- 다음 할 일: ` 줄에 적는다

섹션이 없으면 신규 생성, 있으면 해당 섹션만 갱신.
**자동 채움 X — 사용자 명시 입력 후 작성.**

`- 마지막 세션 종료:` 와 `- 진행:` 두 줄은 SessionEnd 훅 소유다. **손대지 않는다.**
(훅이 매번 그 두 줄만 교체하고 나머지 줄은 순서까지 보존한다.)

### 3C-2: Reflect 수집

사용자에게 다음 3 슬롯 입력을 요구한 뒤 분류를 제안한다:

- **잘된 것** → `specs/_memory/success-patterns.md` append 후보 (사용자 명시 승인 후 기록)
- **개선할 것** → `specs/_memory/failure-patterns.md` append 후보 (사용자 명시 승인 후 기록)
- **다음 작업에 가져갈 것** → `active-context.md` "다음 단계" 갱신 (3C-1 결과와 통합)

자동 기록 X. 형식적 산출물 방지를 위해 **빈 슬롯 허용** (실 인사이트가 없으면 그대로 비운다).

### 3C-3: 학습 추출

1. `specs/_memory/` 의 기존 파일을 읽는다.
2. 세션 이력에서 직접 분석한다.
   - `failure-patterns.md`: **3회 이상** 실패한 접근법만
   - `success-patterns.md`: 의미 있는 세션에서만
3. 기존 failure-patterns 와 대조해 재발 패턴을 식별한다.

등재 **부정 목록**(일회성 환경 문제 / 도구 quirk / CLAUDE.md 위반)은 `sdd:session-protocol` §3 에
있다. 하나라도 해당하면 쓰지 않는다. 상세는 session-log, 교훈만 patterns — 2단 저장을 지킨다.

## 4단계: Final Review (Part 3 모든 태스크 완료 시에만)

1. plan.md Part 1 AC 전체 pass/fail 판정
2. 각 항목의 증거(테스트 결과, 빌드 출력) 함께 제시
3. 전체 PASS → `/sdd:verify` 로 독립 검증 (자기 평가는 검증이 아니다)
4. 실패 항목이 있으면 해당 태스크 재실행 제안
5. plan.md 진행 표기 갱신
6. 결과 요약을 `session-log.md` 에 기록

## 5단계: 완료 알림

미소비 residue, 무장 잔재(`armed`), 열린 PR 여부를 마지막으로 확인해 알린다.

> "세션이 종료되었습니다. 다음 세션에서 `/sdd:session-start` 로 시작하세요."

## 하지 않는 것

- 사용자 서술 슬롯을 대신 채우지 않는다.
- 증거 없이 AC 를 PASS 로 적지 않는다.
- 훅이 소유한 두 줄과 `.sdd/**` 를 건드리지 않는다.
