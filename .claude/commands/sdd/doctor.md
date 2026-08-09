---
description: 설치 상태 진단과 하네스 업데이트.
argument-hint: "[--repair] [--update --from <하네스 레포>]"
---

# /sdd:doctor — 진단 · 복구 · 업데이트

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| (없음) | 진단만 한다. 아무것도 고치지 않는다 |
| `--repair` | 고칠 수 있는 것만 고친다: 실행권한, `.gitignore` 마커 블록, stale 무장, stale test-lease |
| `--update --from <하네스 레포>` | managed 파일을 교체한다. `--from` 대신 `$SDD_TEMPLATE_DIR` 도 된다 |

```bash
.claude/hooks/sdd/sdd doctor
.claude/hooks/sdd/sdd doctor --repair
.claude/hooks/sdd/sdd doctor --update --from ~/src/claude-sdd-workflow
```

출력: `ok`, `checks[]{id,level,message,detail}`, `summary{fail,warn,info,ok}`,
`failures[]`, `warnings[]`, `infos[]`.
`level` 은 `ok|warn|fail|info` 이고, `fail` 이 하나라도 있으면 `ok:false` + exit 1 이다.
`info` 는 **판정이 아니라 사실 보고**다 — ok 로 세지 않는다(세면 "확인했다"는 거짓 주장이 된다).

---

## 1. 검사 항목 — id 별 의미와 복구

### 강제력 (여기가 FAIL 이면 하네스는 장식이다)

| id | 뜻 | 복구 |
|---|---|---|
| `self-test` | 합성 payload 를 stdin 으로 먹여 write-guard 가 **deny JSON 을 stdout 으로** 내는지. `.claude/settings.json` 쓰기 시도는 무장 여부와 무관하게 거부돼야 한다 | `detail.stdout`/`stderr` 를 보고 원인을 찾는다. 훅이 실행 안 되면 `exec:*` 와 `hooks` 를 먼저 본다 |
| `hooks` | `.claude/settings.json` 의 훅 등록이 기대 배선과 정확히 같은지 + 모든 command 가 `$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd-hook.sh ` 접두사인지. **기대값을 여기에 옮겨 적지 않는다** — `detail.expected` 가 정본이다 | `detail.expected` 와 `detail.got` 을 나란히 보여주고, `detail.bad_commands` 와 함께 `--update` 로 settings 를 되돌린다 |
| `exec:.claude/hooks/sdd/sdd-hook.sh` `exec:.claude/hooks/sdd/sdd` | 실행권한(`-x`) | `--repair` 가 `chmod 755` 한다 |
| `exec:.claude/scripts/sdd-statusline.sh` | 상태줄 스크립트. **warn** — 없어도 강제는 동작한다 | `--update` |

### 실행 전제

| id | 뜻 |
|---|---|
| `python` | 3.9 이상 |
| `bin:git` `bin:claude` | **fail**. `claude` 없이는 자식 프로세스 전송이 불가능해 `/sdd:build` 의 태스크 실행 자체가 성립하지 않는다 |
| `bin:gh` `bin:docker` | **warn**. 각각 PR 생성, docker 스위트 격리가 강등된다 |
| `bin:uv` | **warn** 이지만 강등이 아니라 **검증 전면 실패**다. 기본 `config.verify.*` 가 전부 `uv run …` 이라 배치·AC·최종 독립 패스가 exit 127 이 된다. uv 를 설치하거나 `.sdd/config.json` 의 verify 명령을 이 프로젝트 것으로 바꾼다 |
| `ceiling` | `nproc` → 실효 동시성 상한. `clamped:true` 면 요청값이 깎였다. `detail.binding` 에 구속 사유가 있다 |

### 예산 (D-46 / D-47)

| id | 뜻 | 임계 |
|---|---|---|
| `budget:always-loaded` | `CLAUDE.md` + 스킬/커맨드/에이전트 frontmatter `description` 합 + SessionStart 주입 예산 2,000 B. 셋은 **설치 config 디렉토리**에서 센다 — 유저 레벨 설치도 같은 값이 나온다 | 합계 10,500 B 초과 시 **FAIL** |
| `budget:adoption` | README Quickstart 절 줄 수 + `<!-- sdd:required-reading -->` 마커가 있는 `docs/*.md` 전체 줄 수 + 커맨드 파일 개수 | 400줄 초과 시 **WARN** |

`detail.caps` 에 개별 상한이 있다: CLAUDE.md 4,000 / 스킬 2,000 / 커맨드 1,500 / 에이전트 700 B.
초과했으면 어느 항목이 얼마나 넘었는지 계산해 보여준다.

### 설치 정합

| id | 뜻 | 복구 |
|---|---|---|
| `manifest` | `<설치 config 디렉토리>/hooks/sdd/manifest.json` 대비 현재 파일 sha 비교(경로 기준선도 그 config 디렉토리다). `missing` 은 FAIL, `modified` 는 WARN | `modified` 는 사용자 수정본이다. `--update` 는 그것을 덮지 않고 `.sdd-new` 로 병기한다 |
| `gitignore` | `.gitignore` 에 `# >>> sdd v2 >>>` … `# <<< sdd v2 <<<` 블록 존재 | `--repair` 가 삽입한다. `.sdd/` 가 추적되면 워크트리·리스가 통째로 커밋된다 |
| `name-conflict` | PATH 의 다른 `sdd` 실행파일, `<설치 config 디렉토리>/{commands,agents,skills}/sdd.md` | 이름을 바꾸거나 파일을 옮긴다 |

### 런타임 잔재

| id | 뜻 | 복구 |
|---|---|---|
| `enforce` | 무장 상태. pid 가 없으면 stale 이다 | `sdd build --abort` 또는 `--repair` |
| `test-lease` | `.sdd/leases/_test.json` 만료 여부 | `sdd testlease release` 또는 `--repair`(teardown 포함) |
| `compose-orphans` | 이름이 `sdd_` 로 시작하는 남은 compose 스택 | `docker compose -p <name> down -v --remove-orphans` |

### 정책

| id | 뜻 |
|---|---|
| `plannotator` | `review.backend` 와 플러그인 탐지 결과. 백엔드가 plannotator 인데 없으면 WARN. `bypassPermissions` 자식 세션에서는 프롬프트가 없어 강등된다 |
| `unattended` | `SDD_AUTONOMY=auto` 인데 `permissions.ask` 규칙이 있으면 WARN — 무인 실행이 프롬프트에서 멈출 수 있다 |
| `native-review` | 네이티브 `/code-review`·`/security-review` 가용성. **INFO 전용 — warn/fail 로 올리지 않는다.** 둘은 CLI 내장이라 파일로 확인되지 않으므로 여기서는 `claude` CLI 존재와 `.claude/commands/*.md` 오버라이드만 본다. 실제 가용성은 세션에서 `/code-review` 를 호출해 확인한다 |

---

## 2. 러너가 하지 않는 보강 점검 (수동)

```bash
cat .sdd/.root                      # 절대경로 1줄. PROJECT 마커
git worktree list                   # 고아 슬롯
find . -name '*.sdd-new' -not -path './.git/*'   # 병기된 업데이트 파일
tail -40 .sdd/logs/hook.log         # 훅이 실제로 무엇을 했는지
```

`.sdd/.root` 가 워크트리 안을 가리키면 훅이 전부 거부한다. 내용이 이 레포 루트인지 확인한다.

---

## 3. `--update` (D-43)

```bash
.claude/hooks/sdd/sdd doctor --update --from <하네스 레포>
```

규칙:

- `current_sha == deployed_sha` 인 managed 파일만 덮어쓴다.
- 사용자가 수정한 파일은 **덮지 않고** `<경로>.sdd-new` 로 병기한다.
- 사용자 소유 구역(`CLAUDE.md`, `.sdd/config.json`, `.claude/*/local/**`, `specs/**`)은 건드리지 않는다.
- 템플릿에서 사라진 파일은 우리가 배치한 그대로일 때만 지운다.

읽는 키: `updated[]`, `sidecars[]`, `removed[]`, `kept_user_zone`, `template`, `classification`, `note`.

`sidecars[]` 를 **전부** 나열하고, 각각 원본과의 diff 를 볼 명령을 함께 준다:

```bash
diff -u <경로> <경로>.sdd-new
```

업데이트 후 `.claude/hooks/sdd/sdd doctor` 를 다시 돌려 `self-test` 와 `hooks` 가 ok 인지 확인한다.

---

## 4. 보고 형식

1. `summary{fail,warn,info,ok}` 한 줄
2. **FAIL 전부** — id, message, 복구 명령
3. WARN — id, message (한 줄씩)
4. INFO — id, message (한 줄씩). 실패로 보고하지 않는다
5. ok 항목은 개수만
5. `--update` 를 돌렸으면 §3 의 결과

FAIL 이 있는데 "정상" 이라고 말하지 않는다. 특히 `self-test` FAIL 은
**하네스가 아무것도 막지 않는 상태**라는 뜻이므로 가장 먼저, 가장 크게 보고한다.

## 하지 않는 것

- `.claude/**` 아래 어떤 파일도 직접 편집하지 않는다(무조건 deny). 고치려면 하네스 레포에서
  고치고 `--update` 로 배포한다.
- 실패 항목을 "무시해도 된다" 고 넘기지 않는다.
