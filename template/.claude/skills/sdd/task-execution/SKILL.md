---
name: task-execution
description: 태스크 워커 실행 규율 — write-lease 경계, 베이스라인 캡처, 증거 사다리, TASK_RESULT 반환 계약.
---

# Task Execution

`/sdd:build` 가 띄운 구현 태스크 워커가 따르는 규율. 위임을 보내는 쪽도 이 계약을 읽는다.

---

## 1. 경계 — 네가 쓸 수 있는 곳은 리스가 정한다

태스크마다 write-lease 파일이 하나 있고, 경로는 환경변수 `SDD_LEASE` 에 있다.
그 안의 `writes` glob 목록이 **네가 쓸 수 있는 전부**다.

```
SDD_LEASE          이 태스크의 리스 파일 절대경로
SDD_ROOT           소유 루트 (워크트리 슬롯 또는 메인 체크아웃). writes 는 이 경로 상대다
SDD_PROJECT_DIR    메인 체크아웃 절대경로
SDD_EVIDENCE_DIR   증거 로그를 쓰는 유일한 디렉토리 (항상 PROJECT 절대경로)
SDD_TID            태스크 ID
```

**이 glob 밖의 쓰기는 훅이 거부한다.** 설득도 우회도 없다. 거부되면 두 가지 선택지뿐이다:

1. 범위 밖 작업이면 → 편집을 중단하고 `blockers[]` 에 보고한다.
2. 선언이 잘못된 것이면 → plan.md Part 3 의 `writes:` 를 고쳐야 하고, 그것은 Part 3 재승인 대상이다.

리스 파일을 직접 편집하려는 시도도 거부된다. `.sdd/**` 와 `.claude/**` 는 무조건 deny 경로이고,
**읽기 명령(`cat`/`grep`/`ls`)도 같이 거부된다.** 상태가 궁금하면 `sdd status --json` 을 쓴다.

### 예산

리스에는 `budget.tool_calls` 와 `budget.edits_per_file` 가 있다.
초과하면 그 시점부터 모든 쓰기가 거부된다. 같은 파일을 6번 고치고 있다면
접근이 틀린 것이지 한 번 더 고치면 되는 것이 아니다.

---

## 2. 파일 쓰기는 Write / Edit / MultiEdit 도구로만 한다 (D-25)

무장 중 bash-guard 는 아래를 **기본 거부**한다:

`>` `>>` 리다이렉션 · `tee` · `sed -i` · `cp` · `mv` · `install` · `dd` · `truncate`

그리고 인터프리터 인라인 스크립트(`python3 -c` / `perl -e` / `node -e`, `-uc` 처럼 뭉친 플래그 포함)는
**무장 여부와 무관하게** 안전 바닥이 거부한다 — 내용을 검사할 방법이 없기 때문이다.
같은 이유로 프로세스 치환 `<(…)`/`>(…)` 은 토큰화 단계에서 끊긴다.

유일한 예외는 **`$SDD_EVIDENCE_DIR` 하위로의 리다이렉션**(증거 사다리)이다.

이유: write-guard 는 편집 도구만 매칭하므로, 셸로 쓴 파일은 스코프 검사를 통과하지 못한 채
통합 브랜치에 올라간다. 그리고 통합 게이트는 **관측된 diff** 로 판정하므로(D-31)
셸로 몰래 쓴 파일은 결국 lease-violation 으로 잡혀 머지가 통째로 거부된다.
숨겨서 얻는 것이 없다.

---

## 3. pre-flight — 베이스라인을 먼저 캡처한다

**아무것도 고치기 전에** 아래 블록을 그대로 실행한다.
이것이 없으면 "내가 깬 것"과 "원래 깨져 있던 것"을 구분할 수 없다.

```bash
mkdir -p "$SDD_EVIDENCE_DIR"
BASE="$SDD_EVIDENCE_DIR/${SDD_TID:-task}-baseline.log"
{
  echo "=== HEAD ==="; git rev-parse --short HEAD
  echo "=== status ==="; git status --porcelain=v2 -uall
  echo "=== baseline verify ==="
} > "$BASE" 2>&1
uv run pytest -q >> "$BASE" 2>&1; echo "baseline_exit=$?" >> "$BASE"
tail -30 "$BASE"
```

`baseline_exit` 이 0 이 아니면 **그 실패 목록을 먼저 기록**한다.
그것이 `baseline_delta.persisting` 의 근거가 된다.

---

## 4. 증거 사다리

모든 검증 명령은 아래 3단계로 실행한다. 요약해서 보고하지 않는다.

```bash
<cmd> > "$SDD_EVIDENCE_DIR/<id>.log" 2>&1; echo "exit=$?"
tail -50 "$SDD_EVIDENCE_DIR/<id>.log"
```

1. **실행** — 출력 전체를 파일로 남긴다.
2. **exit code** — 반드시 인쇄한다. "통과했다"는 문장은 증거가 아니다.
3. **tail** — 최대 50줄을 결과에 인라인한다.

증거 디렉토리는 git 비추적이므로 **경로만 인용하면 무근거 주장이다.**
`exit` 과 `tail` 이 본문에 함께 있어야 한다.

슬롯 안에 증거를 쓰지 않는다. 풀 재활용의 `git clean` 이 지운다.
`$SDD_EVIDENCE_DIR` 는 항상 PROJECT 절대경로다.

---

## 5. baseline-attribution 3집합

| 집합 | 정의 |
|---|---|
| `resolved` | 베이스라인에서 실패했고 지금 통과하는 것 |
| `persisting` | 베이스라인에서도 실패했고 지금도 실패하는 것 (**네 책임이 아니다. 숨기지도 않는다**) |
| `regressions` | 베이스라인에서 통과했는데 지금 실패하는 것 (**즉시 중단 사유**) |

`regressions` 가 비어 있지 않은데 `status: "done"` 을 보내면 통합 게이트에서 되돌려진다.

---

## 6. 반환 계약 — `TASK_RESULT`

반환은 산문이 아니라 아래 스키마의 구조체다. **다만 CLI 가 그것을 강제해 주지 않는다** —
`--json-schema` 를 넘겨도 봉투에 `structured_output` 은 오지 않고, 구조화 결과는 `result` 문자열 안
```json``` 펜스로 온다(F-23). 실제 방어선은 **러너가 파싱 후 검증**하는 것이고, 파싱 실패 = 태스크 실패다.
**"스키마가 막아 줄 것" 이라고 가정하지 마라.** 필드를 빠뜨리면 호출이 실패하는 것이 아니라 네 태스크가 실패한다.

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "TASK_RESULT",
  "type": "object",
  "additionalProperties": false,
  "required": ["tid", "status", "tests_run", "baseline_delta", "claim", "gaps"],
  "properties": {
    "tid":    { "type": "string", "pattern": "^T[0-9]{2,4}$" },
    "status": { "type": "string", "enum": ["done", "blocked", "failed"] },
    "files_written": { "type": "array", "items": { "type": "string" } },
    "red_evidence":  { "type": "string", "minLength": 1 },
    "tests_run": {
      "type": "array", "minItems": 1,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["cmd", "exit", "evidence", "tail"],
        "properties": {
          "cmd":      { "type": "string" },
          "exit":     { "type": "integer" },
          "evidence": { "type": "string" },
          "tail":     { "type": "string" }
        }
      }
    },
    "baseline_delta": {
      "type": "object",
      "additionalProperties": false,
      "required": ["resolved", "persisting", "regressions"],
      "properties": {
        "resolved":    { "type": "array", "items": { "type": "string" } },
        "persisting":  { "type": "array", "items": { "type": "string" } },
        "regressions": { "type": "array", "items": { "type": "string" } }
      }
    },
    "claim":          { "type": "string" },
    "gaps":           { "type": "array", "items": { "type": "string" } },
    "residual_risk":  { "type": "array", "items": { "type": "string" } },
    "blockers": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["parameter", "expected", "rationale"],
        "properties": {
          "parameter": { "type": "string" },
          "expected":  { "type": "string" },
          "rationale": { "type": "string" }
        }
      }
    }
  }
}
```

필드 주석:

| 필드 | 규칙 |
|---|---|
| `red_evidence` | 태스크에 `tdd: true` 면 **required**. 실제 assertion 실패 출력이어야 한다 |
| `tests_run` | **최소 1건**. 실행 경로 AC 의 `required_verification` 이 비면 결과가 거부된다 |
| `files_written` | **표시용이다.** 게이트 근거가 아니다(D-31). 관측 diff 와 다르면 finding 으로 기록된다 |
| `gaps` | 빈 배열은 "검증 못 한 것이 없다"는 **강한 주장**이다. 함부로 비우지 않는다 |
| `status: "blocked"` | `blockers[]` 가 비어 있으면 안 된다 |

---

## 7. blockers — 막혔을 때 보내는 것

막히면 우회하지 않는다. 파라미터 하나를 지목해 반환한다.

| 필드 | 의미 | 예 |
|---|---|---|
| `parameter` | 무엇이 바뀌어야 하는가 | `"writes"` |
| `expected` | 어떤 값이어야 하는가 | `"src/billing/**"` |
| `rationale` | 왜 그렇게 판단했는가 (관측 사실) | `"invoice.py 의 시그니처를 함께 고쳐야 테스트가 통과한다"` |

전형적인 blocker:

- 리스 밖 경로를 써야 함 → `parameter: "writes"`
- 의존성 추가가 필요함 → `parameter: "dependency"`, `expected: "httpx>=0.27"`
- AC 가 모호해 통과 조건을 알 수 없음 → `parameter: "AC-0N.verify"`
- 예산 부족 → `parameter: "budget.edits_per_file"`

---

## 8. 위임 템플릿 (하위 작업을 다시 나눌 때)

| Section | Content | Required |
|---------|---------|:--------:|
| TASK | 원자적 목표 (1문장) | O |
| EXPECTED OUTCOME | 완료 상태 설명 | O |
| CONTEXT | 배경 정보, 파일 경로, 기존 패턴 요약 | O |
| MUST DO | 필수 수행 사항 | — |
| MUST NOT DO | 금지 사항 | — |
| REFERENCE FILES | 참조 파일 (path:line) | — |

```
TASK: UserService login 메서드에 rate limiting 추가
EXPECTED OUTCOME: 동일 IP에서 5회 이상 실패 시 30초 차단
CONTEXT: src/services/user.py:45 기존 login 메서드, Redis 기반 캐시 사용
MUST DO: 기존 Redis 패턴 따르기, type hints 포함
MUST NOT DO: 다른 메서드 수정, 새 의존성 추가
REFERENCE FILES: src/services/user.py:45, src/utils/redis.py:12
```

분해 규칙: 여러 모듈/레이어에 걸치면 레이어별로 나눈다. 각 sub-task 는 독립 실행 가능해야 한다.
의존성이 없으면 병렬, 있으면 순차.

**경로는 소유 루트 상대로만 쓴다.** 프롬프트에 프로젝트 절대경로나 `cd /abs/path &&` 를 넣지 않는다 —
프롬프트 생성기가 절대경로 접두사를 발견하면 예외를 던진다.

---

## 9. 완료 직전 체크리스트

- [ ] 베이스라인을 먼저 캡처했는가?
- [ ] `tdd: true` 인데 `red_evidence` 가 비어 있지 않은가?
- [ ] 모든 검증에 `exit=` 과 tail 50줄이 붙어 있는가?
- [ ] `regressions` 가 비어 있는가? 아니면 `status` 가 `done` 이 아닌가?
- [ ] 쓴 파일이 전부 `writes` glob 안인가? (`git status --porcelain -uall` 로 눈으로 확인)
- [ ] `gaps` 를 정직하게 채웠는가?
