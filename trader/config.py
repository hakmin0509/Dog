"""설정 로딩 — .env 를 외부 라이브러리 없이 읽고, 안전 기본값을 강제한다.

원칙
1. 기본값은 언제나 안전한 쪽이다.  DRY_RUN=true, TOSS_LIVE_ORDERS=false.
2. 실제 주문은 두 스위치가 **동시에** 열려야만 나간다(= live_orders).
   - DRY_RUN=false          (모의 실행 해제)
   - TOSS_LIVE_ORDERS=true  (토스 주문 전송 허용)
   하나라도 닫혀 있으면 주문은 전송되지 않고 기록만 남는다.
3. 값이 잘못돼도 프로그램이 멈추지 않게, 대신 warnings 에 남겨 화면에 보여 준다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

TRUTHY = {"1", "true", "yes", "on", "y", "t"}
FALSY = {"", "0", "false", "no", "off", "n", "f"}

DEFAULT_ENV_PATH = Path(os.getenv("DOG_ENV", ".env"))


def parse_env_file(path: Path) -> Dict[str, str]:
    """KEY=VALUE 형식의 .env 를 읽는다. 주석(#), 빈 줄, 앞뒤 따옴표를 처리."""
    out: Dict[str, str] = {}
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return out
    except OSError:
        return out
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _bool(value: Optional[str], default: bool) -> bool:
    if value is None:
        return default
    v = str(value).strip().lower()
    if v in TRUTHY:
        return True
    if v in FALSY:
        return False
    return default


def _int(value: Optional[str], default: int) -> int:
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return default


def _float(value: Optional[str], default: float) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def mask(value: str, keep: int = 3) -> str:
    if not value:
        return "(없음)"
    if len(value) <= keep * 2:
        return "***"
    return f"{value[:keep]}…{value[-keep:]}"


@dataclass
class Settings:
    # ── 토스증권 Open API ─────────────────────────────
    client_id: str = ""
    client_secret: str = ""
    account_seq: str = ""          # 모르면 비워 두고 `python bot.py --check`
    base_url: str = "https://openapi.tossinvest.com"

    # ── 종목·전략 ────────────────────────────────────
    symbol: str = "001440"
    symbol_name: str = "대한전선"
    strategy: str = "simons"       # simons | mahaseven | breakout
    base_price: Optional[int] = None   # None 이면 시작할 때 현재가를 기준가로 잡는다

    # ── 실행 안전장치 ────────────────────────────────
    dry_run: bool = True
    live_orders_flag: bool = False  # 환경변수 TOSS_LIVE_ORDERS
    per_order_krw: int = 50_000    # 1회 주문 한도 (기본 5만 원)
    per_buy_krw: int = 50_000      # 1회 매수 금액
    daily_limit_krw: int = 300_000 # 하루 투입 한도
    daily_loss_limit_pct: float = 3.0   # 하루 손실 -3% 에서 자동 정지
    crash_pct: float = 3.0         # 급락 감지 폭 (%)
    crash_window_min: int = 5      # 급락 감지 관찰 창 (분)
    crash_cooldown_min: int = 10   # 급락 뒤 신규 매수 금지 (분)

    # ── 전략 파라미터 (프리셋 값이 기본) ───────────────
    drop_step_pct: float = 2.0
    tranches: int = 5
    take_profit_pct: float = 3.0
    stop_loss_pct: float = 5.0
    max_hold_minutes: int = 0
    breakout_k: float = 0.5
    pullback_pct: float = 1.0

    # ── 트레일링 스탑 · 본전 보호 ─────────────────────
    trailing: bool = True
    trailing_pct: float = 1.2
    breakeven: bool = True
    breakeven_trigger_pct: float = 1.5
    breakeven_buffer_pct: float = 0.2

    # ── 호출 · 비용 ──────────────────────────────────
    poll_seconds: float = 20.0
    min_request_interval: float = 0.15   # 초당 약 6.6회 — 토스 429 버스트 회피
    market_hours_only: bool = True
    close_before_minutes: int = 10
    fee_bps: float = 1.5
    sell_tax_bps: float = 15.0
    slippage_bps: float = 5.0
    state_dir: str = "state"

    warnings: List[str] = field(default_factory=list)

    # ── 파생 값 ──────────────────────────────────────
    @property
    def live_orders(self) -> bool:
        """실제 주문이 나갈 수 있는 상태인가 (두 스위치 모두 열려야 True)."""
        return (not self.dry_run) and self.live_orders_flag

    @property
    def has_credentials(self) -> bool:
        return bool(self.client_id.strip() and self.client_secret.strip())

    @property
    def mode_label(self) -> str:
        if self.live_orders:
            return "실거래"
        if not self.dry_run and not self.live_orders_flag:
            return "모의(주문 잠금)"
        return "모의"

    def validate(self) -> List[str]:
        w: List[str] = []
        if self.per_buy_krw > self.per_order_krw:
            w.append(
                f"1회 매수금액 {self.per_buy_krw:,}원이 1회 주문 한도 {self.per_order_krw:,}원보다 큽니다. "
                "첫 주문부터 막히므로 한도를 올리거나 매수금액을 낮추세요."
            )
        if self.per_order_krw > self.daily_limit_krw:
            w.append("1회 주문 한도가 하루 투입 한도보다 큽니다. 하루 한도 기준으로만 지켜집니다.")
        if self.daily_loss_limit_pct <= 0:
            w.append("일일 손실 한도가 0 이하입니다. -3% 같은 값을 넣으세요(부호 없이).")
        if self.stop_loss_pct <= 0 and not (self.trailing or self.breakeven):
            w.append("손절·트레일링·본전 보호가 모두 꺼져 있습니다. 손실이 제한되지 않습니다.")
        if self.tranches < 1:
            w.append("분할 차수가 1보다 작습니다. 1차로 맞춥니다.")
        if self.min_request_interval < 0.1:
            w.append("요청 간격이 0.1초 미만입니다. 토스 rate limit(429)에 걸릴 수 있습니다.")
        if self.live_orders:
            w.append("실거래 모드입니다. 실제 계좌에서 주문이 나갑니다.")
        self.warnings = w
        return w

    def summary(self) -> List[Tuple[str, str]]:
        """화면·로그에 보여 줄 (항목, 값) 목록 — 비밀은 마스킹."""
        return [
            ("TOSS_CLIENT_ID", mask(self.client_id)),
            ("TOSS_CLIENT_SECRET", "설정됨(***)" if self.client_secret else "(없음)"),
            ("TOSS_ACCOUNT_SEQ", self.account_seq or "(자동 탐색)"),
            ("종목", f"{self.symbol_name} ({self.symbol})"),
            ("전략", self.strategy),
            ("DRY_RUN", str(self.dry_run).lower()),
            ("TOSS_LIVE_ORDERS", str(self.live_orders_flag).lower()),
            ("실행 모드", self.mode_label),
            ("1회 주문 한도", f"{self.per_order_krw:,}원"),
            ("하루 투입 한도", f"{self.daily_limit_krw:,}원"),
            ("일일 손실 한도", f"-{self.daily_loss_limit_pct:.1f}%"),
            ("트레일링 스탑", f"{str(self.trailing).lower()} ({self.trailing_pct:.1f}%)"),
            ("본전 보호", f"{str(self.breakeven).lower()} (+{self.breakeven_trigger_pct:.1f}% → +{self.breakeven_buffer_pct:.1f}%)"),
        ]

    # ── 생성 ─────────────────────────────────────────
    @classmethod
    def load(cls, env_path: Optional[Path] = None) -> "Settings":
        path = Path(env_path) if env_path is not None else DEFAULT_ENV_PATH
        file_vals = parse_env_file(path)

        def get(key: str, default: Optional[str] = None) -> Optional[str]:
            # 우선순위: 실제 환경변수 > .env 파일 > 기본값
            if key in os.environ:
                return os.environ[key]
            return file_vals.get(key, default)

        s = cls(
            client_id=(get("TOSS_CLIENT_ID") or "").strip(),
            client_secret=(get("TOSS_CLIENT_SECRET") or "").strip(),
            account_seq=(get("TOSS_ACCOUNT_SEQ") or "").strip(),
            base_url=(get("TOSS_BASE_URL") or "https://openapi.tossinvest.com").strip(),
            symbol=(get("TOSS_SYMBOL") or "001440").strip(),
            symbol_name=(get("TOSS_SYMBOL_NAME") or "대한전선").strip(),
            strategy=(get("STRATEGY") or "simons").strip(),
            base_price=(_int(get("BASE_PRICE"), 0) or None),
            dry_run=_bool(get("DRY_RUN"), True),
            live_orders_flag=_bool(get("TOSS_LIVE_ORDERS"), False),
            per_order_krw=max(1_000, _int(get("MAX_ORDER_KRW"), 50_000)),
            per_buy_krw=max(1_000, _int(get("PER_BUY_KRW"), 50_000)),
            daily_limit_krw=max(1_000, _int(get("DAILY_LIMIT_KRW"), 300_000)),
            daily_loss_limit_pct=abs(_float(get("DAILY_LOSS_LIMIT_PCT"), 3.0)),
            crash_pct=abs(_float(get("CRASH_ALERT_PCT"), 3.0)),
            crash_window_min=max(1, _int(get("CRASH_WINDOW_MIN"), 5)),
            crash_cooldown_min=max(0, _int(get("CRASH_COOLDOWN_MIN"), 10)),
            drop_step_pct=_float(get("DROP_STEP_PCT"), 2.0),
            tranches=max(1, _int(get("TRANCHES"), 5)),
            take_profit_pct=_float(get("TAKE_PROFIT_PCT"), 3.0),
            stop_loss_pct=_float(get("STOP_LOSS_PCT"), 5.0),
            max_hold_minutes=max(0, _int(get("MAX_HOLD_MINUTES"), 0)),
            breakout_k=_float(get("BREAKOUT_K"), 0.5),
            pullback_pct=_float(get("PULLBACK_PCT"), 1.0),
            trailing=_bool(get("TRAILING_STOP"), True),
            trailing_pct=abs(_float(get("TRAILING_PCT"), 1.2)),
            breakeven=_bool(get("BREAKEVEN_PROTECT"), True),
            breakeven_trigger_pct=abs(_float(get("BREAKEVEN_TRIGGER_PCT"), 1.5)),
            breakeven_buffer_pct=_float(get("BREAKEVEN_BUFFER_PCT"), 0.2),
            poll_seconds=max(3.0, _float(get("POLL_SECONDS"), 20.0)),
            min_request_interval=max(0.05, _float(get("MIN_REQUEST_INTERVAL"), 0.15)),
            market_hours_only=_bool(get("MARKET_HOURS_ONLY"), True),
            close_before_minutes=max(0, _int(get("CLOSE_BEFORE_MINUTES"), 10)),
            fee_bps=_float(get("FEE_BPS"), 1.5),
            sell_tax_bps=_float(get("SELL_TAX_BPS"), 15.0),
            slippage_bps=_float(get("SLIPPAGE_BPS"), 5.0),
            state_dir=(get("STATE_DIR") or "state").strip(),
        )
        s.validate()
        return s

    def state_path(self, name: str) -> Path:
        d = Path(self.state_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d / name
