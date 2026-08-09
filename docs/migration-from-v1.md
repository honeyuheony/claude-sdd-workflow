# v1 → v2 이관

두 종류의 잔재를 정리한다.

1. **v1 SDD 워크플로우** — `~/.claude/` 에 `cp` 로 복사해 넣었던 전역 설정. → §1, §2
2. **MoAI 프로젝트** — 레포 안의 `.moai/` 와 `.claude/{commands,skills,agents}/moai/`. → §3, §4

**자동 임포트 컨버터는 만들지 않는다.** 근거: MoAI 의 583개 SPEC 중 34개가 이미 **자기 자신과 상태가
어긋나 있고**, 자동 임포트는 그 불일치를 그대로 들여온다. 아래는 전부 수동 절차이며, 손으로 옮기는 것은
살아 있는 SPEC 몇 개뿐이다(대개 한 자리 수다).

---

## 1. `~/.claude/` 잔재 정리

v2 는 **프로젝트 스코프 `.claude/` 가 정본**이다. `~/.claude/` 에 v1 파일이 남아 있으면 두 세트의 규칙이
동시에 로딩되어 서로 모순된다. 특히 위험한 것은 **훅**이다 — v1 의 `exit-plan-mode-guard.sh` 가 남아 있으면
`ExitPlanMode` 에 훅이 두 개 걸린다.

```bash
# 0) 먼저 통째로 백업한다. 지우기 전에.
STAMP=$(date +%Y%m%dT%H%M%S)
tar czf ~/claude-v1-backup-$STAMP.tar.gz -C ~ .claude
echo "백업: ~/claude-v1-backup-$STAMP.tar.gz"

# 1) 지금 무엇이 있는지 본다 (지우기 전에 눈으로 확인)
ls -la ~/.claude/ ~/.claude/rules ~/.claude/hooks ~/.claude/commands ~/.claude/skills 2>/dev/null
```

지울 대상은 v1 이 배치했던 것만이다. 아래는 **삭제가 아니라 격리**(옮기기)라 되돌릴 수 있다:

```bash
OLD=~/.claude/_v1-retired-$STAMP; mkdir -p "$OLD"

# v1 이 배치한 파일들
for p in rules CLAUDE.md \
         hooks/exit-plan-mode-guard.sh \
         commands/start-session.md commands/end-session.md \
         scripts/context-bar.sh \
         skills/plan-lifecycle skills/standard-plan-mode skills/steering-load \
         skills/oracle-consultation skills/agent-handbook skills/dev-experiment ; do
  [ -e ~/.claude/"$p" ] && mkdir -p "$OLD/$(dirname "$p")" && mv ~/.claude/"$p" "$OLD/$p"
done
find "$OLD" -type f | sort
```

`~/.claude/settings.json` 은 **지우지 말고 편집한다**(사용자의 다른 설정이 섞여 있다). 아래 키를 제거한다:

| 제거할 키 | 이유 |
|---|---|
| `hooks.PreToolUse` 중 `exit-plan-mode-guard.sh` 항목 | v2 의 `plan-gate` 와 경쟁한다. v1 것은 어차피 아무것도 막지 못했다 |
| `enabledPlugins` 의 superpowers / hookify / context7 | v2 는 필수 플러그인이 0개다. 계속 쓰고 싶으면 남겨도 되지만 하네스는 참조하지 않는다 |
| `"language": "korean"` | **설정 키가 아니다.** 무시되고 있었다 |
| `"effortLevel"` | 문서화된 키가 아니다 |
| `statusLine` 이 `context-bar.sh` 를 가리키는 항목 | 스크립트를 격리했으므로 깨진다. 프로젝트의 `sdd-statusline.sh` 가 대신한다 |

편집 후 확인:

```bash
python3 -c "import json;json.load(open('$HOME/.claude/settings.json'));print('JSON OK')"
claude doctor
```

문제가 없으면 며칠 뒤 `$OLD` 디렉토리를 지운다. 서두를 이유가 없다.

---

## 2. v1 파일 → v2 대응표

| v1 (`claude-config/`) | v2 | 비고 |
|---|---|---|
| `CLAUDE.md` | `template/CLAUDE.md.tmpl` → 타깃의 `CLAUDE.md` | 절대 규칙·언어 규칙·충돌 해결은 유지. Auto Memory 표·`rules/` 인덱스·플러그인 표는 삭제 |
| `rules/01-principles.md` | `skills/sdd/engineering-discipline/SKILL.md` | Red 품질 기준·3-Failure Rule·Hypothesis First·Tidy First 는 verbatim 유지 |
| `rules/02-architecture.md` | `skills/sdd/engineering-discipline/references/architecture.md` | 거의 그대로 |
| `rules/03-coding.md` | `skills/sdd/python-conventions/SKILL.md` | uv/FastAPI/pytest/alembic 관례를 덧붙였다 |
| `rules/04-integration.md` | **삭제** | 사이클 프로토콜의 세 번째 사본이며 이미 드리프트했다 |
| `commands/start-session.md` | **커맨드 아님** — `SessionStart` 훅(`events/session.py`) + `/sdd:status` | 세션을 여는 데 사람의 커맨드가 필요 없어졌다. 상태 출처는 `sdd status` 이고 Ultraplan 공지·소문자 status 필터는 삭제 |
| `commands/end-session.md` | **커맨드 아님** — `/sdd:verify` + `/sdd:close` | AC 기반 완료 평가는 verify 의 AC 러너가, 메모리 등재는 close 의 `specs/_memory/NNN-slug.md` 단계가 이어받았다(등재는 사용자 승인 후에만) |
| `hooks/exit-plan-mode-guard.sh` | `events/plan_gate.py` + `events/plan_record.py` | 이유는 [`../CHANGELOG.md`](../CHANGELOG.md) |
| `skills/plan-lifecycle/` | `skills/sdd/plan-authoring/` | 문서 형식과 메모리 규칙을 분리했다 |
| `skills/standard-plan-mode/` | `skills/sdd/review-cycle/` | Pre-Edit Checklist 5문항 + 함정 노트는 verbatim. 사이클 정의는 게이트 2개로 다시 썼다 |
| `skills/agent-handbook/` | `skills/sdd/task-execution/` | 반환 계약을 JSON Schema 로 승격했다 |
| `skills/dev-experiment/` | **이관하지 않았다** | v2 스킬 트리에 대응물이 없다. 실패 기록은 `specs/_memory/failure-patterns.md` 로 흡수됐다 |
| `skills/oracle-consultation/`, `skills/steering-load/` | **삭제** | 이유는 CHANGELOG |
| `scripts/context-bar.sh` | `scripts/sdd-statusline.sh` | 잔여 컨텍스트 추정치 폐지 |

**저장 위치가 바뀐다**: v1 은 프로젝트마다 `specs/` 를 썼고 메모리는 `~/.claude/` 아래였다.
v2 는 **메모리도 레포 안**(`specs/_memory/`)이다. 기존 메모리에서 살릴 것이 있으면 손으로 옮긴다 —
등재 기준(특히 **부정 목록**: 일회성 환경 문제 / 도구 quirk / CLAUDE.md 위반은 등재하지 않는다)은
SessionStart 훅이 세션마다 자동으로 브리핑한다(`events/session.py`).

---

## 3. `.moai/` 동결 체크리스트

목표는 **`.moai/` 를 읽기 전용 아카이브로 만들고, 살아 있는 작업만 v2 로 손으로 옮기는 것**이다.
지우지 않는다 — 나중에 참조할 일이 생긴다.

### 3-1. 마지막 상태 스냅샷을 먼저 만든다

동결하면 더 이상 갱신되지 않으므로, **동결 직전의 상태를 한 파일로 고정**한다.
MoAI 의 상태는 세 곳에 흩어져 있다:

| 무엇 | 어디 |
|---|---|
| SPEC 별 상태 | `.moai/specs/SPEC-*/spec.md` 의 프론트매터 `status` / `tier` / `lifecycle` / `issue_number` |
| 페이즈 원장 | `.moai/specs/SPEC-*/progress.md` (스키마 없는 추가형 로그) |
| 런타임 상태 | `.moai/state/` (goal, loop-verdict, routing-ledger, audit-gate) |

`jq` 없이 python3 표준 라이브러리만으로 인벤토리를 만든다:

```bash
python3 - <<'PY' > .moai/FROZEN-inventory.tsv
import os, glob
KEYS = ("status", "tier", "lifecycle", "issue_number")
print("spec\t" + "\t".join(KEYS) + "\tprogress_lines\tlast_progress")
for spec in sorted(glob.glob(".moai/specs/*/spec.md")):
    name = os.path.basename(os.path.dirname(spec))
    text = open(spec, encoding="utf-8", errors="replace").read()
    fm = text.split("---", 2)[1] if text.startswith("---") else ""
    got = {}
    for line in fm.splitlines():
        k, _, v = line.partition(":")
        if k.strip() in KEYS:
            got[k.strip()] = v.strip().strip("\"'")
    prog = os.path.join(os.path.dirname(spec), "progress.md")
    lines = open(prog, encoding="utf-8", errors="replace").read().splitlines() if os.path.exists(prog) else []
    tail = next((l.strip() for l in reversed(lines) if l.strip()), "")
    print("\t".join([name] + [got.get(k, "") for k in KEYS] + [str(len(lines)), tail[:120]]))
PY
wc -l .moai/FROZEN-inventory.tsv
```

이 TSV 가 §4 매핑 표의 입력이다. **동결 이후에는 이것이 유일한 요약본**이므로 git 에 커밋한다.

### 3-2. 동결 노트를 남긴다 (읽기 전용으로 만들기 **전에**)

```bash
cat > .moai/FROZEN.md <<EOF
# 이 디렉토리는 동결됐다

- 동결 시각: $(date -Is)
- 동결 시점 커밋: $(git rev-parse HEAD)
- 이유: SDD v2 로 이관. v2 는 .moai/ 를 읽지 않는다.
- 마지막 상태 요약: .moai/FROZEN-inventory.tsv
- 살아 있던 SPEC 의 이관 결과: docs/moai-spec-mapping.md
- 되돌리려면: chmod -R u+w .moai
EOF
git add .moai/FROZEN.md .moai/FROZEN-inventory.tsv
```

### 3-3. 읽기 전용으로 만든다 (실제 명령)

```bash
# 파일에서 쓰기 비트를 뺀다
find .moai -type f -exec chmod a-w {} +
# 디렉토리에서도 뺀다 → 새 파일 생성·삭제도 막힌다
find .moai -type d -exec chmod a-w {} +

# 확인: 쓰기 가능한 항목이 0건이어야 한다
find .moai \( -type f -o -type d \) -writable -print | head
```

마지막 명령이 아무것도 출력하지 않으면 동결된 것이다. **되돌리기**: `chmod -R u+w .moai`.

> `chmod` 는 같은 사용자의 의도적 우회를 막지 못한다(루트도 마찬가지다). 이것은 보안 경계가 아니라
> **사고 방지**다 — 도구나 스크립트가 실수로 `.moai/` 를 갱신하는 것을 막는 것이 목적이다.
> 진짜 불변 아카이브가 필요하면 `tar czf moai-frozen-$(date +%Y%m%d).tar.gz .moai` 를 따로 보관한다.

### 3-4. MoAI 훅·커맨드를 내린다 (이것을 빼먹으면 v2 가 깨진다)

MoAI 는 **Stop 훅을 6개 등록**하고 그중 2개가 `decision: block` 을 경쟁 발행했다.
v2 는 **Stop 훅을 하나도 배선하지 않는다** — 남아 있는 MoAI Stop 훅은 v2 가 대체하지 않으므로
직접 내려야 한다. `/sdd:doctor` 의 훅 배선 검사가 남은 배선을 잡는다.

```bash
grep -n "moai" .claude/settings.json          # 남은 배선을 눈으로 확인
mkdir -p .claude/_moai-retired
for d in commands/moai skills/moai agents/moai workflows; do
  [ -e .claude/"$d" ] && mv .claude/"$d" .claude/_moai-retired/
done
```

그런 다음 `.claude/settings.json` 에서 `moai` 를 가리키는 `hooks` 항목과 `enabledPlugins` 를 제거하고:

```bash
python3 -c "import json;json.load(open('.claude/settings.json'));print('JSON OK')"
```

**v2 설치는 이 정리 뒤에 한다.** `install.sh` 는 `.claude/settings.json` 을 관리 파일로 배치하므로,
사용자가 수정한 상태면 덮어쓰지 않고 `.claude/settings.json.sdd-new` 로 병기한다(D-43) — 그 경우 두 파일을
손으로 병합해야 한다. 미리 정리해 두면 이 단계가 없다.

---

## 4. 살아 있는 SPEC 을 v2 로 옮긴다

### 4-1. 무엇이 "살아 있는가"

`.moai/FROZEN-inventory.tsv` 에서 `status` 가 `in-progress` 또는 `planned` 인 것만이다.
`implemented` / `completed` / `superseded` / `archived` / `rejected` 는 옮기지 않는다 — 이미 끝났거나 죽었다.

> **주의**: MoAI 의 상태 필터는 소문자 비교라 `In-Progress` 같은 표기를 놓쳤다. 위 스크립트는 값을 그대로
> 출력하므로 **대소문자가 섞인 값이 보이면 그것도 살아 있는 것으로 취급하라.**

### 4-2. 매핑 표를 만든다

`docs/moai-spec-mapping.md` 를 새로 만들고 아래 서식으로 채운다. 이 표가 이관의 **유일한 기록**이다.

```markdown
# MoAI SPEC → SDD v2 feature 매핑

동결 커밋: <sha>   /   작성: <날짜>

| SPEC | 제목 | MoAI status | 기존 브랜치 | v2 feature | 처분 | 근거 |
|---|---|---|---|---|---|---|
| SPEC-042 | 토큰 자동 갱신 | in-progress | feature/SPEC-042-token | `001-token-refresh` | adopt-branch | 브랜치에 커밋 7개, 테스트 통과 |
| SPEC-051 | 결제 웹훅 | planned | (없음) | `002-payment-webhook` | 새로 계획 | 코드 0줄. 계획만 있었다 |
| SPEC-038 | 검색 개선 | in-progress | feature/SPEC-038-search | — | 폐기 | 3개월 정지. 요구사항이 바뀌었다 |
```

- **v2 feature 번호는 `NNN-<slug>` 이고 SPEC 번호를 물려받지 않는다.** `001` 부터 새로 센다 —
  SPEC 번호를 유지하면 두 체계가 영원히 얽힌다.
- `처분` 은 `adopt-branch` / `새로 계획` / `폐기` 셋 중 하나다. **비워 두지 마라.**
- `근거` 는 한 줄이라도 반드시 적는다. 6개월 뒤 "왜 이건 안 옮겼지"를 묻는 것은 자기 자신이다.

### 4-3. `--adopt-branch` — 이미 코드가 있는 SPEC

작업 중인 브랜치가 있으면 처음부터 다시 구현하지 않는다.

```
/sdd:plan "토큰 만료 시 refresh 로 1회 재발급한다" --feature 001-token-refresh --adopt-branch feature/SPEC-042-token
```

이때 일어나는 일:

1. `feature/SPEC-042-token` 이 `state.integration_branch` 가 되고, `base_sha` 는 **merge-base** 로 잡힌다.
   기존 커밋을 다시 쓰거나 리베이스하지 않는다.
2. 그 위에서 평소대로 Part 1~4 를 작성하고 게이트 A·B 를 사람이 승인한다. **기존 코드가 있다고 리뷰를 건너뛰지 않는다** —
   AC 가 없으면 완료를 정의할 수 없기 때문이다.
3. 이미 구현이 끝난 태스크는 실행하지 말고 **증거와 함께 인수**한다:

```
/sdd:build --feature 001-token-refresh --adopt T003 --evidence "uv run pytest tests/auth/test_refresh.py -q"
```

- 증거 명령의 **exit 0 으로만** 인정한다. "구현했다"는 서술은 근거가 아니다(D-17).
- `tdd` 요구는 면제되지만 `adopted: true` 가 `state.json` 과 **PR 본문에 남는다.** 은폐 경로가 아니다.
- 인수할 것이 없으면 그냥 `/sdd:build` 를 돌려 나머지를 정상 실행한다.

### 4-4. 이관 후 확인

```
/sdd:doctor        # 훅 배선 5개 · 이름 충돌 · 예산 · 매니페스트 드리프트
/sdd:status        # phase · 태스크 · 마지막 verdict
```

`doctor` 의 `name-conflict` 검사가 `sdd` 라는 토큰이 기존 코드와 부딪치는지 본다. 부딪치면 이관을
멈추고 먼저 해결한다 — 훅이 잘못된 파일을 프로젝트 루트로 해석하는 것보다 낫다.

마지막으로 `.moai/` 가 여전히 읽기 전용인지 한 번 더 본다:

```bash
find .moai \( -type f -o -type d \) -writable -print | head
```

출력이 있으면 무언가가 동결을 풀었다는 뜻이다. 무엇이 그랬는지 찾기 전에는 v2 작업을 계속하지 마라.
