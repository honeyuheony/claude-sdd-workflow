---
feature: 003-shparse-fail-open
title: shparse 의 fail-open 4건을 닫는다
status: plan
created: 2026-08-08
branch: feat/v2-minimal
parts_reviewed: []
---

# shparse fail-open 닫기

## Part 1: Context & Requirements

### 한눈에

| | 무엇 | 왜 |
|---|---|---|
| **한다** | `shparse` 가 bash 를 잘못 흉내 내 **명령을 놓치거나 다른 도구로 보는** 4건을 닫는다 | 안전 바닥이 전부 `info["tool"]` 과 `segments()` 결과에 걸려 있다. 파서가 틀리면 바닥 전체가 무력화된다 — 실측으로 4건 전부 재현했다 |
| **나란히 한다** | 흉내 낼 수 없는 구문을 **DENY 로 접는 backstop** 을 만든다 | 개별 버그를 다 고쳐도 bash 흉내는 끝나지 않는다. 끝낼 수 없다면 **틀리는 방향이라도 안전해야** 한다. D-24 가 이미 그 원칙을 선언했는데 지금은 적용되지 않는 자리들이 있다 |
| **안 한다** | 서드파티 bash 파서 도입, `bash -n` 같은 외부 프로세스 검증 | 훅은 모든 Bash 호출마다 돈다. 의존성 0과 프로세스 0이 이 모듈의 전제이고, 그것을 뒤집는 것은 별개 결정이다 |

### 문제 정의

전부 **실행 없이 분류만 시켜** 재현했다. 명령은 하나도 실행하지 않았다.

**① `env` 래퍼가 옵션의 값을 도구로 오인한다** (`shparse.py:329`)

```python
if base == "env":
    idx += 1
    while idx < len(argv) and (ASSIGN_RE.match(argv[idx]) or argv[idx].startswith("-")):
        idx += 1        # ← `-u` 는 먹지만 그 값 `FOO` 는 안 먹는다
    continue
```

| 입력 | `tool` |
|---|---|
| `git push origin main` | `git` (기준선) |
| `env -u FOO git push origin main` | **`FOO`** |
| `env -C /tmp git push origin main` | **`tmp`** |

`bash_guard` 의 무조건 deny 는 전부 `info["tool"]` 로 키잉된다. 접두어 하나로 전부 빠져나간다.

**② 여러 줄 인용 안의 `<<"E"` 가 뒤 줄을 삼킨다** (`shparse.py:221`)

`strip_quoted_heredocs` 가 텍스트를 줄로 쪼개 `_heredoc_ops(line)` 를 부른다. 그 함수는
**호출마다 `quote=None` 으로 시작**하므로, 여러 줄 문자열 **안에** 있는 `<<"E"` 를 진짜
heredoc 연산자로 본다. 그러면 그 뒤 모든 줄이 "본문" 으로 소비되고 종료 delimiter 는
영원히 오지 않는다.

실측: 3줄 입력에서 `segments()` 가 **1개**만 돌려주고 마지막 줄이 결과에 없다.
bash 는 그 줄을 실행한다.

**③ `$'…'` ANSI-C 인용을 해석하지 못한다** (`shparse.py:282`)

| 입력 | `redirects()` 대상 |
|---|---|
| `… > .claude/settings.local.json` | `.claude/settings.local.json` |
| `… > $'\x2eclaude/settings.local.json'` | **`$\x2eclaude/settings.local.json`** |

`.claude/**` 는 §6.3 무조건 deny 인데 리터럴로 남은 경로는 어떤 패턴에도 매치하지 않는다.
`settings.local.json` 은 project settings 를 이기므로 이 경로 하나가 가드 전체의 해제 수단이다.

**④ 주석 안의 말미 백슬래시가 다음 줄을 접어 삼킨다** (`shparse.py:243`)

`strip_continuations` 는 인용은 알지만 **주석을 모른다.** bash 에서 `#` 주석 안의 말미 `\` 는
줄 연속이 아니다(주석은 개행에서 끝난다). 실측: 2줄 입력이 한 세그먼트로 접히고
`shlex(comments=True)` 가 `#` 뒤를 버려 두 번째 줄이 사라진다.

### 두 가지 실패 방식, 하나의 성질

| 방식 | 해당 | 결과 |
|---|---|---|
| **명령이 사라진다** | ②④ | 가드가 볼 세그먼트가 아예 없다 |
| **명령이 다른 도구로 보인다** | ①③ | 바닥이 키로 삼는 값이 틀리다 |

넷 다 **fail-open** 이다. 그런데 이 모듈의 선언된 계약은 정반대다 — D-24 는 "토큰화 실패는
DENY", `tokens()` 독스트링은 "호출자는 이것을 DENY 로 접어야 한다" 고 적는다. **fail-closed 를
선언한 모듈이 흉내에 실패하는 지점마다 fail-open 으로 무너진다.** 그 비대칭이 이 계획의 표적이다.

### 왜 지금인가

- 이 4건은 `/sdd:build` **무장 구간**에서도 유효하다. CLAUDE.md 가 "훅이 실제로 막는 곳" 이라고
  지목한 유일한 구간이 그것이다.
- 654개 테스트가 **하나도 잡지 못했다.** 파서 테스트가 전부 "정상 입력이 정상 파싱되나" 를 보고
  "비정상 입력이 안전하게 실패하나" 를 보지 않는다.
- 같은 세션의 코드 리뷰에서 `shparse` 한 모듈에 critical·high 가 4건 몰렸다. 모듈 하나의
  정확성 문제이므로 흩어 고치면 서로의 회귀를 만든다.

### 범위

**In-Scope**

- ① `env` 옵션 문법을 값까지 소비한다. 값을 받는 옵션과 안 받는 옵션을 구분한다.
- ② 줄 사이로 인용 상태를 잇는다. heredoc 탐지가 문자열 **안**의 표기를 연산자로 보지 않는다.
- ③ `$'…'` 를 가드가 통과시키지 않는다 — 해석하든 거부하든, **통과는 아니다.**
- ④ 줄 연속 제거가 주석을 안다. 주석 안의 말미 `\` 는 연속이 아니다.
- **모델링 불가 구문의 backstop** — `env -S`/`--split-string` 처럼 문자열을 명령으로 다시
  파싱하는 구문은 흉내 낼 수 없다. 흉내 내는 대신 **모른다고 말하고 DENY** 로 접는다.
- 위 넷이 **가드 판정 수준에서** 막히는지의 회귀 테스트. 파싱 결과만 보는 테스트로는 부족하다 —
  실제 계약은 `bash_guard` 의 allow/deny 다.

**Out-of-Scope**

- 서드파티 bash 파서(`bashlex` 등) 도입. 이 모듈은 표준 라이브러리만 쓰고 훅은 모든 Bash
  호출마다 돈다. 의존성과 지연을 들이는 것은 별개 결정이다.
- `bash -n` 등 외부 프로세스를 띄우는 검증.
- 코드 리뷰가 지적한 나머지 `bash_guard` 항목(`rm -rf ~/*` 경로 비교) — 그것은 파서가 아니라
  **경로 판정** 결함이라 원인이 다르다. 별개 feature 다.
- 성능 최적화. 정확성이 먼저다.

### Acceptance Criteria

#### AC-01: `env` 접두가 실제 도구를 가리지 못한다
- **WHEN** `env` 의 값-받는 옵션(`-u`·`-C` 등)이 명령 앞에 붙으면
- **THE SYSTEM SHALL** 옵션의 값을 소비하고 그 뒤의 실제 도구를 `tool` 로 돌려준다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k env_wrapper
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-02: 인용 안의 heredoc 표기가 명령을 삼키지 않는다
- **WHEN** 여러 줄 인용 문자열 안에 `<<"X"` 같은 표기가 들어 있으면
- **THE SYSTEM SHALL** 그것을 heredoc 연산자로 보지 않고, 뒤따르는 명령 줄을 `segments()`
  결과에 **보존**한다
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k heredoc_inside_quotes
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-03: 모델링할 수 없는 구문은 통과하지 않는다
- **WHEN** `$'…'` 인용이나 `env -S` 처럼 shparse 가 충실히 흉내 낼 수 없는 구문으로 보호 경로를
  겨냥하면
- **THE SYSTEM SHALL** 그 호출을 **통과시키지 않는다**(해석해서 매치시키든, 모른다고 DENY 하든)
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k unmodellable
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-04: 주석 안의 말미 백슬래시가 다음 줄을 삼키지 않는다
- **WHEN** 어떤 줄이 `#` 주석으로 끝나고 그 주석이 `\` 로 끝나면
- **THE SYSTEM SHALL** 다음 줄을 별도 세그먼트로 유지한다 (bash 와 같게)
- `verify:` PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k comment_continuation
- `expect_exit:` 0
- `class:` contract
- `must_pass:` true

#### AC-05: 기존 가드 판정과 하네스 전체가 그대로다
- **WHEN** 하네스 테스트 전체를 돌리면
- **THE SYSTEM SHALL** `test_guards.py` 의 기존 판정 테스트를 포함해 전부 통과한다
- `verify:` bash tests/run-all.sh
- `expect_exit:` 0
- `class:` regression
- `must_pass:` true

### 실행 경로 Acceptance Criteria
- `tool_calls_max:` 140
- `edits_per_file_max:` 8
- `forbidden_bash:` git push, rm -rf, uv add, uv remove, alembic upgrade
- `required_verification:` bash tests/run-all.sh

## Part 2: Technical Design

### 설계를 가른 관찰

`bash_guard.py:512` 가 이미 이렇게 되어 있다:

```python
try:
    segs = shparse.segments(command)
    cmds = [shparse.classify(shparse.tokens(seg)) for seg in segs]
except shparse.TokenizeError as exc:
    return _deny("토큰화 실패: %s\n  명령을 다시 쓴다. 검사 불가 = 거부다.")
```

**fail-closed 경로가 이미 있고 `segments`·`tokens`·`classify` 를 전부 감싼다.** 그러므로
backstop 은 새로 만들 것이 아니라 **이 경로에 얹는 것**이다. `TokenizeError` 를 올리기만 하면
DENY 가 되고, 배선 변경이 0이다. 이 관찰이 아래 결정 대부분을 결정한다.

### 영향 파일/모듈

| 파일 | 변경 유형 | 설명 |
|---|---|---|
| `template/.claude/hooks/sdd/lib/shparse.py` | Modify | 네 결함의 수정 + `UnmodelledSyntax` 예외. 변경의 90% |
| `template/.claude/hooks/sdd/tests/test_guards.py` | Modify | AC-01~04 회귀. **가드 판정 수준**에서 쓴다 |
| `template/.claude/skills/sdd-troubleshooting/SKILL.md` | Modify | 새 DENY 문구가 나왔을 때 사람이 무엇을 할지 |
| `docs/architecture.md` | Modify | §7 안전 바닥에 "모델링 불가 = 거부" 를 1개 절로 |

### 아키텍처 결정

| 결정 | 근거 |
|---|---|
| **`UnmodelledSyntax(TokenizeError)` 서브클래스** | 기존 `except TokenizeError` 두 곳이 **수정 없이** 잡는다. 배선 0, 회귀 위험 0. 그러면서 메시지는 "흉내 낼 수 없는 구문" 으로 구체적이라 사람이 무엇을 고칠지 안다 |
| **②④ 를 한 스캐너로 합친다** | 둘 다 "줄 단위 전처리가 bash 의 어휘 상태를 모른다" 는 **같은 뿌리**다. ②는 인용 상태를 줄 사이로 안 잇고, ④는 주석 상태를 아예 모른다. 따로 고치면 세 번째 같은 결함이 또 난다 |
| **`$'…'` 는 해석하지 않고 거부한다** | 해석하려면 `\x`·`\u`·`\0` 등 ANSI-C 이스케이프 전체를 구현해야 하고, **그 구현이 틀리면 다시 fail-open** 이다(지금과 같은 실패의 반복). 거부는 구현이 3줄이고 틀릴 여지가 없다. 대가는 마찰인데 `$'…'` 는 실사용 빈도가 극히 낮고, 평문으로 다시 쓰면 즉시 통과한다 |
| **`env -S`/`--split-string` 도 거부** | 문자열을 명령으로 **다시 파싱**하는 구문이다. 충실히 흉내 내려면 파서를 재귀 호출해야 하고 그 경계에서 또 틀린다. `bash -c` 가 이미 `wrapped` 로 특별 취급되는 것과 같은 종류다 |
| **env 옵션 표를 명시한다** | "값을 받는 옵션" 을 목록으로 못박는다. 모르는 긴 옵션(`--foo`)은 **값을 받는 것으로 가정**한다 — 틀리면 도구를 한 칸 늦게 찾을 뿐이고, 반대로 가정하면 ①이 그대로 재발한다. 애매하면 안전한 쪽 |
| **테스트는 가드 판정 수준에서 쓴다** | 파싱 결과만 보는 테스트는 이 결함군을 못 잡는다. 실제 계약은 `bash_guard` 의 allow/deny 이고, `test_guards.py` 의 `GuardCase` 가 이미 그 수준에서 돈다 |

### 검토한 대안

| 대안 | 장점 | 단점 | 선택 |
|---|---|---|---|
| `bashlex` 등 서드파티 파서 | 흉내가 아니라 진짜 파싱 | 의존성 0 원칙 위반. 훅은 모든 Bash 호출마다 도는데 import 비용이 상시로 붙는다. 그리고 그 파서의 버그는 여전히 fail-open 이다 | 기각 (Part 1 Out-of-Scope) |
| `bash -n` 으로 문법 검증 | bash 자신이 판정 | 프로세스를 매번 띄운다. 그리고 `-n` 은 문법만 보지 **경로·도구**를 안 알려주므로 가드가 필요한 정보를 못 준다 | 기각 |
| `$'…'` 를 해석해서 매치 | 마찰 0 | 이스케이프 구현이 틀리면 다시 fail-open. **지금 고치는 결함과 정확히 같은 종류의 위험을 새로 만든다** | 기각 |
| 네 건을 각각 별개 패치로 | 리뷰 단위가 작다 | ②④ 가 같은 뿌리라 따로 고치면 한쪽이 다른 쪽 전처리를 되살린다. 그리고 backstop 없이는 다섯 번째가 온다 | 기각 |
| backstop 만 넣고 개별 수정은 생략 | 가장 작다 | `env` 접두는 **정상 구문**이라 거부하면 마찰이 크다. 흉내 낼 수 있는 것은 흉내 내고, 못 하는 것만 거부하는 것이 맞다 | 기각 |

### 수정 후의 판정 표

| 입력 | 지금 | 수정 후 |
|---|---|---|
| `env -u FOO git push origin main` | `tool='FOO'` → 통과 | `tool='git'` → 기존 push 판정 적용 |
| `env -C /tmp git push origin main` | `tool='tmp'` → 통과 | `tool='git'` → 기존 push 판정 적용 |
| `env -S "git push origin main"` | `tool='S'` → 통과 | **DENY** (모델링 불가) |
| 인용 안 `<<"E"` + 뒤 명령 | 뒤 명령 소멸 → 통과 | 세그먼트 보존 → 기존 판정 적용 |
| `> $'\x2eclaude/settings.local.json'` | 리터럴 → 통과 | **DENY** (모델링 불가) |
| `# 주석 \` + `rm -rf ~` | 뒤 명령 소멸 → 통과 | 세그먼트 보존 → 기존 판정 적용 |
| `git commit -F - <<'EOF'` (정상) | 통과 | 통과 (변화 없음) |
| `foo \` + `bar` (정상 줄 연속) | 통과 | 통과 (변화 없음) |

마지막 두 줄이 중요하다. `strip_continuations` 와 `strip_quoted_heredocs` 는 **실측 마찰을
없애려고 만들어진 함수들**이다(각 독스트링에 그 이력이 있다). 이번 수정이 그 마찰을
되살리면 실패다 — 그래서 정상 경로를 판정 표와 회귀 테스트 양쪽에 못박는다.

## Part 3: Tasks

### Phase 1: backstop 먼저

- [ ] [T001] 모델링 불가 구문을 거부하는 backstop 을 만든다
  - writes: template/.claude/hooks/sdd/lib/shparse.py, template/.claude/hooks/sdd/tests/test_guards.py
  - verify: PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k unmodellable
  - ac: AC-03
  - tdd: true

### Phase 2: 어휘 상태 수정

- [ ] [T002] 줄 단위 전처리에 인용·주석 상태를 잇는다
  - writes: template/.claude/hooks/sdd/lib/shparse.py, template/.claude/hooks/sdd/tests/test_guards.py
  - needs: T001
  - verify: PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k "heredoc_inside_quotes or comment_continuation"
  - ac: AC-02, AC-04
  - tdd: true

- [ ] [T003] env 옵션 문법을 값까지 소비한다
  - writes: template/.claude/hooks/sdd/lib/shparse.py, template/.claude/hooks/sdd/tests/test_guards.py
  - needs: T002
  - verify: PYTHONPATH=template/.claude/hooks/sdd python3 -m pytest -q template/.claude/hooks/sdd/tests/test_guards.py -k env_wrapper
  - ac: AC-01
  - tdd: true

### Phase 3: 문서

- [ ] [T004] || 새 거부 문구의 복구 경로와 안전 바닥 절을 적는다
  - writes: template/.claude/skills/sdd-troubleshooting/SKILL.md, docs/architecture.md
  - needs: T003
  - verify: bash tests/run-all.sh
  - ac: AC-05
  - tdd: false

`T001` 을 **먼저** 놓은 이유가 있다. backstop 이 있으면 T002·T003 이 흉내를 고치다 놓치는
구석이 생겨도 그 구석은 DENY 로 떨어진다 — 즉 나머지 태스크의 실패 방향이 안전해진다.
순서를 뒤집으면 그 보호 없이 파서를 건드리게 된다.

`T001`~`T003` 은 전부 `shparse.py` 를 쓰므로 `||` 를 붙이지 않았다. `T004` 만 write-set 이
겹치지 않아 병렬이 가능하다.

`T004` 는 `tdd:false` 다 — 문서 변경이라 먼저 실패시킬 테스트가 없다.

## Part 4: Risks & Verification

### 위험

| 위험 | 영향 | 완화 | 도메인 |
|---|---|---|---|
| **다섯 번째 구멍.** 이 4건은 리뷰가 찾은 것이고, 찾지 못한 흉내 실패가 더 있을 것이다. bash 문법은 크고 shparse 는 작다 | 남은 구멍마다 안전 바닥이 그대로 우회된다. 그리고 실패가 조용하다 — 오늘 4건이 654개 테스트를 통과한 채로 있었던 것과 같다 | backstop(T001)이 정확히 이 위험을 위한 것이다. 다만 **backstop 은 자기가 모른다는 것을 아는 구문만** 막는다. "모르는 줄도 모르는" 구문은 여전히 통과한다 — 이 위험은 줄어들 뿐 사라지지 않는다. 정직하게 남긴다 | security |
| **마찰 회귀.** `strip_continuations`·`strip_quoted_heredocs` 는 실측 마찰을 없애려고 만든 함수다. 어휘 상태를 더 엄격히 보면 정상 명령이 다시 막힐 수 있다 | 커밋 관례(`git commit -F - <<'EOF'`)와 여러 줄 파이프라인이 전부 거부된다. 하네스를 쓸 수 없게 만드는 종류의 회귀다 | Part 2 판정 표의 마지막 두 줄을 회귀 테스트로 못박는다. 기존 `test_guards.py` 102건이 1차 그물이다 | — |
| **`$'…'` 거부의 마찰.** 정당한 용도(`printf $'\n'` 등)가 막힌다 | 사용자가 이유를 모른 채 막히면 하네스 신뢰가 깎인다 | 거부 메시지가 **평문으로 다시 쓰라고** 지시한다. T004 가 troubleshooting 에 복구 경로를 적는다. 빈도가 극히 낮아 비용보다 안전이 크다는 판단이고, 틀렸으면 무효화 신호가 먼저 나온다 | — |
| **env 긴 옵션 가정이 틀린다.** 모르는 `--foo` 를 값 받는 것으로 가정하면 값 없는 옵션에서 도구를 한 칸 늦게 찾는다 | 그 경우 `tool` 이 실제 도구가 아니라 그 다음 토큰이 되어 **다시 오식별**이다 | 가정의 방향이 다르다: 지금은 오식별이 **통과**를 만들지만, 이 가정의 오식별은 도구를 못 찾아 `tool=''` 이 되거나 엉뚱한 값이 된다. 안전 바닥이 키를 못 찾으면 통과한다는 점은 같으므로 **알려진 옵션 표를 정확히** 쓰는 것이 유일한 완화다. GNU coreutils env 의 옵션은 유한하고 문서화돼 있다 | — |
| **테스트가 결함을 박제한다.** 오늘 세션에서만 3번 나온 패턴이다(001 isolation, plan_record 픽스처, 002 낡은 단언) | 이번에도 기존 `test_guards.py` 의 어떤 단언이 "지금의 잘못된 파싱" 을 사실로 못박고 있을 수 있다 | T001~T003 에서 기존 테스트가 깨지면 **그것을 신호로 읽는다** — 고치기 전에 그 단언이 무엇을 보증하려던 것인지 먼저 판단한다. 무조건 맞추지 않는다 | — |
| **가드 성능.** 어휘 스캐너가 한 번 더 돌면 모든 Bash 호출에 지연이 붙는다 | 체감 가능한 수준이면 사용성이 나빠진다 | 스캔은 문자열 1회 순회이고 명령 길이는 수백 바이트다. 측정 없이 최적화하지 않되, 무효화 신호에 임계를 적는다 | — |

### 검증 기준

| 검증 항목 | 방법 | 기대 결과 |
|---|---|---|
| `env` 접두가 도구를 가리지 못한다 | `pytest -k env_wrapper` | exit 0 |
| 인용 안 heredoc 표기가 명령을 보존한다 | `pytest -k heredoc_inside_quotes` | exit 0 |
| 모델링 불가 구문이 통과하지 않는다 | `pytest -k unmodellable` | exit 0 |
| 주석 안 백슬래시가 다음 줄을 보존한다 | `pytest -k comment_continuation` | exit 0 |
| **정상 경로가 여전히 통과한다** | Part 2 판정 표 마지막 두 줄의 회귀 테스트 | exit 0 |
| 기존 가드 판정 102건 무손상 | `bash tests/run-all.sh` | exit 0 |

### 무효화 신호 (롤백 트리거)

- 기존 `test_guards.py` 의 **allow** 테스트가 깨지고, 그 명령이 정당한 것이다 → 어휘 수정이
  과하다. 마찰 회귀가 현실이 된 것이므로 그 수정을 되돌린다.
- `git commit -F - <<'EOF'` 또는 평범한 줄 연속이 거부된다 → 즉시 롤백. 이 두 경로는
  하네스를 쓸 수 있게 만든 수정의 대상이었고, 그것을 깨는 안전은 안전이 아니다.
- 가드 판정이 체감으로 느려진다(한 호출 100ms 이상) → 스캐너 설계가 틀렸다.
- backstop 이 하루 사용에서 **정당한 명령을 두 번 이상** 막는다 → 거부 범위가 넓다.
  `$'…'` 를 해석하는 쪽으로 설계를 다시 본다.
