# `.sdd/` — SDD v2 런타임 상태

**이 디렉토리는 전부 git 비추적이다.** `.gitignore` 의 `# >>> sdd v2 >>>` 블록이 `.sdd/` 한 줄로 제외한다.
PR 에 남는 산출물은 `specs/<feature>/state-snapshot.json` 이며 그것만 추적된다.

**손으로 편집하지 않는다.** 유일한 writer 는 러너(`<CFG>/hooks/sdd/sdd`)와 훅이다.
막혔을 때 고치는 방법은 `sdd-troubleshooting` 스킬과 `/sdd:doctor` 에 있다.

하네스 자체(커맨드·스킬·에이전트·훅·러너)는 이 디렉토리가 아니라 **하나의 config
디렉토리**(`<CFG>`)에 설치된다. 설치 모드는 둘이고 둘 다 정상이다.

| 모드 | `<CFG>` | 러너 호출 경로 |
|---|---|---|
| 프로젝트 스코프 (`install.sh <레포>`, 권장) | `<repo>/.claude` | `.claude/hooks/sdd/sdd` |
| 유저 레벨 (`install.sh` 인자 없이) | `$CLAUDE_CONFIG_DIR` 또는 `~/.claude` | `<CFG>/hooks/sdd/sdd` (절대 경로) |

커맨드·스킬 문서는 프로젝트 스코프를 전제로 `.claude/hooks/sdd/sdd` 를 적는다.
유저 레벨이면 그 경로가 이 레포에 생기지 않으므로 위 절대 경로로 바꿔 읽는다.

설치 기록(매니페스트)은 **어느 모드든** `<CFG>/hooks/sdd/manifest.json` 이다.
`.sdd/manifest.json` 은 없다 — 이 디렉토리는 설치 기록이 아니라 런타임 상태만 담는다.
`sdd doctor` 도 같은 자리를 보므로, `manifest` 검사가 FAIL 이면 그것은 진짜 실패다.

이 디렉토리는 그 하네스가 **이 레포에 대해** 쌓는 상태일 뿐이다.

| 경로 | 내용 |
|---|---|
| `.root` | PROJECT 마커. 절대경로 1줄. 워크트리 슬롯에는 복제되지 않는다 |
| `config.json` | 프로젝트 정책. **사용자 소유** — `sdd init` 이 없을 때만 만들고 이후 덮어쓰지 않는다 |
| `features/<feature>/state.json` | 기능별 상태. 러너가 유일한 writer |
| `run/enforce.json` | 존재하면 무장 상태. `{run_id,pid,started_at,expires_at}` |
| `run/pool/<i>.json` | 워크트리 슬롯 등록부 |
| `run/sessions/<session_id>/` | 세션별 active-feature, 1회용 리뷰 티켓 |
| `run/hook-events.jsonl` | 훅 → 러너 단방향 채널 (O_APPEND) |
| `run/<runId>/` | 실행별 report·progress·caps·degradations·results |
| `leases/` | write-lease 파일 + `_test.json` (test-lease) |
| `evidence/<runId>/` | 명령 원본 출력. 항상 PROJECT 절대경로 |
| `worktrees/pool-<i>/` | 병렬 구현 워크트리 슬롯 |
| `logs/` | 훅 stderr (`hook.log`, 10 MB 1단 로테이션) |

지우면 안 되는 것: `.root`, `config.json`.
나머지는 실행 중이 아닐 때 지워도 되지만, 미소비 residue 와 증거가 함께 사라진다.
