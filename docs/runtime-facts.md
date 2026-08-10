# 런타임 실측 사실 (F-01 ~ F-38)

SDD v2 설계의 **기반 사실**을 재현 명령과 함께 보존한다. `docs/architecture.md` 의 D-nn 결정 중 절반 이상이
여기 적힌 관측값 위에 서 있다. **근거 없이 되돌리지 말 것** — 되돌리려면 아래 명령을 다시 실행해
반대 결과를 이 문서에 기록하라.

- 재확인: 2026-08-08 / `claude 2.1.224` / `python3 3.10.12` / `git 2.34.1` / `nproc=6` / WSL2
  (F-01 ~ F-23 은 2026-08-06 / `claude 2.1.222` 에서 관측했고, F-24 이후가 2.1.224 관측이다.
  2.1.222 → 2.1.224 사이에 **ExitPlanMode 의 계약이 바뀌었다** — F-21 의 경고와 F-25 를 함께 읽어라.)
- 이 머신에 **없는 것**: `jq`, `rg` → 하네스 코드는 이들에 의존하지 않는다(python3 표준 라이브러리만).
  `gh` 는 2.4.0 이 있으나 `gh attestation verify`(2.49+) 는 없다.
  **`uv` 는 0.12.2 가 있다**(2026-08-08 `sdd init detect` 가 `caps.uv: true` 로 잡았다).
  2026-08-06 기준으로 "없다" 고 적혀 있던 것을 정정한다 — 실주행이 문서 오류를 잡은 사례다.
- 아래 모든 명령은 **캡처 시점에** 그대로 실행해 통과시킨 것이다.
  **지금 이 레포에서 그대로 재현되지는 않는다** — 아래 "재현 가능성" 을 먼저 읽어라.
- 커밋 sha·md5 는 실행마다 다르다. 고정된 것은 **패턴**이다. 관측 출력의 절대경로는 명령의 `$P`/`$G`
  값(`/tmp/sdd-probe`, `/tmp/sdd-gitfacts`)에 맞춰 치환했다 — 원 캡처는 다른 스크래치 경로에서 이뤄졌다.
- `console` 블록의 `$` 는 입력, 나머지는 관측 출력이다. 긴 출력은 폭에 맞춰 손으로 줄바꿈했다(내용은 verbatim).

## 재현 가능성 — **33개 F 중 17개는 지금 그대로는 돌지 않는다**

정직하게 적는다. 이 문서의 값은 "언제든 다시 돌릴 수 있다" 가 아니라 **"그때 이것을 봤다"** 에 있다.

- 아래 `S` 함수에 하드코딩된 `BIN` 경로는 **캡처 당시 사용자의 홈**(`/home/kwh1019/…`)이고, 캡처 당시
  설치돼 있던 **버전**(`2.1.222` / `2.1.224`)을 가리킨다. 둘 다 지금 이 머신에 없다.
  `S` 를 쓰는 F 는 **17개**다: F-01 ~ F-06, F-12 ~ F-14, F-20, F-21, F-22, F-26, F-29, F-30, F-32, F-35.
  돌리려면 `BIN` 을 **자기 머신의 실제 경로**(`ls ~/.local/share/claude/versions/`)로 바꾸고,
  **버전이 다르면 결과도 다를 수 있다는 것을 전제로** 읽어라. 문자열이 사라졌다고 사실이 뒤집힌 것은 아니고,
  문자열이 남아 있다고 계약이 유지되는 것도 아니다 — 바이너리 문자열 조회는 **정황 증거**다.
- 나머지 16개는 `git`·`claude -p`·플러그인 CLI 를 직접 돌린 것이라 명령 자체는 지금도 실행 가능하지만,
  출력의 sha·경로·타임스탬프는 당연히 다르다.
- **처방이 뒤집힌 F 가 둘 있다** — F-32 와 F-33. 두 절의 조치 문단은 **더 이상 유효하지 않고 지금은
  테스트가 그것을 금지한다**(`5423145`). 취소선과 `정정` 블록을 각 절 안에 붙여 두었다.
  **관측 자체는 그대로 유효하다** — 뒤집힌 것은 "그래서 무엇을 하자" 쪽뿐이다.

바이너리 조회는 `grep` 이 아니라 아래 `S` 함수로 한다. 캡처 머신의 `grep` 은 ugrep 이라 넓은 컨텍스트 패턴에서
`exceeds complexity limits` 로 죽고, 바이너리는 1바이트 문자열과 UTF-16LE 문자열을 섞어 담고 있다.

```bash
# 캡처 당시의 경로다. 그대로 붙여넣으면 파일이 없다 — 자기 머신 경로로 바꿔라.
BIN=/home/kwh1019/.local/share/claude/versions/2.1.224   # 단일 파일, 295,676,936 B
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

> **현재 비활성 — 부활 시 읽을 근거다. 지우지 마라.**
> v2 에는 Stop 훅이 0개다(`settings.json.tmpl` 의 hooks 는 PreToolUse·PostToolUse·SessionStart 뿐,
> `events/stop.py` 도 없다). 그래서 아래 셋은 지금 발동 경로가 없고 재확인할 수도 없다.
> 그럼에도 남기는 이유는 `docs/hooks.md` 와 `docs/architecture.md` 가 "Stop 훅을 되살릴 때 먼저
> 다시 읽어라" 로 이 절을 명시적으로 가리키기 때문이다. **잔재가 아니라 부활 근거다.**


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

### F-15 추적 중인 `.sdd/` 를 편집하면 `git diff HEAD` 가 매번 변한다 → 작업 트리 해시가 매번 달라진다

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
→ **D-05**(`.sdd/` 전부 git 비추적).
D-38 의 `tree_key` 캐시는 **코드에 들어온 적이 없다**([`architecture.md`](architecture.md) §10) —
이 사실은 그 캐시가 깨진다는 보고가 아니라, 되살린다면 `git diff HEAD` 레그와 제외 pathspec 이
왜 필수인지의 근거다.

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

> ⚠ **2.1.224 에서 마커는 그대로지만 마커 뒤에 오는 본문의 출처가 바뀌었다.**
> 예전에는 `ExitPlanMode` 인자로 넘긴 계획 본문이었고, 지금은 **런타임이 지정한 플랜 파일의 내용**이다.
> `classify()` 는 계속 유효하나 `approved_text` 의 의미가 다르다. F-25 · F-26 을 반드시 함께 읽어라.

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
`skills/sdd-task-execution/SKILL.md` 는 한때 "`--json-schema` 로 **강제된다**" 고 적었다.
모델이 읽는 파일에서 그 표현은 "스키마가 막아주니까 내가 확인 안 해도 된다" 로 읽힌다.
지금은 전부 **"러너가 파싱 후 검증한다"** 로 통일되어 있다. 되돌리지 마라.
---

## 7. 플랜모드·권한모드·사고강도 (F-24 ~ F-36) — `claude 2.1.224`, 2026-08-08

이 절은 **2.1.222 → 2.1.224 사이의 변경**과 그때까지 조사되지 않았던 것을 담는다.
F-25 는 하네스의 제출 절차를 무효화한 변경이므로 이 절에서 가장 먼저 읽어야 한다.

### F-24 `EnterPlanMode` 툴이 실재한다 — 모델이 스스로 플랜모드에 들어갈 수 있다

툴 스키마에 파라미터가 없고(`properties: {}`), 설명에 이렇게 적혀 있다:

```
This tool transitions you into plan mode …
This tool REQUIRES user approval - they must consent to entering plan mode
```

관측 방법은 바이너리가 아니라 **툴 목록 자체**다(이 하네스에서 `ToolSearch("select:EnterPlanMode")`).

→ 사용자가 Shift+Tab 으로 직접 모드를 바꿀 필요가 없다. 커맨드가 호출하면 된다.
현재 `template/` 전체에 이 툴 언급이 **0건**이라 매 리뷰 사이클마다 수동 전환을 전제하고 있다.

### F-25 ★ `ExitPlanMode` 는 계획 본문을 인자로 받지 않는다 (계약 변경)

툴 설명 원문:

```
You should have already written your plan to the plan file specified in the plan mode system message
This tool does NOT take the plan content as a parameter - it will read the plan from the file you wrote
```

파라미터는 deprecated 된 `allowedPrompts` 하나뿐이다.

→ `commands/sdd/review.md` §5 의 **"계획 본문으로 Part N 본문 그대로를 넘긴다"** 는 넘길 자리가 없다.
Part N 본문은 **플랜 파일에 써야** 승인 대상이 된다. 제출 절차 전체가 이 사실 위에서 다시 쓰여야 한다.

### F-26 플랜 파일 — 위치는 `plansDirectory` 로 바꿀 수 있고, 플랜모드에서 편집 가능한 유일한 파일이다

```console
$ S 'plansDirectory:.\(\).optional\(\).describe\([ -~]{0,120}'
plansDirectory:$().optional().describe("Custom directory for plan files, relative to project
root. If not set, defaults to ~/.claude/plans/")

$ S 'No plan file exists yet[ -~]{0,80}'
No plan file exists yet. You should create your plan at ${e.planFilePath}
```

플랜모드 시스템 메시지에서 관측한 실제 값(2026-08-08 세션):

```
/home/kwh1019/.claude/plans/nested-sparking-manatee.md
```

파일명은 **런타임이 정하는 무작위 세 단어 슬러그**다. 그리고 같은 메시지가 이렇게 못박는다:

```
NOTE that this is the only file you are allowed to edit -
other than this you are only allowed to take READ-ONLY actions.
```

→ 두 가지가 따라온다.
1. **`/sdd:plan` 의 P0 이 `specs/NNN-slug/plan.md` 를 쓰는 것은 플랜모드 안에서 불가능하다.**
   즉 하네스는 플랜모드를 "계획을 세우는 공간" 으로 쓰지 않으며, 쓸 수도 없다.
   플랜모드는 **승인 신호 전송로**로만 쓰인다. 문서가 그렇게 읽히도록 고쳐야 한다.
2. `plansDirectory` 를 프로젝트 상대 경로로 지정할 수 있으나 **파일명은 여전히 런타임 소유**다.
   따라서 플랜 파일을 `specs/NNN-slug/plan.md` 자체로 만들 수는 없다.

### F-27 PostToolUse(ExitPlanMode) 의 `tool_response` — 실측

2026-08-08 세션에서 실제로 승인해 관측한 모양:

```
User has approved your plan. You can now start coding. …
Your plan has been saved to: /home/kwh1019/.claude/plans/nested-sparking-manatee.md
…
## Approved Plan:
<플랜 파일의 전체 내용이 그대로>
```

거부 시에는 툴 호출이 오류로 끝나고 PostToolUse 가 발화하지 않는다(D-12 의 전제 유지).

→ `events/plan_record.py` 의 `classify()` 는 **그대로 유효하다**. 다만 `approved_text` 는
플랜 파일 내용이므로, `content_sha256`(plan.md 의 Part N 본문 해시)과 일치시키려면
**Part N 본문을 플랜 파일에 그대로 복사해 넣어야 한다.**

### F-28 plannotator 0.26.2 의 훅 등록 지점 — `PermissionRequest`

`~/.claude/plugins/cache/plannotator/plannotator/0.26.2/hooks/hooks.json`:

```json
{"hooks":{
  "PreToolUse":       [{"matcher":"EnterPlanMode","hooks":[{"type":"command","command":"plannotator improve-context","timeout":5}]}],
  "PermissionRequest":[{"matcher":"ExitPlanMode", "hooks":[{"type":"command","command":"plannotator","timeout":345600}]}]}}
```

`PermissionRequest` 는 이 런타임이 지원하는 훅 이벤트다(바이너리에 `PermissionRequestHooks` 실재).
훅 페이로드에 `{planFilePath, planContent, requestId}` 가 들어간다.

→ 두 가지가 따라온다.
1. plannotator 의 플랜 리뷰 UI 로 들어가는 입구는 **`ExitPlanMode` 하나뿐**이다.
   플랜모드를 버리면 이 화면도 함께 사라진다. `/plannotator-annotate` 는 대체재가 아니다 —
   그쪽은 결과가 대화로 돌아오므로 승인 신호가 **모델을 경유한다**(위조 불가능성이 사라진다).
2. `PermissionRequest` 훅은 **권한 요청이 실제로 발생할 때만** 발화한다.
   `plan_gate.py` 의 `NO_PROMPT_MODES` 판정(`bypassPermissions` 에서 plannotator 백엔드 거부)은
   이 성질에 대한 올바른 대응이다.

**미결(2026-08-08)**: 플러그인이 로드된 세션(`.in_use` 마커로 확인)에서 ExitPlanMode 를 승인했는데도
plannotator 가 뜨지 않았다. `plannotator sessions` 도 "No active sessions" 였다 —
**훅이 실행조차 되지 않았다.** 바이너리 자체는 정상이다(`plannotator annotate <file> --hook` 은
서버를 띄우고 블록한다). 후보는 ① 세션의 권한 모드 ② 훅 실행 셸의 PATH 에 `~/.local/bin` 부재.
가려지기 전까지 **plannotator 백엔드를 전제한 설계를 확정하지 마라.**

### F-29 사고 확장 키워드 — `megathink` 는 존재하지 않는다

```console
$ S 'function oyu\(e\)\{return [ -~]{0,40}'
function oyu(e){return /\bultrathink\b/i.test(e)}

$ S 'The user included the keyword \\"ultrathink\\"[ -~]{0,90}'
The user included the keyword "ultrathink", requesting deeper reasoning on this turn.
Reason as thoroughly as the task warrants.

$ S 'The user included the keyword \\"ultracode\\"[ -~]{0,90}'
The user included the keyword "ultracode", opting this turn into multi-agent orchestration
— use the Workflow tool to fulfill the request.
```

`strings` 덤프에서의 출현 횟수: `ultrathink` 18 / `ultracode` 54 / `ultraplan` 109 / `ultrareview` 113 /
**`megathink` 0**.

부가: `/effort` 레벨에 `ultracode` 가 있고 "xhigh + dynamic workflow orchestration (this session only)" 이다.
상태 토큰 `ultrathink-active`("Deeper reasoning requested for this turn"), 텔레메트리 `tengu_ultrathink`.

### F-30 `ultracode`/`ultraplan`/`ultrareview` 는 **슬래시로 시작하는 입력에서 발화하지 않는다**

세 키워드는 공통 탐지 함수 `qaa(e,t)` 를 쓰고 그 앞머리에 가드가 있다:

```console
$ S 'function qaa\(e,t\)\{[ -~]{0,80}'
function qaa(e,t){if(!new RegExp(t,"i").test(e))return[];if(e.startsWith("/"))return[];
```

`ultrathink` 의 탐지(`oyu`/`arn`)에는 이 가드가 **없다**.

→ `/sdd:plan ultracode …` 처럼 슬래시 커맨드로 시작하는 입력에서는 `ultracode` 가 무효다.
그리고 탐지 대상이 **사용자가 친 입력**이므로, 커맨드 마크다운 본문에 키워드를 박아 넣는 것으로
런타임 효과를 얻으려 하지 마라. 발화하더라도 주입되는 것은 위 한 문장뿐이다.
자식 프로세스의 강도를 올리려면 F-31 의 플래그를 쓴다.

### F-31 `claude -p --effort <level>` 는 실재하고 `-p` 와 함께 동작한다

```console
$ claude --help | grep -A1 -- --effort
  --effort <level>    Effort level for the current session
                      (low, medium, high, xhigh, max)

$ timeout 90 claude -p --effort high --max-turns 1 'Reply with exactly: OK'
OK
$ echo $?
0
```

→ `lib/spawn.py:263` 의 `build_argv` 에 붙이면 자식(`sdd-implementer` 등)의 추론 강도를
**기계로** 조절할 수 있다. 프롬프트 본문에 단어를 넣는 것보다 확실하고 태스크별 차등이 가능하다.

### F-32 ★ 권한 모드가 6종으로 늘었고, 프롬프트가 사람에게 가지 않는 모드가 셋이다

```console
$ S '"acceptEdits","auto"[ -~]{0,120}'
"acceptEdits","auto","bypassPermissions","default","dontAsk","plan"]…
Cannot set permission mode: must be one of …

$ S "'acceptEdits' - Auto-accept[ -~]{0,340}"
'acceptEdits' - Auto-accept file edit operations.
'bypassPermissions' - Bypass all permission checks (requires allowDangerouslySkipPermissions).
'plan' - Planning mode, no actual tool execution.
'dontAsk' - Don't prompt for permissions, deny if not pre-approved.
'auto' - Use a model classifier to approve/deny permission prompts.
```

`claude --permission-mode` 의 CLI 표기는 `default` 대신 `manual` 을 쓴다(같은 것으로 보인다).

2.1.222 기준으로 적힌 `events/plan_gate.py:25` 의 주석 —
"실측 모드명: default/acceptEdits/plan/bypassPermissions" — 은 **낡았다.** `auto` 와 `dontAsk` 가 빠져 있다.

**실측(2026-08-08)**: `auto` 모드 세션에서 plannotator 플러그인이 로드된 상태로(`/hooks` 에 표시됨)
ExitPlanMode 를 승인했으나 **plannotator 는 실행되지 않았다**(`plannotator sessions` = "No active sessions",
승인 응답도 즉시 반환 — 4일 타임아웃 훅이 돌았다면 블록됐어야 한다).
`auto` 는 모델 분류기가 판정하므로 **사람에게 가는 권한 프롬프트가 존재하지 않고**,
`PermissionRequest` 훅이 붙을 지점도 없다.

→ ~~**`plan_gate.NO_PROMPT_MODES = ("bypassPermissions",)` 는 불충분하다.**
최소한 `auto` 와 `dontAsk` 를 포함해야 한다.~~

> **정정 (2026-08-08, `5423145`).** 이 처방은 **되돌렸고 지금은 테스트가 금지한다.**
> `NO_PROMPT_MODES` 라는 상수 자체가 `events/plan_gate.py` 에서 사라졌고,
> `tests/test_plan.py::test_gate_never_spawns_a_process` 가 그 이름의 재등장을 실패로 만든다
> (`for banned in ("import subprocess", "Popen", "NO_PROMPT_MODES", "start_new_session")`).
> 되돌린 이유는 **모드 분기가 한 번도 참이 되지 않았기 때문**이다 — ExitPlanMode 시점의
> `permission_mode` 는 플랜모드 자체라 **언제나 `'plan'`** 이고, 그 밑에 깔린 auto/manual 은 그 순간
> 보이지 않는다. `tests/test_plan.py::test_ticket_passes_regardless_of_permission_mode` 가
> "게이트는 모드로 갈라지지 않는다" 를 반대 방향으로 못박는다.
> **위의 관측(auto 모드에서 plannotator 가 돌지 않았다)은 여전히 참이다.** 뒤집힌 것은 조치뿐이다.

이 사실은 백엔드 판정 전반에도 걸린다: `project.plannotator()` 는 **설치 여부**만 본다.
설치돼 있어도 현재 세션의 권한 모드에서 **발화하지 않을 수 있다**는 것이 여기서 처음 관측됐다.
탐지는 "설치됨 ∧ 프롬프트가 사람에게 감" 두 조건이어야 한다.

### F-33 ★ `plannotator annotate --gate --json --require-approval` 이 모드 독립 리뷰 경로다

~~`PermissionRequest` 가 죽는 모드(F-32)에서도 리뷰를 성립시킬 유일한 방법이다.
`PreToolUse` 는 모든 권한 모드에서 발화하므로(F-10), SDD 의 `plan_gate` 가 plannotator 를
**직접 호출**하면 된다.~~

> **정정 (2026-08-08, `5423145`).** "게이트가 plannotator 를 직접 몬다" 는 처방은 **되돌렸고 지금은
> 테스트가 금지한다** — `test_gate_never_spawns_a_process` 가 `plan_gate.py` 안의 `import subprocess` ·
> `Popen` · `start_new_session` 을 전부 실패로 만든다. 게이트가 외부 프로세스를 띄우면 훅 타임아웃과
> 무한 deny 루프가 생기고, 애초에 그 분기는 발화하지 않았다(F-32 정정 참조).
> **화면과 승인은 다른 층이다** — 화면을 무엇으로 띄울지는 메인 세션의 판단이고(로컬이면 plannotator,
> 원격·모바일이면 Artifact), 승인 신호는 어느 화면을 쓰든 ExitPlanMode 하나다(F-34).
> 아래 CLI 계약 실측은 그대로 유효하다. 다만 **그것을 부르는 주체는 게이트가 아니라 사람/메인 세션**이다.

CLI 계약을 실측했다:

```console
$ plannotator annotate --help
  --gate              Add an Approve button (review-gate UX)
  --json              Emit a structured decision JSON on stdout
  --require-approval  Exit 1 unless the reviewer approves (requires --gate --json;
                      usage/startup errors exit 2)
  --result-file <path>  Atomically publish the stdout JSON (requires --gate --json)

$ plannotator annotate <plan.md> --gate --json --require-approval --result-file R.json
  … (사람이 브라우저에서 Approve) …
$ echo $?
0
$ cat R.json
{"decision":"approved"}
```

승인 시 exit 0 / stdout·result-file 모두 `{"decision":"approved"}`.
**미검증**: 거부 경로(exit 1 과 그때의 `decision` 값), 주석이 붙었을 때의 JSON 모양.

**이 머신에서 브라우저는 자동으로 열리지 않는다.** WSL interop 이 꺼져 있어
`explorer.exe`·`powershell.exe`·`wslview`·`xdg-open` 이 전부 없고 `WSL_INTEROP` 도 없다.
plannotator 는 이를 원격 환경으로 자동판정해 **브라우저 대신 stderr 로 URL 을 출력한다**:

```
Plannotator session ready — open on your local machine (forward port 19432 if needed):
  http://localhost:19432
```

원격 모드는 **고정 포트(19432)** 를 쓴다 → 동시 리뷰 두 건은 충돌한다.

→ **설계 제약 둘.**
1. 훅 안에서 동기 호출하면 안 된다. 훅의 stderr 는 사용자에게 보이지 않으므로
   URL 이 증발하고 세션이 타임아웃까지 조용히 멈춘다. **detach 후 URL 을 deny 메시지에 실어야 한다** —
   deny 메시지는 사용자에게 보이는 유일한 채널이다.
2. 고정 포트 탓에 리뷰는 한 번에 하나다. 병렬 feature 리뷰를 설계에 넣지 마라.

### F-34 승인 신호와 리뷰 화면은 다른 층이다 — 열화하는 것은 화면뿐이다

**실측(2026-08-08, `auto` 모드)**: `ExitPlanMode` 호출에 대해 사람이 **거부 1회 → 승인 1회** 했고,
거부에서는 툴이 오류로 끝나 PostToolUse 가 발화하지 않았으며 승인에서만 `## Approved Plan:` 이 왔다.

→ `auto` 모드가 없앤 것은 **권한 프롬프트**(= plannotator 의 `PermissionRequest` 진입점)이지
**플랜 승인 다이얼로그가 아니다.** 따라서 **D-12 의 위조 불가능성은 `auto`·원격·Remote Control 에서
모두 그대로 성립한다.** 잃는 것은 주석 UI 하나뿐이다.

리뷰 화면의 열화 사다리:

| 단 | 화면 | 승인 신호 | 가능 조건 |
|---|---|---|---|
| 1 | plannotator 주석 UI | PostToolUse | 브라우저가 `localhost:19432` 에 닿음(로컬·포트포워딩·WSL) |
| 2 | Artifact 한 장 | PostToolUse | claude.ai 가 렌더 — **Remote Control·폰에서도 열린다** |
| 3 | 터미널 렌더 | PostToolUse | 언제나 |

plannotator 는 원격 판정 시 `https://share.plannotator.ai/#<압축된 문서>` 링크도 함께 출력한다.
문서가 URL fragment 에 들어가므로 서버로 나가지 않고 폰에서도 열린다. 다만 **결정이 자동으로
돌아오지 않아** 사람이 주석을 옮겨야 하고 그러면 모델 경유가 된다 → 사다리에 넣지 말고 읽기 보조로만 쓴다.

→ `plan_gate` 는 plannotator 를 **요구하지 않고 탐침한다.** 닿으면 1단, 아니면
`backend:"native"` + `bypass_reason` 을 레코드에 박고 2/3단으로 진행하며 `degradations[]` 에 남긴다.
**plannotator 가 뜨지 않았는데 `backend:"plannotator"` 로 기록하는 것이 F-32 에서 발견한 결함이고,
이 배선이 그것을 닫는다.**

### F-35 ★ `ultrathink` 는 예산이 아니라 지시를 주입한다 — 자식은 `--effort`, 사람은 키워드

F-29 는 키워드가 **실재한다**까지만 말했다. 그것이 무엇을 하는지는 이 항목이다.

```console
$ S '\[\"low\",\"medium\",\"high\",\"xhigh\",\"max\"\];[ -~]{0,60}'
["low","medium","high","xhigh","max"];Zgu={med:"medium"},eyu={ultracode:"xhigh"}
```

**런타임 자신이 키워드를 effort 레벨로 매핑한다**(`ultracode` → `xhigh`).
별도의 사고 예산 축이 아니라 effort enum 이 유일한 기계적 축이다. 옆에 `effort_cost_index`
(레벨별 비용 가중치)도 있다.

부재로 확인한 것 — 덤프 전수 검색 결과:

| 찾은 것 | 건수 | 뜻 |
|---|---:|---|
| `31999` (구 ultrathink 토큰 예산) | **0** | 예산 레버가 바이너리에 없다 |
| `deepthink` / `megathink` / `think har[a-z]*` | **0** | 존재하지 않는 키워드다 |
| `budget_tokens` | 4 | 전부 `countTokens` API 배관. ultrathink 와 무관 |
| `thinking_budget` | 4 | 전부 **텔레메트리 필드**(`message_count`·`assistant_turn_count` 와 나란히). 설정자가 아니다 |
| `ultrathink` 주변 | 4 | `\bultrathink\b` · `ultrathink_effort` · `ultrathink-active` — **숫자가 하나도 없다** |

키워드가 무엇을 하는지는 여기서 갈린다:

```console
$ S 'oyu\(e\)\)return\[\];return O\([ -~]{0,120}'
oyu(e))return[];return O("tengu_ultrathink",{}),[{type:"ultrathink_effort"}]

$ S 'date_change:\(e\)=>Eh[ -~]{0,300}'
date_change:(e)=>Eh([nn({content:`The date has changed…`,isMeta:!0})]),
ultrathink_effort:()=>Eh([nn({content:'The user included the keyword "ultrathink", …
```

`ultrathink_effort` 는 **effort 설정자가 아니라 메시지 타입 이름**이다 — `date_change` 와
같은 팩토리 맵에 들어 있다. 이름이 오해를 부르므로 그것만 보고 판단하지 마라.
`eyu={ultracode:"xhigh"}`(①)는 **`/effort ultracode` 를 칠 때의 별칭 해석**이지
프롬프트 키워드 경로가 아니다.

| | 프롬프트 키워드 감지 | effort 레벨 변경 | 부가 상태 |
|---|---|---|---|
| `ultrathink` | 메시지 주입 + `tengu_ultrathink` | **없음** | `ultrathink-active` UI 배지 |
| `ultracode` | 메시지 주입 + `tengu_workflow_keyword` | `/effort ultracode` 경로에서만 `xhigh` | `ultracodeActive` → 워크플로우 크기 |

→ **결론 둘. 대상이 다르므로 하나로 뭉뚱그리지 마라.**

1. **자식 프로세스**(`claude -p`)의 추론 강도는 `--effort`(F-31)로 조절한다. 5단계이고
   명시적이며 하네스가 직접 통제한다. 프롬프트에 키워드를 박아 이것을 대신하려 하지 마라.
2. **키보드 앞의 사람**에게 `ultrathink` 는 유효한 도구다. 예산 레버는 아니지만 전용
   텔레메트리와 UI 배지를 가진 1급 경로이고, 주입되는 지시문은 실제로 동작한다.
   무엇보다 **슬래시 가드가 없다**(F-30 과의 비대칭):

   ```
   /sdd:plan 인증 리팩터링 ultrathink   ← 먹는다 (oyu 에는 startsWith("/") 가드가 없다)
   /sdd:plan 인증 리팩터링 ultracode    ← 안 먹는다 (qaa 의 가드에 걸린다)
   ```

   커맨드 문서는 이 사실을 사용자에게 안내해야 한다. "예산을 안 세운다" 를 "쓸모없다" 로
   옮겨 적지 마라 — 소프트한 레버가 널 레버는 아니다.

**F-36 이 이 미검증 항목을 닫았다 — 확장된 본문도 스캔된다.** 아래를 읽어라.

외부 자료도 같은 방향을 말한다(ultrathink 는 2026-01 에 정리됐고 확장 사고가 기본이 됐다).
이 사실이 바뀌면 위 명령으로 **다시 확인**하라: `31999` 가 다시 나타나면 예산 레버가 부활한 것이다.

### F-38 ★ 모델은 `/sdd:` 커맨드를 `Skill` 도구로 **스스로 부를 수 있다**

F-37 과 짝인 사실이고, "명시적 호출 없이 맥락으로 동작한다"(사용자 목적 1-b)의 **토대**다.
이것을 모르면 다음 세션이 "모델은 커맨드를 못 부른다" 로 잘못 추론해 **불필요한 진입점
스킬을 다시 만든다.**

실측 (2026-08-10, 하네스를 이 레포에 설치한 뒤 같은 세션):

```
Skill(sdd:status)  →  commands/sdd/status.md 의 본문 전체가 주입됐다
세션 스킬 목록      →  /sdd:build /sdd:close /sdd:doctor /sdd:init
                       /sdd:plan /sdd:review /sdd:status /sdd:verify   (커맨드 8)
                       sdd-engineering-discipline … sdd-troubleshooting (스킬 8)
```

**두 표면의 규칙이 다르다** — 이것이 오래 혼동을 만들었다:

| 표면 | 설치 경로 | 노출 이름 | 하위 디렉토리 |
|---|---|---|---|
| 커맨드 | `.claude/commands/sdd/build.md` | `/sdd:build` | **네임스페이스로 동작** |
| 스킬 | `.claude/skills/sdd-terminology/SKILL.md` | `sdd-terminology` | **발견되지 않음**(F-37) |

즉 진입점을 위해 새 스킬을 만들 필요가 없다. 막고 있던 것은 경로도 기능도 아니고
**커맨드 `description` 이 "무엇을 하는가" 만 말하고 "언제 쓰는가" 를 말하지 않는다**는 것뿐이다.
그래서 `plan.md` 의 description 을 "언제 + 부정 트리거" 로 바꾼 것이 1-b 의 실제 배선이다.

**미실증**: `Skill(sdd:plan, args="…")` 의 `args` 가 커맨드 본문의 `$ARGUMENTS` 로 치환되는지는
이 문서를 쓰는 시점에 확인하지 못했다. 안 실리면 CLAUDE.md 진입 규칙에 "Skill 호출 직후
사용자 문장을 다시 적는다" 한 줄을 더해야 한다.

---

### F-37 ★ 스킬 디렉토리는 **1단**이다 — 2단에 두면 발견되지 않는다

이 하네스가 오래도록 `skills/sdd/<name>/SKILL.md`(2단)로 설치해 온 것이 **사용자 목적
"명시적 호출 없이 맥락으로 동작" 이 0 이었던 근본 원인**이다. 스킬 8개가 모델에게 한 번도
보인 적이 없었고, 그래서 description 문구를 아무리 고쳐도 값이 0 이었다.

공식 문서(`code.claude.com/docs/en/skills`)의 경로 표:

```
Personal   ~/.claude/skills/<skill-name>/SKILL.md
Project     .claude/skills/<skill-name>/SKILL.md
```

문서가 말하는 "nested" 는 `apps/web/.claude/skills/deploy/` 처럼 **작업 디렉토리 하위의 별도
`.claude/`** 를 뜻하지 `skills/<group>/<name>/` 그룹 중첩이 아니다. `plugin:skill` 콜론 표기는
**플러그인 전용**이라, 비-플러그인 설치에서 `sdd:engineering-discipline` 같은 이름은
애초에 존재할 수 없다.

**커맨드와 스킬의 규칙이 다르다** — 이것이 혼동의 원인이었다:

| 표면 | 설치 경로 | 노출 이름 | 하위 디렉토리 |
|---|---|---|---|
| 커맨드 | `.claude/commands/sdd/build.md` | `/sdd:build` | **네임스페이스로 동작** |
| 스킬 | `.claude/skills/sdd-terminology/SKILL.md` | `sdd-terminology` | **발견되지 않음** |

실측 (2026-08-10, 이 레포에 `install.sh` 로 설치 직후 같은 세션):

```
설치 전 : 세션 스킬 목록에 sdd 관련 항목 0개
설치 후 : sdd-engineering-discipline · sdd-parallel-build · sdd-plan-authoring
          sdd-python-conventions · sdd-review-cycle · sdd-task-execution
          sdd-terminology · sdd-troubleshooting        (스킬 8, 1단 + `sdd-` 접두)
          /sdd:build /sdd:close /sdd:doctor /sdd:init
          /sdd:plan /sdd:review /sdd:status /sdd:verify (커맨드 8, 하위 디렉토리 네임스페이스)
```

**별도 프로세스를 띄워 잴 필요가 없다.** 올바르게 설치하고 세션 스킬 목록을 보면 된다.
(조사 과정에서 한 에이전트가 이것을 재려고 `~/.claude/.credentials.json` 을 복사해 별도
`claude` 를 띄우려다 권한 분류기에 차단됐다 — 그런 우회는 필요하지도 않고 해서도 안 된다.)

`tests/test_template_tree.py::test_skills_are_one_level_deep` 이 깊이와 `sdd-` 접두를 고정한다.
1단에는 네임스페이스 디렉토리가 없으므로 접두가 이름 충돌을 막는 유일한 수단이다.

---

### F-36 ★ 슬래시 커맨드의 **확장된 본문**도 ultrathink 스캔 대상이다 (ultracode 는 아니다)

F-35 가 미검증으로 남긴 것을 대조 실험으로 닫았다. 커맨드 마크다운 본문은 확장되어
사용자 메시지로 들어가고, **그 텍스트가 ultrathink 감지에 걸린다.**

```
실험 (2026-08-08, 같은 세션 연속 두 턴)
  사용자 입력  : "후자"                        ← 어느 턴에도 키워드 없음
  턴 A         : /sdd:plan  호출
                 → 확장된 본문에 `ultrathink` 3건
                 → 시스템 리마인더 **떴다**
  턴 B (대조군): /sdd:status 호출
                 → 확장된 본문에 `ultrathink` 0건
                 → 시스템 리마인더 **안 떴다**
```

같은 턴 A 의 본문에는 `ultracode` 도 1건 있었으나 **workflow 리마인더는 뜨지 않았다.**

→ **두 감지기가 서로 다른 문자열을 본다.**

| 키워드 | 스캔 대상 (관측 기반 추론) | 커맨드 본문에서 발화하나 |
|---|---|---|
| `ultrathink` (`oyu`/`arn`) | 확장된 최종 사용자 메시지 | **한다** |
| `ultracode` 계열 (`qaa`) | 사용자가 친 원문 (`startsWith("/")` 가드가 그 증거) | **안 한다** |

**따라서 하네스가 쓸 수 있는 레버가 하나 늘었다.** 판단이 무거운 커맨드(`/sdd:plan`,
`sdd-engineering-discipline` 의 3-Failure 경로)의 본문에 `ultrathink` 를 적어 두면
그 커맨드가 돌 때마다 추론 깊이 요청이 붙는다. 지금 그렇게 배선되어 있고 **의도된 것이다** —
그 단어를 지우면 조용히 레버가 빠지므로 산문이라고 생각해 정리하지 마라.

**대칭으로 위험 하나.** `ultracode`/`ultraplan`/`ultrareview` 를 본문에 적는 것은
현재 관측상 발화하지 않지만, 그것은 `qaa` 가 원문만 본다는 **구현 세부에 기대는 것**이다.
그 세부가 바뀌면 커맨드가 돌 때마다 멀티에이전트 오케스트레이션이 켜진다 — 비싸고 조용하다.
**커맨드·스킬·에이전트 본문에는 `ultrathink` 외의 `ultra*` 키워드를 적지 마라.**
설명이 필요하면 `docs/` 에 적어라(로딩되지 않는다).

미측정: 이 스캔이 `additionalContext`(SessionStart 훅 주입)에도 걸리는지.

---

## 재확인 체크리스트

되돌리기 전에 최소한 이 넷은 직접 실행하라. 실패하면 설계가 아니라 이 문서가 틀린 것이다.

| # | 한 줄 판정 | 깨지면 무너지는 것 |
|---|---|---|
| F-08 | 훅에서 `os.environ["SDD_LEASE"]` 가 보이는가 | 리스 프로토콜 전체 (D-21) |
| F-09 | 자식의 `CLAUDE_PROJECT_DIR` 가 슬롯인가 | PROJECT 해석 (D-18) |
| F-10 | `bypassPermissions` 에서 deny 가 먹는가 | 무인 실행 전제 (D-03) |
| F-22 | exit 1 이 쓰기를 통과시키는가 | 디스패처 fail-closed 설계 (D-08) |
| F-25 | `ExitPlanMode` 가 계획 본문을 인자로 받는가 (받지 **않아야** 한다) | 리뷰 제출 절차 전체 (D-12, D-15) |
| F-32 | `auto` 모드에서 plannotator 가 실제로 뜨는가 (**뜨지 않아야** 한다) | 백엔드 판정과 승인 고지의 정직성 (D-12) |
| F-35 | 바이너리에 `31999` 가 있는가 (**없어야** 한다) | 자식 추론 강도 레버가 `--effort` 뿐이라는 전제 (W5) |
