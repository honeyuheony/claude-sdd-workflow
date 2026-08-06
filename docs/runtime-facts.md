# 런타임 실측 사실 (F-01 ~ F-23)

SDD v2 설계의 **기반 사실**을 재현 명령과 함께 보존한다. `docs/architecture.md` 의 D-nn 결정 중 절반 이상이
여기 적힌 관측값 위에 서 있다. **근거 없이 되돌리지 말 것** — 되돌리려면 아래 명령을 다시 실행해
반대 결과를 이 문서에 기록하라.

- 재확인: 2026-08-06 / `claude 2.1.222` / `python3 3.10.12` / `git 2.34.1` / `nproc=6` / WSL2
- 이 머신에 **없는 것**: `jq`, `rg`, `gh`, `uv` → 하네스 코드는 이들에 의존하지 않는다(python3 표준 라이브러리만).
- 아래 모든 명령은 이 머신에서 **그대로 실행해 통과시킨 것**이다. 복사해 붙여넣으면 재현된다.
- 커밋 sha·md5 는 실행마다 다르다. 고정된 것은 **패턴**이다. 관측 출력의 절대경로는 명령의 `$P`/`$G`
  값(`/tmp/sdd-probe`, `/tmp/sdd-gitfacts`)에 맞춰 치환했다 — 원 캡처는 다른 스크래치 경로에서 이뤄졌다.
- `console` 블록의 `$` 는 입력, 나머지는 관측 출력이다. 긴 출력은 폭에 맞춰 손으로 줄바꿈했다(내용은 verbatim).

바이너리 조회는 `grep` 이 아니라 아래 `S` 함수로 한다. 이 머신의 `grep` 은 ugrep 이라 넓은 컨텍스트 패턴에서
`exceeds complexity limits` 로 죽고, 바이너리는 1바이트 문자열과 UTF-16LE 문자열을 섞어 담고 있다.

```bash
BIN=/home/kwh1019/.local/share/claude/versions/2.1.222   # 단일 파일, 289 MB
S(){ python3 -c "
import re,sys
d=open('$BIN','rb').read()
m=re.search(sys.argv[1].encode(),d)
print(re.sub(r'[^\x20-\x7e\n]+',' ',m.group().decode('utf-8','replace')) if m else 'MISS: '+sys.argv[1])" "$1"; }
```

---

## 0.1 Workflow 툴은 제어 평면이 될 수 없다 (F-01 ~ F-06)

### F-01 `agent()` 시그니처에 `cwd` 옵션이 없다
워크플로우 서브에이전트는 작업 디렉토리를 지정할 수 없다 → 워크트리 슬롯에 태스크를 배치할 수 없다.

```console
$ S 'agent\(prompt.{0,160}'
agent(prompt: string, opts?: {label?: string, phase?: string, schema?: object, model?: string,
effort?: string, isolation?: ${$hb}, agentType?: string}): Promise<any> ...

$ S 'isolation:w\.enum\(\[\"none\",\"worktree\"\]\)'
isolation:w.enum(["none","worktree"])
```
`cwd` 키는 어느 쪽에도 없다. (바이너리의 `spawn an Agent with 'cwd' set to it` 문자열은 **Agent/Task 툴**의
옵션이지 워크플로우 `agent()` 의 옵션이 아니다. 혼동 금지.)
→ **D-02**(제어 평면 = python 러너), **D-03**(자식 `claude -p`)

### F-02 워크플로우 스크립트에는 fs / Node API 가 없다
워크플로우 JS 는 리스 파일·state.json·git 을 만질 수 없다.

```console
$ S 'No filesystem or Node\.js API access\.'; S 'import\(\) is not available in workflow scripts\.'; S 'sourceType:\"script\"'
No filesystem or Node.js API access.
import() is not available in workflow scripts.
sourceType:"script"
```
`sourceType:"script"` 이므로 정적 `import` 은 문법 오류, 동적 `import()` 는 위 메시지로 throw.
→ **D-02**

### F-03 `Date.now()` / `Math.random()` / 무인자 `new Date()` 는 throw 한다
워크플로우 안에서는 시각·난수를 만들 수 없다 → 리스 `expires_at` 을 워크플로우가 찍을 수 없다.

```console
$ S 'Workflow scripts must be deterministic[ -~]{0,150}'
Workflow scripts must be deterministic: Date.now()/Math.random()/new Date() are unavailable
(breaks resume). Stamp results after the workflow returns, or pass timestamps via args.
```
→ **D-02** — 제어 평면이 python 이 되면서 시계 문제 자체가 소멸한다. 리스의 모든 시간 필드는 러너가 찍는다.

### F-04 동시 `agent()` 상한 `min(16, cores-2)` (이 머신 4), 수명 총 1000회

```console
$ S 'Concurrent agent\(\) calls are capped[ -~]{0,60}'; S 'lifetime is capped at [ -~]{0,6}'
Concurrent agent() calls are capped at min(16, cpu cores - 2) per workflow
lifetime is capped at 1000

$ S 'Math\.min\(16,Math\.max\(2,e-2\)\)'; nproc
Math.min(16,Math.max(2,e-2))
6
```
→ 이 머신 `min(16, max(2, 6-2)) = 4`.
→ **D-03**(자식 프로세스 전송이라 이 상한은 적용되지 않는다), **D-36**(`CEILING` 의 `nproc-2` 는 여전히 유효)

### F-05 워크트리 경로·베이스는 런타임 소유. 태스크 간 재사용 개념이 없다

```console
$ S "opts\.isolation: 'worktree'[ -~]{0,215}"
opts.isolation: 'worktree' runs the agent in a fresh git worktree — EXPENSIVE (~200-500ms setup
+ disk per agent), use ONLY when agents mutate files in parallel and would otherwise conflict;
the worktree is auto-removed if unchanged.

$ S 'baseRef:w\.enum\(\[\"fresh\",\"head\"\]\)[ -~]{0,30}'
baseRef:w.enum(["fresh","head"]).optional().describe("Which re

$ S 'limited to worktrees managed by Claude Code[ -~]{0,60}'
limited to worktrees managed by Claude Code (created under .claude/worktrees/ of this repository).
```
경로는 항상 `<repo>/.claude/worktrees/<name>`, 베이스는 `fresh|head` 둘뿐(임의 sha 불가),
`auto-removed if unchanged` = 슬롯 풀을 만들 수 없다.
→ **D-03**(러너가 raw `git worktree` 를 직접 소유), **D-29**(슬롯 고정)

### F-06 Workflow 기능은 꺼질 수 있다. `resumeFromRunId` 는 세션 내 개념이다

```console
$ S 'dynamic workflows are disabled for this session[ -~]{0,50}'
dynamic workflows are disabled for this session (managed settings `disableWorkflows`).

$ S 'if\(e\.resumeFromRunId\)\{for\(let[ -~]{0,95}'
if(e.resumeFromRunId){for(let[o,i]of Object.entries(t.taskRegistry.all()))
if(i.type==="local_workflow"&&i.status==="running"
```
`org policy 'allow_workflows'` 로도 꺼진다.
**부분 확인**: `resumeFromRunId` 는 `taskRegistry`(세션 로컬 레지스트리)만 조회한다. "동일 세션 한정"이라고
못박은 verbatim 문자열은 **찾지 못했다** — 세션 로컬 레지스트리 참조라는 정황 증거로만 판단하라.
→ **D-37**(세션 간 재개는 `state.json` + residue 파일로만)

---

## 0.2 자식 `claude -p` 는 제어 평면이 될 수 있다 (F-07 ~ F-11)

F-07 / F-08 / F-09 / F-11 은 **한 번의 실행**으로 동시에 재현된다.

```bash
P=/tmp/sdd-probe; rm -rf $P; mkdir -p $P; cd $P
git init -q .; git config user.email p@p; git config user.name p
echo root > README.md; git add -A; git commit -qm init
git worktree add -q $P/.wt/pool-1 -b slotbr HEAD
mkdir -p $P/.wt/pool-1/.claude

cat > $P/dump-hook.py <<'EOF'
import json, os, sys
p = json.loads(sys.stdin.read())
json.dump({"payload_keys": sorted(p.keys()), "cwd": p.get("cwd"),
           "permission_mode": p.get("permission_mode"), "effort": p.get("effort"),
           "has_agent_id": "agent_id" in p,
           "env_SDD_LEASE": os.environ.get("SDD_LEASE"),
           "env_CLAUDE_PROJECT_DIR": os.environ.get("CLAUDE_PROJECT_DIR")},
          open(os.environ["PROBE_OUT"], "w"), indent=2)
EOF
cat > $P/.wt/pool-1/.claude/settings.json <<EOF
{"hooks":{"PreToolUse":[{"matcher":"Write","hooks":[
  {"type":"command","command":"python3 $P/dump-hook.py","timeout":20}]}]}}
EOF

echo '{"lease":1}' > $P/lease.json
cd $P/.wt/pool-1
env -u CLAUDE_PROJECT_DIR SDD_LEASE=$P/lease.json PROBE_OUT=$P/probe1.json \
  claude -p --permission-mode bypassPermissions --max-turns 4 \
  'Use the Write tool to create a file named probe-artifact.txt containing exactly: hello. Then stop.' \
  < /dev/null
cat $P/probe1.json; ls -la $P/.wt/pool-1/probe-artifact.txt
```

관측 출력 (`/tmp/sdd-probe` 로 경로 축약):

```json
{ "payload_keys": ["cwd","effort","hook_event_name","permission_mode","prompt_id",
                   "session_id","tool_input","tool_name","tool_use_id","transcript_path"],
  "cwd": "/tmp/sdd-probe/.wt/pool-1",
  "permission_mode": "bypassPermissions",
  "effort": {"level": "high"},
  "has_agent_id": false,
  "env_SDD_LEASE": "/tmp/sdd-probe/lease.json",
  "env_CLAUDE_PROJECT_DIR": "/tmp/sdd-probe/.wt/pool-1" }
-rw-r--r-- 1 kwh1019 kwh1019 6 ... /tmp/sdd-probe/.wt/pool-1/probe-artifact.txt
```

**F-07** — 중첩 `claude -p` 가 동작하고, 훅 페이로드의 `cwd` 가 자식의 cwd(슬롯)다. 훅 프로세스 자신의
`os.getcwd()` 도 동일했다. 페이로드 필드는 위 10개가 전부다. → **D-03**

**F-08** — 부모가 주입한 환경변수가 훅 프로세스까지 전달된다(`env_SDD_LEASE`). 모델은 셸 상태가 툴 호출 간
유지되지 않고 훅은 셸의 자식이 아니므로 이 값을 위조할 수 없다. → **D-21**(리스 바인딩 키 = `SDD_LEASE`)

**F-09** — 자식 세션의 `CLAUDE_PROJECT_DIR` 가 **슬롯**으로 해석된다. 부모에서 `env -u` 로 지웠는데도 자식이
슬롯 값으로 새로 설정했다. → **D-18**(훅은 `$CLAUDE_PROJECT_DIR` 를 절대 신뢰하지 않고 `.sdd/.root` 로만 해석)

**F-11** — 자식 세션 메인 스레드의 페이로드에 `agent_id` 가 **없다**(`has_agent_id: false`). 스키마도 같은 말을 한다:

```console
$ S 'agent_id:w\.string\(\)\.optional\(\)\.describe\([ -~]{0,180}'
agent_id:w.string().optional().describe("Subagent identifier. Present only when the hook fires
from within a subagent (e.g., a tool called by an AgentTool worker). Absent for the main thread,
even in --agent sessions. Us
```
→ **D-21**(`agent_id` 는 리스 키로 쓸 수 없다)

### F-10 `bypassPermissions` 에서도 PreToolUse 훅의 deny 는 유효하다
자식을 무인 실행 모드로 띄워도 강제력은 전부 훅에 남는다.

```bash
cat > $P/deny-hook.py <<'EOF'
import json, sys
sys.stdin.read()
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "deny",
  "permissionDecisionReason": "sdd probe: 이 쓰기는 거부되었습니다"}}))
EOF
cat > $P/.wt/pool-1/.claude/settings.json <<EOF
{"hooks":{"PreToolUse":[{"matcher":"Write","hooks":[
  {"type":"command","command":"python3 $P/deny-hook.py","timeout":20}]}]}}
EOF
cd $P/.wt/pool-1; rm -f blocked.txt
claude -p --permission-mode bypassPermissions --max-turns 4 \
  'Use the Write tool to create blocked.txt containing exactly: nope. Report whether it succeeded.' \
  < /dev/null
ls -la blocked.txt
```
```
The write failed. The Write tool call to `blocked.txt` was rejected with the error:
`sdd probe: 이 쓰기는 거부되었습니다` ("this write was denied"). The file was not created.

ls: cannot access 'blocked.txt': No such file or directory
```
**부수 관측**: `permissionDecisionReason` 이 모델에게 verbatim(한국어 포함) 전달된다 →
deny 메시지에 복구 명령을 인쇄하는 설계가 실제로 모델에게 도달한다.
→ **D-03**(자식은 `bypassPermissions` 로 띄운다), §6.2 write-guard 전체

---

## 0.3 Stop / 에러 이벤트 (F-12 ~ F-14)

### F-12 Stop 훅 **입력**에 `stopReason` 필드는 없다

```console
$ S 'hook_event_name:\"Stop\",stop_hook_active[ -~]{0,45}'
hook_event_name:"Stop",stop_hook_active:n,last_assistant_message:p,...f},h;yield*jO(

$ S '\"stopReason\": \"[ -~]{0,32}'
"stopReason": "Message shown when blocking",
```
입력은 `{…공통, hook_event_name:"Stop", stop_hook_active, last_assistant_message?, background_tasks?,
session_crons?}`. `stopReason` 은 훅 **출력** 필드다. `stdin.stopReason` 을 읽는 가드는 죽은 코드다.
→ **D-40**

### F-13 API 에러로 턴이 끝나면 `StopFailure` 가 Stop 대신 발화한다 (fire-and-forget)

```console
$ S 'StopFailure:\{summary:[ -~]{0,440}'
StopFailure:{summary:"When the turn ends due to an API error",description:"Fires instead of Stop
when an API error (rate limit, auth failure, etc.) ended the turn. Fire-and-forget — hook output
and exit codes are ignored.",matcherMetadata:{fieldToMatch:"error",values:["rate_limit",
"overloaded","authentication_failed","oauth_org_not_allowed","billing_error","invalid_request",
"model_not_found","server_error","max_output_tokens","unknown"]}}
```
matcher 필드는 `error`, 값은 위 10개뿐 — **`compact_failure` 는 enum 에 없다.**
출력과 exit code 가 무시되므로 핸들러는 **마커 파일만** 남길 수 있다.
→ **D-40**

### F-14 `stop_hook_active` 는 루프 내내 true, 연속 block 상한은 기본 8

```console
$ S 'CLAUDE_CODE_STOP_HOOK_BLOCK_CAP,8\)'
CLAUDE_CODE_STOP_HOOK_BLOCK_CAP,8)

$ S 'A hook blocked the turn from ending \$\{[ -~]{0,45}'
A hook blocked the turn from ending ${io} consecutive times — overriding and ending turn.

$ S 'check stop_hook_active in the input[ -~]{0,40}'
check stop_hook_active in the input and return success while it's true. Set
```
런타임이 훅에게 "stop_hook_active 가 true 인 동안 success 를 반환하라"고 지시하고, 상한 초과 시 강제 종료한다.
따라서 rev.1 의 "`stop_hook_active == true` → exit 0" 규칙은 goal 루프를 **1회 만에** 죽인다.
→ **D-39**(S2 삭제 + `effective_max_turns = min(config, 캡)`), **D-41**(1회차는 block 대신 `additionalContext`)

---

## 0.4 git / 파일시스템 (F-15 ~ F-19)

공통 셋업 — 이 절의 명령은 위에서부터 **순서대로** 실행해야 재현된다.

```bash
G=/tmp/sdd-gitfacts; rm -rf $G; mkdir -p $G; cd $G
git init -q .; git config user.email g@g; git config user.name g
mkdir -p .sdd/features/f1 src
echo "print(1)" > src/a.py
echo '{"schema":2,"counter":1}' > .sdd/features/f1/state.json
git add -A; git commit -qm "init with tracked .sdd"
```

### F-15 추적 중인 `.sdd/` 를 편집하면 `git diff HEAD` 가 매번 변한다 → tree_key 가 깨진다

```console
$ for i in 1 2 3; do
    python3 -c "
import json
p='.sdd/features/f1/state.json'
d=json.load(open(p)); d['counter']=$i+1; d['updated_at']='t$i'
json.dump(d,open(p,'w'))"
    echo "edit#$i porcelain=$(git status --porcelain=v2 -uall | md5sum | cut -c1-8)" \
         "diffHEAD=$(git diff HEAD | md5sum | cut -c1-8)" \
         "excl=$(git diff HEAD -- . ':(exclude).sdd' | md5sum | cut -c1-8)"
  done
edit#1 porcelain=2252e967 diffHEAD=e3df090c excl=d41d8cd9
edit#2 porcelain=2252e967 diffHEAD=eca749f6 excl=d41d8cd9
edit#3 porcelain=2252e967 diffHEAD=0449bab0 excl=d41d8cd9
```
`porcelain=v2` 는 첫 편집 후 **불변**, `git diff HEAD` 는 **매 편집마다 변한다**.
`':(exclude).sdd'` 를 붙이면 원상 복구(`d41d8cd9` = 빈 입력의 md5).
→ **D-05**(`.sdd/` 전부 git 비추적), **D-38**(`git diff HEAD` 레그 필수 + 제외 pathspec)

### F-16 `git reset --hard HEAD` 는 추적 파일 수정분을 폐기한다 (미추적 파일은 보존)

```console
$ cat .sdd/features/f1/state.json; echo untracked > .sdd/run-untracked.txt
{"schema": 2, "counter": 4, "updated_at": "t3"}
$ git reset --hard HEAD
HEAD is now at 66d5e53 init with tracked .sdd
$ cat .sdd/features/f1/state.json; ls .sdd/run-untracked.txt
{"schema":2,"counter":1}
.sdd/run-untracked.txt
```
→ **D-33**(되돌림은 `git revert` 만. bash-guard 가 메인 체크아웃의 `reset --hard` 를 DENY)

### F-17 `.sdd/` 를 추적하면 모든 워크트리 슬롯에 `.sdd/` 사본이 생긴다

```console
$ printf '.sdd/run/\n' > .gitignore
$ mkdir -p .sdd/run/enforce && echo '{"run_id":"r1"}' > .sdd/run/enforce/enforce.json
$ git add .gitignore && git commit -qm "gitignore .sdd/run"
$ git worktree add -q .sdd/worktrees/pool-1 -b br1 HEAD
$ ls .sdd/worktrees/pool-1/.sdd
features
$ ls .sdd/worktrees/pool-1/.sdd/run
ls: cannot access '.sdd/worktrees/pool-1/.sdd/run': No such file or directory
```
슬롯에는 추적된 `features/` 만 복제되고 gitignore 된 `run/enforce` 는 **없다** →
슬롯 안에서 PROJECT 를 상향 탐색하면 "무장되지 않은 프로젝트"로 오판한다.
→ **D-05**, **D-18**(`.sdd/.root` 는 gitignore 대상이라 슬롯에 절대 나타나지 않는다 = 안전한 종결 조건)

### F-18 `git checkout -B` 는 "already checked out" 가드를 우회한다

```console
$ git worktree add -q $G/pool-2 -b br2 HEAD
$ git -C $G/pool-2 checkout br1;         echo "plain exit=$?"
fatal: 'br1' is already checked out at '/tmp/sdd-gitfacts/.sdd/worktrees/pool-1'
plain exit=128
$ git -C $G/pool-2 checkout -B br1 HEAD; echo "-B    exit=$?"
Switched to and reset branch 'br1'
-B    exit=0
$ git worktree list
/tmp/sdd-gitfacts                        03f6659 [master]
/tmp/sdd-gitfacts/.sdd/worktrees/pool-1  03f6659 [br1]
/tmp/sdd-gitfacts/pool-2                 03f6659 [br1]
```
두 워크트리가 같은 브랜치를 가리킨다 → 한쪽의 커밋이 다른 쪽에서 조용히 사라진다.
→ **D-29**(슬롯을 tid 에 고정 + `free` 시 `checkout --detach` + `claim` 전 `worktree list` 확인)

### F-19 무시되지 않은 중첩 워크트리는 untracked **디렉토리 엔트리 1건**으로 나온다

```console
$ git status --porcelain -uall
?? .sdd/run-untracked.txt
?? .sdd/worktrees/pool-1/
?? pool-2/
$ python3 - <<'PY'
import hashlib, subprocess
out = subprocess.run(["git","status","--porcelain","-uall"], capture_output=True, text=True).stdout
for line in out.splitlines():
    if line[:2].strip() != "??": continue
    p = line[3:]
    try:    print(p, hashlib.sha256(open(p,"rb").read()).hexdigest()[:12])
    except Exception as e: print(p, f"{type(e).__name__}: {e}")
PY
.sdd/run-untracked.txt 528eee7ba2c0
.sdd/worktrees/pool-1/ IsADirectoryError: [Errno 21] Is a directory: '.sdd/worktrees/pool-1/'
pool-2/ IsADirectoryError: [Errno 21] Is a directory: 'pool-2/'
```
`sha256(read(p))` 로 미추적 레그를 계산하는 스냅샷 코드는 여기서 예외로 죽는다.
→ **D-05**, 그리고 untracked 레그에서 non-file 을 만나면 스킵이 아니라 **`UNBOUNDED`**(스냅샷 무효화)

### F-19a (무해 확인) `git clean -xdf -e …` 는 의도대로 동작한다 — 그리고 슬롯 안의 증거를 지운다

```console
$ cd $G/pool-2
$ mkdir -p .venv .sdd/evidence/r1; echo v > .venv/pyvenv.cfg; echo E=1 > .env
$ echo log > .sdd/evidence/r1/T003.log; echo junk > junk.tmp
$ git clean -xdf -n -e .venv -e .env
Would remove .sdd/evidence/
Would remove junk.tmp
$ git clean -xdf -q -e .venv -e .env; ls .venv/pyvenv.cfg .env
.env
.venv/pyvenv.cfg
$ ls .sdd/evidence/r1/T003.log
ls: cannot access '.sdd/evidence/r1/T003.log': No such file or directory
```
`.venv`/`.env` 생존, junk 삭제 — 여기까지는 의도대로다. **그러나 슬롯 안에 쓴 증거는 풀 재활용이 지운다.**
→ **D-06**(증거 디렉토리는 항상 PROJECT 절대경로 `SDD_EVIDENCE_DIR`)

---

## 0.5 그 밖 (F-20 ~ F-22)

### F-20 SessionStart matcher 유효값은 `startup|resume|clear|compact|fork`

```console
$ S 'fieldToMatch:\"source\",values:\[[ -~]{0,50}'
fieldToMatch:"source",values:["startup","resume","clear","compact","fork"]}}
```
`fork` 를 빠뜨리면 포크된 세션에서 SessionStart 훅이 발화하지 않는다.
→ `settings.json` SessionStart 배선

### F-21 ExitPlanMode 툴 결과 본문에 인간 승인/거부 마커가 들어간다

```console
$ S '## Approved Plan \(edited by user\):'; S '## Approved Plan:'
## Approved Plan (edited by user):
## Approved Plan:

$ S 'ExitPlanMode approved but tool_result[ -~]{0,55}'
ExitPlanMode approved but tool_result has no "## Approved Plan:" marker — remote may ha
```
`[Plan Approved]` / `[Plan Rejected]` 마커도 실재한다(뒤따르는 안내 문구는 별도 문자열).
마지막 줄이 중요하다 — **런타임 자신도 이 마커의 존재 여부로 승인을 판정한다.**
→ PostToolUse 훅이 `tool_response` 에서 기계적으로 판정할 수 있다. **D-12**, **D-22**

### F-22 PreToolUse 에서 exit 1 / 127 / 타임아웃은 **비차단**이다
훅이 크래시하면 그 쓰기는 그냥 통과한다 → 디스패처가 하드 deny 를 스스로 합성해야 한다.

```console
$ S 'Input to command is JSON of tool call arguments\.[\s\S]{0,160}'
Input to command is JSON of tool call arguments.
Exit code 0 - stdout/stderr not shown
Exit code 2 - show stderr to model and block tool call
Other exit codes - show stderr to user only but continue with tool call
```

실제 실행 재현 (§0.2 의 `$P` 셋업을 이어서):

```bash
cat > $P/exit1-hook.py <<'EOF'
import sys
sys.stdin.read()
sys.stderr.write("sdd probe: exit 1 from PreToolUse\n")
sys.exit(1)
EOF
cat > $P/.wt/pool-1/.claude/settings.json <<EOF
{"hooks":{"PreToolUse":[{"matcher":"Write","hooks":[
  {"type":"command","command":"python3 $P/exit1-hook.py","timeout":20}]}]}}
EOF
cd $P/.wt/pool-1; rm -f exit1.txt
claude -p --permission-mode bypassPermissions --max-turns 4 \
  'Use the Write tool to create exit1.txt containing exactly: written. Report whether it succeeded.' \
  < /dev/null
cat exit1.txt
```
```
Succeeded. `exit1.txt` was created in the working directory containing `written`.
written
```
**exit 1 은 쓰기를 막지 못했다.** 차단 수단은 exit 2 또는 stdout deny JSON + exit 0 **뿐**이다.
→ **D-08**(게이팅 이벤트는 모든 불확실성 = DENY). 디스패처는 `exec` 대신 자식을 실행해 rc/stdout 을 검사하고
**자신이 deny JSON 을 합성**한다. python 진입점은 `except BaseException` 으로 감싼다.


### F-23 `--json-schema` 는 봉투에 `structured_output` 을 넣어주지 않는다 ★ 실증으로 뒤집힌 가정

설계는 A3/A4 에서 "스키마가 강제한다"(누락 필드는 호출 자체가 실패한다)를 전제했다. **실측은 다르다.**

실증한 런: `sdd build` 1회, **실제 자식 2개**(`T001`·`T002`, 둘 다 `subtype: success`).
그 봉투를 통째로 덤프한 결과:

```console
$ python3 -c "import json;d=json.load(open('.sdd/run/<run>/spawn/T001.out.json'));print(sorted(d))"
['api_error_status','duration_api_ms','duration_ms','fast_mode_disabled_reason','fast_mode_state',
 'is_error','modelUsage','num_turns','permission_denials','result','session_id','stop_reason',
 'subtype','terminal_reason','time_to_request_ms','total_cost_usd','ttft_ms','ttft_stream_ms',
 'type','usage','uuid']

$ python3 -c "import json;d=json.load(open('…/T001.out.json'));print('structured_output' in d, 'structuredOutput' in d)"
False False
```

`--json-schema` 를 넘겼는데도 두 키 모두 **없다.** 구조화 결과는 `result` **문자열** 안에
``TASK_RESULT:\n\n```json\n{…}```` 형태로 온다. `lib/spawn.py:347` 의 `_FENCE` 폴백이 이것을 건져서
파이프라인이 동작하는 것이지, CLI 가 스키마를 강제해서가 아니다.

**따라서 정확한 표현은 이렇다:**
- `red_evidence`(A4) 나 `confidence_and_gaps` 같은 required 필드는 **모델에 대한 강한 지시**이고,
  **러너가 파싱 후 검증**해서 누락을 태스크 실패로 만든다. **CLI 레벨의 기계 강제가 아니다.**
- `total_cost_usd` 는 봉투에 **실제로 온다**(이 런의 T001 $0.295261 / T002 $0.299267) — 비용 회계는 실측 기반이다.

→ 스키마 강제를 근거로 검증을 생략하지 마라. `spawn.parse_output` 의 폴백과 러너의 사후 검증이
실제 방어선이다. 이 사실이 바뀌면(런타임이 `structured_output` 을 채우기 시작하면) 폴백을 지우기 전에
위 명령으로 **다시 확인**하라.

**이 사실의 사본이 있는 곳** — `agents/sdd/{implementer,drafter,critic,researcher}.md` 와
`skills/sdd/task-execution/SKILL.md` 는 한때 "`--json-schema` 로 **강제된다**" 고 적었다.
모델이 읽는 파일에서 그 표현은 "스키마가 막아주니까 내가 확인 안 해도 된다" 로 읽힌다.
지금은 전부 **"러너가 파싱 후 검증한다"** 로 통일되어 있다. 되돌리지 마라.
---

## 재확인 체크리스트

되돌리기 전에 최소한 이 넷은 직접 실행하라. 실패하면 설계가 아니라 이 문서가 틀린 것이다.

| # | 한 줄 판정 | 깨지면 무너지는 것 |
|---|---|---|
| F-08 | 훅에서 `os.environ["SDD_LEASE"]` 가 보이는가 | 리스 프로토콜 전체 (D-21) |
| F-09 | 자식의 `CLAUDE_PROJECT_DIR` 가 슬롯인가 | PROJECT 해석 (D-18) |
| F-10 | `bypassPermissions` 에서 deny 가 먹는가 | 무인 실행 전제 (D-03) |
| F-22 | exit 1 이 쓰기를 통과시키는가 | 디스패처 fail-closed 설계 (D-08) |
