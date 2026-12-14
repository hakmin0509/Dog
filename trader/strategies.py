"""전략 3종 — 짐 사이먼스식 분할매수(추천) · 마하세븐 눌림목 · 변동성 돌파.

각 전략은 '언제 몇 주를 사고, 언제 나오는가'만 정한다.
금액·한도·킬스위치는 RiskManager 가 따로 막는다(전략은 돈을 직접 만지지 않는다).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

# ── 호가 단위 (KRX 2023 개편 이후) ─────────────────────────
def tick_size(price: float) -> int:
    p = float(price)
    if p < 2_000:
        return 1
    if p < 5_000:
        return 5
    if p < 20_000:
        return 10
    if p < 50_000:
        return 50
    if p < 200_000:
        return 100
    if p < 500_000:
        return 500
    return 1_000


def round_tick(price: float, mode: str = "near") -> int:
    t = tick_size(price)
    if mode == "up":
        return int(-(-price // t) * t)
    if mode == "down":
        return int((price // t) * t)
    return int(round(price / t) * t)


@dataclass(frozen=True)
class Rule:
    key: str
    label: str
    emoji: str
    tagline: str
    steps: List[str]
    drop_step_pct: float
    tranches: int
    take_profit_pct: float
    stop_loss_pct: float
    max_hold_minutes: int = 0
    pullback_pct: float = 1.0
    breakout_k: float = 0.5
    recommended: bool = False
    close_at_session_end: bool = True   # 장 마감 전 청산(단타) — 평균회귀는 며칠 들고 갈 수 있다
    # 시뮬레이션용 가정(전략 성격): 일변동성·드리프트 — 화면의 섀도 계좌가 쓴다
    sim_vol: float = 0.021
    sim_drift: float = 0.0002
    sim_reversion: float = 0.0     # >0 이면 시가로 되돌아오는 경로(평균회귀 전제)
    sim_continuation: float = 0.0  # 보유 중 5분봉당 추가 드리프트(추세 지속 전제)
    sim_seed: int = 1579


PRESETS: Dict[str, Rule] = {
    "simons": Rule(
        key="simons",
        label="짐 사이먼스식 분할매수",
        emoji="🧮",
        tagline="초보 추천 · 평균회귀",
        steps=[
            "기준가에서 -2%마다 5차까지 나눠 매수",
            "평균 단가 +3%에서 전량 익절",
            "손절 -5% · 트레일링/본전 보호로 이익 반납 방지",
        ],
        drop_step_pct=2.0,
        tranches=5,
        take_profit_pct=3.0,
        stop_loss_pct=5.0,
        max_hold_minutes=0,
        recommended=True,
        close_at_session_end=False,
        sim_vol=0.026,
        sim_drift=0.0003,
        sim_reversion=0.15,
        sim_seed=1579,
    ),
    "mahaseven": Rule(
        key="mahaseven",
        label="마하세븐 눌림목",
        emoji="🔥",
        tagline="상승 추세 눌림 단타",
        steps=[
            "상승 추세에서 고점 -1% · -2% 두 번 분할",
            "익절 +3% / 칼손절 -2%",
            "60분 넘으면 시간 청산",
        ],
        drop_step_pct=1.0,
        tranches=2,
        take_profit_pct=3.0,
        stop_loss_pct=2.0,
        max_hold_minutes=60,
        pullback_pct=1.0,
        close_at_session_end=True,
        sim_vol=0.026,
        sim_drift=0.0003,
        sim_reversion=0.15,
        sim_continuation=0.0,
        sim_seed=7736,
    ),
    "breakout": Rule(
        key="breakout",
        label="변동성 돌파",
        emoji="⚡",
        tagline="시가 돌파 추세 추종",
        steps=[
            "당일 시가 + 전일 변동폭×0.5 를 위로 뚫으면 1회 진입",
            "익절 +4% / 손절 -2.5%",
            "장 마감 전 자동 청산",
        ],
        drop_step_pct=0.0,
        tranches=1,
        take_profit_pct=4.0,
        stop_loss_pct=2.5,
        max_hold_minutes=0,
        breakout_k=0.5,
        close_at_session_end=True,
        sim_vol=0.026,
        sim_drift=0.0003,
        sim_reversion=0.15,
        sim_continuation=0.0,
        sim_seed=2758,
    ),
}

ORDER = ["simons", "mahaseven", "breakout"]


def get_rule(key: str) -> Rule:
    return PRESETS.get((key or "").strip().lower(), PRESETS["simons"])


@dataclass
class Level:
    n: int
    price: int
    drop_pct: float
    qty: int
    amount: int
    cumulative: int = 0
    skipped: bool = False
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "n": self.n,
            "price": self.price,
            "drop_pct": round(self.drop_pct, 2),
            "qty": self.qty,
            "amount": self.amount,
            "cumulative": self.cumulative,
            "skipped": self.skipped,
            "note": self.note,
        }


@dataclass
class Plan:
    strategy: str
    base_price: int
    levels: List[Level]
    take_profit_pct: float
    stop_loss_pct: float
    per_buy_krw: int
    capped: bool = False

    @property
    def invested(self) -> int:
        return sum(l.amount for l in self.levels if not l.skipped)

    @property
    def qty(self) -> int:
        return sum(l.qty for l in self.levels if not l.skipped)

    @property
    def avg_price(self) -> float:
        q = self.qty
        return (self.invested / q) if q else float(self.base_price)

    @property
    def target_price(self) -> int:
        return round_tick(self.avg_price * (1 + self.take_profit_pct / 100), "down")

    @property
    def stop_price(self) -> int:
        return round_tick(self.avg_price * (1 - self.stop_loss_pct / 100), "up")

    @property
    def expected_profit(self) -> int:
        return int(self.qty * (self.target_price - self.avg_price))

    @property
    def expected_loss(self) -> int:
        return int(self.qty * (self.avg_price - self.stop_price))

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "base_price": self.base_price,
            "levels": [l.as_dict() for l in self.levels],
            "invested": self.invested,
            "qty": self.qty,
            "avg_price": round(self.avg_price, 2),
            "target_price": self.target_price,
            "stop_price": self.stop_price,
            "expected_profit": self.expected_profit,
            "expected_loss": self.expected_loss,
            "capped": self.capped,
        }


def build_plan(
    base_price: float,
    rule: Rule,
    per_buy_krw: int,
    day_open: Optional[float] = None,
    prev_range: Optional[float] = None,
    daily_limit_krw: Optional[int] = None,
) -> Plan:
    """기준가로부터의 매수 사다리를 만든다.

    - simons       : -drop, -2·drop, ... tranches 개 (1차는 기준가)
    - mahaseven    : 고점에서 -pullback, -(pullback+drop) 두 번
    - breakout     : 시가 + 전일변동폭×k 한 칸만
    하루 투입 한도(daily_limit_krw)가 있으면 그 안에서만 주문한다.
    """
    base = max(100.0, float(base_price))
    per = max(1_000, int(per_buy_krw))
    prices: List[float] = []

    if rule.key == "breakout":
        o = float(day_open or base)
        rng = float(prev_range or (base * 0.02))
        prices = [round_tick(o + rng * rule.breakout_k, "up")]
    elif rule.key == "mahaseven":
        n = max(1, rule.tranches)
        prices = [
            round_tick(base * (1 - (rule.pullback_pct + i * rule.drop_step_pct) / 100), "down")
            for i in range(n)
        ]
    else:  # simons
        n = max(1, rule.tranches)
        prices = [round_tick(base * (1 - rule.drop_step_pct * i / 100), "down") for i in range(n)]

    levels: List[Level] = []
    cum = 0
    capped = False
    for i, price in enumerate(prices, start=1):
        price_i = int(price)
        qty = int(per // price_i) if price_i > 0 else 0
        amount = qty * price_i
        if daily_limit_krw is not None and i > 1 and cum + amount > daily_limit_krw:
            capped = True
            qty = int(max(0, daily_limit_krw - cum) // price_i)
            amount = qty * price_i
        note = ""
        if qty <= 0:
            note = "1주 미만"
        cum += amount
        levels.append(
            Level(
                n=i,
                price=price_i,
                drop_pct=(price_i / base - 1) * 100,
                qty=max(0, qty),
                amount=max(0, amount),
                cumulative=cum,
                skipped=max(0, qty) == 0,
                note=note,
            )
        )

    return Plan(
        strategy=rule.key,
        base_price=int(round(base)),
        levels=levels,
        take_profit_pct=rule.take_profit_pct,
        stop_loss_pct=rule.stop_loss_pct,
        per_buy_krw=per,
        capped=capped,
    )


@dataclass
class Exit:
    action: Optional[str] = None      # TP | SL | TIME | TRAIL | BREAKEVEN
    price: int = 0
    reason: str = ""


def evaluate_exit(
    rule: Rule,
    avg_price: float,
    price: float,
    held_minutes: float,
    stop_loss_pct: Optional[float] = None,
) -> Exit:
    """보유 중 청산 판단 — 익절 → 손절 → 시간 순서."""
    if avg_price <= 0:
        return Exit()
    tp = avg_price * (1 + rule.take_profit_pct / 100)
    sl_pct = rule.stop_loss_pct if stop_loss_pct is None else stop_loss_pct
    sl = avg_price * (1 - sl_pct / 100) if sl_pct > 0 else 0
    if price >= tp:
        return Exit("TP", round_tick(tp, "down"), f"익절 +{rule.take_profit_pct:.1f}%")
    if sl and price <= sl:
        return Exit("SL", round_tick(sl, "up"), f"손절 -{sl_pct:.1f}%")
    if rule.max_hold_minutes and held_minutes >= rule.max_hold_minutes:
        return Exit("TIME", int(price), f"시간 청산 {rule.max_hold_minutes}분")
    return Exit()


def entry_price_for(rule: Rule, plan: Plan, current: float) -> Optional[Level]:
    """지금 가격에 도달한 '아직 안 산' 칸 중 가장 낮은 것을 돌려준다."""
    hit = [l for l in plan.levels if not l.skipped and current <= l.price]
    return hit[-1] if hit else None


def plan_warnings(plan: Plan, max_order_krw: int, daily_limit_krw: int) -> List[str]:
    """사람이 읽는 설정 진단 — '이대로면 1주도 못 산다' 같은 것들을 먼저 알려 준다."""
    out: List[str] = []
    tradable = [l for l in plan.levels if not l.skipped and l.qty > 0]
    if not tradable:
        out.append(
            f"1회 매수금액 {plan.per_buy_krw:,}원으로는 {plan.base_price:,}원짜리 1주도 살 수 없습니다. "
            "1회 금액을 올리거나 더 낮은 가격대 종목을 고르세요."
        )
    for l in plan.levels:
        if l.qty > 0 and l.amount > max_order_krw:
            out.append(f"{l.n}차 주문 {l.amount:,}원이 1회 주문 한도 {max_order_krw:,}원을 넘습니다.")
            break
    if plan.capped:
        out.append(f"하루 투입 한도 {daily_limit_krw:,}원에 걸려 마지막 칸이 줄거나 빠집니다.")
    if plan.invested > daily_limit_krw:
        out.append("총 투입이 하루 한도를 넘습니다. 봇은 한도까지만 삽니다.")
    try:
        stop_loss_amount = plan.expected_loss
        if stop_loss_amount > 0 and daily_limit_krw and stop_loss_amount / max(1, plan.invested) > 0.5:
            out.append("손실 폭이 투입금의 절반을 넘습니다. 손절 폭을 줄이세요.")
    except Exception:
        pass
    return out
