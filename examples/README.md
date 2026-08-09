# examples/ — 문법 참조용 합성 예시

**여기 있는 것은 실행 기록이 아니다.** 하네스가 실제로 완주시킨 feature 의 산출물이 아니라,
**파일 형식을 보여주려고 손으로 만든 예시**다. 타임스탬프·슬롯 번호·재시도 횟수·`counters` 는 전부
그럴듯하게 지어낸 값이고, 관측된 값이 아니다.

이 구분을 문서 첫 줄에 박아 두는 이유는 MoAI 와 v1 이 죽은 이유가 정확히 이것이기 때문이다 —
**예시가 증거처럼 읽히기 시작하면 아무도 무엇이 실증됐는지 알 수 없게 된다.**
무엇이 실제로 실행됐는지는 [`README.md` 의 "검증된 것과 아직 아닌 것"](../README.md) 절이 정본이다.

| 파일 | 무엇인가 | 진짜인 부분 |
|---|---|---|
| `specs/001-token-refresh/plan.md` | §5A 4-Part 문법 참조. `sdd plan-compile` 로 errors 0 을 유지한다 | **컴파일 결과는 진짜다** — 이 파일은 실제 컴파일러를 통과한다 |
| `specs/001-token-refresh/review/gate-A.json` | plan-record 훅이 쓰는 게이트 A(Part 1) 승인 레코드의 형식 | **해시 전부가 진짜다** (아래) |
| `specs/001-token-refresh/review/gate-B.json` | 같은 훅이 쓰는 게이트 B(Part 2+3+4) 승인 레코드의 형식 | **해시 전부가 진짜다** (아래) |
| `specs/001-token-refresh/state-snapshot.json` | `sdd close` 가 남기는 스냅샷의 형식 | 해시와 `line` 만 진짜. 나머지는 합성 |
| `specs/001-token-refresh/session-log.md` | 세션 로그의 형식 | 없음. 전부 합성 |

승인 레코드는 **게이트당 하나**다. 파일명은 `lib/plan.review_path()` 가 정하고
(`specs/<feature>/review/gate-<A|B>.json`), 쓰는 곳은 `events/plan_record.py` 하나뿐이다.
Part 별 파일은 없다 — `part_sha256` 은 레코드 **안**의 감사용 필드이고 판정에 쓰이지 않는다.

## 두 레코드의 해시는 실제 계산값이다

`content_sha256` · `plan_gate_sha256` · `approved_text_sha256` · `plan_sha256` · `part_sha256`,
그리고 `state-snapshot.json` 의 `plan_sha256` 과 `review.gates.*.approved_sha256` 는 지어낸 값이
아니라 **하네스 자신의 `lib/plan` 으로 계산해 일치를 확인한 값**이다. 그래서 이 예시는
D-13(drift 감지)의 동작을 실제로 보여준다 — `plan.md` 를 한 글자라도 고치면 해당 게이트가
`stale-approved` 로 접힌다.

**따라서 이 해시들을 손으로 고치지 마라.** 검증은 이렇게 한다:

```bash
cd template/.claude/hooks/sdd
python3 -c "
import json, sys; sys.path.insert(0, '.')
from lib import plan
root, feat = '../../../../examples', '001-token-refresh'
md = plan.read_plan(root, feat)
snap = json.load(open(root + '/specs/' + feat + '/state-snapshot.json'))
for gate in ('A', 'B'):
    rec = json.load(open(plan.review_path(root, feat, gate)))
    body = plan.gate_body(plan.parse_parts(md), gate)
    print(gate,
          rec['content'] == body,
          rec['content_sha256'] == plan.sha256_normalized(body),
          rec['plan_sha256'] == plan.sha256_normalized(md),
          snap['review']['gates'][gate]['approved_sha256'] == rec['content_sha256'])
print('snapshot', snap['plan_sha256'] == plan.sha256_normalized(md))
print(plan.format_gate_table(plan.gate_status(root, feat)))
"
```

`True` 만 나와야 하고, 마지막 두 줄의 게이트 상태가 둘 다 `approved` 여야 한다.
`plan.md` 를 고쳤으면 두 레코드의 해시를 **재계산해 다시 쓴다**(손으로 고치는 것이 아니다).

**그래서 `plan.md` 에는 배너를 달지 않았다.** 그 파일은 한 글자만 바뀌어도 위 검증이 전부
무너진다 — 배너를 넣으려면 해시를 다시 계산해야 하고, 그럴 바에는 배너를 넣지 않는 편이 낫다.
`plan.md` 의 면책은 파일 안 기존 주석(`§5A 문법의 참조 예시다. 실제 기능이 아니다`)과 이 문서가 맡는다.

반면 두 레코드의 `backend: "plannotator"` 는 **합성이다.** plannotator 탐지의 참(true) 경로는
아직 실증되지 않았다(README 참조). 실제 이 머신에서 나오는 값은 `backend: "native"` 다.
