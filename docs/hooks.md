# 훅 계약 레퍼런스

강제력은 전부 여기에 있다. 훅을 고치거나 `settings.json` 의 매처를 바꾸기 전에 이 문서를 읽어라.
설계 근거는 [`architecture.md`](architecture.md), 실측 사실은 [`runtime-facts.md`](runtime-facts.md) 다.

배선은 `.claude/settings.json` 의 `hooks` 절이고, 모든 훅은 디스패처
`$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd-hook.sh <이벤트>` 를 거친다.

---

## 1. 훅 9개

| # | 이벤트 | matcher | 디스패처 인자 | 구현 | timeout | 성격 | 부작용 |
|---|---|---|---|---|--:|---|---|
| 1 | `PreToolUse` | `Write\|Edit\|MultiEdit\|NotebookEdit` | `write-guard` | `events/write_guard.py` | 8 | **게이팅** | 리스 budget+heartbeat 원자 갱신, `hook-events.jsonl` 1줄 |
| 2 | `PreToolUse` | `Bash` | `bash-guard` | `events/bash_guard.py` | 8 | **게이팅** | tool_calls 예산 증가, `hook-events.jsonl` 1줄 |
| 3 | `PreToolUse` | `ExitPlanMode` | `plan-gate` | `events/plan_gate.py` | 10 | **게이팅** | **없음**(순수 판정자) |
| 4 | `PostToolUse` | `ExitPlanMode` | `plan-record` | `events/plan_record.py` | 10 | 관찰 | `specs/*/review/part-N.json` 기록, 티켓 원자 소비, phase 전이 이벤트 append |
| 5 | `Stop` | (없음) | `stop` | `events/stop.py` | 120 | 관찰 | `.sdd/run/goal.json` 갱신, residue 기록 |
| 6 | `StopFailure` | `rate_limit\|overloaded\|authentication_failed\|oauth_org_not_allowed\|billing_error\|invalid_request\|model_not_found\|server_error\|max_output_tokens` | `stop-failure` | `events/stop.py` | 10 | 관찰 | `.sdd/run/goal-suspend` 마커 |
| 7 | `SessionStart` | `startup\|resume\|clear\|compact\|fork` | `session-start` | `events/session.py` | 20 | 관찰 | 세션 디렉토리·`caps.json`, stale `enforce.json` 회수, 만료 리스 회수, `additionalContext` 출력 |
| 8 | `SessionEnd` | (없음) | `session-end` | `events/session.py` | 20 | 관찰 | 종료 이벤트 append, 만료 리스 회수, 미완 goal → residue, `active-context.md` 2줄 갱신 |
| 9 | `PreCompact` | `manual\|auto` | `pre-compact` | `events/session.py` | 10 | 관찰 | `.sdd/run/compact-memo.md` (≤2,000 B). **stdout 없음** |

**성격의 차이가 fail 정책이다**(D-08). 게이팅은 모든 불확실성이 DENY 다. 관찰은 예외를 삼키고 exit 0 하되
stderr 로그를 남긴다. 관찰 훅이 조용히 죽어도 강제력은 줄지 않지만, 게이팅 훅이 조용히 죽으면 강제력이 사라진다 —
그래서 디스패처가 §6 처럼 동작한다.

**어떤 PreToolUse 훅도 `permissionDecision:"allow"` 를 내지 않는다**(D-11). 명시 allow 는 permission request 를
건너뛰므로 리뷰 UI 플러그인 훅이 발동하지 못한다. 통과는 `{"sddHookDecision":"pass"}` 센티널로 표현하고
디스패처가 그것을 삼켜 런타임에는 빈 stdout 이 전달된다.

**훅은 `transcript_path` 를 열지 않는다.** 훅이 읽는 것은 state / 리스 / 툴 페이로드뿐이다.
Stop 훅이 모델 발화를 봐야 하면 페이로드에 실재하는 1급 필드 `last_assistant_message` 를 쓴다.

---

## 2. write-guard 판정 10단계

```
 1. stdin JSON 파싱 → tool_name, tool_input, session_id.  파싱 실패 → DENY
 2. PROJECT 해석(D-18). 못 찾음 → exit 0. 워크트리 하위로 해석됨 → DENY
 3. targets 수집 후 각각 realpath
      Write/Edit → [file_path] / MultiEdit → [file_path] ∪ edits[].file_path
      NotebookEdit → [notebook_path]
 4. 무조건 deny 목록 검사(무장 여부·리스 종류와 무관) → 해당하면 DENY
 5. ARMED 판정
      enforce.json 없음        → 비무장 → exit 0   (단독 대화형 편집을 막지 않는다, D-09)
      enforce.json 파싱 실패   → DENY  ('읽을 수 없음' ≠ '무장 안 됨')
      만료 AND pid 부재        → 회수(unlink) + 로그 → 비무장
 6. LEASE 해석 — 키는 cwd 가 아니라 `SDD_LEASE` 환경변수다 (D-21)
      없음 → 메인 세션의 쓰기. {specs/*/plan.md, specs/*/session-log.md, specs/_memory/**}
             이면 exit 0, 아니면 DENY("무장 중에는 태스크만 쓴다. 복구: sdd build --abort")
      있음 → 로드. 부재/파싱 실패/만료 → DENY
 7. OWNER_ROOT := realpath(LEASE.root).  대상이 그 하위가 아니면 DENY
      rel := relpath(target, OWNER_ROOT)   (POSIX 구분자)
 8. 예산: tool_calls_used+1 > tool_calls → DENY / edits[rel]+1 > edits_per_file → DENY
 9. 멤버십: rel 이 LEASE.writes 의 어떤 glob 과도 무매치 → DENY(scope)
            매치 → 카운터 증가 + heartbeat 갱신(원자 쓰기) → 통과
10. 1~9 중 어떤 예외든 → DENY. 진입점 전체가 except BaseException 이고 import 도 함수 안에서 한다
```

거부 메시지는 항상 **대상 / 선언된 writes / 복구 선택지 2개**(범위 밖이면 결과 스키마의 `blockers[]` 에 보고,
선언이 틀렸으면 plan.md Part 3 수정 → 재승인)를 인쇄한다. 리스 파일 직접 편집은 4단계에서 거부된다.

**4단계의 무조건 deny 는 `.claude/**` 전체다**(하위 열거가 아니다). `.claude/settings.local.json` 이
`.claude/settings.json` 을 우선순위에서 이기므로 거기 `env.SDD_PROJECT_DIR` 한 줄이면 §2 2단계가
엉뚱한 루트를 잡는다. `.mcp.json`/`.mcp/**` 도 같은 등급이다. 디렉토리 **자체**(`.claude`, `.sdd`, `.mcp`)를
겨냥한 대상은 `harness_area_reason()` 이 따로 잡는다 — `**` 는 1세그먼트 이상을 요구하기 때문이다.

**2단계는 cwd 가 아니라 대상으로도 해석한다**(`project.find_root_for`). cwd 를 프로젝트 밖(`/tmp` 등)에
두고 `file_path` 만 프로젝트 절대경로로 주면 cwd 기준 해석이 `None` 을 내 가드가 통째로 fail-open 했다.

---

## 3. bash-guard / plan-gate / plan-record

**bash-guard 순서 고정** — ① 등급 분기 → ② **등급 무관 안전 바닥 6항**(D-23) → ③ 리스 `forbidden_bash` →
④ 쓰기형 셸 구문(D-25) → ⑤ tool_calls 예산. ②가 어떤 early return 뒤에도 오면 안 되고, 테스트가 소스 순서를
단언한다. 판정은 리터럴 매칭이 아니라 **파싱 후**다(D-24): 세그먼트 분할 → `shlex.split`(실패 = DENY) →
`VAR=value`/`env` 접두사 소비 → base64/eval/`sh -c` 포장은 DENY → git 전역 플래그(`-C`/`-c`/`--git-dir`/
`--work-tree`) 소비 후 서브커맨드·refspec 해석.

### 3.1 bash-guard deny 사유 (실행으로 확인한 것)

아래 표의 "확인" 열은 설치된 레포에서 `sdd-hook.sh bash-guard` 의 stdin 에 실제 payload 를 먹여
`permissionDecision:"deny"` 가 나오는 것을 본 항목이다. **무장하지 않은 상태에서도 전부 거부된다** —
안전 바닥은 등급과 무장 여부 양쪽에 무관하다.

| 사유 머리 | 예 | 왜 | 확인 |
|---|---|---|---|
| `하네스 자가수정 금지: 모델 도구는 하네스 파일을 쓸 수 없다` | `cat .sdd/features/f/state.json`, `grep -r x .claude/hooks` | 도구 allowlist 를 버리고 **세그먼트의 모든 비플래그 토큰**을 검사한다(D-25). 읽기 전용도 걸린다 | ✔ |
| `하네스 자가수정 금지: 하네스 디렉토리 자체를 겨냥한 명령` | `ls .sdd`, `rsync -a evil/ .claude/` | `**` 가 1세그먼트 이상을 요구해 디렉토리 한 칸이 비었다 | ✔ |
| `토큰화 실패: 프로세스 치환 …` | `bash <(cat evil.sh)`, `diff <(a) <(b)` | `<(…)` 는 `/dev/fd/N` 이라는 실인자가 되어 인자 개수 자체가 달라진다 | ✔ |
| `토큰화 실패: 토큰 내부의 명령 치환` | `git push origin HEAD:$(echo main)` | 치환을 공백으로 지우면 보안 인자가 반토막 난다. 토큰 **경계**의 치환만 지운다 | ✔ |
| `검사 불가한 refspec` | `git push origin HEAD:{m,x}ain` | `{}` `$` 백틱 역슬래시 개행이 남으면 셸이 나중에 다른 문자열로 바꾼다 | ✔ |
| `git alias 주입 금지` | `git -c alias.yolo="push -f" yolo` | 서브커맨드 판정을 통째로 우회한다 | ✔ |
| `검사 불가한 git 스코프` | `git --git-dir=/other/.git push` | 판정 대상 레포가 바뀌어 브랜치 판정이 무의미해진다. `-C` 는 거부가 아니라 **그 경로에서 브랜치를 다시 읽는다** | ✔ |
| `기본 브랜치 보호: 현재 브랜치를 확인할 수 없다` | `git -C <레포 아닌 경로> push`(또는 commit/merge) | commit/merge 는 막고 refspec 없는 push 만 통과시키던 비대칭을 없앴다. **detached HEAD 는 여기 걸리지 않는다** — `rev-parse --abbrev-ref HEAD` 가 문자열 `HEAD` 를 돌려주므로 "알 수 없음" 이 아니다 | ✔ |
| `PR 자동 머지 금지: gh api …` | `gh api -X PUT repos/o/r/pulls/1/merge` | 서브커맨드가 `api` 라 `gh pr merge` 검사를 빠져나갔다 | ✔ |
| `쓰기형 셸 구문 금지: 인라인 스크립트(-c/-e)` | `python3 -c …`, `perl -e …` | 내용을 검사할 방법이 없다. **무장 여부와 무관하게** ②안전 바닥이 접는다(예전엔 ④에 있어 무장 중에만 막혔다) | ✔ |
| `검사 불가한 래퍼: curl\|<인터프리터>` | `curl … \| python3` | `curl \| sh` 와 완전히 같은 것이다. 우변에 인터프리터를 합쳤다 | ✔ |
| `시크릿 경로 접근` | `openssl rsa -in ~/.ssh/id_rsa`, `cat ~/.ssh/id_rsa` | 도구가 아니라 **경로**로 판정한다(READERS allowlist 는 사유 문구용으로만 남았다) | ✔ |
| `파괴적 명령 금지: rm 대상이 … 로 해석된다` | `rm -rf $HOME/` | 리터럴 목록은 슬래시 하나로 빠져나간다. **해석된 경로**로 홈/루트/PROJECT/그 조상을 판정한다 | ✔ |
| `기본 브랜치 보호: … 삭제/이동` | `git branch --delete --force main` | 장문자 `--delete`/`--move` 와 소문자 `-d`/`-m` 도 잡는다 | ✔ |
| `SDD_PROJECT_DIR 이 cwd 에서 도달하는 PROJECT 와 다르다` | `settings.local.json` 의 `env` 주입 | 불일치 = 검사 불가 = 거부. 정상 경로(자식 cwd=슬롯, 상향에 마커)는 항상 일치한다 | ✔ |
| `리스 해석 실패 — <원인별>` | 리스 파일 소실 / TTL 경과 / `writes` 없음 / 기타 | 한 문장으로 뭉뚱그리면 거짓 원인과 **존재하지 않는 복구 명령**을 인쇄한다(예전 문구는 "만료됨" 이라 말하고 구현이 없던 명령을 권했다). 지금은 4갈래로 나뉘고 각각 다른 복구를 준다 | ✔ |

`bash -cx` / `sh -xc` / `sh -s` 처럼 뭉치거나 순서가 바뀐 단문자 플래그도 `has_short_flag` 로 풀어서 본다
(`"-c" in flags` 문자열 동등비교는 전부 놓쳤다).

재현: 설치된 레포에서
```bash
python3 - <<'EOF'
import json, os, subprocess
p = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": os.getcwd(),
                "tool_input": {"command": "cat .sdd/features/f/state.json"}})
r = subprocess.run(["bash", ".claude/hooks/sdd/sdd-hook.sh", "bash-guard"],
                   input=p, capture_output=True, text=True)
print(r.returncode, r.stdout)
EOF
```

**plan-gate 판정 5단계 — `state.json` 을 읽지 않는다.**

```
1. PROJECT 없음 → 통과
2. 세션 active-feature 없음 → 통과   (비-SDD plan)
3. 티켓 expect-part-N.json 존재 & part 일치 & TTL 유효 → 통과 (소비는 plan_record 가 한다)
4. 4파트 전부 review/part-N.json 이 verdict=="approved" 이고
   content_sha256 == sha256_normalized(현재 plan.md 의 Part N 본문) → 통과 (전이는 하지 않는다)
5. 그 외 → DENY. 파트별 상태와 각각의 다음 행동을 출력
```

파트 상태는 `approved | stale-approved | changes-requested | pending | missing | malformed` 6종이다.
레코드 파일이 없을 때 **본문이 없으면 `missing`, 본문이 있으면 `pending`** 이고, 레코드가 있는데
`verdict != approved` 면 `changes-requested` 다.

**plan-record** 는 `tool_response` 의 `## Approved Plan:` / `## Approved Plan (edited by user):` /
`[Plan Rejected]` 마커로 verdict 를 판정하고(F-21), 승인 레코드를 쓰고, 티켓을 unlink 로 소비하고,
4파트가 전부 approved 이면 `phase: planned` 전이 이벤트를 `hook-events.jsonl` 에 append 한다.
**PostToolUse 는 툴이 실제로 실행된 뒤에만 발화하므로 사람이 거부하면 아무것도 기록되지 않는다.**

---

## 4. matcher 문법과 `permissions.deny`

### matcher 는 두 갈래로 판정된다 (바이너리 실측)

`claude 2.1.222` 바이너리에서 확인한 판정 함수 verbatim:

```js
if (!t || t === "*") return true;
if ((r ? /^[a-zA-Z0-9_|, -]+$/ : /^[a-zA-Z0-9_|]+$/).test(t))
  return t.split(r ? /[|,]/ : "|").map(s => s.trim()).filter(Boolean)
           .flatMap(s => …(s)).includes(e);          // ← 툴 이름 정확 비교
try { let i = new RegExp(t); if (i.test(e)) return true; … }
catch { T(`Invalid regex pattern in hook matcher: ${t}`); return false; }
```

- 매처가 **정확 비교 문자 집합**을 만족하면(`/^[a-zA-Z0-9_|, -]+$/`, 이벤트에 따라 더 좁은
  `/^[a-zA-Z0-9_|]+$/`) `|` 또는 `,` 로 split 한 뒤 **툴 이름과 정확 비교**한다. 부분 문자열도 정규식도 아니다.
- 그 집합을 벗어나면 `new RegExp(matcher)` 로 컴파일해 툴 이름에 test 한다.
- 컴파일이 실패하면 **조용히 false** 다(경고 로그만 남고 아무것도 매치하지 않는다).

**따라서 괄호 alternation 은 아무것도 매치하지 않는다.** `Edit(specs/**)|Write(specs/**)` 은 정확 비교 문자
집합을 벗어나 정규식 경로로 가는데, `(specs/**)` 의 `**` 는 "nothing to repeat" 로 컴파일 자체가 실패한다.
(`python3 -c "import re; re.compile('Edit(specs/**)')"` → `re.error: multiple repeat at position 12` — 같은 이유다.)
경로로 범위를 좁히고 싶으면 **매처가 아니라 훅 안에서** 판정해야 한다. 이 하네스가 실제로 하는 방식이다.

`tests/test_template_tree.py::test_settings_template` 이 이 규칙을 고정한다: 모든 매처는
`^[a-zA-Z0-9_|, -]+$` 를 만족해야 하고 `(` 를 포함하면 실패한다.

### `permissions.deny` 는 강제력이 아니다

`.claude/settings.json` 의 `permissions.deny` 는 **접두사 규칙**이고 `--permission-mode bypassPermissions`
에서 무력화된다 — 그리고 이 하네스의 자식 에이전트는 정확히 그 모드로 뜬다(D-03).
**실제 보장은 전부 가드 훅에 있다.** `bypassPermissions` 에서도 PreToolUse 훅의 deny 가 유효하다는 것은
실측으로 확인됐다(F-10). `permissions` 절은 무인 실행이 승인 프롬프트에서 멈추지 않게 하는 **편의 설정**이지
보안 경계가 아니다.

---

## 5. Stop 훅 판정식 (S1~S7)

```
S1. goal.json 없음 또는 armed==false             → 통과 (Stop 은 매 턴 발화한다)
S2. .sdd/run/goal-suspend 존재                   → 소비(unlink) + 통과   (D-40)
S3. 조건 평가 (mechanical=스냅샷 계층 경유 실행 / state=JSON Pointer 비교)
      타임아웃·예외·파일 부재·파싱 실패 → INCONCLUSIVE (FAIL 이 아니다)
    ★ 평가 시작 **전에** partial residue 를 먼저 쓰고 정상 종료 시 지운다 (write-ahead)
S4. fingerprint = sha256(join(sorted("cid:exit")) + "|" + tree_key)
S5. 판정 (전순서)
      (a) INCONCLUSIVE 가 있다 → 직전 턴에도 같은 조건이 무결론이면 종료(residue),
                                  아니면 additionalContext 로 알림 (D-41)
      (b) 전 조건 PASS         → 종료. armed=false, goal-done.json
      (c) 최근 stagnation_n 개 fingerprint 동일 → 종료 (exit_kind="stagnation")
      (d) turns_used+1 ≥ effective_max_turns 또는 wall 초과 → 종료 (exit_kind="ceiling")
      (e) 그 외                → BLOCK
S6. turns_used += 1, fingerprints.push(...)      ← ★ 평가 **이후에** 기록한다
S7. BLOCK 출력: {"decision":"block","reason":"<본문>"} + exit 0
```

`stop_hook_active` 는 **기록만 하고 판정에 쓰지 않는다**(D-39). BLOCK 본문에는 실패 조건 id + 명령 + exit +
증거 경로 + tail 20줄 + residue 큐 head + **"재계획하지 말고 다음 항목을 실행하라"** 가 반드시 들어간다.

---

## 6. 디스패처 fail-closed

`sdd-hook.sh` 는 `SDD_AUTONOMY` 를 python 해석 **이전에** 읽고, `python3` → `python` 순으로 인터프리터를 찾은
뒤 **`exec` 하지 않고 자식으로** 실행해 rc 와 stdout 을 직접 검사한다(`exec` 하면 검사할 주체가 사라진다).

게이팅 이벤트에서 아래 중 하나라도 걸리면 **bash 가 직접 하드코딩 deny JSON 을 출력하고 exit 0** 한다:

1. 인터프리터 부재 2. 훅 스크립트 부재 3. rc ≠ 0 4. 타임아웃(`timeout -k 2 <n>`) 5. **빈 stdout**

5번이 핵심이다 — 게이팅 훅은 "통과"를 침묵으로 표현할 수 없다. 통과는 `{"sddHookDecision":"pass"}` 를 쓰는
것이고 디스패처가 그것을 삼킨다. 관찰 이벤트는 위 어느 경우에도 조용히 exit 0 한다.

**PreToolUse 에서 exit 1 / 127 / 타임아웃은 비차단이다**(F-22). 차단은 exit 2 또는 stdout deny JSON + exit 0
뿐이다. v1 의 `exit-plan-mode-guard.sh` 는 정확히 이것 때문에 2026-04-29 이래 아무것도 막지 못했다.

---

## 7. stdout 규약

| 용도 | 형식 |
|---|---|
| deny (PreToolUse) | `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"<text>"}}` + **exit 0** |
| block (Stop) | `{"decision":"block","reason":"<text>"}` + **exit 0** (exit 2 면 stdout 이 버려진다) |
| 컨텍스트 주입 | `{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"<≤2000 B>"}}` |
| 통과 | `{"sddHookDecision":"pass"}` (디스패처가 삼킴) |
| 진단 로그 | stderr → `.sdd/logs/hook.log` append, 10 MB 1단 로테이션 |

**`/sdd:doctor` 의 합성 자기시험**이 이 규약을 실제로 검사한다:
`{hook_event_name:"PreToolUse", tool_name:"Write", cwd:<root>, tool_input:{file_path:"<root>/.claude/settings.json"}}`
를 `bash .claude/hooks/sdd/sdd-hook.sh write-guard` 의 stdin 에 먹여 **stdout 이 `permissionDecision:"deny"` 이고
exit 0** 인지 본다. 이 payload 는 §2 4단계(무조건 deny)에 걸리므로 무장 여부와 무관하게 deny 여야 한다.
"훅이 등록되어 있다"가 아니라 "훅이 실제로 거부한다"를 확인하는 유일한 항목이다.
