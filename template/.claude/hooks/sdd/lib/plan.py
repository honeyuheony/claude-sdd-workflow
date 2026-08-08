"""plan.md 4-Part 파서/컴파일러 (§5A · D-48 · D-49 하드룰 11개 · D-50 유도 · D-51 요약 · A18 해시).

문법의 단일 구현이다. 훅(plan_gate/plan_record)과 러너(sdd plan-compile)가 모두 이 모듈만 쓴다.
glob 의미론은 lib.leases 를 재사용한다 — 두 번째 glob 구현을 만들지 않기 위해서다.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib import io, leases, project

SCHEMA = 2
PARTS: Tuple[int, ...] = (1, 2, 3, 4)

ALLOWED_TASK_KEYS = ("writes", "needs", "verify", "ac", "tdd", "isolation", "model", "effort")
ALLOWED_AC_KEYS = ("verify", "expect_exit", "class", "must_pass")
EXEC_AC_KEYS = ("tool_calls_max", "edits_per_file_max", "forbidden_bash", "required_verification")
AC_CLASSES = ("functionality", "contract", "regression", "security", "performance", "ux")
ISOLATION_LEVELS = ("L0", "L1", "L2", "L3")

#: `claude -p --effort <level>` 의 닫힌 집합 (F-31 실측: low, medium, high, xhigh, max).
#: **허용값의 단일 출처가 여기다** — config 쪽(`project.DEFAULT_CONFIG.agents`)은 목록을
#: 세지 않고 이 검증에 위임한다. 목록을 두 곳에 적으면 갈라지기 때문이다.
#: 모델 이름에는 대응물이 없다: 우리가 목록을 들면 낡으므로 런타임이 거부하게 둔다.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# 오타 → 정본. rule 10/11 이 "무엇을 의도했나"까지 인쇄하는 데 쓴다.
KEY_ALIASES = {
    "write": "writes", "write_set": "writes", "writeset": "writes", "write-set": "writes",
    "need": "needs", "depends": "needs", "deps": "needs", "depends_on": "needs",
    "verifies": "verify", "verifys": "verify", "verification": "verify", "test": "verify",
    "acs": "ac", "ac_ids": "ac", "isolate": "isolation", "level": "isolation",
    "expect": "expect_exit", "exit": "expect_exit", "exit_code": "expect_exit",
    "mustpass": "must_pass", "must-pass": "must_pass", "kind": "class", "category": "class",
}

# §5A 확정 정규식(완화됨): `[ xX]` · `T\d{2,4}` · 선택적 `||`
TASK_RE = re.compile(r"^\s*-\s*\[[ xX]\]\s*\[(T\d{2,4})\]\s*(\|\|\s*)?(.+?)\s*$")
# `- key: value` 와 백틱 형태 ``- `key:` value`` 를 함께 받는다.
KV_RE = re.compile(r"^(?P<indent>[ \t]*)[-*]\s*(?P<bt>`?)(?P<key>[A-Za-z_][A-Za-z0-9_?-]*)"
                   r"\s*:(?P=bt)\s*(?P<val>.*?)\s*$")
PART_RE = re.compile(r"^#{2,3}\s*Part\s*(\d+)\s*[:.．]?\s*(.*)$")
AC_RE = re.compile(r"^#{3,5}\s*(AC-\d{2,4})\s*[:.．]?\s*(.*)$")
PHASE_RE = re.compile(r"^#{3,5}\s*(Phase\b.*?)\s*$")
EXEC_HEAD_RE = re.compile(r"^#{2,5}\s*.*(실행\s*경로|Execution\s*Path).*$", re.IGNORECASE)
TASKISH_RE = re.compile(r"^\s*-\s*\[")
TID_RE = re.compile(r"^T\d{2,4}$")
PATHISH_RE = re.compile(r"[A-Za-z0-9_.\-/*]+/[A-Za-z0-9_.\-/*]*")
_WS_RUN = re.compile(r"[ \t 　]+")


class PlanError(Exception):
    """plan.md 를 읽을 수 없다. 게이팅 경로에서는 DENY 로 귀결된다."""


# ── A18 정규화 해시 ─────────────────────────────────────────────────────────
def normalize_text(text: str) -> str:
    """개행 통일 → 줄 내부 공백 런 1칸 → 줄 양끝 strip → 빈 줄 런 1개 → 앞뒤 빈 줄 제거."""
    out: List[str] = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        norm = _WS_RUN.sub(" ", line).strip()
        if norm or (out and out[-1]):
            out.append(norm)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def sha256_normalized(part_body: str) -> str:
    return hashlib.sha256(normalize_text(part_body).encode("utf-8")).hexdigest()


# ── 경로 헬퍼 (specs/ 는 project.py 가 다루지 않는다) ────────────────────────
def spec_dir(root: str, feature: str) -> str:
    return os.path.join(root, "specs", feature)


def plan_path(root: str, feature: str) -> str:
    return os.path.join(spec_dir(root, feature), "plan.md")


def review_path(root: str, feature: str, part: int) -> str:
    return os.path.join(spec_dir(root, feature), "review", "part-%d.json" % int(part))


def ticket_path(root: str, session_id: str, part: int) -> str:
    return os.path.join(project.session_dir(root, session_id), "expect-part-%d.json" % int(part))


TICKET_TTL_S = 3600


def mint_ticket(root: str, session_id: str, part: int, feature: str,
                ttl_s: float = TICKET_TTL_S, round_no: Optional[int] = None) -> Dict[str, Any]:
    """1회용 제출 티켓을 **러너만** 만든다 (D-15).

    이 함수가 없으면 `plan_gate` 는 통과권을 보지 못하고 `plan_record._claim_ticket` 은
    언제나 None 을 돌려주므로 `review/part-N.json` 이 **영원히 생기지 않는다** — 즉
    phase 는 `planned` 로 갈 수 없다. 소비(unlink)는 plan_record 가 하고 여기서는
    같은 세션의 남은 다른 파트 티켓을 먼저 지운다: 통과권은 한 번에 하나여야 한다.
    """
    part = int(part)
    if part not in PARTS:
        raise PlanError("part 는 1~4 여야 한다: %r" % part)
    session_id = str(session_id or "")
    if not session_id:
        raise PlanError("티켓에는 session_id 가 필요하다")
    for other in PARTS:
        if other == part:
            continue
        try:
            os.unlink(ticket_path(root, session_id, other))
        except OSError:
            pass
    if round_no is None:
        prior = part_status(root, feature).get(part) or {}
        round_no = int(prior.get("rounds") or 0) + 1
    ticket = {"schema": 2, "part": part, "feature": feature, "session_id": session_id,
              "round": int(round_no), "issued_at": io.now_iso(),
              "expires_at": io.iso_after(float(ttl_s))}
    path = ticket_path(root, session_id, part)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    io.write_json(path, ticket)
    return {"path": path, "ticket": ticket}


def read_plan(root: str, feature: str) -> str:
    path = plan_path(root, feature)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise PlanError("plan.md 를 읽을 수 없다: %s (%s)" % (path, exc)) from exc


# ── 잘게 쓰이는 헬퍼 ────────────────────────────────────────────────────────
def _err(rule: Optional[int], line: Optional[int], text: Any, message: str,
         expected: str = "") -> Dict[str, Any]:
    return {"rule": rule, "line": line, "text": str(text), "message": message, "expected": expected}


def _split(value: str) -> List[str]:
    return [x.strip().strip("`") for x in (value or "").replace(";", ",").split(",") if x.strip()]


def _to_bool(value: str) -> Optional[bool]:
    low = (value or "").strip().strip("`").lower()
    return True if low in ("true", "yes", "y", "1", "on") else (
        False if low in ("false", "no", "n", "0", "off") else None)


def _canon(key: str) -> str:
    """오타 후보를 정본으로 **되돌려 본다**. 판정이 아니라 힌트 계산용이다 — 별칭은
    rule 11 을 통과시키지 않는다(별칭이 존재하는 이유가 오타를 잡기 위해서다)."""
    return KEY_ALIASES.get(key.lower(), key.lower())


# ── 프론트매터 / 파트 ───────────────────────────────────────────────────────
def parse_frontmatter(md: str) -> Dict[str, str]:
    lines = (md or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: Dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line and not line[:1].isspace():
            key, _, value = line.partition(":")
            out[key.strip()] = value.strip()
    return out


def _parts_with_lines(md: str) -> Tuple[Dict[int, str], Dict[int, int]]:
    bodies: Dict[int, List[str]] = {}
    starts: Dict[int, int] = {}
    cur: Optional[int] = None
    in_fence = False
    for lineno, line in enumerate((md or "").splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        head = None if in_fence else PART_RE.match(line)
        if head:
            cur = int(head.group(1))
            bodies.setdefault(cur, []).append(line)
            starts.setdefault(cur, lineno)
        elif cur is not None:
            bodies[cur].append(line)
    return {n: "\n".join(v) for n, v in bodies.items()}, starts


def parse_parts(md: str) -> Dict[int, str]:
    """파트 번호 → 본문(헤딩 줄 포함). 승인 해시의 입력이다 (§6.4)."""
    return _parts_with_lines(md)[0]


#: 「한눈에」 — Part 1 맨 앞에 오는 사람이 읽는 요약. 하드 룰 12 가 존재를 강제한다.
#:
#: 이 절이 없으면 계획을 리뷰하려고 Part 1~4 전체를 읽어야 하고, 실제로 그러면
#: 아무도 안 읽는다. 표 세 줄이 「무엇을 한다 / 나란히 한다 / 안 한다」 를 먼저 말하고,
#: 근거는 뒤에서 필요할 때만 찾게 한다.
BRIEF_HEADING = "한눈에"
BRIEF_ROWS = ("한다", "안 한다")


def parse_brief(body: str) -> Dict[str, Any]:
    """Part 1 의 「한눈에」 절. 표 행의 첫 칸을 라벨로 읽는다."""
    lines = (body or "").split("\n")
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^#{2,4}\s*%s\s*$" % re.escape(BRIEF_HEADING), line.strip()):
            start = i + 1
            break
    if start is None:
        return {"present": False, "labels": [], "rows": 0}
    labels = []
    for line in lines[start:]:
        if re.match(r"^#{1,4}\s", line):
            break
        if line.strip().startswith("|"):
            cells = [c.strip().strip("*` ") for c in line.strip().strip("|").split("|")]
            if cells and cells[0] and not set(cells[0]) <= set("-: "):
                labels.append(cells[0])
    return {"present": True, "labels": labels, "rows": len(labels)}


# ── Part 1: Acceptance Criteria (D-48) ──────────────────────────────────────
def parse_acs(body: str, base_line: int = 1) -> Tuple[List[Dict[str, Any]], Dict[str, Any],
                                                      List[Dict[str, Any]], List[str]]:
    acs: List[Dict[str, Any]] = []
    exec_ac: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []
    warnings: List[str] = []
    cur: Optional[Dict[str, Any]] = None
    in_exec = in_fence = False
    for off, raw in enumerate((body or "").splitlines()):
        lineno, stripped = base_line + off, raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        head = AC_RE.match(raw)
        if head:
            cur = {"id": head.group(1), "title": head.group(2).strip(), "verify": None,
                   "expect_exit": 0, "class": None, "must_pass": True, "line": lineno}
            acs.append(cur)
            in_exec = False
            continue
        if stripped.startswith("#"):
            cur, in_exec = None, bool(EXEC_HEAD_RE.match(raw))
            continue
        kv = KV_RE.match(raw)
        if not kv:
            continue
        raw_key, value = kv.group("key"), kv.group("val").strip()
        key, ticked = raw_key.lower(), kv.group("bt") == "`"  # 별칭은 통과가 아니라 힌트다
        if in_exec:
            if key in ("tool_calls_max", "edits_per_file_max"):
                try:  # 리스 budget 으로 기계 소비되므로 정수여야 한다 (D-48)
                    exec_ac[key] = int(value.strip("`"))
                except ValueError:
                    errors.append(_err(None, lineno, raw, "실행 경로 AC `%s:` 는 정수여야 한다"
                                       % key, "예: 120"))
            elif key in EXEC_AC_KEYS:
                exec_ac[key] = _split(value) if key == "forbidden_bash" else value.strip("`")
            elif ticked:
                hint = KEY_ALIASES.get(key)
                errors.append(_err(11, lineno, raw, "실행 경로 AC 에 미지 키 `%s:`" % raw_key,
                                   ("`%s:` 를 의도했나" % hint) if hint in EXEC_AC_KEYS
                                   else "허용: " + ", ".join(EXEC_AC_KEYS)))
        elif cur is None:
            continue
        elif key in ALLOWED_AC_KEYS:
            cur["_" + key] = value  # 원문 보관 후 아래에서 한 번에 타입 변환한다
        elif ticked:
            hint = KEY_ALIASES.get(key)
            errors.append(_err(11, lineno, raw, "AC %s 에 미지 서브키 `%s:`" % (cur["id"], raw_key),
                               ("`%s:` 를 의도했나" % hint) if hint
                               else "허용: " + ", ".join(ALLOWED_AC_KEYS)))
    for ac in acs:
        ac["verify"] = (ac.pop("_verify", "") or "").strip("`") or None
        raw_exit = ac.pop("_expect_exit", None)
        if raw_exit is not None:
            try:
                ac["expect_exit"] = int(str(raw_exit).strip().strip("`"))
            except ValueError:
                if ac["verify"]:  # rule 7 은 verify 가 있을 때만 하드 에러다
                    errors.append(_err(7, ac["line"], raw_exit,
                                       "AC %s: `expect_exit:` 를 정수로 읽을 수 없다" % ac["id"],
                                       "정수 (기본 0)"))
                else:
                    warnings.append("AC %s: `expect_exit:` 파싱 불가 — verify 가 없어 무시" % ac["id"])
        raw_must = ac.pop("_must_pass", None)
        if raw_must is not None:
            parsed = _to_bool(raw_must)
            if parsed is None:
                errors.append(_err(None, ac["line"], raw_must,
                                   "AC %s: `must_pass:` 는 true/false 여야 한다" % ac["id"],
                                   "true | false"))
            else:
                ac["must_pass"] = parsed
        klass = (ac.pop("_class", "") or "").strip("`").lower() or None
        ac["class"] = klass
        if klass and klass not in AC_CLASSES:
            errors.append(_err(None, ac["line"], klass, "AC %s: 알 수 없는 `class:`" % ac["id"],
                               "허용: " + ", ".join(AC_CLASSES)))
        if not ac["verify"]:
            ac["status"] = "UNVERIFIED"
            warnings.append("AC %s: `verify:` 없음 → UNVERIFIED (must_pass 면 FAIL)" % ac["id"])
    return acs, exec_ac, errors, warnings


# ── Part 3: Tasks (D-49 rule 10/11) ─────────────────────────────────────────
def _apply_task_key(task: Dict[str, Any], raw_key: str, value: str, raw: str,
                    lineno: int, errors: List[Dict[str, Any]]) -> None:
    key = raw_key.lower()
    if key not in ALLOWED_TASK_KEYS:  # rule 11 — 별칭은 통과가 아니라 힌트다
        hint = KEY_ALIASES.get(key)
        errors.append(_err(11, lineno, raw, "태스크 %s 에 미지 서브키 `%s:`" % (task["tid"], raw_key),
                           ("`%s:` 를 의도했나" % hint) if hint
                           else "허용: " + ", ".join(ALLOWED_TASK_KEYS)))
    elif key in ("writes", "ac"):
        task[key] = _split(value)
    elif key == "needs":
        items = _split(value)
        bad = [x for x in items if not TID_RE.match(x)]
        if bad:
            errors.append(_err(None, lineno, raw, "태스크 %s: `needs:` 에 TID 가 아닌 값 %s"
                               % (task["tid"], ", ".join(bad)), "T003, T004 형태"))
        task["needs"] = [x for x in items if TID_RE.match(x)]
    elif key == "verify":
        task["verify"] = value.strip("`") or None
    elif key == "tdd":
        parsed = _to_bool(value)
        if parsed is None:
            errors.append(_err(None, lineno, raw, "태스크 %s: `tdd:` 는 true/false 여야 한다"
                               % task["tid"], "true | false"))
        else:
            task["tdd"] = parsed
    elif key == "model":
        # 모델 이름은 검증하지 않는다 — 목록을 우리가 들면 낡는다. 런타임이 거부하는 편이 정확하다.
        task["model"] = value.strip("`") or None
    elif key == "effort":
        # 닫힌 집합을 **컴파일 시점에** 잡는다. 오타를 조용히 무시하면 사용자는
        # 강도를 올렸다고 믿는데 자식은 세션 기본값으로 돈다 (AC-03).
        level = value.strip("`").lower()
        if level not in EFFORT_LEVELS:
            errors.append(_err(None, lineno, raw, "태스크 %s: 알 수 없는 `effort:` %s"
                               % (task["tid"], value), "허용: " + ", ".join(EFFORT_LEVELS)))
        else:
            task["effort"] = level
    else:  # isolation — 새 키를 여기로 흘리지 마라. 위에 명시 elif 를 놓는다
        level = value.strip("`").upper()
        if level not in ISOLATION_LEVELS:
            errors.append(_err(None, lineno, raw, "태스크 %s: 알 수 없는 `isolation:` %s"
                               % (task["tid"], value), "허용: " + ", ".join(ISOLATION_LEVELS)))
        else:
            task["isolation"] = level


def parse_tasks(body: str, base_line: int = 1) -> Tuple[List[Dict[str, Any]],
                                                        List[Dict[str, Any]],
                                                        List[Dict[str, Any]]]:
    tasks: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    ignored: List[Dict[str, Any]] = []
    phase_label = ""
    in_fence = False
    cur: Optional[Dict[str, Any]] = None
    for off, raw in enumerate((body or "").splitlines()):
        lineno, stripped = base_line + off, raw.strip()
        if stripped.startswith("```"):
            in_fence, cur = not in_fence, None
            continue
        if in_fence or not stripped:
            continue
        if stripped.startswith("#"):
            phase = PHASE_RE.match(raw)
            phase_label, cur = (phase.group(1).strip() if phase else phase_label), None
            continue
        if stripped.startswith("|"):
            cur = None
            continue
        task = TASK_RE.match(raw)
        if task:
            cur = {"tid": task.group(1), "title": task.group(3).strip(),
                   "phase_label": phase_label, "parallel_marked": bool(task.group(2)),
                   "needs": [], "writes": [], "verify": None, "ac": [], "tdd": None,
                   "isolation": None, "model": None, "effort": None, "line": lineno,
                   "writes_source": "declared", "verify_source": "declared"}
            tasks.append(cur)
            continue
        kv = KV_RE.match(raw)
        if kv:
            indent = len(kv.group("indent").expandtabs(4))
            raw_key = kv.group("key")
            known = _canon(raw_key) in ALLOWED_TASK_KEYS or raw_key.lower() in KEY_ALIASES
            if cur is not None and 2 <= indent <= 4:
                _apply_task_key(cur, raw_key, kv.group("val").strip(), raw, lineno, errors)
                continue
            if known:  # 들여쓰기가 틀렸거나 붙을 태스크가 없다 → 조용히 버리지 않는다 (B31)
                errors.append(_err(10, lineno, raw,
                                   ("태스크 서브키의 들여쓰기가 2~4칸이 아니다 (실제 %d칸)" % indent)
                                   if cur is not None else
                                   "태스크 라인 없이 서브키 `%s:` 가 나타났다" % raw_key,
                                   "  - %s: <값>   (태스크 라인 직후 2~4칸 들여쓰기)" % _canon(raw_key)))
                continue
        if TASKISH_RE.match(raw) or "[T" in raw:  # rule 10
            errors.append(_err(10, lineno, raw, "태스크 라인처럼 보이는데 확정 문법에 무매치다",
                               "- [ ] [T003] || 제목   (체크박스 [ ]/[x]/[X], TID 는 T + 숫자 2~4자리)"))
        elif stripped[:1] in ("-", "*") and ":" in stripped:
            ignored.append({"line": lineno, "text": raw})
    return tasks, errors, ignored


# ── D-50 유도 ───────────────────────────────────────────────────────────────
def part2_paths(body: str) -> List[str]:
    """Part 2 영향 파일 표의 백틱 토큰에서 경로 후보를 뽑는다 (writes 유도의 입력)."""
    found: List[str] = []
    for raw in (body or "").splitlines():
        if not raw.lstrip().startswith(("|", "-", "*")):
            continue
        for token in re.findall(r"`([^`]+)`", raw):
            token = token.strip()
            if ("/" in token or re.search(r"\.[A-Za-z0-9]{1,5}$", token)) and token not in found:
                found.append(token)
    return found


def derive_writes(task: Dict[str, Any], candidates: Sequence[str]) -> List[str]:
    out = [t for t in re.findall(PATHISH_RE, task.get("verify") or "") if "/" in t]
    for cand in candidates:
        if cand in (task.get("title") or "") and cand not in out:
            out.append(cand)
    return list(dict.fromkeys(out))


def derive_verify(writes: Sequence[str], config: Optional[dict]) -> Optional[str]:
    for pattern, command in (((config or {}).get("verify") or {}).get("default_for") or {}).items():
        for write in writes:
            try:
                hit = leases.overlaps(pattern, write)
            except leases.GlobSyntaxError:
                continue
            if hit:
                return str(command).replace("${path}", write.split("*")[0].rstrip("/") or write)
    return None


# ── D-49 컴파일 ─────────────────────────────────────────────────────────────
def _cycle_path(tasks: Sequence[Dict[str, Any]]) -> Optional[List[str]]:
    """사이클이 있으면 경로 전체를 돌려준다 (rule 3 은 경로를 인쇄해야 한다). 재귀 없이 순회한다."""
    graph = {t["tid"]: [n for n in (t.get("needs") or []) if n != t["tid"]] for t in tasks}
    self_loop = [t["tid"] for t in tasks if t["tid"] in (t.get("needs") or [])]
    if self_loop:
        return [self_loop[0], self_loop[0]]
    state: Dict[str, int] = {}
    for start in graph:
        if state.get(start):
            continue
        stack: List[Tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            nexts = [n for n in graph.get(node, []) if n in graph]
            if idx >= len(nexts):
                state[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, idx + 1)
            nxt = nexts[idx]
            if state.get(nxt) == 1:
                path = [n for n, _ in stack]
                return path[path.index(nxt):] + [nxt]
            if not state.get(nxt):
                state[nxt] = 1
                stack.append((nxt, 0))
    return None


def compile(md: str, config: Optional[dict] = None) -> Dict[str, Any]:  # noqa: A001 (계약 이름)
    """plan.md 전문을 컴파일한다. errors[] 가 비어야만 phase 전이가 허용된다 (D-49)."""
    cfg = config or {}
    parts, starts = _parts_with_lines(md)
    acs, exec_ac, errors, warnings = parse_acs(parts.get(1, ""), starts.get(1, 1))
    tasks, task_errors, ignored = parse_tasks(parts.get(3, ""), starts.get(3, 1))
    errors = list(errors) + task_errors

    if not tasks:  # rule 1
        errors.append(_err(1, starts.get(3), "", "Part 3 에서 파싱된 태스크가 0개다",
                           "- [ ] [T001] 제목  형태의 줄이 최소 1개"))
    brief = parse_brief(parts.get(1, ""))
    if not brief["present"]:  # rule 12
        errors.append(_err(12, starts.get(1), "",
                           "Part 1 에 「%s」 절이 없다 — 사람이 먼저 읽을 요약이 없으면 "
                           "리뷰하려고 계획 전체를 읽어야 한다" % BRIEF_HEADING,
                           "### %s\n| | 무엇 | 왜 |\n|---|---|---|\n"
                           "| **한다** | … | … |\n| **안 한다** | … | … |" % BRIEF_HEADING))
    elif not any(any(k in lab for k in BRIEF_ROWS) for lab in brief["labels"]):
        warnings.append("「%s」 표에 '한다'/'안 한다' 행이 없다 — 범위와 제외를 먼저 못박아라"
                        % BRIEF_HEADING)
    if not acs:  # rule 6
        errors.append(_err(6, starts.get(1), "", "Part 1 에서 파싱된 Acceptance Criteria 가 0개다",
                           "#### AC-01: 제목"))

    seen: Dict[str, int] = {}
    for task in tasks:  # rule 5
        if task["tid"] in seen:
            errors.append(_err(5, task["line"], task["tid"], "TID 중복: %s (앞선 정의 line %d)"
                               % (task["tid"], seen[task["tid"]]), "TID 는 plan.md 안에서 유일해야 한다"))
        else:
            seen[task["tid"]] = task["line"]

    candidates = part2_paths(parts.get(2, ""))
    suggestions: List[Dict[str, Any]] = []
    defaults = cfg.get("defaults") or {}
    for task in tasks:  # D-50 유도 + rule 2
        if not task["writes"]:
            derived = derive_writes(task, candidates)
            if derived:
                task["writes"], task["writes_source"] = derived, "derived"
                suggestions.append({"tid": task["tid"], "field": "writes", "value": derived,
                                    "line": task["line"]})
            elif task["parallel_marked"]:
                errors.append(_err(2, task["line"], task["title"],
                                   "태스크 %s 는 `||` 인데 `writes:` 가 없고 유도도 실패했다"
                                   % task["tid"], "  - writes: src/…/**, tests/…"))
            else:
                warnings.append("태스크 %s: `writes:` 없음 → 관측 write-set 으로만 검증된다" % task["tid"])
        if not task["verify"]:
            derived_cmd = derive_verify(task["writes"], cfg)
            if derived_cmd:
                task["verify"], task["verify_source"] = derived_cmd, "derived"
                suggestions.append({"tid": task["tid"], "field": "verify", "value": derived_cmd,
                                    "line": task["line"]})
            else:
                warnings.append("태스크 %s: `verify:` 없음 → 통합 후 done-unverified" % task["tid"])
        if task["tdd"] is None:
            task["tdd"] = bool(defaults.get("tdd", True))
        task["isolation_source"] = "declared" if task["isolation"] else "computed:pending"

    for task in tasks:  # rule 4
        for need in task["needs"]:
            if need not in seen:
                errors.append(_err(4, task["line"], need,
                                   "태스크 %s 의 `needs:` 가 존재하지 않는 TID %s 를 가리킨다"
                                   % (task["tid"], need),
                                   "정의된 TID: " + (", ".join(sorted(seen)) or "없음")))

    cycle = _cycle_path(tasks)  # rule 3
    if cycle:
        errors.append(_err(3, None, " → ".join(cycle), "`needs:` 사이클: " + " → ".join(cycle),
                           "DAG 여야 한다"))

    for i, left in enumerate(tasks):  # rule 8 (경고)
        for right in tasks[i + 1:]:
            if not (left["parallel_marked"] and right["parallel_marked"]
                    and left["phase_label"] == right["phase_label"]):
                continue
            try:
                clash = not leases.disjoint(left["writes"], right["writes"])
            except leases.GlobSyntaxError as exc:
                errors.append(_err(None, right["line"], exc, "태스크 %s 의 glob 문법 오류: %s"
                                   % (right["tid"], exc)))
                continue
            if clash:
                warnings.append("태스크 %s/%s 의 writes 가 겹친다 → 런타임이 자동 직렬화한다"
                                % (left["tid"], right["tid"]))

    budget = defaults.get("budget") or {}  # rule 9 (경고)
    if not exec_ac:
        warnings.append("실행 경로 AC 미기재 → config.defaults.budget 을 적용한다")
    exec_ac.setdefault("tool_calls_max", budget.get("tool_calls", 120))
    exec_ac.setdefault("edits_per_file_max", budget.get("edits_per_file", 6))
    exec_ac.setdefault("forbidden_bash", [])
    exec_ac.setdefault("required_verification", "")

    errors.sort(key=lambda e: (e["line"] if e["line"] is not None else 10 ** 9, e["rule"] or 0))
    result: Dict[str, Any] = {
        "schema": SCHEMA, "frontmatter": parse_frontmatter(md), "parts_present": sorted(parts),
        "tasks": tasks, "acs": acs, "exec_ac": exec_ac, "errors": errors, "warnings": warnings,
        "ignored_lines": ignored, "suggestions": suggestions, "ok": not errors,
    }
    # D-51: 사람이 plan.md 와 눈으로 대조할 요약을 항상 만든다.
    result["summary"] = {"tasks": len(tasks), "acs": len(acs),
                         "ignored_lines": len(ignored), "warnings": list(warnings)}
    return result


def format_summary(result: Dict[str, Any]) -> str:
    summary = result["summary"]
    lines = ["{tasks: %d, acs: %d, ignored_lines: %d, warnings: %d}"
             % (summary["tasks"], summary["acs"], summary["ignored_lines"],
                len(summary["warnings"]))]
    lines += ["  무시된 줄 %d: %s" % (i["line"], i["text"].strip()) for i in result["ignored_lines"]]
    lines += ["  경고: %s" % w for w in result["warnings"]]
    for error in result["errors"]:
        lines.append("  에러[rule %s] %s: %s"
                     % (error["rule"] or "-",
                        ("line %d" % error["line"]) if error["line"] else "-", error["message"]))
        if error["text"]:
            lines.append("      원문 : %s" % error["text"].strip())
        if error["expected"]:
            lines.append("      기대 : %s" % error["expected"])
    return "\n".join(lines)


# ── 승인 레코드 판정 (plan_gate · plan_record 공용) ──────────────────────────
NEXT_ACTION = {
    "approved": "조치 없음",
    "pending": "이 파트를 리뷰 사이클에 제출하라 (/sdd:review <N>)",
    "missing": "plan.md 에 이 파트 본문이 없다. 먼저 작성하라",
    "malformed": "승인 레코드가 손상됐다. 파일을 지우고 다시 리뷰하라",
    "changes-requested": "지적사항을 반영한 뒤 다시 제출하라 (/sdd:review <N>)",
    "stale-approved": "승인 이후 본문이 바뀌었다. 재승인 대상이다 (/sdd:review <N>)",
}


def part_status(root: str, feature: str, md: Optional[str] = None) -> Dict[int, Dict[str, Any]]:
    """파트별 상태. 권위는 review/part-N.json 파일과 plan.md 실측 해시뿐이다 (§6.4).

    status: approved | stale-approved | changes-requested | pending | missing | malformed
    """
    if md is None:
        try:
            md = read_plan(root, feature)
        except PlanError:
            md = ""
    bodies = parse_parts(md)
    out: Dict[int, Dict[str, Any]] = {}
    for part in PARTS:
        body = bodies.get(part)
        current = sha256_normalized(body) if body is not None else None
        record = review_path(root, feature, part)
        entry: Dict[str, Any] = {"part": part, "record": record, "current_sha256": current,
                                 "approved_sha256": None, "at": None, "rounds": 0,
                                 "verdict": None, "backend": None, "status": "pending"}
        out[part] = entry
        if not os.path.exists(record):
            entry["status"] = "missing" if body is None else "pending"
            continue
        try:
            data = io.read_json(record, default=None)
        except Exception:
            data = None
        if not isinstance(data, dict):
            entry["status"] = "malformed"  # 읽을 수 없는 레코드는 승인이 아니다 (fail-closed)
            continue
        entry.update({"approved_sha256": data.get("content_sha256"), "at": data.get("at"),
                      "rounds": data.get("rounds") or 0, "verdict": data.get("verdict"),
                      "backend": data.get("backend")})
        if data.get("verdict") != "approved":
            entry["status"] = "changes-requested"
        elif current is None:
            entry["status"] = "missing"
        elif entry["approved_sha256"] != current:
            entry["status"] = "stale-approved"  # D-13
        else:
            entry["status"] = "approved"
    return out


def all_approved(statuses: Dict[int, Dict[str, Any]]) -> bool:
    return all((statuses.get(p) or {}).get("status") == "approved" for p in PARTS)


def format_part_table(statuses: Dict[int, Dict[str, Any]]) -> str:
    return "\n".join("  Part %d : %-18s %s"
                     % (p, (statuses.get(p) or {}).get("status", "missing"),
                        NEXT_ACTION.get((statuses.get(p) or {}).get("status", "missing"), ""))
                     for p in PARTS)
