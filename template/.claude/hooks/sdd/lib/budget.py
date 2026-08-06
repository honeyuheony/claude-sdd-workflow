"""달러 비용 상한 — 무인 실행의 안전 바닥 (SAFETY).

두 층이고, 둘 다 **기계가 강제**한다. 산문 경고가 아니다.

1. **자식 1개 상한** — 자식 argv 에 `--max-budget-usd <amount>` 를 싣는다. CLI 가 스스로
   끊으므로 러너가 죽어도 상한은 살아 있다. 실측(claude 2.1.222):
   `--max-budget-usd <amount>` 는 `--print` 에서만 동작하고 값은 **0 보다 큰 수**여야 한다
   (`abc` → "must be a positive number greater than 0"). 상한에 닿은 자식은 **exit 0** 이지만
   봉투가 `is_error:true, subtype:"error_max_budget_usd",
   terminal_reason:"budget_exhausted"` 이고 `total_cost_usd` 는 **그대로 실려 온다**.
   → 그래서 회계는 성공 경로만 보면 안 된다. 실패한 자식도 돈을 썼다.

2. **런 전체 상한** — 회수한 봉투의 `total_cost_usd` 를 누적한다. 진행 중 자식은
   **예약(reservation)** 으로 선점해 두어 병렬 자식 N개가 상한을 함께 넘기지 못하게 한다.
   가용액 = `run_usd - spent - 예약합`. 가용액이 0 이면 **새 자식 admission 을 멈춘다**.

절대 하지 않는 것:
- 상한에 닿았다고 **진행 중 자식을 죽이지 않는다**. 회수는 끝까지 한다(죽은 위임 금지, A14).
- 비용을 **모를 때 0 으로 접지 않는다**. 봉투에 `total_cost_usd` 가 없으면 그 자식이 예약분을
  전부 썼다고 **보수적으로** 계상하고 `unknown` 으로 센다 (침묵 강등 금지, D-04).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from lib import io, project

SCHEMA = 2

#: `--max-budget-usd` 는 0 보다 큰 수만 받는다. 이보다 작은 잔액은 "없음" 과 같다.
MIN_CAP_USD = 1e-6

#: 자식 봉투가 상한 도달로 끝났음을 알리는 실측 마커.
CHILD_EXHAUSTED_SUBTYPE = "error_max_budget_usd"
CHILD_EXHAUSTED_TERMINAL = "budget_exhausted"

#: typed residue / degradation 의 이름. schedule 과 goal 이 같은 문자열을 쓴다.
EXIT_KIND = "budget-exhausted"

MAX_ENTRIES = 500


def amount(value: Any) -> Optional[float]:
    """설정값 → 양수 달러 또는 None. 0·음수·비수치는 **미설정**으로 접는다.

    `--max-budget-usd 0` 은 CLI 가 거부하므로 0 을 '무제한' 으로도 '금지' 로도 읽지 않는다.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0.0:      # NaN 포함
        return None
    return number


def clause(config: Optional[dict] = None) -> Dict[str, Optional[float]]:
    """`config.budget` 정규화. 키가 없으면 둘 다 None(미설정)."""
    node = ((config or {}).get("budget") or {})
    return {"run_usd": amount(node.get("run_usd")),
            "child_usd": amount(node.get("child_usd"))}


def configured(config: Optional[dict] = None) -> bool:
    """상한이 **하나라도** 설정되어 있는가. `SDD_AUTONOMY=auto` 의 무장 조건이다."""
    caps = clause(config)
    return caps["run_usd"] is not None or caps["child_usd"] is not None


def format_usd(value: Optional[float]) -> str:
    """CLI 인자용 표기. `%.6f` 는 `0.0001` 같은 소액도 그대로 통과한다(실측)."""
    return "%.6f" % float(value or 0.0)


def cost_of(envelope: Any) -> Optional[float]:
    """`--output-format json` 봉투에서 `total_cost_usd` 를 꺼낸다. 없으면 None(0 아님)."""
    if not isinstance(envelope, dict):
        return None
    raw = envelope.get("total_cost_usd")
    if raw is None:
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    return max(0.0, number)


def child_exhausted(envelope: Any) -> bool:
    """자식이 **자기 상한**에 닿아 끝났는가 (실패 사유를 오진하지 않기 위해)."""
    if not isinstance(envelope, dict):
        return False
    return (envelope.get("subtype") == CHILD_EXHAUSTED_SUBTYPE
            or envelope.get("terminal_reason") == CHILD_EXHAUSTED_TERMINAL)


def ledger_path(root: str, run_id: str) -> str:
    return os.path.join(project.run_dir(root, run_id), "budget.json")


class Ledger:
    """런 1개의 비용 원장. 파일이 정본이라 `--detach` 자식과 `sdd status` 가 같은 값을 본다."""

    def __init__(self, root: str, run_id: str, *, run_usd: Optional[float] = None,
                 child_usd: Optional[float] = None, spent_usd: float = 0.0,
                 children: int = 0, unknown: int = 0,
                 entries: Optional[List[Dict[str, Any]]] = None,
                 assumed_usd: float = 0.0, ceiling: int = 1) -> None:
        self.root = os.path.abspath(root)
        self.run_id = str(run_id or "adhoc")
        self.run_usd = amount(run_usd)
        self.child_usd = amount(child_usd)
        self.spent_usd = max(0.0, float(spent_usd or 0.0))
        # 보수 계상분(봉투에 비용이 없던 자식)의 **별도 버킷**이다. `spent_usd` 의 부분집합이라
        # 잔액 계산은 그대로지만, 보고에서 실측 소비와 뒤섞이면 "왜 상한에 닿았는지" 가 사라진다.
        # (실측: 타임아웃 자식 하나가 1.0/1.0 을 만들었는데 그 1.0 은 아무도 측정한 적이 없다.)
        self.assumed_usd = max(0.0, float(assumed_usd or 0.0))
        self.children = int(children or 0)
        self.unknown = int(unknown or 0)
        self.entries: List[Dict[str, Any]] = list(entries or [])
        self.reserved: Dict[str, float] = {}
        #: 예약을 못 잡은(상한 미설정) 자식도 `release` 로 되돌릴 수 있어야 한다.
        self.pending: set = set()
        #: 동시 실행 상한. `child_usd` 미설정 시 기본 자식 상한을 `run_usd/ceiling` 으로 유도한다.
        self.ceiling = max(1, int(ceiling or 1))

    # ── 적재 / 저장 ──
    @classmethod
    def load(cls, root: str, run_id: str, config: Optional[dict] = None) -> "Ledger":
        """재개 시 이전 소비를 이어받는다. 상한은 **언제나 현재 config** 가 정본이다."""
        caps = clause(config)
        data: Dict[str, Any] = {}
        try:
            loaded = io.read_json(ledger_path(root, run_id), default=None)
            if isinstance(loaded, dict):
                data = loaded
        except (ValueError, OSError):
            data = {}                      # 판독 불가한 원장은 0 부터 — 상한 자체는 유지된다
        return cls(root, run_id, run_usd=caps["run_usd"], child_usd=caps["child_usd"],
                   spent_usd=data.get("spent_usd") or 0.0,
                   children=data.get("children") or 0,
                   unknown=data.get("unknown") or 0,
                   assumed_usd=data.get("assumed_usd") or 0.0,
                   entries=data.get("entries") if isinstance(data.get("entries"), list) else [])

    @property
    def path(self) -> str:
        return ledger_path(self.root, self.run_id)

    def flush(self) -> Optional[str]:
        """원장을 디스크에 반영한다. 실패해도 회계는 메모리에서 계속된다(상한은 유지)."""
        try:
            return io.write_json(self.path, self.snapshot(entries=True))
        except OSError as exc:
            io.log("[budget] 원장을 쓸 수 없다: %s (%s)" % (self.path, exc), self.root)
            return None

    # ── 회계 ──
    @property
    def reserved_usd(self) -> float:
        return sum(self.reserved.values())

    def available(self) -> Optional[float]:
        """런 상한 기준 남은 돈. 상한 미설정이면 None(무제한)."""
        if self.run_usd is None:
            return None
        return max(0.0, self.run_usd - self.spent_usd - self.reserved_usd)

    def derived_child_usd(self) -> Optional[float]:
        """`child_usd` 미설정 시 유도되는 기본 자식 상한 = `run_usd / ceiling`.

        이것이 없으면 첫 자식이 **잔액 전부**를 예약해 `available()==0` 을 만들고,
        `exhausted()` 가 참이 되어 동시 실행이 조용히 1 로 붕괴한다(ceiling 4 여도 1).
        """
        if self.child_usd is not None or self.run_usd is None or self.ceiling <= 1:
            return None
        return self.run_usd / float(self.ceiling)

    def child_cap(self) -> Optional[float]:
        """이번 자식에게 실을 `--max-budget-usd`. None 이면 플래그를 붙이지 않는다.

        `min(child_usd 또는 run_usd/ceiling, 잔액)`. 자식 상한이 **설정되어 있으면 그것이
        정본**이다 — 잔액을 동시 자식 수로 쪼개 설정값보다 작게 주면 자식이 자기 상한에
        닿아 중도 실패하고 그 돈은 통째로 버려진다. 설정이 없을 때만 몫을 유도한다.
        """
        caps = [c for c in (self.child_usd if self.child_usd is not None
                            else self.derived_child_usd(), self.available()) if c is not None]
        return min(caps) if caps else None

    def admits(self) -> bool:
        """새 자식을 띄워도 되는가. 상한 미설정이면 언제나 True."""
        cap = self.child_cap()
        return cap is None or cap >= MIN_CAP_USD

    def exhausted(self) -> bool:
        """더 이상 자식을 띄울 수 없다. **진행 중 자식을 죽이라는 뜻이 아니다.**"""
        return not self.admits()

    def reserve(self, key: str) -> Optional[float]:
        """자식 1개분을 선점한다. 돌려주는 값이 그대로 `--max-budget-usd` 인자다."""
        cap = self.child_cap()
        if cap is not None:
            self.reserved[str(key)] = float(cap)
        self.pending.add(str(key))
        self.children += 1
        self.flush()
        return cap

    def settle(self, key: str, cost: Optional[float], *, kind: str = "ok",
               exhausted: bool = False) -> Dict[str, Any]:
        """자식 1개를 정산한다. `cost is None` 이면 예약분을 전부 쓴 것으로 **보수 계상**한다."""
        held = self.reserved.pop(str(key), 0.0)
        self.pending.discard(str(key))
        assumed = cost is None
        charged = float(held) if assumed else max(0.0, float(cost))
        if assumed:
            self.unknown += 1
            self.assumed_usd += charged     # 실측이 아니다 — 소비에 넣되 따로도 센다
        self.spent_usd += charged
        entry = {"key": str(key), "cost_usd": round(charged, 6), "kind": str(kind),
                 "assumed": assumed, "child_exhausted": bool(exhausted),
                 "reserved_usd": round(float(held), 6), "at": io.now_iso()}
        self.entries.append(entry)
        if len(self.entries) > MAX_ENTRIES:
            del self.entries[:-MAX_ENTRIES]
        self.flush()
        return entry

    def release(self, key: str) -> None:
        """자식이 뜨지도 못했다 — 예약만 되돌린다(소비 0).

        상한 미설정이면 예약이 없다. 그래도 `children` 은 늘었으므로 되돌려야 한다.
        """
        had_reservation = self.reserved.pop(str(key), None) is not None
        if had_reservation or str(key) in self.pending:
            self.pending.discard(str(key))
            self.children = max(0, self.children - 1)
            self.flush()

    # ── 보고 ──
    def snapshot(self, *, entries: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "schema": SCHEMA, "run_id": self.run_id,
            "run_usd": self.run_usd, "child_usd": self.child_usd,
            "spent_usd": round(self.spent_usd, 6),
            "assumed_usd": round(self.assumed_usd, 6),
            "derived_child_usd": self.derived_child_usd(),
            "ceiling": self.ceiling,
            "reserved_usd": round(self.reserved_usd, 6),
            "available_usd": None if self.available() is None else round(self.available(), 6),
            "children": self.children, "unknown": self.unknown,
            "configured": self.run_usd is not None or self.child_usd is not None,
            "exhausted": self.exhausted(), "updated_at": io.now_iso()}
        if entries:
            out["entries"] = list(self.entries)
        return out

    def message(self) -> str:
        assumed = (", 그중 보수 계상 $%.4f (비용 미상 자식 %d개)"
                   % (self.assumed_usd, self.unknown)) if self.assumed_usd > 0 else ""
        return ("런 비용 상한 $%s 에 도달했다 (소비 $%.4f, 예약 $%.4f, 자식 %d개%s)"
                % (format_usd(self.run_usd) if self.run_usd else "-",
                   self.spent_usd, self.reserved_usd, self.children, assumed))


# ── 보고용 조회 (`sdd status` / statusline) ─────────────────────────────────
def _run_ids(root: str) -> List[str]:
    base = project.run_dir(root)
    try:
        names = os.listdir(base)
    except OSError:
        return []
    return [n for n in names if os.path.isfile(os.path.join(base, n, "budget.json"))]


def latest(root: str, run_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """보여줄 원장 1개. 지정 run → 무장된 run → 가장 최근에 갱신된 원장 순."""
    candidates: List[str] = []
    if run_id:
        candidates.append(str(run_id))
    try:
        armed = project.armed(root) or {}
    except project.ProjectError:
        armed = {}
    if armed.get("run_id"):
        candidates.append(str(armed["run_id"]))
    for name in candidates:
        try:
            data = io.read_json(ledger_path(root, name), default=None)
        except (ValueError, OSError):
            continue
        if isinstance(data, dict):
            return data
    newest, newest_mtime = None, -1.0
    for name in _run_ids(root):
        path = ledger_path(root, name)
        try:
            mtime = os.path.getmtime(path)
            data = io.read_json(path, default=None)
        except (ValueError, OSError):
            continue
        if isinstance(data, dict) and mtime > newest_mtime:
            newest, newest_mtime = data, mtime
    return newest


def status(root: str, run_id: Optional[str] = None,
           config: Optional[dict] = None) -> Dict[str, Any]:
    """`sdd status` 에 실리는 비용 절. 원장이 없어도 **상한 설정 여부는 항상 보고한다**."""
    caps = clause(config)
    data = latest(root, run_id) or {}
    return {"run_usd": caps["run_usd"] if caps["run_usd"] is not None else data.get("run_usd"),
            "child_usd": (caps["child_usd"] if caps["child_usd"] is not None
                          else data.get("child_usd")),
            "spent_usd": round(float(data.get("spent_usd") or 0.0), 6),
            "assumed_usd": round(float(data.get("assumed_usd") or 0.0), 6),
            "children": int(data.get("children") or 0),
            "unknown": int(data.get("unknown") or 0),
            "exhausted": bool(data.get("exhausted")),
            "configured": configured(config) or bool(data.get("configured")),
            "run_id": data.get("run_id")}


def line_segment(info: Dict[str, Any]) -> Optional[str]:
    """statusline 조각. 상한도 소비도 없으면 **아무것도 붙이지 않는다**(형식 고정 유지)."""
    spent = float(info.get("spent_usd") or 0.0)
    cap = info.get("run_usd")
    if not info.get("configured") and spent <= 0.0:
        return None
    return "usd %.2f/%s" % (spent, ("%.2f" % float(cap)) if cap else "-")
