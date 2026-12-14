"""실행 엔진 — 시세 → 리스크 게이트 → 주문 → 기록.

같은 엔진이 세 가지 모드로 돈다.
  · paper   : 가상 시세/가상 체결 (완전 오프라인, --demo)
  · dry     : 실제 시세 + 주문 미전송(체결은 로컬 기록) — 기본값
  · live    : 실제 시세 + 실제 주문 (DRY_RUN=false + TOSS_LIVE_ORDERS=true 둘 다일 때만)

엔진은 '주문을 내도 되는가'를 스스로 판단하지 않는다. 그건 RiskManager 의 몫이고,
여기서는 그 답이 '예'일 때만 브로커를 부른다.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # 패키지 실행과 단독 실행을 모두 지원
    from .filters import FilterDecision, MarketFilter, filter_settings
    from .risk import Limits, RiskManager, now_kst
    from .strategies import Plan, Rule, build_plan, evaluate_exit, get_rule, round_tick
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import FilterDecision, MarketFilter, filter_settings
    from risk import Limits, RiskManager, now_kst
    from strategies import Plan, Rule, build_plan, evaluate_exit, get_rule, round_tick

log = logging.getLogger("dog.engine")

SESSION_OPEN = (9, 0)
SESSION_CLOSE = (15, 30)


def is_market_open(now: Optional[datetime] = None) -> bool:
    now = now or now_kst()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return SESSION_OPEN[0] * 60 + SESSION_OPEN[1] <= hm < SESSION_CLOSE[0] * 60 + SESSION_CLOSE[1]


def minutes_to_close(now: Optional[datetime] = None) -> int:
    now = now or now_kst()
    close_min = SESSION_CLOSE[0] * 60 + SESSION_CLOSE[1]
    return max(0, close_min - (now.hour * 60 + now.minute))


@dataclass
class Quote:
    price: float
    prev_close: float = 0.0
    prev_range: float = 0.0
    day_open: float = 0.0


class Broker:
    """브로커 인터페이스 — 테스트에서 가짜로 갈아 끼운다."""

    mode = "paper"

    def quote(self) -> Quote:
        raise NotImplementedError

    def daily_candles(self, count: int = 0) -> List[Dict[str, Any]]:
        """일봉(과거→최신). 진입 필터가 쓴다. 모르는 브로커는 빈 목록 → 필터 판단 보류."""
        return []

    def position(self) -> Dict[str, float]:
        return {"qty": 0, "avg_price": 0.0}

    def cash(self) -> float:
        return 0.0

    def equity(self, price: float) -> float:
        pos = self.position()
        return self.cash() + pos["qty"] * price

    def buy(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def sell(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        raise NotImplementedError


# ── 모의(가상 체결) ────────────────────────────────────
class PaperBroker(Broker):
    mode = "paper"

    def __init__(self, cash: float = 3_000_000, price: float = 72_000, symbol: str = "005930",
                 name: str = "삼성전자", fee_bps: float = 1.5, tax_bps: float = 15.0, slip_bps: float = 5.0,
                 candles: Optional[List[Dict[str, Any]]] = None):
        self._cash = cash
        self._price = price
        self._qty = 0
        self._avg = 0.0
        self.symbol = symbol
        self.name = name
        self.fee_bps = fee_bps
        self.tax_bps = tax_bps
        self.slip_bps = slip_bps
        self.fills: List[dict] = []
        self.candles = list(candles or [])   # 테스트·리허설용 일봉(없으면 필터는 판단 보류)

    def set_price(self, price: float) -> None:
        self._price = float(price)

    def quote(self) -> Quote:
        return Quote(price=self._price, prev_close=self._price, prev_range=self._price * 0.02,
                     day_open=self._price)

    def daily_candles(self, count: int = 0) -> List[Dict[str, Any]]:
        rows = self.candles
        return rows[-count:] if count and len(rows) > count else list(rows)

    def position(self) -> Dict[str, float]:
        return {"qty": self._qty, "avg_price": self._avg}

    def cash(self) -> float:
        return self._cash

    def buy(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        fill = price * (1 + self.slip_bps / 10_000)
        cost = fill * qty * (1 + self.fee_bps / 10_000)
        if cost > self._cash:
            return {"ok": False, "error": "현금 부족", "filled_price": 0.0}
        self._cash -= cost
        total = self._avg * self._qty + cost
        self._qty += qty
        self._avg = total / self._qty
        self.fills.append({"side": "BUY", "price": round(fill, 2), "qty": qty, "reason": reason})
        return {"ok": True, "sent": False, "filled_price": fill, "orderId": "PAPER"}

    def sell(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        qty = min(qty, self._qty)
        if qty <= 0:
            return {"ok": False, "error": "보유 수량 없음", "filled_price": 0.0}
        fill = price * (1 - self.slip_bps / 10_000)
        gross = fill * qty
        cost = gross * (self.fee_bps + self.tax_bps) / 10_000
        self._cash += gross - cost
        self._qty -= qty
        if self._qty == 0:
            self._avg = 0.0
        self.fills.append({"side": "SELL", "price": round(fill, 2), "qty": qty, "reason": reason})
        return {"ok": True, "sent": False, "filled_price": fill, "orderId": "PAPER"}


# ── 토스 브로커 (dry/live 공용) ────────────────────────
class TossBroker(Broker):
    """실제 토스 시세를 쓰되, 주문은 live 일 때만 전송한다.

    dry 모드에서도 체결을 로컬에 기록해 '그대로 돌렸다면 어떻게 됐을까'를 남긴다.
    """

    def __init__(self, client, symbol: str, name: str = "", paper_fill: bool = True):
        self.client = client
        self.symbol = symbol
        self.name = name or symbol
        self.paper_fill = paper_fill
        self._paper = PaperBroker(cash=0, price=0, symbol=symbol, name=name)
        self._has_local = False

    @property
    def mode(self) -> str:  # type: ignore[override]
        return "live" if self.client.live_orders else "dry"

    def quote(self) -> Quote:
        row = self.client.quote(self.symbol)
        ctx = {}
        try:
            ctx = self.client.day_context(self.symbol)
        except Exception as e:  # 캔들 실패는 치명적이지 않다
            log.debug("일봉 문맥 조회 실패: %s", e)
        price = row["price"]
        if not self._has_local:
            self._paper = PaperBroker(cash=0, price=price, symbol=self.symbol, name=self.name)
            self._has_local = True
        self._paper.set_price(price)
        return Quote(
            price=price,
            prev_close=ctx.get("prev_close", 0.0),
            prev_range=ctx.get("prev_range", 0.0),
            day_open=ctx.get("today_open", 0.0),
        )

    def daily_candles(self, count: int = 0) -> List[Dict[str, Any]]:
        """추세·거래량 필터용 일봉. 하루에 몇 번만 바뀌니 MarketFilter 가 캐시해서 쓴다."""
        return self.client.candles(self.symbol, "1d", max(2, int(count or 160)))

    def position(self) -> Dict[str, float]:
        if self.client.live_orders:
            pos = self.client.position(self.symbol)
            return {"qty": pos["qty"], "avg_price": pos["avg_price"]}
        return self._paper.position()

    def cash(self) -> float:
        if self.client.live_orders:
            try:
                return self.client.buying_power("KRW")
            except Exception:
                return 0.0
        return self._paper.cash()

    def equity(self, price: float) -> float:
        if self.client.live_orders:
            pos = self.client.position(self.symbol)
            try:
                return self.client.buying_power("KRW") + pos["qty"] * price
            except Exception:
                return pos["qty"] * price
        return self._paper.equity(price)

    def buy(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        if not self.client.live_orders:
            return self._paper.buy(price, qty, reason)
        res = self.client.order(self.symbol, "BUY", qty, price=round_tick(price * 1.002, "up"), order_type="LIMIT")
        return {"ok": bool(res.get("orderId")), "sent": res.get("sent", False),
                "orderId": res.get("orderId", ""), "filled_price": price, "raw": res}

    def sell(self, price: float, qty: int, reason: str = "") -> Dict[str, Any]:
        if not self.client.live_orders:
            return self._paper.sell(price, qty, reason)
        res = self.client.order(self.symbol, "SELL", qty, price=round_tick(price * 0.998, "down"), order_type="LIMIT")
        return {"ok": bool(res.get("orderId")), "sent": res.get("sent", False),
                "orderId": res.get("orderId", ""), "filled_price": price, "raw": res}


class DemoBroker(PaperBroker):
    """오프라인 데모 — 시간에 따라 완만히 흔들리는 가격."""

    def __init__(self, base_price: float = 26_000, **kw):
        super().__init__(price=base_price, **kw)
        self._base = float(base_price)
        self._t0 = time.time()

    def quote(self) -> Quote:
        import math

        t = time.time() - self._t0
        base = self._base
        price = base * (1 + 0.012 * math.sin(t / 45) + 0.004 * math.sin(t / 7))
        self.set_price(price)
        return Quote(price=price, prev_close=base, prev_range=base * 0.02, day_open=base)


# ── 엔진 ──────────────────────────────────────────────
class Engine:
    def __init__(
        self,
        broker: Broker,
        settings,
        risk: Optional[RiskManager] = None,
        state_dir: Optional[Path] = None,
    ):
        self.broker = broker
        self.s = settings
        self.rule: Rule = get_rule(settings.strategy)
        self.state_dir = Path(state_dir or settings.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        limits = Limits(
            max_order_krw=settings.per_order_krw,
            daily_limit_krw=settings.daily_limit_krw,
            daily_loss_limit_pct=settings.daily_loss_limit_pct,
            crash_pct=settings.crash_pct,
            crash_window_min=settings.crash_window_min,
            crash_cooldown_min=settings.crash_cooldown_min,
            trailing=settings.trailing,
            trailing_pct=settings.trailing_pct,
            breakeven=settings.breakeven,
            breakeven_trigger_pct=settings.breakeven_trigger_pct,
            breakeven_buffer_pct=settings.breakeven_buffer_pct,
        )
        self.risk = risk or RiskManager(limits, state_path=self.state_dir / "risk.json")
        self.plan: Optional[Plan] = None
        self.filled_levels: List[int] = []
        self.entry_time: Optional[datetime] = None
        self.last_quote: Optional[Quote] = None
        self.day = now_kst().strftime("%Y-%m-%d")

        # ── 진입 필터 (상승 추세 · 거래량 급증) ──────────
        fs = filter_settings(settings)
        self.filters: Optional[MarketFilter] = None
        if fs["trend_enabled"] or fs["volume_enabled"]:
            self.filters = MarketFilter(lambda count=0: self.broker.daily_candles(count), **fs)
        self.filter_decision: Optional[FilterDecision] = None
        self.filter_blocks: int = 0          # 오늘 필터로 막힌 사이클 수
        self._filter_logged: set = set()

    # ── 상태 ─────────────────────────────────────────
    @property
    def journal_path(self) -> Path:
        return self.state_dir / "journal.jsonl"

    def log_trade(self, payload: dict) -> None:
        payload = dict(payload)
        payload.setdefault("at", now_kst().strftime("%Y-%m-%d %H:%M:%S"))
        try:
            with self.journal_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def snapshot(self, price: float) -> Dict[str, Any]:
        pos = self.broker.position()
        equity = self.broker.equity(price)
        return {
            "updated_at": now_kst().strftime("%Y-%m-%d %H:%M:%S"),
            "mode": self.broker.mode,
            "live_orders": self.s.live_orders,
            "strategy": self.rule.key,
            "strategy_label": self.rule.label,
            "symbol": self.s.symbol,
            "symbol_name": self.s.symbol_name,
            "price": round(price, 2),
            "equity": round(equity, 0),
            "cash": round(self.broker.cash(), 0),
            "qty": pos["qty"],
            "avg_price": round(pos["avg_price"], 2),
            "unrealized": round((price - pos["avg_price"]) * pos["qty"], 0) if pos["qty"] else 0,
            "day_pnl_pct": round(self.risk.day_pnl_pct(equity), 2),
            "plan": self.plan.as_dict() if self.plan else None,
            "filled_levels": self.filled_levels,
            "filters": self.filter_decision.as_dict() if self.filter_decision else self.filter_state(),
            "filter_blocks": self.filter_blocks,
            "risk": self.risk.status(),
            "api": {"min_interval": self.s.min_request_interval},
        }

    def filter_state(self) -> Dict[str, Any]:
        """필터 설정만 담은 상태 — 아직 판단 전이어도 화면에 무엇이 켜졌는지 보여 준다."""
        f = self.filters
        if f is None:
            return {"ok": True, "label": "필터 꺼짐", "code": "off",
                    "reason": "상승 추세·거래량 필터 모두 꺼짐"}
        return {
            "ok": True,
            "label": "대기",
            "code": "idle",
            "reason": "아직 진입 시점이 없어 판단 전입니다.",
            "trend_enabled": f.trend_enabled,
            "volume_enabled": f.volume_enabled,
            "volume_surge_ratio": f.volume_surge_ratio,
            "ma_short": f.ma_short,
            "ma_mid": f.ma_mid,
            "ma_long": f.ma_long,
        }

    def write_status(self, price: float) -> Dict[str, Any]:
        snap = self.snapshot(price)
        try:
            (self.state_dir / "status.json").write_text(
                json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        return snap

    # ── 하루 준비 ────────────────────────────────────
    def prepare_day(self, quote: Quote) -> None:
        base = float(self.s.base_price or quote.day_open or quote.price)
        if self.rule.key == "breakout" and quote.prev_range <= 0:
            quote.prev_range = base * 0.02
        self.plan = build_plan(
            base_price=base,
            rule=self.rule,
            per_buy_krw=self.s.per_buy_krw,
            day_open=quote.day_open or base,
            prev_range=quote.prev_range,
            daily_limit_krw=self.s.daily_limit_krw,
        )
        self.filled_levels = []
        self.day = now_kst().strftime("%Y-%m-%d")
        self.filter_blocks = 0
        self._filter_logged.clear()

    # ── 한 사이클 ────────────────────────────────────
    def cycle(self, force: bool = False) -> Dict[str, Any]:
        now = now_kst()
        q = self.broker.quote()
        self.last_quote = q
        price = q.price
        if price <= 0:
            return {"skipped": "시세 없음"}

        equity = self.broker.equity(price)
        self.risk.roll_day(equity)
        if self.plan is None or self.day != now.strftime("%Y-%m-%d"):
            self.prepare_day(q)

        # 시장 시간
        if self.s.market_hours_only and not force and not is_market_open(now):
            self.write_status(price)
            return {"skipped": "장 마감", "price": price}

        # 리스크 관찰 — 급락/트레일링/본전
        events = self.risk.observe(price)
        pos = self.broker.position()
        actions: List[Dict[str, Any]] = []

        # 킬스위치(일일 손실)
        if self.risk.check_daily_loss(self.broker.equity(price)):
            self.log_trade({"side": "KILL", "price": price, "qty": 0, "reason": "일일 손실 한도 도달"})
            if pos["qty"] > 0:
                res = self.broker.sell(price, int(pos["qty"]), "KILL")
                if res.get("ok"):
                    self.risk.note_sell(res["filled_price"], int(pos["qty"]), "KILL")
                    actions.append({"action": "SELL", "reason": "킬스위치 청산", "price": res["filled_price"]})
                    self.log_trade({"side": "SELL", "price": res["filled_price"], "qty": pos["qty"],
                                    "reason": "킬스위치 청산"})

        # 청산 판단
        if pos["qty"] > 0 and not self.risk.halted:
            held = 0.0
            if self.entry_time:
                held = (now_kst() - self.entry_time).total_seconds() / 60
            reason = None
            if "TRAIL" in events:
                # 보호선은 '트리거'일 뿐, 체결은 지금 시장가로 한다
                reason = ("TRAIL", price, "트레일링 스탑")
            elif "BREAKEVEN" in events:
                reason = ("BREAKEVEN", price, "본전 보호")
            else:
                ex = evaluate_exit(self.rule, pos["avg_price"], price, held, self.s.stop_loss_pct)
                if ex.action:
                    reason = (ex.action, ex.price or price, ex.reason)
            if reason is None and self.s.close_before_minutes and is_market_open(now) and \
                    minutes_to_close(now) <= self.s.close_before_minutes:
                reason = ("CLOSE", price, "장 마감 전 정리")
            if reason:
                code, px, label = reason
                res = self.broker.sell(px, int(pos["qty"]), code)
                if res.get("ok"):
                    pnl = self.risk.note_sell(res["filled_price"], int(pos["qty"]), code)
                    self.entry_time = None
                    actions.append({"action": "SELL", "reason": label, "price": res["filled_price"], "pnl": pnl})
                    self.log_trade({"side": "SELL", "price": res["filled_price"], "qty": pos["qty"],
                                    "reason": label, "pnl": pnl})
                pos = self.broker.position()

        # 진입 판단
        if not self.risk.halted and self.plan:
            for level in self.plan.levels:
                if level.skipped or level.n in self.filled_levels:
                    continue
                if price > level.price:
                    continue
                # 사다리에 닿았다 — 사기 전에 '추세·거래량'을 한 번만 확인한다
                gate = self._entry_gate(price, now)
                if gate is not None and gate.blocked:
                    self.filter_blocks += 1
                    actions.append({"action": "FILTER", "level": level.n, "reason": gate.reason,
                                    "code": gate.code, "detail": gate.as_dict()})
                    key = (self.day, gate.code)
                    if key not in self._filter_logged:
                        self._filter_logged.add(key)
                        self.log_trade({"side": "FILTER", "price": price, "qty": 0,
                                        "reason": f"진입 차단 — {gate.reason}", "code": gate.code})
                    break
                # 사다리는 위에서 아래로 — 이미 지나간 칸은 건너뛰지 않고 한 칸씩만
                ok, why = self.risk.check_order("BUY", level.price, level.qty, current_price=price, level=level.n)
                if not ok:
                    actions.append({"action": "BLOCK", "level": level.n, "reason": why})
                    if "급락" in why or "킬" in why:
                        break
                    continue
                res = self.broker.buy(level.price, level.qty, f"L{level.n}")
                if res.get("ok"):
                    self.risk.note_order("BUY", res["filled_price"], level.qty, level.n)
                    self.filled_levels.append(level.n)
                    if self.entry_time is None:
                        self.entry_time = now_kst()
                    actions.append({"action": "BUY", "level": level.n, "price": res["filled_price"], "qty": level.qty})
                    self.log_trade({"side": "BUY", "price": res["filled_price"], "qty": level.qty,
                                    "level": level.n, "reason": f"{level.n}차 분할매수"})
                else:
                    actions.append({"action": "ERROR", "level": level.n, "reason": res.get("error", "")})
                break   # 한 사이클에는 한 칸만

        snap = self.write_status(price)
        self.risk.save()
        snap["actions"] = actions
        snap["events"] = events
        return snap

    # ── 진입 필터 ────────────────────────────────────
    def _entry_gate(self, price: float, now: Optional[datetime] = None) -> Optional[FilterDecision]:
        """신규 진입 가부. 필터가 없으면 None(그냥 통과)."""
        if self.filters is None:
            return None
        try:
            decision = self.filters.evaluate(price, now=now)
        except Exception as e:  # noqa: BLE001 - 필터 오류로 매매를 세우지 않는다
            log.warning("진입 필터 오류 — 통과로 처리: %s", e)
            return None
        self.filter_decision = decision
        return decision


def build_engine(settings, demo: bool = False) -> Engine:
    """설정에 맞는 엔진을 만든다 (demo → 가상, 그 외 → 토스 시세)."""
    if demo or not settings.has_credentials:
        broker: Broker = DemoBroker(cash=max(settings.daily_limit_krw, 1_000_000),
                                    base_price=float(settings.base_price or 26_000),
                                    symbol=settings.symbol, name=settings.symbol_name)
    else:
        try:
            from .toss_client import TossClient
        except ImportError:  # pragma: no cover
            from toss_client import TossClient

        client = TossClient(
            client_id=settings.client_id,
            client_secret=settings.client_secret,
            account_seq=settings.account_seq,
            base_url=settings.base_url,
            live_orders=settings.live_orders,
            min_interval=settings.min_request_interval,
            token_cache=settings.state_path("toss_token.json"),
        )
        broker = TossBroker(client, settings.symbol, settings.symbol_name)
    return Engine(broker, settings, state_dir=Path(settings.state_dir))
