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
    from .filters import (
        FilterDecision,
        MarketFilter,
        evaluate_entry_window,
        evaluate_open_gap,
        filter_settings,
    )
    from .guards import GuardDecision, build_guards
    from .notifier import sell_kind_label, won as won_text
    from .premarket import PREMARKET_NOTE, in_premarket_window, premarket_window
    from .risk import Limits, RiskManager, now_kst
    from .strategies import Plan, Rule, build_plan, evaluate_exit, get_rule, round_tick
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import (
        FilterDecision,
        MarketFilter,
        evaluate_entry_window,
        evaluate_open_gap,
        filter_settings,
    )
    from guards import GuardDecision, build_guards
    from notifier import sell_kind_label, won as won_text
    from premarket import PREMARKET_NOTE, in_premarket_window, premarket_window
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

    def set_symbol(self, symbol: str, name: str = "") -> None:
        """종목을 바꾼다 — 스캐너가 1등 종목으로 갈아탈 때 쓴다.

        보유 수량·평단은 그대로 둔다(엔진은 보유가 있을 때 스캔하지 않는다).
        """
        self.symbol = str(symbol or self.symbol)
        if name:
            self.name = name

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

    def set_symbol(self, symbol: str, name: str = "") -> None:
        """종목 교체 — 스캐너가 고른 종목으로 간다. 모의 체결 장부는 그대로 유지한다."""
        self.symbol = str(symbol or self.symbol)
        if name:
            self.name = name
        self._paper.symbol = self.symbol
        self._paper.name = self.name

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

    def set_symbol(self, symbol: str, name: str = "") -> None:
        """스캐너가 고른 종목으로 교체 — 데모 경로의 기준가도 그 종목 가격으로 옮긴다."""
        super().set_symbol(symbol, name)
        self._base = float(self._price or self._base)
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
        scanner=None,
        guards=None,
        notifier=None,
        premarket=None,
    ):
        self.broker = broker
        self.s = settings
        self.notifier = notifier           # 텔레그램 알림(선택) — 실패해도 매매를 막지 않는다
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
            partial_tp=settings.partial_tp,
            partial_tp_pct=settings.partial_tp_pct,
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

        # ── 집중 매수 시간대 (신규 진입 전용) ──────────────
        # 시간대 밖이면 신규 매수만 보류한다. 청산(손절·본전·분할 익절·트레일링·장 마감)은
        # 이 게이트보다 먼저 처리되므로 장중 내내 그대로 돈다.
        self.buy_window_enabled = bool(getattr(settings, "buy_window_enabled", True))
        self.buy_window_start = str(getattr(settings, "buy_window_start", "09:05") or "09:05")
        self.buy_window_end = str(getattr(settings, "buy_window_end", "10:30") or "10:30")

        # ── 시초가 갭상승(+5% 이상) 추격 방지 ──────────────
        self.open_gap_enabled = bool(getattr(settings, "open_gap_enabled", True))
        try:
            self.max_open_gap_pct = float(getattr(settings, "max_open_gap_pct", 5.0))
        except (TypeError, ValueError):
            self.max_open_gap_pct = 5.0
        self.gap_decision: Optional[FilterDecision] = None

        # ── 장전 후보 미리 뽑기 (08:30~09:00 KST · 주문 없음) ──
        self.premarket = premarket
        self.premarket_data: Optional[Dict[str, Any]] = None
        self._premarket_notified_day: Optional[str] = None

        # ── 다종목 스캐너 (관심종목 → 팩터 1등 종목) ──────
        self.scanner = scanner
        self.last_scan = None                # 마지막 ScanResult
        self.scan_error: str = ""
        self.scan_skipped: str = ""
        self.scanned_symbol: Optional[str] = None   # 스캐너가 고른 종목이면 BASE_PRICE 를 쓰지 않는다
        self._scan_at: float = 0.0           # 마지막 스캔 시각(monotonic)

        # ── 안전장치 (① 수급 · ② DART 공시 · ③ 경제캘린더) ──
        self.guards = guards
        self.guard_decision: Optional[GuardDecision] = None
        self.guard_blocks: int = 0           # 오늘 안전장치로 막힌 사이클 수
        self._guard_logged: set = set()
        self.size_factor: float = 1.0        # 오늘 1회 매수 비중 배수(경제캘린더)
        if self.guards is None:
            try:
                self.guards = build_guards(settings, demo=str(getattr(broker, "mode", "") or "") == "paper")
            except Exception as e:  # noqa: BLE001 - 안전장치 없이도 엔진은 돈다
                log.warning("안전장치 초기화 실패 — 필터만으로 돌립니다: %s", e)
                self.guards = None

    # ── 스캐너 ──────────────────────────────────────
    @property
    def scan_interval(self) -> float:
        return float(getattr(self.s, "scan_interval_seconds", 120.0) or 0.0)

    def _maybe_scan(self, now: Optional[datetime] = None, force: bool = False):
        """보유가 없을 때만 관심종목을 훑는다. 보유 중이면 그 종목 관리가 우선이다.

        순서: 주기 확인 → 보유 확인 → 스캔. 주기를 먼저 보는 이유는 20초마다 도는 사이클마다
        보유 조회(실거래에서는 API 호출)를 하지 않기 위해서다.
        """
        if self.scanner is None:
            return None
        if not force and self._scan_at and (time.monotonic() - self._scan_at) < self.scan_interval:
            return self.last_scan
        try:
            held = int(self.broker.position().get("qty") or 0)
        except Exception as e:  # noqa: BLE001 - 보유 조회 실패로 매매를 세우지 않는다
            log.debug("보유 조회 실패 — 스캔 보류: %s", e)
            held = 0
        if held > 0:
            self.scan_skipped = f"보유 {held}주 — 스캔 보류(그 종목 관리)"
            self._scan_at = time.monotonic()   # 보유 중에도 주기마다만 확인한다
            return self.last_scan
        self.scan_skipped = ""
        try:
            res = self.scanner.scan(self.s.per_order_krw, now=now, force=force)
        except Exception as e:  # noqa: BLE001 - 스캔 실패해도 기존 종목으로 계속 돈다
            log.warning("다종목 스캔 실패 — 기존 종목으로 계속: %s", e)
            self.scan_error = str(e)
            return self.last_scan
        self._scan_at = time.monotonic()
        self.scan_error = ""
        self.last_scan = res
        if res.winner is not None:
            self._use_symbol(res.winner)
        return res

    def _use_symbol(self, cand) -> bool:
        """스캐너 1등 종목으로 갈아탄다(같은 종목이면 계획을 건드리지 않는다)."""
        current = str(getattr(self.broker, "symbol", "") or "")
        if cand.symbol == current:
            self.s.symbol, self.s.symbol_name = cand.symbol, cand.name or self.s.symbol_name
            return False
        setter = getattr(self.broker, "set_symbol", None)
        if setter is None:
            log.debug("브로커가 종목 교체를 지원하지 않아 스캔 결과를 반영하지 못했습니다")
            return False
        # 모의(데모) 브로커는 시세가 없으니 스캔이 본 가격을 그대로 옮겨 준다. 순서 중요: 가격 먼저.
        if cand.price > 0 and getattr(self.broker, "mode", "") == "paper":
            set_price = getattr(self.broker, "set_price", None)
            if set_price is not None:
                set_price(cand.price)
        setter(cand.symbol, cand.name)
        self.s.symbol = cand.symbol
        self.s.symbol_name = cand.name or cand.symbol
        self.scanned_symbol = cand.symbol
        self.plan = None                     # 새 종목의 사다리를 다시 만든다
        self.filled_levels = []
        self.entry_time = None
        self.filter_decision = None
        if self.filters is not None:
            self.filters.reset()             # 캐시된 일봉은 이전 종목 것이다
        score = f"{cand.factor_score:.0f}점" if cand.factor_score is not None else "—"
        extras = []
        if getattr(cand, "bonus", 0):
            extras.append(f"수급 +{cand.bonus:.1f}")
        if getattr(cand, "volume_bonus", 0):
            extras.append(f"거래량 3배↑ 양봉 +{cand.volume_bonus:.0f}점")
        extra_txt = (" · " + " · ".join(extras)) if extras else ""
        self.log_trade({"side": "SCAN", "price": round(cand.price, 2), "qty": 0,
                        "reason": f"다종목 스캔 1등 — {cand.label} 팩터 {score}{extra_txt}"})
        return True

    def scan_state(self) -> Dict[str, Any]:
        """status.json 에 실을 스캐너 상태 — 순위표 상위 몇 개까지."""
        if self.scanner is None:
            return {"enabled": False}
        res = self.last_scan
        data: Dict[str, Any] = {
            "enabled": True,
            "count": len(getattr(self.scanner, "watchlist", []) or []),
            "interval_seconds": self.scan_interval,
            "skipped": self.scan_skipped,
            "error": self.scan_error,
        }
        if res is not None:
            data.update(res.as_dict(top=5))
            if res.winner is not None:
                data["symbol"] = res.winner.symbol
                data["name"] = res.winner.name
        return data

    # ── 안전장치 (① 수급 · ② 공시 · ③ 경제캘린더) ─────
    def guard_state(self) -> Dict[str, Any]:
        """status.json 에 실을 안전장치 상태 — 오늘 경고·비중 축소·차단 사유까지."""
        if self.guards is None:
            return {"enabled": False}
        try:
            data: Dict[str, Any] = {"enabled": True, **(self.guards.as_dict() or {})}
        except Exception as e:  # noqa: BLE001 - 상태 출력 때문에 매매를 세우지 않는다
            return {"enabled": True, "error": str(e)}
        data["blocks"] = self.guard_blocks
        data["size_factor"] = round(float(self.size_factor or 1.0), 2)
        if self.guard_decision is not None:
            data["last"] = self.guard_decision.as_dict()
        return data

    def _guard_gate(self, price: float, now: Optional[datetime] = None) -> Optional[GuardDecision]:
        """진입 순간의 안전장치 판정 — 공시·거래정지·공매도 차단과 오늘의 비중 배수."""
        if self.guards is None:
            return None
        try:
            day = now.date() if isinstance(now, datetime) else None
            decision = self.guards.check_entry(
                self.s.symbol, self.s.symbol_name, now=day
            )
        except Exception as e:  # noqa: BLE001 - 안전장치 오류로 매매를 세우지 않는다
            log.warning("안전장치 판정 오류 — 통과로 처리: %s", e)
            return None
        self.guard_decision = decision
        self.size_factor = float(decision.size_factor or 1.0)
        return decision

    # ── 시초가 갭상승(+5% 이상) 추격 방지 ──────────────
    def _gap_gate(self, price: float, quote: Optional[Quote] = None) -> FilterDecision:
        """진입 순간의 갭상승 판정 — 시가·현재가가 전일 종가 대비 +5% 이상이면 gap_fail."""
        q = quote if quote is not None else self.last_quote
        prev_close = float(getattr(q, "prev_close", 0.0) or 0.0) if q is not None else 0.0
        day_open = float(getattr(q, "day_open", 0.0) or 0.0) if q is not None else 0.0
        decision = evaluate_open_gap(price, prev_close, day_open,
                                     enabled=self.open_gap_enabled,
                                     max_gap_pct=self.max_open_gap_pct)
        self.gap_decision = decision
        return decision

    def open_gap_state(self) -> Dict[str, Any]:
        """status.json 에 실을 시초가 갭상승 필터 상태 — 지금 종목의 갭까지."""
        q = self.last_quote
        prev_close = float(getattr(q, "prev_close", 0.0) or 0.0) if q is not None else 0.0
        day_open = float(getattr(q, "day_open", 0.0) or 0.0) if q is not None else 0.0
        price = float(getattr(q, "price", 0.0) or 0.0) if q is not None else 0.0
        d = evaluate_open_gap(price, prev_close, day_open, enabled=self.open_gap_enabled,
                              max_gap_pct=self.max_open_gap_pct)
        return {
            "enabled": bool(self.open_gap_enabled and self.max_open_gap_pct > 0),
            "max_pct": float(self.max_open_gap_pct),
            "ok": bool(d.ok),
            "code": d.code,
            "label": d.label(),
            "reason": d.reason,
            "gap_pct": d.gap_pct,
            "open_gap_pct": d.open_gap_pct,
            "price_gap_pct": d.price_gap_pct,
            "prev_close": prev_close or None,
            "day_open": day_open or None,
            "scope": "장 시작 후 신규 진입만 차단(SKIP gap_fail) · 보유 청산은 그대로",
        }

    # ── 장전 후보 미리 뽑기 (08:30~09:00 KST · 주문 없음) ──
    def _maybe_premarket(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """장전 창이면 관심종목의 전일 종가 기준 후보를 준비한다 — 주문은 내지 않는다."""
        if self.premarket is None:
            return self.premarket_data
        now = now or now_kst()
        try:
            res = self.premarket.maybe_run(now)
        except Exception as e:  # noqa: BLE001 - 브리핑 오류로 매매를 세우지 않는다
            log.warning("장전 후보 브리핑 실패(무시): %s", e)
            return self.premarket_data
        if res is not None:
            self.premarket_data = res
            day = res.get("date") or now.strftime("%Y-%m-%d")
            if self._premarket_notified_day != day:
                self._premarket_notified_day = day
                self._notify("notify_premarket", day=day, rows=res.get("top") or [],
                             passed=int(res.get("passed") or 0), count=int(res.get("count") or 0))
        return self.premarket_data

    def premarket_state(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """status.json 에 실을 장전 후보 상태 — 최근 브리핑 상위 10개까지."""
        now = now or now_kst()
        if self.premarket is None:
            return {"enabled": False}
        start = str(getattr(self.premarket, "start", "08:30") or "08:30")
        end = str(getattr(self.premarket, "end", "09:00") or "09:00")
        data: Dict[str, Any] = {
            "enabled": True,
            "window": premarket_window(now, start, end),
            "top_n": int(getattr(self.premarket, "top_n", 10) or 10),
            "interval_seconds": float(getattr(self.premarket, "interval_seconds", 300.0) or 0.0),
            "watch_count": len(getattr(self.premarket, "watchlist", []) or []),
            "order_none": True,
            "scope": "장전 후보만 준비 · 08:30~09:00 에는 주문하지 않음(신규 매수는 09:05~11:30)",
            "note": PREMARKET_NOTE,
        }
        res = self.premarket_data
        if res:
            for k in ("at", "date", "count", "evaluated", "passed", "top_n", "top", "elapsed"):
                if k in res:
                    data[k] = res[k]
            data["top_n"] = len(res.get("top") or [])
            data["at"] = res.get("at")
            data["date"] = res.get("date")
            data["count"] = res.get("count")
            data["evaluated"] = res.get("evaluated")
            data["passed"] = res.get("passed")
            data["top"] = res.get("top") or []
        else:
            data.update({"at": None, "date": None, "count": data["watch_count"], "evaluated": 0,
                         "passed": 0, "top": []})
        return data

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

    def snapshot(self, price: float, now: Optional[datetime] = None) -> Dict[str, Any]:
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
            "entry_window": self.window_state(now),
            "open_gap": self.open_gap_state(),
            "premarket": self.premarket_state(now),
            "guards": self.guard_state(),
            "size_factor": round(float(self.size_factor or 1.0), 2),
            "scanner": self.scan_state(),
            "notify": self.notify_state(),
            "risk": self.risk.status(),
            "api": {"min_interval": self.s.min_request_interval},
        }

    def notify_state(self) -> Dict[str, Any]:
        """status.json 에 실을 알림 상태 — 토큰·Chat ID 값 자체는 싣지 않는다."""
        n = getattr(self, "notifier", None)
        return {
            "telegram": {
                "enabled": bool(getattr(self.s, "telegram_enabled", True)),
                "configured": bool(getattr(n, "configured", False)),
                "active": bool(getattr(n, "active", False)),
            }
        }

    # ── 텔레그램 알림 (실패해도 매매를 막지 않는다) ──────
    def _display_name(self) -> str:
        return str(self.s.symbol_name or getattr(self.broker, "name", "") or self.s.symbol or "")

    def _display_symbol(self) -> str:
        return str(self.s.symbol or getattr(self.broker, "symbol", "") or "")

    def _notify(self, method: str, **kw: Any) -> None:
        """알림 1통 — 알림 쪽 오류가 나도 예외를 밖으로 내보내지 않는다."""
        n = getattr(self, "notifier", None)
        if n is None:
            return
        try:
            getattr(n, method)(**kw)
        except Exception as e:  # noqa: BLE001 — 알림 오류로 매매를 세우지 않는다
            log.warning("텔레그램 알림 오류(무시): %s", e)

    def _notify_error(self, title: str, detail: str = "") -> None:
        self._notify("notify_error", title=title, detail=detail)

    def _notify_sell(self, *, code: str, label: str, qty: int, price: float, pnl: int, avg_price: float) -> None:
        """매도 체결 알림 — 구분 · 종목 · 수량 · 매도가 · 실현손익(원·%)."""
        pct = ((float(price) / avg_price - 1) * 100) if avg_price > 0 else None
        partial_pct = float(getattr(self.s, "partial_tp_pct", 3.0) or 3.0)
        self._notify(
            "notify_sell",
            kind=sell_kind_label(code, label, partial_pct=partial_pct),
            name=self._display_name(),
            symbol=self._display_symbol(),
            qty=int(qty),
            price=price,
            pnl=pnl,
            pnl_pct=pct,
            remaining=int(getattr(self.risk.position, "qty", 0) or 0),
        )

    def _score_text(self) -> str:
        """매수 체결 알림에 붙일 스캐너 점수·사유 — 스캐너가 고른 종목일 때만."""
        res = self.last_scan
        cand = getattr(res, "winner", None) if res is not None else None
        if cand is None or str(getattr(cand, "symbol", "")) != self._display_symbol():
            return ""
        parts: List[str] = []
        fs = getattr(cand, "factor_score", None)
        if fs is not None:
            parts.append(f"팩터 {float(fs):.0f}점")
        if getattr(cand, "bonus", 0):
            parts.append(f"수급 +{float(cand.bonus):.1f}")
        if getattr(cand, "volume_bonus", 0):
            parts.append(f"거래량 3배↑ 양봉 +{float(cand.volume_bonus):.0f}")
        total = getattr(cand, "total_score", None)
        text = " + ".join(parts)
        if parts and total is not None:
            text += f" = {float(total):.1f}점"
        elif not text and total is not None:
            text = f"{float(total):.1f}점"
        reason = str(getattr(cand, "reason", "") or "").strip()
        if reason:
            if len(reason) > 160:
                reason = reason[:159] + "…"
            text = (text + " · " if text else "") + reason
        return text

    def window_state(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """status.json 에 실을 집중 매수 시간대 상태 — 지금 신규 매수가 되는 시간인지까지."""
        now = now or now_kst()
        d = evaluate_entry_window(now, enabled=self.buy_window_enabled,
                                  start=self.buy_window_start, end=self.buy_window_end)
        return {
            "enabled": bool(d.window_enabled),
            "start": d.window_start,
            "end": d.window_end,
            "now": f"{now.hour:02d}:{now.minute:02d}",
            "active": bool(d.ok),
            "ok": d.ok,
            "code": d.code,
            "label": d.label(),
            "reason": d.reason,
            "scope": "신규 매수(진입)만 제한 · 보유 청산은 장중 내내",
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

    def write_status(self, price: float, now: Optional[datetime] = None) -> Dict[str, Any]:
        snap = self.snapshot(price, now=now)
        try:
            (self.state_dir / "status.json").write_text(
                json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        return snap

    # ── 하루 준비 ────────────────────────────────────
    def prepare_day(self, quote: Quote, now: Optional[datetime] = None) -> None:
        # 스캐너가 고른 종목이면 BASE_PRICE(다른 종목용 값)를 쓰지 않고 그 종목의 당일 시가를 기준으로 삼는다
        base_from_settings = None if self.scanned_symbol else self.s.base_price
        base = float(base_from_settings or quote.day_open or quote.price)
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
        self.day = (now or now_kst()).strftime("%Y-%m-%d")
        self.filter_blocks = 0
        self.guard_blocks = 0
        self._filter_logged.clear()
        self._guard_logged.clear()

    # ── 한 사이클 ────────────────────────────────────
    def cycle(self, force: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
        """한 사이클 — force=True 는 장 시간·집중 매수 시간대를 건너뛴다(데모·테스트)."""
        now = now or now_kst()
        # 장전 후보 미리 뽑기 — 08:30~09:00 이면 전일 종가로 관심 후보만 준비한다(주문 없음).
        if self.premarket is not None and in_premarket_window(
                now, getattr(self.premarket, "start", "08:30"), getattr(self.premarket, "end", "09:00")):
            self._maybe_premarket(now)
        # 다종목 스캔 — 보유가 없고 장중일 때만. 1등 종목이 지금 종목과 다르면 갈아탄다.
        # (장이 닫혀 있으면 50종목 × 시세·일봉을 받을 이유가 없다 — 호출만 낭비된다)
        if self.scanner is not None and not self.risk.halted and \
                (force or not self.s.market_hours_only or is_market_open(now)):
            self._maybe_scan(now, force=force)
        q = self.broker.quote()
        self.last_quote = q
        price = q.price
        if price <= 0:
            return {"skipped": "시세 없음"}

        equity = self.broker.equity(price)
        self.risk.roll_day(equity, day=now.strftime("%Y-%m-%d"))
        if self.plan is None or self.day != now.strftime("%Y-%m-%d"):
            self.prepare_day(q, now)

        # 시장 시간
        if self.s.market_hours_only and not force and not is_market_open(now):
            skipped = "장 마감"
            premarket_now = None
            if self.premarket is not None and in_premarket_window(
                    now, getattr(self.premarket, "start", "08:30"), getattr(self.premarket, "end", "09:00")):
                skipped = "장전 — 후보만 준비(주문 없음)"
                premarket_now = self.premarket_state(now)
            self.write_status(price, now)
            out = {"skipped": skipped, "price": price}
            if premarket_now is not None:
                out["premarket"] = premarket_now
            return out

        # 리스크 관찰 — 급락/트레일링/본전
        events = self.risk.observe(price)
        pos = self.broker.position()
        actions: List[Dict[str, Any]] = []

        # 킬스위치(일일 손실)
        if self.risk.check_daily_loss(self.broker.equity(price)):
            self.log_trade({"side": "KILL", "price": price, "qty": 0, "reason": "일일 손실 한도 도달"})
            self._notify_error(
                "킬스위치 작동 — 일일 손실 한도 도달",
                f"신규 매수 정지 · 오늘 손익 {self.risk.day_pnl_pct(self.broker.equity(price)):+.2f}%"
                + (f" · 보유 {int(pos['qty'])}주 청산" if pos["qty"] > 0 else ""),
            )
            if pos["qty"] > 0:
                kill_qty = int(pos["qty"])
                kill_avg = float(pos.get("avg_price") or 0.0)
                res = self.broker.sell(price, kill_qty, "KILL")
                if res.get("ok"):
                    pnl = self.risk.note_sell(res["filled_price"], kill_qty, "KILL")
                    actions.append({"action": "SELL", "reason": "킬스위치 청산", "code": "KILL",
                                    "price": res["filled_price"], "qty": kill_qty, "pnl": pnl})
                    self.log_trade({"side": "SELL", "price": res["filled_price"], "qty": kill_qty,
                                    "reason": "킬스위치 청산", "code": "KILL", "pnl": pnl})
                    self._notify_sell(code="KILL", label="킬스위치 청산", qty=kill_qty,
                                      price=res["filled_price"], pnl=pnl, avg_price=kill_avg)
                else:
                    actions.append({"action": "ERROR", "code": "KILL", "reason": res.get("error", "")})
                    self._notify_error(
                        "매도 주문 실패 — 킬스위치 청산",
                        f"{self._display_name()}({self._display_symbol()}) {kill_qty}주 · {res.get('error', '')}",
                    )

        # 청산 판단 — 집중 매수 시간대와 무관하게 장중 내내 돈다
        if pos["qty"] > 0 and not self.risk.halted:
            held = 0.0
            if self.entry_time:
                held = (now - self.entry_time).total_seconds() / 60
            reason = None
            partial_attempted = False
            if "TRAIL" in events:
                # 보호선은 '트리거'일 뿐, 체결은 지금 시장가로 한다
                reason = ("TRAIL", price, "트레일링 스탑")
            elif "BREAKEVEN" in events:
                reason = ("BREAKEVEN", price, "본전 보호")
            elif "PARTIAL_TP" in events and pos["qty"] >= 2:
                # 단타용 1차 분할 매도 — 평단 +3% 에 닿으면 보유의 절반만 먼저 익절한다.
                # 남은 수량은 이 사이클에서 팔지 않고, 다음 사이클부터 본전 보호·트레일링 스탑이 따라간다.
                partial_attempted = True
                self._take_partial_profit(price, int(pos["qty"]), actions)
                pos = self.broker.position()
            if not partial_attempted:
                if reason is None:
                    ex = evaluate_exit(self.rule, pos["avg_price"], price, held, self.s.stop_loss_pct)
                    # 1차 분할 익절을 마친 포지션의 남은 수량은 전량 TP 로 팔지 않는다 —
                    # 보호선(트레일링·본전)이 고점을 따라가며 청산한다. 손절·시간·마감은 그대로다.
                    if ex.action and not (ex.action == "TP" and self._partial_taken()):
                        reason = (ex.action, ex.price or price, ex.reason)
                if reason is None and self.s.close_before_minutes and is_market_open(now) and \
                        minutes_to_close(now) <= self.s.close_before_minutes:
                    reason = ("CLOSE", price, "장 마감 전 정리")
                if reason:
                    code, px, label = reason
                    sell_qty = int(pos["qty"])
                    sell_avg = float(pos.get("avg_price") or 0.0)
                    res = self.broker.sell(px, sell_qty, code)
                    if res.get("ok"):
                        pnl = self.risk.note_sell(res["filled_price"], sell_qty, code)
                        self.entry_time = None
                        actions.append({"action": "SELL", "reason": label, "code": code,
                                        "price": res["filled_price"], "qty": sell_qty, "pnl": pnl})
                        self.log_trade({"side": "SELL", "price": res["filled_price"], "qty": sell_qty,
                                        "reason": label, "code": code, "pnl": pnl})
                        self._notify_sell(code=code, label=label, qty=sell_qty,
                                          price=res["filled_price"], pnl=pnl, avg_price=sell_avg)
                    else:
                        actions.append({"action": "ERROR", "code": code, "reason": res.get("error", "")})
                        self._notify_error(
                            "매도 주문 실패",
                            f"{label} · {self._display_name()}({self._display_symbol()}) "
                            f"{sell_qty}주 · {res.get('error', '')}",
                        )
                    pos = self.broker.position()

        # 진입 판단 — 집중 매수 시간대(기본 09:05~10:30) 밖이면 '신규 매수'만 보류한다.
        # (force=True 인 데모·테스트에서는 건너뛴다)
        window_block: Optional[FilterDecision] = None
        if not self.risk.halted and self.plan and not force:
            wd = evaluate_entry_window(now, enabled=self.buy_window_enabled,
                                       start=self.buy_window_start, end=self.buy_window_end)
            if wd.blocked:
                window_block = wd
        if not self.risk.halted and self.plan:
            if window_block is not None:
                self.filter_blocks += 1
                self.filter_decision = window_block
                actions.append({"action": "FILTER", "code": window_block.code, "reason": window_block.reason,
                                "detail": window_block.as_dict()})
                key = (self.day, window_block.code)
                if key not in self._filter_logged:
                    self._filter_logged.add(key)
                    self.log_trade({"side": "FILTER", "price": price, "qty": 0,
                                    "reason": f"진입 차단 — {window_block.reason}", "code": window_block.code})
            else:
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
                    # ①-2 시초가 갭상승(+5% 이상) 추격 방지 — 시가·현재가가 전일 종가 대비 +5% 이상이면 SKIP
                    gap = self._gap_gate(price, q)
                    if gap.blocked:
                        self.filter_blocks += 1
                        self.filter_decision = gap
                        actions.append({"action": "FILTER", "level": level.n, "reason": gap.reason,
                                        "code": gap.code, "detail": gap.as_dict()})
                        key = (self.day, gap.code)
                        if key not in self._filter_logged:
                            self._filter_logged.add(key)
                            self.log_trade({"side": "FILTER", "price": price, "qty": 0,
                                            "reason": f"진입 차단 — {gap.reason}", "code": gap.code})
                        break
                    # ② 안전장치 — 공시·거래정지·공매도면 사지 않고, 오늘 변동성 주의면 비중을 줄인다
                    guard = self._guard_gate(price, now)
                    if guard is not None and guard.blocked:
                        self.guard_blocks += 1
                        actions.append({"action": "GUARD", "level": level.n, "code": guard.code,
                                        "reason": guard.reason, "detail": guard.as_dict()})
                        key = (self.day, guard.code)
                        if key not in self._guard_logged:
                            self._guard_logged.add(key)
                            self.log_trade({"side": "GUARD", "price": price, "qty": 0,
                                            "reason": f"안전장치 차단 — {guard.reason}", "code": guard.code})
                        break
                    # 사다리는 위에서 아래로 — 이미 지나간 칸은 건너뛰지 않고 한 칸씩만
                    ok, why = self.risk.check_order("BUY", level.price, level.qty, current_price=price, level=level.n)
                    if not ok:
                        actions.append({"action": "BLOCK", "level": level.n, "reason": why})
                        if "급락" in why or "킬" in why:
                            break
                        continue
                    qty = int(level.qty)
                    factor = float(getattr(guard, "size_factor", 1.0) or 1.0) if guard is not None else 1.0
                    if factor < 1.0 and qty > 1:
                        qty = max(1, int(round(qty * factor)))
                    note = "" if qty == int(level.qty) else f" · 변동성 주의로 {factor * 100:.0f}% 축소"
                    res = self.broker.buy(level.price, qty, f"L{level.n}")
                    if res.get("ok"):
                        self.risk.note_order("BUY", res["filled_price"], qty, level.n)
                        self.filled_levels.append(level.n)
                        if self.entry_time is None:
                            self.entry_time = now
                        actions.append({"action": "BUY", "level": level.n, "price": res["filled_price"], "qty": qty})
                        self.log_trade({"side": "BUY", "price": res["filled_price"], "qty": qty,
                                        "level": level.n, "reason": f"{level.n}차 분할매수{note}"})
                        self._notify("notify_buy", name=self._display_name(), symbol=self._display_symbol(),
                                     qty=qty, price=res["filled_price"], reason=f"{level.n}차 분할매수{note}",
                                     score=self._score_text())
                    else:
                        actions.append({"action": "ERROR", "level": level.n, "reason": res.get("error", "")})
                        self._notify_error(
                            "매수 주문 실패",
                            f"{level.n}차 분할매수 · {self._display_name()}({self._display_symbol()}) "
                            f"{qty}주 @ {won_text(level.price)} · {res.get('error', '')}",
                        )
                    break   # 한 사이클에는 한 칸만

        snap = self.write_status(price, now)
        self.risk.save()
        snap["actions"] = actions
        snap["events"] = events
        return snap

    # ── 1차 분할 익절 (+3% 절반) ───────────────────────
    def _partial_taken(self) -> bool:
        return bool(getattr(self.risk.position, "partial_taken", False))

    def _take_partial_profit(self, price: float, qty: int, actions: List[Dict[str, Any]]) -> bool:
        """보유의 절반(qty // 2, 최소 1주)만 먼저 익절하고 partial_taken 을 남긴다.

        broker.sell 을 그대로 쓰므로 DRY_RUN(모의 체결 기록)과 실전 주문이 같은 경로로 처리된다.
        실패하면 partial_taken 을 세우지 않아 다음 사이클에 다시 시도한다.
        """
        half = max(1, int(qty) // 2)
        if half >= qty:
            half = int(qty) - 1          # 남은 수량을 보호선이 따라갈 수 있게 최소 1주는 남긴다
        if half <= 0:
            return False
        pct = float(getattr(self.risk.limits, "partial_tp_pct", 3.0))
        label = f"[PARTIAL_TP] 1차 분할 익절 (+{pct:.1f}% 절반)"
        avg_before = float(self.risk.position.avg_price or 0.0)
        res = self.broker.sell(price, half, "PARTIAL_TP")
        if not res.get("ok"):
            log.warning("[PARTIAL_TP] 분할 매도 실패 — 다음 주기에 다시 시도: %s", res.get("error", ""))
            actions.append({"action": "ERROR", "code": "PARTIAL_TP", "reason": res.get("error", "")})
            self._notify_error(
                "분할 매도 실패",
                f"{self._display_name()}({self._display_symbol()}) {half}주 · {res.get('error', '')}",
            )
            return False
        pnl = self.risk.note_partial_sell(res["filled_price"], half, "PARTIAL_TP")
        actions.append({"action": "SELL", "reason": label, "code": "PARTIAL_TP",
                        "price": res["filled_price"], "qty": half, "pnl": pnl})
        self.log_trade({"side": "SELL", "price": res["filled_price"], "qty": half,
                        "reason": label, "code": "PARTIAL_TP", "pnl": pnl})
        self._notify_sell(code="PARTIAL_TP", label=label, qty=half,
                          price=res["filled_price"], pnl=pnl, avg_price=avg_before)
        log.info("%s %d주 @ %.0f · 남은 %d주는 트레일링·본전 보호로", label, half,
                 res["filled_price"], self.risk.position.qty)
        return True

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
    """설정에 맞는 엔진을 만든다 (demo → 가상, 그 외 → 토스 시세).

    `SCANNER_ENABLED=true` 이고 관심종목이 있으면 다종목 스캐너를 함께 붙인다 —
    보유가 없을 때 관심종목을 훑어 팩터 1등 종목으로 진입한다.
    """
    broker: Broker
    virtual = bool(demo or not settings.has_credentials)
    if virtual:
        broker = DemoBroker(cash=max(settings.daily_limit_krw, 1_000_000),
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

    scanner = None
    if getattr(settings, "scanner_enabled", False) and getattr(settings, "watchlist", None):
        try:
            from .scanner import build_scanner
        except ImportError:  # pragma: no cover
            from scanner import build_scanner

        guards = build_guards(settings, demo=demo or not settings.has_credentials)
        scanner = build_scanner(settings, broker, demo=demo, guards=guards)
    else:
        guards = build_guards(settings, demo=demo or not settings.has_credentials)

    # 텔레그램 알림 — 실제 시세·계좌로 도는 봇에만 붙인다(가상 데모에서는 보내지 않는다).
    # 토큰·Chat ID 가 비어 있으면 active=False 로 조용히 꺼진다.
    notifier = None
    if not virtual:
        try:
            from .notifier import notifier_from_settings
        except ImportError:  # pragma: no cover
            from notifier import notifier_from_settings
        notifier = notifier_from_settings(settings)

    # 장전 후보 미리 뽑기 (08:30~09:00 · 주문 없음)
    premarket = None
    if bool(getattr(settings, "premarket_enabled", True)) and getattr(settings, "watchlist", None):
        try:
            from .premarket import build_premarket
        except ImportError:  # pragma: no cover
            from premarket import build_premarket
        try:
            premarket = build_premarket(settings, broker, demo=virtual)
        except Exception as e:  # noqa: BLE001 - 브리핑을 못 만들어도 매매는 돈다
            log.warning("장전 후보 브리핑 초기화 실패 — 건너뜀: %s", e)
            premarket = None
    return Engine(broker, settings, state_dir=Path(settings.state_dir), scanner=scanner, guards=guards,
                  notifier=notifier, premarket=premarket)
