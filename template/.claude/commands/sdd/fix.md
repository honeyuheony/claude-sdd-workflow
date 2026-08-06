---
description: 계획 사이클 없이 스캔 큐를 고친다.
argument-hint: "\"<설명>\" | --from ruff|mypy|pytest [--writes a.py,b.py]"
---

# /sdd:fix — 유한 큐 수정 (계획 사이클 없는 유일한 변경 경로)

인자: `$ARGUMENTS`

| 인자 | 의미 |
|---|---|
| `"<설명>"` | 자유 서술. 이때 `--writes` 로 고칠 파일을 **명시해야** 리스가 만들어진다 |
| `--from ruff\|mypy\|pytest` | 스캔을 돌려 그 출력에서 큐를 만든다 |
| `--writes a.py,b.py` | 리스에 들어갈 파일 집합 |
| `--feature NNN-slug` | 기록용 이름. 생략하면 `fix` |

**생략하는 것**: plan.md, 인간 리뷰 사이클, AC 신설, 저지 패널.
**생략하지 않는 것**: 브랜치 + PR, 안전 바닥, write-lease, 증거 사다리, 5섹션 verdict.

---

## 1. 브랜치

```bash
git rev-parse --abbrev-ref HEAD
git switch -c fix/<slug>
```

기본 브랜치에서는 `git commit` 자체가 거부된다. 먼저 브랜치를 만든다.
워킹트리가 dirty 하면 커밋하거나 stash 한 뒤 시작한다.

## 2. 큐 컴파일

```bash
.claude/hooks/sdd/sdd fix-compile --from ruff
.claude/hooks/sdd/sdd fix-compile --writes src/a.py,src/b.py -- "<설명>"
```

읽는 키: `ok`, `empty`, `task`, `lease`, `base_sha`, `queue[]`(`{path,line,text}`),
`queue_total`, `scan{cmd,exit,log_path,tail}`, `brief`, `constraints[]`, `degradations[]`.

`brief` 는 러너가 큐·리스 범위·증거 규율로 조립한 **수정 브리프**다. §4 는 그 본문을 따른다.
산문으로 다시 쓰지 않는다 — 브리프와 리스가 갈라지면 갈라진 쪽은 아무도 강제하지 않는다.

- `empty:true` → **스캔이 깨끗하다. 여기서 끝낸다.** 없는 문제를 만들지 않는다.
- 리스에 넣을 파일 집합이 비면 러너가 exit 1 한다. `--writes` 를 주거나 `--from` 을 쓴다.
- `queue_total` 이 50 을 넘으면 앞 50건만 큐에 들어온다. 남은 건수를 사용자에게 알린다.

## 3. 베이스라인 캡처 (증거 사다리의 시작)

수정 전에 스캔/테스트를 한 번 돌려 로그를 남긴다. 뒤에서 Resolved / Persisting / Regression
3집합을 만들 근거다. 형식과 명령은 `sdd:task-execution` 의 증거 사다리를 따른다.

## 4. 수정 — 큐 항목만

- 리스의 `writes` 목록 **밖의 파일을 고치지 않는다.** 새 파일을 만들지 않는다.
- `specs/**`, `pyproject.toml`, `uv.lock` 을 고치지 않는다. 의존성이 필요하면 그것은 fix 가 아니다.
- 큐에 없는 문제를 발견하면 고치지 말고 보고한다. 유한 큐가 이 경로의 존재 이유다.

> 강제 범위에 대한 정직한 고지: `.sdd/**`·`specs/*/review/**`·안전 바닥 6항은 **항상** 훅이 막는다.
> 반면 `/sdd:fix` 는 `enforce.json` 을 만들지 않으므로 write-lease 범위와 `forbidden_bash` 는
> **계약이지 기계 강제가 아니다.** 계약 위반을 발견하면 즉시 멈추고 보고한다.

## 5. 검증

```bash
<스캔 명령 재실행>            # scan.cmd 를 그대로
```

베이스라인과 비교해 3집합을 만든다.

- **Regression 이 하나라도 있으면** 해당 편집을 되돌리거나(`git revert` / 편집 원복)
  `file:line` 으로 보고한다. 조용한 수용은 금지다.
- Persisting 은 남긴 채로 개수와 이유를 적는다.

## 6. 5섹션 verdict

Claim / Evidence / Baseline-attribution / Gaps / Residual-risk 로 보고한다.
Evidence 는 명령 원문 + exit + 로그 경로 + tail verbatim 이다. 요약은 증거가 아니다.

## 7. 커밋 · push · PR

```bash
git add <고친 파일들> && git commit -m "fix: <요약>"
git push -u origin fix/<slug>
gh pr create --base <config.project.pr_base> --head fix/<slug> --title "fix: <요약>" --body-file <본문>
```

PR 본문에 넣는 것: 스캔 명령과 before/after exit, 큐 건수(`queue_total`)와 처리 건수,
Persisting 목록, Regression 처리 내역, `@DEBT` 가 새로 생겼으면 그 목록.

`gh` 가 없으면 push 까지만 하고 수동 PR 절차를 안내한다. 강등이라고 명시한다.

## 하지 않는 것

- 큐 밖으로 리팩터링을 확장하지 않는다.
- 리스를 직접 편집하거나 `writes` 를 늘리지 않는다(`.sdd/**` 는 거부된다).
- 회귀를 남긴 채 PR 을 열지 않는다.
