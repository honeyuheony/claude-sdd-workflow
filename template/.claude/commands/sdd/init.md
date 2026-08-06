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

레포 **최상위**에서 실행한다. 하위 디렉토리면 `install.sh` 가 exit 2 로 거부한다.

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

## 3. 설치

```bash
bash <하네스 경로>/install.sh "$PWD"        # --dry-run 이면 뒤에 붙인다
```

종료 코드: `0` 정상 / `2` git 레포 아님·최상위 아님 / `3` python3 없음 / `4` claude 없음.

출력에서 `[보류] <경로> — 수정본이 있어 <경로>.sdd-new 로 병기했다` 줄을 **전부** 모아
사용자에게 목록으로 보여준다. 병기 파일은 자동 병합하지 않는다.

`CLAUDE.md` 와 `.sdd/config.json` 은 사용자 소유 구역이라 `--force` 로도 덮어쓰지 않는다.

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

## 6. `.sdd/config.json` 반영 — 모델은 이 파일을 쓸 수 없다

`.sdd/**` 는 §6.3 **무조건 deny** 경로다. Write/Edit 도, 셸 리다이렉트도 거부된다.
따라서 최종 JSON 을 코드블록으로 제시하고 **사용자가 직접** 적용하게 한다.

```
승인된 값을 반영하려면 아래를 직접 실행하세요(모델은 .sdd/ 를 쓸 수 없습니다):

  ${EDITOR:-vi} .sdd/config.json
```

바꿔야 할 키와 값만 짚어준다. 전체 파일을 다시 쓰라고 하지 않는다.

## 7. 검증

```bash
.claude/hooks/sdd/sdd doctor
```

`summary.fail` 이 0 이어야 설치가 끝난 것이다. 특히 다음 둘은 실패하면 강제력이 없다는 뜻이다:

- `self-test` — 합성 payload 로 write-guard 가 deny JSON 을 내는지
- `hooks` — 훅 9개 등록

`gitignore` FAIL 은 `.claude/hooks/sdd/sdd doctor --repair` 로 고친다.

## 8. 보고

설치 파일 수 / 병기 파일 / 탐지 결과 / doctor 요약 / 남은 수동 작업(`.sdd/config.json` 편집)을
한 화면에 정리하고, 다음 단계로 `/sdd:plan` 을 안내한다.

## 하지 않는 것

- `.sdd/**`, `.claude/**` 전체, `.mcp.json` 을 직접 쓰지 않는다(훅이 거부한다). 읽기 명령도 거부된다.
- doctor FAIL 을 남긴 채 "설치 완료" 라고 말하지 않는다.
