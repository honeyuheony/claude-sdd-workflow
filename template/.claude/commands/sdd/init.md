---
description: 하네스 설치와 프로젝트 탐지. 레포당 최초 1회.
argument-hint: "[<하네스 레포 경로>] [--dry-run]"
---

# /sdd:init — 설치와 프로젝트 탐지

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `<하네스 레포 경로>` | `install.sh` 가 있는 디렉토리. 생략하면 `$SDD_TEMPLATE_DIR`, 그것도 없으면 사용자에게 묻는다 |
| `--dry-run` | `install.sh` 에 그대로 전달. 한 글자도 쓰지 않고 계획만 출력한다 |

레포 **최상위**에서 실행한다. `install.sh` 는 최상위인지 검사하지 않는다 —
거부하는 것은 3.5 의 `sdd init` 이고 exit 1(레포 아님) / exit 2(최상위 아님) 다.

## 1. 선행 확인 — 하나라도 실패하면 여기서 중단한다

```bash
git rev-parse --show-toplevel && pwd    # 두 값이 같아야 한다
command -v python3 || echo "MISSING python3"
command -v claude  || echo "MISSING claude"
```

- git 레포가 아니다 → 중단. `git init` 을 먼저 하라고 안내한다.
- `python3` 없음 → 중단. 훅과 러너 전체가 python3 다.
- `claude` 없음 → 중단. 러너가 자식 프로세스를 띄울 수 없어 build/verify 가 성립하지 않는다.

## 2. 이름 충돌 확인

`rg` 는 없다고 가정한다. 다음으로 대신한다.

```bash
command -v sdd
ls .claude/commands/sdd.md .claude/agents/sdd.md .claude/skills/sdd.md 2>/dev/null
grep -rnw sdd .gitignore Makefile justfile 2>/dev/null | head -20
```

PATH 에 다른 `sdd` 실행파일이 있거나 위 파일이 있으면 **먼저 보고하고** 계속할지 묻는다.
설치 자체는 막지 않는다(하네스 러너는 항상 `.claude/hooks/sdd/sdd` 경로로 호출된다).

## 3. 설치 (1/2) — 하네스 벤더링

```bash
bash <하네스 경로>/install.sh "$PWD"        # --dry-run 이면 뒤에 붙인다
```

위치 인자는 **레포 경로**다 — `--config-dir "$PWD/.claude"` 로 적어도 결과가 같다(설치기는
표기가 아니라 목적지로 판정한다). 하네스가 `$PWD/.claude/` 아래에만 들어간다:
`.claude/{hooks,agents,skills,commands}/sdd/` · `.claude/scripts/` ·
`.claude/hooks/sdd/manifest.json` · `.claude/settings.json` 의 hooks/env/statusLine 절.
이 단계는 `.sdd/` 도 `CLAUDE.md` 도 `.gitignore` 도 만들지 않는다. 인자 없이 설치하면 유저
레벨이라 이 레포에 그 경로가 안 생기므로 3.5 부터는 `<CFG>/hooks/sdd/sdd` 를 쓴다.

종료 코드: `0` 정상 / `1` 인자 / `2` 템플릿 / `3` python3 / `4` claude / `5` settings 병합 중단.
**`1`~`4` 는 쓰기 전에 멈췄고 `5` 는 파일·manifest 배치 후다** — 지우고 재설치하지 말고 그
`settings.json` 을 고쳐 같은 명령을 다시 실행하면 병합만 이어서 끝난다.

출력에서 `[보류] <경로> — 수정본이 있어 <경로>.sdd-new 로 병기했다` 줄을 **전부** 모아
사용자에게 목록으로 보여준다. 병기 파일은 자동 병합하지 않는다.

## 3.5 설치 (2/2) — 레포 준비. **빼먹으면 4단계부터 전부 exit 3 이다**

```bash
.claude/hooks/sdd/sdd init        # --dry-run 은 받지 않는다
```

이것이 `.sdd/.root`(D-18 프로젝트 마커) · `.sdd/{config.json,glossary.md,README.md}` ·
`.sdd/` 런타임 디렉토리 · `specs/_memory/` · 루트 `CLAUDE.md` ·
`.claude/settings.json` 의 permissions 절 · `.gitignore` 마커 블록을 만든다.

`.sdd/.root` 가 없으면 러너는 `PROJECT 루트를 해석하지 못했다` 로 **exit 3** 을 낸다.
게이팅 훅 셋도 마커를 못 찾으면 조용히 통과하므로 강제력이 0 이다.

멱등이다. `written` / `kept` 를 그대로 보고한다 —
`CLAUDE.md` 와 `.sdd/config.json` 은 사용자 소유 구역이라 이미 있으면 `kept` 로만 남고
`--force` 로도 덮어쓰지 않는다.

## 4. 프로젝트 탐지

```bash
.claude/hooks/sdd/sdd init detect
```

stdout 은 JSON 1개다. 읽는 키:

- `detected.default_branch` `detected.language` `detected.bootstrap` `detected.test_command`
- `detected.docker_suite` `detected.fixtures` — 픽스처 **실측 이름** 스캔 결과다. 경로 정규식이 아니다
- `detected.env_files` `detected.nproc` `detected.caps` `detected.ceiling`
- `config_suggestion` — `.sdd/config.json` 에 반영할 후보값
- `degradations[]` — `stack-unknown`, `cap-missing`, `fixture-scan-truncated` 등. **하나도 숨기지 않는다**

탐지 결과를 표로 요약해 보여준다.

## 5. 승인 질의 — `AskUserQuestion` 1회

한 번만 묻는다. 문항은 최대 4개:

1. 기본 브랜치 / PR base
2. 부트스트랩 명령과 테스트 명령 (`detected.bootstrap`, `detected.test_command`)
3. docker 스위트 직렬화 — `docker_suite` 가 true 면 `isolation.docker_test_default="L2"` + `test_lease.enabled=true` 를 기본으로 제시
4. 동시성 상한 — `detected.ceiling.value` (nproc `detected.nproc` 기준 clamp 된 값)

## 6. `.sdd/config.json` 반영 — `sdd config set` 으로 직접 쓴다

`.sdd/**` 는 §6.3 **무조건 deny** 경로다. Write/Edit 도, 셸 리다이렉트도 거부된다.
**그래서 러너가 그 일을 대신한다** — `sdd config set` 이 정확히 이 결함을 닫으려고 있다.
§5 에서 승인받은 값을 **키 하나씩** 반영한다:

```bash
.claude/hooks/sdd/sdd config set project.pr_base main
.claude/hooks/sdd/sdd config set bootstrap.command "uv sync"
.claude/hooks/sdd/sdd config set concurrency.max 4
```

각 호출은 `{"ok":true,"path":…,"before":…,"after":…,"changed":…}` 를 낸다. `before`/`after`
를 그대로 보여준다 — 무엇이 바뀌었는지 사용자가 확인할 수 있어야 한다.

쓸 수 있는 키는 러너가 갖고 있다: `sdd config get <키>` 의 응답에 `settable` 목록이 실린다.
그 목록 밖의 키는 거부되므로 **`vi .sdd/config.json` 을 시키지 않는다.** 목록 밖 값을
바꿔야 하면 그때만 사용자에게 직접 편집을 요청한다.

> `verify.batch`·`verify.final`·`bootstrap.command` 는 무장 구간(`/sdd:build` 실행 중)에는
> 동결된다 — 셸로 그대로 실행되는 값이라 런 도중 바뀌면 강제 구간을 벗어날 수 있다.

## 7. 검증

```bash
.claude/hooks/sdd/sdd doctor
```

강제력을 보증하는 것은 이 셋이다. 하나라도 FAIL 이면 **설치 완료라고 말하지 않는다**:

- `self-test` — 합성 payload 로 write-guard 가 deny JSON 을 내는지
- `exec:.claude/hooks/sdd/sdd-hook.sh` · `exec:.claude/hooks/sdd/sdd` — 러너·디스패처가 있고 실행 가능한지

**깨끗한 설치는 `summary.fail` 이 0 이다 — 알려진 FAIL 은 없다.** 있으면 진짜 실패다(검사한
실제 파일 경로는 `detail.path`). `gitignore` FAIL 은 `doctor --repair`, `manifest` WARN 은
`doctor --update --from <하네스 레포>` — 사용자 수정본은 `.sdd-new` 로 병기된다(D-43).

## 8. 보고

설치 파일 수 / 병기 파일 / 탐지 결과 / doctor 요약 / 남은 수동 작업(`.sdd/config.json` 편집)을
한 화면에 정리하고, 다음 단계로 `/sdd:plan` 을 안내한다.

## 하지 않는 것

- `.sdd/**`, `.claude/**` 전체, `.mcp.json` 을 직접 쓰지 않는다(훅이 거부한다). 읽기 명령도 거부된다.
- doctor FAIL 을 남긴 채 "설치 완료" 라고 말하지 않는다.
