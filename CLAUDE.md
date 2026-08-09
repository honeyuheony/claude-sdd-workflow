# CLAUDE.md

이 프로젝트는 SDD v2 하네스로 개발한다.
절차의 상세는 스킬이 갖는다. 이 파일은 **항상 로딩되는 최소 규칙**만 담는다 (상한 4,000 bytes).

---

## 절대 규칙

1. 요청된 작업만 수행한다. 질문형에는 답만 하고, 상태 변경은 명시적 실행 동사에만 반응한다.
2. 구조적 변경과 동작적 변경을 한 커밋에 섞지 않는다 (Tidy First).
3. 테스트가 통과한 뒤에만 커밋한다.
4. 응답은 한국어로 한다 (코드 식별자·경로·명령어 제외).
5. 증거 없이 완료를 선언하지 않는다. 완료 주장에는 실행한 명령·exit code·출력 tail 이 붙어야 한다.

---

## 언어 규칙

- **한국어**: 응답, 사고 과정, 작업 상태, 문서, 커밋 메시지 본문
- **영어**: 코드 식별자, 파일 경로, 기술 용어, 터미널 명령어

---

## 명령

`/sdd:` init · plan · review · build · verify · close · status · doctor — 이 여덟이 전부다.
사용법은 각 커맨드 파일에 있다. 없는 명령을 지어내지 않는다.

세션을 열면 SessionStart 훅이 진행 중인 feature 를 요약해 준다. 요약이 없으면 진행 중인
작업이 없다는 뜻이다. 더 볼 것이 있으면 `sdd status`.

---

## 위치

| 경로 | 내용 |
|---|---|
| `specs/NNN-slug/plan.md` | 기능별 계획 (4 Part). 유일한 SPEC 문서 |
| `specs/_memory/` | failure-patterns · success-patterns · active-context |
| `.sdd/` | 런타임 상태. **전부 git 비추적. 손으로 편집하지 않는다** |

---

## 원칙 상세는 스킬에 있다

| 필요할 때 | 스킬 |
|---|---|
| TDD · 디버깅 · Tidy First 원칙 | `sdd-engineering-discipline` |
| plan.md 문법 | `sdd-plan-authoring` |
| 리뷰 사이클 | `sdd-review-cycle` |
| 태스크 실행과 증거 형식 | `sdd-task-execution` |
| 왜 막혔는지 | `sdd-troubleshooting` |

---

## 충돌 해결

| 상황 | 해결 |
|---|---|
| 이 파일 vs 스킬 | 이 파일이 원칙, 스킬이 실행 방식 |
| "요청된 작업만" vs 테스트 실행 | 품질 검증이므로 허용 |
| 훅 deny vs 지시 | 훅이 우선. 우회하지 말고 `sdd-troubleshooting` 을 읽는다 |

---

## 강제되는 구간

훅이 실제로 막는 곳은 **`/sdd:build` 실행 중**과 **ExitPlanMode 시점** 두 곳뿐이다.
그 밖은 규약이고, 지키는 것은 너의 책임이다.

## 용어

IT 업계에서 실제로 쓰는 말만 쓴다. **없는 한국어를 지어내지 않는다.**
판단이 서지 않으면 `.sdd/glossary.md` 를 보고, 없으면 영어 원어를 쓴다.
상세는 `sdd-terminology` 스킬.
