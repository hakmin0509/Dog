"""리스크 관리 — 킬스위치 · 주문 한도 · 트레일링 스탑 · 본전 보호 · 급락 감지.

이 모듈은 '돈이 나가는 결정'을 혼자 막는다. 전략이 사라고 해도 여기서 아니면 나가지 않는다.

  · 1회 주문 한도        (기본 50,000원)
  · 하루 투입 한도       (기본 300,000원)
  · 일일 손실 킬스위치    (하루 시작 자산 대비 -3% → 그날 신규 주문 전면 정지)
  · 급락 감지            (관찰 창 안 최고가 대비 -3% → 신규 매수 금지 + 경보)
  · 트레일링 스탑        (고점 대비 -1.2% 밀리면 보유 청산)
  · 본전 보호            (+1.5% 도달 시 손절선을 평균가 +0.2%로 끌어올림)
  · 1차 분할 익절        (2주 이상 보유가 평단 +3%에 닿으면 절반만 먼저 익절 → 남은 수량은 보호선으로)
  · 중복 주문 방지       (같은 칸/같은 방향 연속 주문 차단)
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from collections import deque

KST = timezone(timedelta(hours=9))


def now_kst() -> datetime:
    """서버 시간대와 무관하게 한국 시간을 만든다(도커 UTC 대비)."""
    return datetime.now(KST).replace(tzinfo=None)


@dataclass
class Limits:
    max_order_krw: int = 50_000
    daily_limit_krw: int = 300_000
    daily_loss_limit_pct: float = 3.0
    crash_pct: float = 3.0
    crash_window_min: int = 5
    crash_cooldown_min: int = 10
    trailing: bool = True
    trailing_pct: float = 1.2
    breakeven: bool = True
    breakeven_trigger_pct: float = 1.5
    breakeven_buffer_pct: float = 0.2
    partial_tp: bool = True            # 단타용 1차 분할 매도 — 2주 이상 보유가 +3%에 닿으면 절반만 익절
    partial_tp_pct: float = 3.0
    price_sanity_pct: float = 30.0     # 현재가 대비 ±30% 벗어난 지정가는 거부


@dataclass
class Position:
    qty: int = 0
    avg_price: float = 0.0
    high_water: float = 0.0
    trailing_armed: bool = False
    breakeven_armed: bool = False
    partial_taken: bool = False        # 1차 분할 익절을 이미 했는가 — risk.json 에 저장돼 중복 매도를 막는다

    def reset(self) -> None:
        self.qty = 0
        self.avg_price = 0.0
        self.high_water = 0.0
        self.trailing_armed = False
        self.breakeven_armed = False
        self.partial_taken = False


class RiskManager:
    def __init__(self, limits: Limits, state_path: Optional[Path] = None):
        self.limits = limits
        self.state_path = Path(state_path) if state_path else None
        self.day = now_kst().strftime("%Y-%m-%d")
        self.day_start_equity: float = 0.0
        self.invested_today: int = 0
        self.realized_pnl: int = 0
        self.orders_today: int = 0
        self.halted = False
        self.kills: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.position = Position()
        self.last_price: float = 0.0
        self._ticks: Deque[Tuple[float, float]] = deque(maxlen=600)
        self._cooldown_until: float = 0.0
        self._last_order: Tuple[str, int, float] = ("", 0, 0.0)   # (side, level, ts)

    # ── 날짜·자산 ─────────────────────────────────────
    def roll_day(self, equity: float, day: Optional[str] = None) -> bool:
        today = day or now_kst().strftime("%Y-%m-%d")
        if today == self.day:
            if self.day_start_equity <= 0:
                self.day_start_equity = equity
            return False
        self.day = today
        self.day_start_equity = equity
        self.invested_today = 0
        self.realized_pnl = 0
        self.orders_today = 0
        self.halted = False          # 킬스위치는 그날만 — 다음 날 새로 시작
        self._ticks.clear()
        self._cooldown_until = 0.0
        self.log_event("DAY_ROLL", f"{today} 새 거래일 · 시작 자산 {int(equity):,}원")
        return True

    def day_pnl(self, equity: float) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return equity - self.day_start_equity

    def day_pnl_pct(self, equity: float) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return (equity / self.day_start_equity - 1) * 100

    # ── 주문 관문 ─────────────────────────────────────
    def check_order(
        self,
        side: str,
        price: float,
        qty: int,
        current_price: Optional[float] = None,
        level: int = 0,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        side = side.upper()
        if qty <= 0:
            return False, "수량이 0주입니다."
        amount = price * qty
        now = time.time() if now is None else now

        if side == "BUY":
            if self.halted:
                return False, f"킬스위치 작동 중 — {self.kills[-1]['reason'] if self.kills else '정지'}"
            if now < self._cooldown_until:
                left = int(self._cooldown_until - now)
                return False, f"급락 감지 뒤 매수 금지({left}초 남음)."
            if amount > self.limits.max_order_krw + 0.5:
                return False, f"1회 주문 한도 초과: {amount:,.0f}원 > {self.limits.max_order_krw:,}원"
            if self.invested_today + amount > self.limits.daily_limit_krw + 0.5:
                return False, f"하루 투입 한도 초과: 누적 {self.invested_today:,}원 + {amount:,.0f}원 > {self.limits.daily_limit_krw:,}원"
            cur = current_price or self.last_price
            if cur > 0 and self.limits.price_sanity_pct > 0:
                dev = abs(price / cur - 1) * 100
                if dev > self.limits.price_sanity_pct:
                    return False, f"가격 이상치: 현재가 대비 {dev:.1f}% (허용 {self.limits.price_sanity_pct:.0f}%)"
            last_side, last_level, last_ts = self._last_order
            if last_side == "BUY" and last_level == level and level > 0 and now - last_ts < 5:
                return False, "같은 칸 중복 주문 방지(5초)."
        else:  # SELL
            if self.position.qty <= 0:
                return False, "보유 수량이 없습니다."
            if qty > self.position.qty:
                return False, f"보유 수량보다 많이 팝니다: {qty}주 > {self.position.qty}주"
        return True, "ok"

    def note_order(self, side: str, price: float, qty: int, level: int = 0, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self._last_order = (side.upper(), level, now)
        self.orders_today += 1
        if side.upper() == "BUY":
            self.invested_today += int(price * qty)
            self._add_position(qty, price)

    def _add_position(self, qty: int, price: float) -> None:
        p = self.position
        total_cost = p.avg_price * p.qty + price * qty
        p.qty += qty
        p.avg_price = total_cost / p.qty if p.qty else 0.0
        # 평단이 바뀌면 트레일링·본전 기준도 새로 잡는다.
        # (물타기 뒤 옛 고점으로 트레일링이 즉시 걸려 손실 청산되는 것을 막는다)
        # partial_taken 은 건드리지 않는다 — 1차 분할 익절은 한 포지션에서 한 번만 한다.
        p.high_water = max(p.avg_price, price)
        p.trailing_armed = False
        p.breakeven_armed = False
        if self.limits.breakeven and p.avg_price and p.high_water >= p.avg_price * (1 + self.limits.breakeven_trigger_pct / 100):
            p.breakeven_armed = True
        if self.limits.trailing and p.avg_price and p.high_water >= p.avg_price * (1 + self.limits.trailing_pct / 100):
            p.trailing_armed = True

    def note_sell(self, price: float, qty: int, reason: str = "") -> int:
        """매도 체결 반영 — 실현 손익(세전)을 돌려준다."""
        p = self.position
        qty = min(qty, p.qty)
        pnl = int((price - p.avg_price) * qty)
        self.realized_pnl += pnl
        p.qty -= qty
        if p.qty <= 0:
            p.reset()
        return pnl

    def note_partial_sell(self, price: float, qty: int, reason: str = "PARTIAL_TP") -> int:
        """1차 분할 익절 체결 반영 — 보유가 남아 있으면 partial_taken 을 세워 다시 실행하지 않는다.

        남은 수량(qty > 0)은 보호선(트레일링·본전)이 그대로 따라가며 청산한다.
        """
        pnl = self.note_sell(price, qty, reason)
        p = self.position
        if p.qty > 0:
            p.partial_taken = True
            self.log_event(
                "PARTIAL_TP",
                f"[PARTIAL_TP] 1차 분할 익절 — {qty}주 @ {price:,.0f}원 · "
                f"남은 {p.qty}주는 트레일링·본전 보호로 청산",
            )
        return pnl

    # ── 가격 관찰 ─────────────────────────────────────
    def observe(self, price: float, now: Optional[float] = None) -> List[str]:
        """가격을 관찰해 이벤트를 돌려준다. 청산 신호: TRAIL / BREAKEVEN, 분할 매도 신호: PARTIAL_TP."""
        now = time.time() if now is None else now
        self.last_price = float(price)
        self._ticks.append((now, float(price)))
        events: List[str] = []

        # 급락 감지 (관찰 창 안 최고가 대비)
        window = self.limits.crash_window_min * 60
        recent = [p for t, p in self._ticks if now - t <= window]
        if recent:
            peak = max(recent)
            if peak > 0 and price <= peak * (1 - self.limits.crash_pct / 100):
                if now >= self._cooldown_until:
                    self._cooldown_until = now + self.limits.crash_cooldown_min * 60
                    self.log_event(
                        "CRASH",
                        f"급락 감지: 최근 {self.limits.crash_window_min}분 최고 {peak:,.0f}원 → {price:,.0f}원 "
                        f"({(price / peak - 1) * 100:+.1f}%) · {self.limits.crash_cooldown_min}분간 신규 매수 금지",
                    )
                    events.append("CRASH")

        p = self.position
        if p.qty > 0 and p.avg_price > 0:
            p.high_water = max(p.high_water, price)
            if self.limits.trailing:
                if not p.trailing_armed and p.high_water >= p.avg_price * (1 + self.limits.trailing_pct / 100):
                    p.trailing_armed = True
                    self.log_event("TRAIL_ARM", f"트레일링 스탑 준비 — 고점 {p.high_water:,.0f}원")
                if p.trailing_armed and price <= p.high_water * (1 - self.limits.trailing_pct / 100):
                    events.append("TRAIL")
            if self.limits.breakeven:
                if not p.breakeven_armed and p.high_water >= p.avg_price * (1 + self.limits.breakeven_trigger_pct / 100):
                    p.breakeven_armed = True
                    self.log_event(
                        "BE_ARM",
                        f"본전 보호 켜짐 — 평단 +{self.limits.breakeven_buffer_pct:.1f}% 아래로는 안 팔게 됩니다",
                    )
                be_stop = p.avg_price * (1 + self.limits.breakeven_buffer_pct / 100)
                if p.breakeven_armed and price <= be_stop:
                    events.append("BREAKEVEN")
            # 단타용 1차 분할 익절 — 2주 이상 보유가 평단 +3% 에 닿으면 절반만 먼저 판다.
            # 이미 한 번 한 포지션(partial_taken)과 1주 보유는 건너뛴다 — 남은 수량은 위 보호선이 따라간다.
            if self.limits.partial_tp and not p.partial_taken and p.qty >= 2:
                partial_line = p.avg_price * (1 + self.limits.partial_tp_pct / 100)
                if price >= partial_line:
                    events.append("PARTIAL_TP")
        return events

    def partial_tp_price(self) -> float:
        """1차 분할 익절 기준가 — 지금 조건(2주 이상 · 아직 안 함)이 아니면 0."""
        p = self.position
        if self.limits.partial_tp and p.avg_price > 0 and p.qty >= 2 and not p.partial_taken:
            return p.avg_price * (1 + self.limits.partial_tp_pct / 100)
        return 0.0

    def trailing_stop_price(self) -> float:
        p = self.position
        if self.limits.trailing and p.trailing_armed:
            return p.high_water * (1 - self.limits.trailing_pct / 100)
        return 0.0

    def breakeven_stop_price(self) -> float:
        p = self.position
        if self.limits.breakeven and p.breakeven_armed:
            return p.avg_price * (1 + self.limits.breakeven_buffer_pct / 100)
        return 0.0

    # ── 킬스위치 ─────────────────────────────────────
    def check_daily_loss(self, equity: float) -> bool:
        """하루 손실 한도 도달 시 정지. True 면 '지금 막 정지됨'."""
        if self.day_start_equity <= 0:
            return False
        pct = self.day_pnl_pct(equity)
        if not self.halted and pct <= -abs(self.limits.daily_loss_limit_pct):
            reason = f"일일 손실 한도 {pct:.2f}% (기준 -{self.limits.daily_loss_limit_pct:.1f}%)"
            self.kill(reason)
            return True
        return False

    def kill(self, reason: str) -> None:
        self.halted = True
        self.kills.append({"at": now_kst().strftime("%Y-%m-%d %H:%M:%S"), "reason": reason})
        self.log_event("KILL", f"킬스위치 작동 — {reason}")

    def resume(self, note: str = "사용자 해제") -> None:
        self.halted = False
        self.log_event("RESUME", f"킬스위치 해제 — {note}")

    # ── 기록 ─────────────────────────────────────────
    def log_event(self, kind: str, message: str) -> None:
        self.events.append({"at": now_kst().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "message": message})
        self.events = self.events[-200:]

    def status(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "halted": self.halted,
            "kills": self.kills[-5:],
            "day_start_equity": round(self.day_start_equity, 0),
            "invested_today": self.invested_today,
            "orders_today": self.orders_today,
            "realized_pnl": self.realized_pnl,
            "limits": asdict(self.limits),
            "position": asdict(self.position),
            "last_price": self.last_price,
            "trailing_stop": round(self.trailing_stop_price(), 2),
            "breakeven_stop": round(self.breakeven_stop_price(), 2),
            "partial_tp_price": round(self.partial_tp_price(), 2),
            "cooldown_left_sec": max(0, int(self._cooldown_until - time.time())),
            "events": self.events[-30:],
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "day_start_equity": self.day_start_equity,
            "invested_today": self.invested_today,
            "realized_pnl": self.realized_pnl,
            "orders_today": self.orders_today,
            "halted": self.halted,
            "kills": self.kills,
            "events": self.events,
            "position": asdict(self.position),
            "cooldown_until": self._cooldown_until,
        }

    def save(self, path: Optional[Path] = None) -> None:
        target = Path(path) if path else self.state_path
        if not target:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def load(self, path: Optional[Path] = None) -> bool:
        target = Path(path) if path else self.state_path
        if not target or not target.exists():
            return False
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        self.day = data.get("day", self.day)
        self.day_start_equity = float(data.get("day_start_equity", 0) or 0)
        self.invested_today = int(data.get("invested_today", 0) or 0)
        self.realized_pnl = int(data.get("realized_pnl", 0) or 0)
        self.orders_today = int(data.get("orders_today", 0) or 0)
        self.halted = bool(data.get("halted", False))
        self.kills = data.get("kills", []) or []
        self.events = data.get("events", []) or []
        pos = data.get("position") or {}
        self.position = Position(**{k: pos.get(k, v) for k, v in asdict(Position()).items()})
        self._cooldown_until = float(data.get("cooldown_until", 0) or 0)
        return True
