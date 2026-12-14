"""섀도 계좌 — 실돈 없이 전략·리스크를 20일/60일 굴려 보는 복기 시뮬레이터.

같은 입력(전략·기준가·금액·시드)이면 언제나 같은 결과가 나온다(재현 가능).
실제 봇과 같은 규칙을 쓴다: 분할 진입 → 익절/손절/시간 청산 → 트레일링·본전 보호,
그리고 하루 손실 -3% 에서 그날 매매를 멈추는 킬스위치까지.

모델은 전략의 전제를 따른다.
  · 짐 사이먼스식 분할매수 : 시가로 되돌아오는 힘이 있는 경로(평균회귀) + 여러 날 보유 허용
  · 마하세븐 눌림목        : 완만한 상승 드리프트 + 눌림, 60분 시간 청산
  · 변동성 돌파            : 드리프트가 있는 추세 경로, 당일 청산

한계는 분명히 말한다. 가격은 실제 시세가 아니라 시드 난수 경로이고, 수수료·세금·슬리피지는
가정치다. '이 전략이 규칙대로 움직이면 어떻게 생겼나'를 보는 용도이지 수익 예측이 아니다.
"""
from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

try:  # 패키지 실행과 단독 실행을 모두 지원
    from .filters import evaluate
    from .risk import Limits
    from .strategies import Rule, build_plan, get_rule
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import evaluate
    from risk import Limits
    from strategies import Rule, build_plan, get_rule

BARS_PER_DAY = 78          # 09:00~15:30 을 5분봉 78개로 본다
SESSION_MINUTES = 390

PRE_ROLL_DAYS = 60         # 20·60일선을 첫날부터 그릴 수 있게 미리 만드는 일봉 수
PRE_ROLL_VOLUME_DAYS = 21  # 거래량 20일 평균용 사전 이력
SIM_SESSION_END = datetime(2026, 1, 2, 15, 30)   # 장 마감 시점 고정값(장중 환산을 끄기 위해)

REASON_LABEL = {
    "TP": "익절",
    "SL": "손절",
    "TIME": "시간 청산",
    "TRAIL": "트레일링 스탑",
    "BREAKEVEN": "본전 보호",
    "CLOSE": "장 마감 청산",
}


@dataclass
class Trade:
    day: int
    date_label: str
    strategy: str
    entry_avg: int
    exit_price: int
    qty: int
    pnl: int
    pnl_pct: float
    reason: str
    held_minutes: int
    entries: int
    held_days: int = 1
    gross_pnl: int = 0
    cost: int = 0

    def as_dict(self) -> dict:
        d = asdict(self)
        d["reason_label"] = REASON_LABEL.get(self.reason, self.reason)
        return d


def _gauss(rng: random.Random) -> float:
    return rng.gauss(0.0, 1.0)


def _pre_roll_prices(rng: random.Random, base_price: float, vol: float, drift: float,
                     days: int = PRE_ROLL_DAYS) -> List[float]:
    """필터가 쓸 과거 일봉을 만든다.

    느리게 오르내리는 추세(AR(1), 하루 변동성 vol)를 기준가 주변에 얹는다. 무작정
    기준가에서 출발하는 랜덤워크를 쓰면 '기준가가 60일 최저점' 처럼 굳어져 필터가
    늘 막히거나 늘 열린다. AR(1) 이면 정배열·역배열 구간이 자연스럽게 번갈아 온다.
    """
    phi = 0.9                       # 느린 추세(반감기 약 7일)
    scale = max(1e-6, float(vol)) * math.sqrt(max(1e-9, 1 - phi * phi))
    out: List[float] = []
    x = 0.0
    for _ in range(max(1, days)):
        x = phi * x + _gauss(rng) * scale
        out.append(max(100.0, float(base_price) * math.exp(x)))
    return out


def _pre_roll_volumes(rng: random.Random, days: int = PRE_ROLL_VOLUME_DAYS) -> List[float]:
    """거래량 이력 — 평균 1.0 으로 맞춘 상대값(비율만 쓰므로 단위는 없다)."""
    raw = [math.exp(0.4 * _gauss(rng)) for _ in range(max(1, days))]
    avg = sum(raw) / len(raw)
    return [v / avg for v in raw] if avg > 0 else [1.0] * len(raw)


def simulate(
    strategy: str = "simons",
    base_price: float = 26_000,
    per_buy_krw: int = 50_000,
    days: int = 20,
    seed: Optional[int] = None,
    fee_bps: float = 1.5,
    sell_tax_bps: float = 15.0,
    slippage_bps: float = 5.0,
    limits: Optional[Limits] = None,
    close_at_session_end: Optional[bool] = None,
    trend_filter: Optional[bool] = None,
    volume_filter: Optional[bool] = None,
    factor_filter: Optional[bool] = None,
    volume_surge_ratio: float = 1.3,
    factor_min_score: float = 55.0,
    filter_lookback: int = 20,
    ma_short: int = 20,
    ma_mid: int = 60,
) -> Dict[str, Any]:
    rule: Rule = get_rule(strategy)
    limits = limits or Limits(
        max_order_krw=max(per_buy_krw, 1_000),
        daily_limit_krw=per_buy_krw * max(1, rule.tranches),
        daily_loss_limit_pct=3.0,
        trailing=True,
        trailing_pct=1.2,
        breakeven=True,
        breakeven_trigger_pct=1.5,
        breakeven_buffer_pct=0.2,
    )
    close_eod = rule.close_at_session_end if close_at_session_end is None else close_at_session_end
    rng = random.Random(seed if seed is not None else rule.sim_seed)
    capital = float(per_buy_krw * max(1, rule.tranches))
    equity = 0.0
    peak = 0.0
    mdd = 0.0
    trades: List[Trade] = []
    daily: List[dict] = []
    curve: List[float] = [0.0]
    kills = 0

    prev_close = float(base_price)
    prev_range = float(base_price) * 0.024

    # 보유 상태(여러 날에 걸쳐 유지될 수 있다)
    plan = None
    filled: List[int] = []
    qty = 0
    avg = 0.0
    raw_invested = 0.0          # 수수료 제외 실제 매수 금액(비용 전 손익 계산용)
    cost_total = 0.0
    high_water = 0.0
    trailing_armed = False
    be_armed = False
    entry_bar_total = -1
    entry_day = 0
    total_bars = 0
    cooldown_until_bar = -1      # 청산 직후 같은 자리에서 곧바로 재진입하지 않는다
    breakout_armed = True
    day_done = False             # 단타: 하루 한 사이클

    # ── 진입 필터 (엔진과 같은 규칙) ────────────────
    use_trend = True if trend_filter is None else bool(trend_filter)
    use_volume = True if volume_filter is None else bool(volume_filter)
    use_factor = True if factor_filter is None else bool(factor_filter)
    use_filters = use_trend or use_volume or use_factor
    hist_closes: List[float] = []
    hist_vols: List[float] = []
    hist_highs: List[float] = []
    hist_lows: List[float] = []
    if use_filters:
        hist_closes = _pre_roll_prices(rng, base_price, rule.sim_vol, rule.sim_drift)[:-1]
        hist_vols = _pre_roll_volumes(rng)
        # 일봉에 고저가가 없으니 종가 주변1% 범위로 만들어 둔다(레인지 팩터용)
        hist_highs = [c * 1.008 for c in hist_closes]
        hist_lows = [c * 0.992 for c in hist_closes]
    filter_blocks = 0
    filter_days = set()
    day_volume = 1.0
    allowed_today = True
    blocked_counted = False

    def gate(ref_price: float) -> tuple:
        """(통과 여부, 코드) — 엔진과 **같은 filters.evaluate** 를 일봉으로 돌린다.

        일봉 복기라 '그날 시가'(전일 종가 근처)를 오늘 봉으로 놓는다. 실제 엔진은 장중
        현재가로 판단한다. 장중 눌림마다 이평선이 흔들려 판단이 바뀌는 것을 막기 위한
        구분이고, 화면에도 그렇게 적어 둔다.
        """
        if not use_filters:
            return True, "off"
        # 거래량 이력은 종가보다 짧다 — 뒤(최근)를 맞춰 붙인다. 앞쪽은 0으로 두어도
        # 20일 평균 창은 항상 실제 거래량으로 채워진다.
        offset = len(hist_closes) - len(hist_vols)
        rows = [
            {"open": hist_closes[i], "high": hist_highs[i], "low": hist_lows[i],
             "close": hist_closes[i],
             "volume": hist_vols[i - offset] if i >= offset else 0.0}
            for i in range(len(hist_closes))
        ]
        rows.append({"open": ref_price, "high": ref_price, "low": ref_price,
                     "close": ref_price, "volume": day_volume})
        d = evaluate(
            rows, ref_price,
            trend_enabled=use_trend,
            volume_enabled=use_volume,
            factor_enabled=use_factor,
            volume_surge_ratio=volume_surge_ratio,
            factor_min_score=factor_min_score,
            lookback=filter_lookback,
            ma_short=ma_short,
            ma_mid=ma_mid,
            now=SIM_SESSION_END,   # 하루가 끝난 봉으로 본다(장중 환산 없음)
        )
        return d.ok, d.code

    def buy(level_price: float, level_no: int, bar_total: int) -> bool:
        nonlocal qty, avg, high_water, entry_bar_total, trailing_armed, be_armed, entry_day, raw_invested, cost_total
        qty_add = max(0, int(per_buy_krw // level_price))
        if qty_add <= 0:
            return False
        amt = qty_add * level_price
        if amt > limits.max_order_krw and filled:
            return False
        cost = amt * (fee_bps + slippage_bps) / 10_000
        cost_total += cost
        raw_invested += amt
        total = avg * qty + amt + cost
        qty += qty_add
        avg = total / qty
        # 물타기 뒤에는 트레일링·본전 기준을 새 평단으로 다시 잡는다
        high_water = max(avg, level_price)
        trailing_armed = False
        be_armed = False
        filled.append(level_no)
        if entry_bar_total < 0:
            entry_bar_total = bar_total
            entry_day = d
        return True

    def try_buy(level_price: float, level_no: int, bar_total: int) -> bool:
        """필터를 통과했을 때만 산다. 막힌 날은 하루 한 번만 센다."""
        nonlocal filter_blocks, blocked_counted
        if not allowed_today:
            if not blocked_counted:
                blocked_counted = True
                filter_blocks += 1
                filter_days.add(d)
            return False
        return buy(level_price, level_no, bar_total)

    def sell(price: float, reason: str, bar_total: int) -> None:
        nonlocal qty, avg, equity, day_pnl, day_trades, high_water, trailing_armed, be_armed, entry_bar_total, cooldown_until_bar, breakout_armed, raw_invested, cost_total, day_done
        if qty <= 0:
            return
        gross = (price - avg) * qty
        cost = price * qty * (fee_bps + sell_tax_bps + slippage_bps) / 10_000
        pnl = int(gross - cost)
        cost_total += cost
        gross_pnl = int(price * qty - raw_invested)
        equity += pnl
        day_pnl += pnl
        day_trades += 1
        held_min = int((bar_total - entry_bar_total) * SESSION_MINUTES / BARS_PER_DAY) if entry_bar_total >= 0 else 0
        trades.append(
            Trade(
                day=d,
                date_label=f"{d:02d}일",
                strategy=rule.key,
                entry_avg=int(round(avg)),
                exit_price=int(round(price)),
                qty=qty,
                pnl=pnl,
                pnl_pct=round((price / avg - 1) * 100, 2) if avg else 0.0,
                reason=reason,
                held_minutes=held_min,
                entries=len(filled),
                held_days=max(1, d - entry_day + 1),
                gross_pnl=gross_pnl,
                cost=int(gross_pnl - pnl),
            )
        )
        qty = 0
        avg = 0.0
        high_water = 0.0
        trailing_armed = be_armed = False
        entry_bar_total = -1
        raw_invested = 0.0
        filled.clear()
        day_done = True
        cooldown_until_bar = bar_total + 6      # 30분 쉬었다가 다시 본다
        if reason in ("TP", "TRAIL", "BREAKEVEN"):
            breakout_armed = False

    for d in range(1, days + 1):
        day_pnl = 0.0
        day_trades = 0
        halted = False
        day_done = False
        blocked_counted = False
        open_px = max(100.0, prev_close * (1 + _gauss(rng) * 0.0045))
        vol = rule.sim_vol * (0.85 + 0.3 * rng.random())
        theta = rule.sim_reversion
        # 오늘의 거래량(상대값) — 가끔 1.8배 수준의 거래량이 붙는다(급증일)
        if use_volume:
            day_volume = math.exp(0.4 * _gauss(rng)) * (1.8 if rng.random() < 0.10 else 1.0)
        # 필터는 하루 한 번 — 시가(전일 종가 근처)를 오늘 봉으로 놓고 본다
        allowed_today, block_code = gate(open_px) if use_filters else (True, "off")

        prices: List[float] = []
        running_high = open_px
        # 평균회귀 전략은 '진입 기준가'로 되돌아오는 경로를 쓴다(며칠 들고 가도 기준이 흔들리지 않게)
        anchor = float(plan.base_price) if (qty > 0 and plan is not None) else open_px
        cur = open_px

        # 보유 중이 아니면 오늘 시가로 새 사다리를 놓는다
        if plan is None or qty == 0:
            plan = build_plan(
                base_price=open_px,
                rule=rule,
                per_buy_krw=per_buy_krw,
                day_open=open_px,
                prev_range=prev_range,
                daily_limit_krw=limits.daily_limit_krw,
            )
            levels = [l for l in plan.levels if not l.skipped]
            filled = []
        else:
            levels = [l for l in plan.levels if not l.skipped]

        for bar in range(BARS_PER_DAY):
            # 5분봉 한 칸을 만들고 바로 매매한다(보유 중이면 추세 지속 전제가 가격에 반영된다)
            shock = _gauss(rng) * vol / math.sqrt(BARS_PER_DAY)
            extra = rule.sim_continuation if qty > 0 else 0.0
            if theta > 0:
                cur = cur + theta * (anchor - cur) / BARS_PER_DAY + cur * (shock + extra)
            else:
                cur = cur * (1 + rule.sim_drift / BARS_PER_DAY + shock + extra)
            price = cur
            prices.append(price)
            total_bars += 1
            running_high = max(running_high, price)
            # 킬스위치: 그날 손실이 계좌 기준자본의 -3% 에 닿으면 그날 신규 진입 중단
            if (not halted and limits.daily_loss_limit_pct > 0
                    and day_pnl <= -capital * limits.daily_loss_limit_pct / 100):
                halted = True
                kills += 1

            if qty > 0 and avg > 0:
                high_water = max(high_water, price)
                tp = avg * (1 + rule.take_profit_pct / 100)
                sl = avg * (1 - rule.stop_loss_pct / 100) if rule.stop_loss_pct > 0 else 0
                held = (total_bars - entry_bar_total) * SESSION_MINUTES / BARS_PER_DAY if entry_bar_total >= 0 else 0
                if price >= tp:
                    sell(tp, "TP", total_bars)
                elif sl and price <= sl:
                    sell(price, "SL", total_bars)      # 손절은 시장가 체결
                elif rule.max_hold_minutes and held >= rule.max_hold_minutes:
                    sell(price, "TIME", total_bars)
                elif limits.trailing and high_water >= avg * (1 + limits.trailing_pct / 100):
                    trailing_armed = True
                    if price <= high_water * (1 - limits.trailing_pct / 100):
                        sell(price, "TRAIL", total_bars)
                elif limits.breakeven and high_water >= avg * (1 + limits.breakeven_trigger_pct / 100):
                    be_armed = True
                    if price <= avg * (1 + limits.breakeven_buffer_pct / 100):
                        sell(price, "BREAKEVEN", total_bars)

            if halted or day_done or not levels or qty > 0 or total_bars < cooldown_until_bar:
                continue
            if rule.key == "breakout":
                target = levels[0].price
                if price <= target * 0.999:
                    breakout_armed = True       # 돌파선 아래로 내려와야 다시 볼 수 있다
                if breakout_armed and 1 not in filled and price >= target:
                    try_buy(target, levels[0].n, total_bars)
            elif rule.key == "mahaseven":
                # 고점이 올라가면 사다리도 따라 올린다 (눌림목 = '지금 고점'에서 -1%, -2%)
                if qty == 0 and not filled and plan and running_high > plan.base_price * 1.001:
                    plan = build_plan(
                        base_price=running_high, rule=rule, per_buy_krw=per_buy_krw,
                        day_open=open_px, prev_range=prev_range,
                        daily_limit_krw=limits.daily_limit_krw,
                    )
                    levels = [l for l in plan.levels if not l.skipped]
                hit = [l for l in levels if price <= l.price and l.n not in filled]
                # 상승 추세 확인: 고점이 시가보다 +0.4% 이상일 때만 눌림을 산다
                if hit and running_high >= open_px * 1.004:
                    lv = hit[0]
                    if per_buy_krw * (len(filled) + 1) <= limits.daily_limit_krw or not filled:
                        try_buy(lv.price, lv.n, total_bars)
            else:
                hit = [l for l in levels if price <= l.price and l.n not in filled]
                if hit:
                    lv = hit[0]          # 가장 가까운(위) 칸부터 채운다
                    if per_buy_krw * (len(filled) + 1) <= limits.daily_limit_krw or not filled:
                        try_buy(lv.price, lv.n, total_bars)

        # 장 마감 청산 — 단타 전략은 여기서 정리, 평균회귀는 다음 날로 넘길 수 있다
        if qty > 0 and (close_eod or d == days):
            sell(prices[-1], "CLOSE", total_bars)
        if qty == 0:
            plan = None

        # 오늘 봉을 이력에 쌓는다 — 내일의 이평선·거래량 평균·레인지가 된다
        if use_filters:
            hist_closes.append(prices[-1])
            hist_highs.append(max([open_px] + prices))
            hist_lows.append(min([open_px] + prices))
            hist_vols.append(day_volume)

        curve.append(equity)
        peak = max(peak, equity)
        mdd = max(mdd, peak - equity)
        daily.append(
            {
                "day": d,
                "pnl": int(day_pnl),
                "trades": day_trades,
                "halted": halted,
                "close": int(prices[-1]),
            }
        )
        prev_range = max(1.0, max([open_px] + prices) - min([open_px] + prices))
        prev_close = prices[-1]

    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl < 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = abs(sum(t.pnl for t in losses))
    ret_pct = equity / capital * 100 if capital else 0.0
    win_rate = len(wins) / len(trades) * 100 if trades else 0.0
    payoff = (gross_win / len(wins)) / (gross_loss / len(losses)) if wins and losses else (
        0.0 if not wins else 99.0
    )

    gross_equity = sum(t.gross_pnl for t in trades)
    return {
        "strategy": rule.key,
        "label": rule.label,
        "gross_equity": int(gross_equity),
        "gross_return_pct": round(gross_equity / capital * 100, 2) if capital else 0.0,
        "cost_total": int(sum(t.cost for t in trades)),
        "days": days,
        "capital": int(capital),
        "equity": int(equity),
        "return_pct": round(ret_pct, 2),
        "win_rate": round(win_rate, 1),
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "mdd": int(mdd),
        "mdd_pct": round(mdd / capital * 100, 2) if capital else 0.0,
        "payoff": round(payoff, 2),
        "avg_win": int(gross_win / len(wins)) if wins else 0,
        "avg_loss": int(gross_loss / len(losses)) if losses else 0,
        "kills": kills,
        "best_day": max([x["pnl"] for x in daily], default=0),
        "worst_day": min([x["pnl"] for x in daily], default=0),
        "curve": [int(v) for v in curve],
        "daily": daily,
        "journal": [t.as_dict() for t in trades],
        "capped": plan.capped if plan else False,
        "close_eod": close_eod,
        "filters": {
            "trend": use_trend,
            "volume": use_volume,
            "factor": use_factor,
            "volume_surge_ratio": round(volume_surge_ratio, 2) if use_volume else None,
            "factor_min_score": round(factor_min_score, 1) if use_factor else None,
            "lookback": filter_lookback,
            "ma_short": ma_short,
            "ma_mid": ma_mid,
        },
        "filter_blocks": filter_blocks,
        "filter_days": len(filter_days),
        "disclaimer": "가상 경로 시뮬레이션 — 실제 시세·수익 예측이 아닙니다.",
    }


def compare(
    base_price: float = 26_000,
    per_buy_krw: int = 50_000,
    days: int = 20,
    trend_filter: Optional[bool] = None,
    volume_filter: Optional[bool] = None,
    factor_filter: Optional[bool] = None,
    volume_surge_ratio: float = 1.3,
    factor_min_score: float = 55.0,
) -> List[Dict[str, Any]]:
    """세 전략을 같은 조건으로 돌려 비교한다(추천 근거)."""
    out = []
    for key in ("simons", "mahaseven", "breakout"):
        res = simulate(
            key, base_price=base_price, per_buy_krw=per_buy_krw, days=days,
            trend_filter=trend_filter, volume_filter=volume_filter, factor_filter=factor_filter,
            volume_surge_ratio=volume_surge_ratio, factor_min_score=factor_min_score,
        )
        out.append(
            {
                "strategy": key,
                "label": res["label"],
                "return_pct": res["return_pct"],
                "win_rate": res["win_rate"],
                "mdd_pct": res["mdd_pct"],
                "trades": res["trades"],
                "payoff": res["payoff"],
                "filter_blocks": res["filter_blocks"],
            }
        )
    return out


def multi_path(
    strategy: str = "simons",
    base_price: float = 26_000,
    per_buy_krw: int = 50_000,
    days: int = 20,
    paths: int = 20,
    trend_filter: Optional[bool] = None,
    volume_filter: Optional[bool] = None,
    factor_filter: Optional[bool] = None,
    volume_surge_ratio: float = 1.3,
    factor_min_score: float = 55.0,
) -> Dict[str, Any]:
    """시드를 바꿔 여러 번 돌린 분포 — 한 번의 운으로 판단하지 않기 위해.

    돌려주는 값: 중앙값 경로, 수익 시나리오 수, 수익률 분위(25/50/75%).
    """
    results = [
        simulate(
            strategy, base_price, per_buy_krw, days=days, seed=1000 + i * 37,
            trend_filter=trend_filter, volume_filter=volume_filter, factor_filter=factor_filter,
            volume_surge_ratio=volume_surge_ratio, factor_min_score=factor_min_score,
        )
        for i in range(max(1, paths))
    ]
    rets = sorted(r["return_pct"] for r in results)
    n = len(rets)

    def q(p: float) -> float:
        idx = min(n - 1, max(0, int(round((n - 1) * p))))
        return rets[idx]

    by_ret = sorted(results, key=lambda r: r["return_pct"])
    typical = by_ret[n // 2]          # 대표 경로 = 중앙값 경로(가장 운 좋은/나쁜 경로를 보여 주지 않는다)
    return {
        "paths": n,
        "profitable": sum(1 for r in rets if r > 0),
        "p25": round(q(0.25), 2),
        "median": round(q(0.5), 2),
        "p75": round(q(0.75), 2),
        "best": round(max(rets), 2),
        "worst": round(min(rets), 2),
        "median_win_rate": round(sorted(r["win_rate"] for r in results)[n // 2], 1),
        "median_mdd": round(sorted(r["mdd_pct"] for r in results)[n // 2], 2),
        "median_trades": round(sorted(r["trades"] for r in results)[n // 2], 1),
        "filter_blocks": sum(r["filter_blocks"] for r in results),
        "typical": typical,
    }
