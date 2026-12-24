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

try:  # 관심종목 타입·기본값 (scanner 는 filters 만 의존한다 — 순환 없음)
    from .filters import (
        DEFAULT_BUY_WINDOW_END,
        DEFAULT_BUY_WINDOW_START,
        DEFAULT_MAX_OPEN_GAP_PCT,
        DEFAULT_TREND_MODE,
        format_hhmm,
        normalize_trend_mode,
        parse_hhmm,
        trend_mode_label,
    )
    from .premarket import (
        DEFAULT_PREMARKET_END,
        DEFAULT_PREMARKET_INTERVAL,
        DEFAULT_PREMARKET_START,
        DEFAULT_PREMARKET_TOP,
    )
    from .scanner import WatchItem, default_watchlist, parse_watchlist, watchlist_text
except ImportError:  # pragma: no cover - 단독 실행 경로(python bot.py)
    from filters import (
        DEFAULT_BUY_WINDOW_END,
        DEFAULT_BUY_WINDOW_START,
        DEFAULT_MAX_OPEN_GAP_PCT,
        DEFAULT_TREND_MODE,
        format_hhmm,
        normalize_trend_mode,
        parse_hhmm,
        trend_mode_label,
    )
    from premarket import (
        DEFAULT_PREMARKET_END,
        DEFAULT_PREMARKET_INTERVAL,
        DEFAULT_PREMARKET_START,
        DEFAULT_PREMARKET_TOP,
    )
    from scanner import WatchItem, default_watchlist, parse_watchlist, watchlist_text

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


def _hhmm(value: Optional[str], default: str) -> str:
    """'9:05' · '0905' · '09:05' → 'HH:MM'. 잘못된 값이면 default."""
    default_min = parse_hhmm(default, 9 * 60 + 5)
    return format_hhmm(parse_hhmm(value, default_min))


def _watchlist(value: Optional[str]) -> List[WatchItem]:
    """WATCHLIST 값 → 관심종목 목록.

    · 값이 없으면(None) 기본 관심종목 52개를 쓴다.
    · 값이 있으면 **그 값만** 신뢰한다 — `WATCHLIST=` 처럼 비워 두면 목록이 비고,
      스캐너는 TOSS_SYMBOL 한 종목만 보는 예전 방식으로 돌아간다(끄는 방법).
    """
    if value is None:
        return default_watchlist()
    return parse_watchlist(value)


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

    # ── 진입 필터 (상승 추세 · 거래량 급증) ────────────
    trend_filter_enabled: bool = True    # 상승 추세일 때만 신규 진입
    trend_mode: str = DEFAULT_TREND_MODE  # strict(정배열) | above_short_mid(현재가>20·60일선) | short(20일선)
    volume_filter_enabled: bool = True   # 20일 평균 대비 거래량 급증일 때만 진입
    volume_surge_ratio: float = 1.1     # 거래량 배수 기준 (2026-12-21 1.3 → 1.1 완화)
    volume_lookback_days: int = 20       # 거래량 평균 기간
    trend_ma_short: int = 20
    trend_ma_mid: int = 60
    trend_ma_long: int = 150
    qlib_factor_enabled: bool = True     # qlib Alpha158 경량 팩터 점수
    qlib_min_score: float = 50.0         # 이 점수 미만이면 진입 금지 (0~100, 2026-12-21 55 → 50 완화)
    filter_cache_seconds: float = 300.0  # 일봉 재조회 간격(초)

    # ── 집중 매수 시간대 (신규 진입 전용) ─────────────
    # 장 초반 변동성이 큰 09:00~09:05 를 피하고 09:05~11:30(KST) 에만 신규 매수(진입)를 허용한다.
    # 이 필터는 신규 매수에만 적용된다 — 보유 종목의 손절·본전 보호·+3% 절반 익절·트레일링·
    # 장 마감 청산은 시간대와 무관하게 장중 내내 계속 돈다.
    buy_window_enabled: bool = True
    buy_window_start: str = DEFAULT_BUY_WINDOW_START   # HH:MM (분 포함)
    buy_window_end: str = DEFAULT_BUY_WINDOW_END

    # ── 시초가 갭상승(+5% 이상) 추격 방지 ──────────────
    # 장 시작 후 진입할 때 당일 시가(또는 현재가)가 전일 종가 대비 MAX_OPEN_GAP_PCT 이상
    # 갭상승으로 떠 있으면 고점 추격 매수를 하지 않는다(SKIP gap_fail · 2026-12-25 추가).
    open_gap_enabled: bool = True
    max_open_gap_pct: float = DEFAULT_MAX_OPEN_GAP_PCT   # 기본 +5.0%

    # ── 장전 후보 미리 뽑기 (08:30~09:00 · 주문 없음) ────
    # 장전 시간대에 --run 이 돌고 있으면 관심종목의 전일 종가 기준 추세·거래량·팩터를 미리 훑어
    # '오늘의 장전 관심 후보 상위 N개'를 state/premarket.json · status.json 에 남긴다.
    premarket_enabled: bool = True
    premarket_start: str = DEFAULT_PREMARKET_START    # 08:30
    premarket_end: str = DEFAULT_PREMARKET_END        # 09:00
    premarket_top: int = DEFAULT_PREMARKET_TOP        # 상위 10개
    premarket_interval_seconds: float = DEFAULT_PREMARKET_INTERVAL   # 300초마다 다시

    # ── 안전장치 ① 수급 (외국인·기관) · 공매도 · 거래상태 ──
    supply_filter_enabled: bool = True       # 수급 가산점을 순위에 반영
    supply_bonus_points: float = 8.0         # 외국인+기관 순매수일 때 더할 최대 점수
    supply_lookback_days: int = 5            # 며칠치 순매매를 합산할까
    supply_cache_seconds: float = 900.0      # 수급 재조회 간격(초)
    supply_check_trading_status: bool = True # 거래정지·투자경고 종목 제외
    shorts_avoid_enabled: bool = True        # 공매도 경고 종목 회피
    shorts_avoid: str = ""                   # '001440:사유,005930' 직접 지정
    shorts_max_ratio: float = 10.0           # 공매도 비중(%) 이 이상이면 경고
    shorts_data_file: str = ""               # KRX에서 내려받은 JSON/CSV
    shorts_data_url: str = ""                # 같은 형식의 JSON URL(선택)

    # ── 안전장치 ② DART 악재 공시 회피 ─────────────────
    dart_filter_enabled: bool = True
    dart_api_key: str = ""                   # OpenDART 키가 있으면 자동 조회
    dart_lookback_days: int = 7              # 최근 며칠 공시를 볼까
    dart_cache_seconds: float = 1800.0       # 공시 재조회 간격(초)
    disclosure_block: str = ""               # '005930:사유' 수동 차단 목록

    # ── 안전장치 ③ 경제캘린더 변동성 주의 ──────────────
    econ_filter_enabled: bool = True
    econ_caution_action: str = "warn"        # warn | reduce | hold
    econ_reduce_pct: float = 50.0            # reduce 일 때 1회 매수 비중(%)
    econ_prev_day: bool = True               # 주요 지표 전날도 경고
    econ_events: str = ""                    # 추가 일정 'YYYY-MM-DD:이름:high'
    guard_timeout_seconds: float = 4.0       # 외부 조회 타임아웃(초)

    # ── 다종목 스캐너 (Watchlist Scanner) ──────────────
    # 켜면 보유가 없을 때 관심종목을 훑어 '필터를 통과한 종목 중 팩터 1등'으로 진입한다.
    # 끄면 예전처럼 TOSS_SYMBOL 한 종목만 본다.
    scanner_enabled: bool = True
    watchlist: List[WatchItem] = field(default_factory=default_watchlist)
    scan_interval_seconds: float = 180.0  # 스캔 주기(초). 낮추면 신선하지만 호출이 늘어난다
    scan_request_interval: float = 0.15   # 종목 사이 rate-limit 간격(초)
    # 스캐너 순위 가산점 — 거래량 3배↑ + 양봉이면 통과 종목 팩터 점수에 +6점.
    # 진입 필터(추세·거래량 1.3배·팩터)와 손절 규칙은 건드리지 않는다.
    volume_bonus_enabled: bool = True
    volume_bonus_points: float = 6.0
    volume_bonus_ratio: float = 3.0

    # ── 트레일링 스탑 · 본전 보호 ─────────────────────
    trailing: bool = True
    trailing_pct: float = 1.2
    breakeven: bool = True
    breakeven_trigger_pct: float = 1.5
    breakeven_buffer_pct: float = 0.2

    # ── 단타용 1차 분할 익절 (+3% 절반) ─────────────
    # 보유 2주 이상이 평단 +3% 에 닿으면 절반(qty // 2, 최소 1주)을 먼저 익절하고,
    # 남은 수량은 트레일링 스탑·본전 보호로 청산한다. 1주 보유는 기존 전량 익절.
    partial_tp: bool = True
    partial_tp_pct: float = 3.0

    # ── 호출 · 비용 ──────────────────────────────────
    poll_seconds: float = 20.0
    min_request_interval: float = 0.15   # 초당 약 6.6회 — 토스 429 버스트 회피
    market_hours_only: bool = True
    close_before_minutes: int = 10
    fee_bps: float = 1.5
    sell_tax_bps: float = 15.0
    slippage_bps: float = 5.0
    state_dir: str = "state"

    # ── 텔레그램 매매 알림 (선택) ──────────────────────
    # TELEGRAM_ENABLED=true 여도 토큰·Chat ID 중 하나라도 비어 있으면 조용히 꺼진다.
    # 토큰·Chat ID 는 공개 저장소에 올리지 않고 .env 에만 적는다.
    telegram_enabled: bool = True
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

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
    def telegram_active(self) -> bool:
        """텔레그램 알림이 실제로 나가는 상태인가 — 스위치 + 토큰 + Chat ID."""
        return bool(self.telegram_enabled and self.telegram_bot_token.strip() and self.telegram_chat_id.strip())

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
        if self.partial_tp and self.partial_tp_pct <= 0:
            w.append("분할 익절 기준이 0% 이하입니다. 3.0% 정도를 권합니다.")
        if self.min_request_interval < 0.1:
            w.append("요청 간격이 0.1초 미만입니다. 토스 rate limit(429)에 걸릴 수 있습니다.")
        if not self.trend_filter_enabled and not self.volume_filter_enabled and not self.qlib_factor_enabled:
            w.append("상승 추세·거래량·팩터 필터가 모두 꺼져 있습니다. 하락 추세·한산한 장에서도 진입합니다.")
        if self.volume_filter_enabled and self.volume_surge_ratio < 1.0:
            w.append("거래량 배수가 1.0 미만입니다. 평균보다 적은 거래량도 통과하니 1.1 이상을 권합니다.")
        if self.qlib_factor_enabled and not (0 <= self.qlib_min_score <= 100):
            w.append("팩터 기준 점수가 0~100 밖입니다. 50점 정도를 권합니다.")
        if self.trend_mode not in ("strict", "above_short_mid", "short"):
            w.append("추세 필터 강도(TREND_MODE)는 strict · above_short_mid · short 중 하나여야 합니다. "
                     "above_short_mid 로 맞춥니다.")
            self.trend_mode = DEFAULT_TREND_MODE
        if self.trend_ma_short >= self.trend_ma_mid:
            w.append("단기선이 중기선보다 길거나 같습니다. 20일·60일처럼 단기를 짧게 두세요.")
        if self.scanner_enabled and not self.watchlist:
            w.append("다종목 스캐너가 켜져 있는데 관심종목(WATCHLIST)이 비어 있습니다. "
                     "TOSS_SYMBOL 한 종목만 봅니다.")
        if self.scanner_enabled and self.watchlist and self.scan_interval_seconds < 30:
            w.append("스캔 주기가 30초 미만입니다. 종목 수만큼 호출이 늘어 토스 429에 걸릴 수 있습니다.")
        if self.scanner_enabled and self.watchlist and self.scan_request_interval > 0:
            one_round = len(self.watchlist) * self.scan_request_interval
            if one_round > max(1.0, self.scan_interval_seconds * 0.5):
                w.append(
                    f"관심종목 {len(self.watchlist)}개를 {self.scan_request_interval:.2f}초 간격으로 훑으면 한 바퀴 "
                    f"{one_round:.1f}초입니다. 스캔 주기 {self.scan_interval_seconds:.0f}초의 절반을 넘어 "
                    "쉬는 시간 없이 계속 호출하니 주기를 늘리거나 종목을 줄이세요."
                )
        if self.scan_request_interval < 0.1:
            w.append("스캔 종목 간격이 0.1초 미만입니다. 토스 rate limit(429)에 걸릴 수 있습니다.")
        if self.scanner_enabled and self.volume_bonus_enabled and self.volume_bonus_points <= 0:
            w.append("거래량 3배↑ 양봉 가산점이 켜져 있는데 가산점이 0점입니다. 순위에 반영하지 않습니다.")
        if self.scanner_enabled and self.volume_bonus_enabled and self.volume_bonus_ratio <= 0:
            w.append("거래량 3배↑ 양봉 가산점 배수가 0 이하입니다. 3.0배 정도를 권합니다.")
        if self.buy_window_enabled:
            w_start = parse_hhmm(self.buy_window_start, -1)
            w_end = parse_hhmm(self.buy_window_end, -1)
            if w_start < 0 or w_end < 0:
                w.append("집중 매수 시간대(BUY_WINDOW_START·BUY_WINDOW_END)는 '09:05' 같은 HH:MM 형식이어야 합니다.")
            elif w_start > w_end:
                w.append("집중 매수 시간대 시작(BUY_WINDOW_START)이 끝(BUY_WINDOW_END)보다 늦습니다. "
                         "09:05~11:30 처럼 시작 ≤ 끝으로 두세요.")
            elif w_start == w_end:
                w.append("집중 매수 시간대 시작과 끝이 같아 그 1분에만 신규 매수가 됩니다. 09:05~11:30 정도를 권합니다.")
        if self.open_gap_enabled and self.max_open_gap_pct <= 0:
            w.append("시초가 갭상승 필터(MAX_OPEN_GAP_PCT)가 켜져 있는데 기준이 0 이하입니다. 5.0% 정도를 권합니다.")
        if self.open_gap_enabled and self.max_open_gap_pct > 30:
            w.append("시초가 갭상승 기준(MAX_OPEN_GAP_PCT)이 30%를 넘습니다. 거의 막지 않는 값입니다.")
        if self.premarket_enabled:
            p_start = parse_hhmm(self.premarket_start, -1)
            p_end = parse_hhmm(self.premarket_end, -1)
            if p_start < 0 or p_end < 0:
                w.append("장전 후보 시간대(PREMARKET_START·PREMARKET_END)는 '08:30' 같은 HH:MM 형식이어야 합니다.")
            elif p_start >= p_end:
                w.append("장전 후보 시간대는 시작(PREMARKET_START)이 끝(PREMARKET_END)보다 앞서야 합니다. 08:30~09:00 을 권합니다.")
            if not (1 <= self.premarket_top <= 20):
                w.append("장전 후보 개수(PREMARKET_TOP)는 1~20 이어야 합니다. 10개 정도를 권합니다.")
        if self.supply_filter_enabled and self.supply_bonus_points <= 0:
            w.append("수급 필터가 켜져 있는데 가산점이 0점입니다. 외국인·기관 순매수를 순위에 반영하지 않습니다.")
        if self.supply_filter_enabled and self.supply_lookback_days < 1:
            w.append("수급 합산 기간이 1일 미만입니다. 5일 정도를 권합니다.")
        if self.shorts_avoid_enabled and self.shorts_max_ratio <= 0:
            w.append("공매도 기준 비중이 0 이하입니다. 10% 정도를 권합니다.")
        if self.shorts_avoid_enabled and not (self.shorts_avoid or self.shorts_data_file or self.shorts_data_url):
            w.append("공매도 회피가 켜져 있지만 자료가 없습니다(SHORTS_AVOID·SHORTS_DATA_FILE·SHORTS_DATA_URL). "
                     "자료가 없으면 막지 않고 '판단 보류'로 둡니다.")
        if self.dart_filter_enabled and not self.dart_api_key and not self.disclosure_block:
            w.append("DART 필터가 켜져 있지만 DART_API_KEY 도 수동 차단 목록도 없습니다. "
                     "공시는 판단하지 않고 진입을 허용합니다(판단 보류).")
        if self.econ_filter_enabled and self.econ_caution_action not in ("warn", "reduce", "hold"):
            w.append("경제캘린더 대응(ECON_CAUTION_ACTION)은 warn·reduce·hold 중 하나여야 합니다. warn 으로 맞춥니다.")
            self.econ_caution_action = "warn"
        if self.econ_filter_enabled and self.econ_caution_action == "reduce" and not (5 <= self.econ_reduce_pct <= 100):
            w.append("경제캘린더 축소 비중이 5~100% 밖입니다. 50% 를 권합니다.")
        if self.guard_timeout_seconds <= 0:
            w.append("외부 조회 타임아웃이 0 이하입니다. 4초 정도를 권합니다(0 이면 조회가 멈추지 않습니다).")
        if self.live_orders:
            w.append("실거래 모드입니다. 실제 계좌에서 주문이 나갑니다.")
        self.warnings = w
        return w

    def summary(self) -> List[Tuple[str, str]]:
        """화면·로그에 보여 줄 (항목, 값) 목록 — 비밀은 마스킹."""
        ma_chain = trend_mode_label(self.trend_mode, self.trend_ma_short, self.trend_ma_mid, self.trend_ma_long)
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
            ("상승 추세 필터", f"{str(self.trend_filter_enabled).lower()} ({ma_chain})"),
            ("거래량 급증 필터", f"{str(self.volume_filter_enabled).lower()} "
                          f"({self.volume_lookback_days}일 평균 × {self.volume_surge_ratio:.2f})"),
            ("qlib 팩터 점수", f"{str(self.qlib_factor_enabled).lower()} "
                          f"({self.qlib_min_score:.0f}점 이상 · 모멘텀40·효율30·레인지30)"),
            ("집중 매수 시간대", self.buy_window_summary()),
            ("시초가 갭상승 필터", self.open_gap_summary()),
            ("장전 후보 미리 뽑기", self.premarket_summary()),
            ("다종목 스캐너", self.scanner_summary()),
            ("거래량 3배↑ 양봉 가산점", self.volume_bonus_summary()),
            ("수급 필터(①)", self.supply_summary()),
            ("공매도 회피(①)", f"{str(self.shorts_avoid_enabled).lower()} ({self.shorts_max_ratio:.0f}% 이상)"),
            ("DART 공시(②)", self.dart_summary()),
            ("경제캘린더(③)", self.econ_summary()),
            ("트레일링 스탑", f"{str(self.trailing).lower()} ({self.trailing_pct:.1f}%)"),
            ("본전 보호", f"{str(self.breakeven).lower()} (+{self.breakeven_trigger_pct:.1f}% → +{self.breakeven_buffer_pct:.1f}%)"),
            ("분할 익절", self.partial_summary()),
            ("텔레그램 알림", self.telegram_summary()),
        ]

    def telegram_summary(self) -> str:
        """화면·로그 한 줄 — 텔레그램 알림 상태(토큰·Chat ID 는 마스킹)."""
        if not self.telegram_enabled:
            return "꺼짐 (TELEGRAM_ENABLED=false)"
        if not self.telegram_active:
            return "꺼짐 (토큰·Chat ID 없음 → 자동 비활성)"
        return f"켜짐 · 토큰 {mask(self.telegram_bot_token, 3)} · Chat ID {mask(self.telegram_chat_id, 2)}"

    def partial_summary(self) -> str:
        """화면·로그 한 줄 — 단타용 1차 분할 익절 상태."""
        if not self.partial_tp:
            return "꺼짐"
        return (f"켜짐 · 2주 이상 보유가 평단 +{self.partial_tp_pct:.1f}% 도달 시 절반 익절 → "
                "남은 수량은 트레일링·본전 보호로")

    def buy_window_summary(self) -> str:
        """화면·로그 한 줄 — 집중 매수 시간대(신규 진입 전용 · 청산은 장중 내내)."""
        if not self.buy_window_enabled:
            return "꺼짐 · 장중 내내 신규 매수"
        return (f"켜짐 · {self.buy_window_start}~{self.buy_window_end} 에만 신규 매수 "
                "(손절·익절·트레일링 청산은 장중 내내)")

    def open_gap_summary(self) -> str:
        """화면·로그 한 줄 — 시초가 갭상승(+5% 이상) 추격 방지 필터."""
        if not self.open_gap_enabled or self.max_open_gap_pct <= 0:
            return "꺼짐 · 갭상승 종목도 추격 매수"
        return (f"켜짐 · 시가·현재가가 전일 종가 대비 +{self.max_open_gap_pct:.1f}% 이상이면 "
                "SKIP(gap_fail · 시초가 갭상승 과열)")

    def premarket_summary(self) -> str:
        """화면·로그 한 줄 — 장전 후보 미리 뽑기(08:30~09:00 · 주문 없음)."""
        if not self.premarket_enabled:
            return "꺼짐"
        return (f"켜짐 · {self.premarket_start}~{self.premarket_end} 전일 종가 기준 "
                f"관심 후보 상위 {self.premarket_top}개 준비 (장전 주문 없음 · "
                f"{self.premarket_interval_seconds:.0f}초마다 갱신)")

    # ── 파생 값 (안전장치) ───────────────────────────
    def supply_summary(self) -> str:
        """화면·로그 한 줄 — 수급 필터 상태."""
        if not self.supply_filter_enabled:
            return "꺼짐"
        return (f"켜짐 · 외국인·기관 {self.supply_lookback_days}일 순매수에 최대 "
                f"+{self.supply_bonus_points:.0f}점 · 거래정지 확인 "
                f"{str(self.supply_check_trading_status).lower()}")

    def dart_summary(self) -> str:
        """화면·로그 한 줄 — 공시 필터 상태(키는 마스킹)."""
        if not self.dart_filter_enabled:
            return "꺼짐"
        head = f"켜짐 · 최근 {self.dart_lookback_days}일"
        if self.dart_api_key:
            head += f" · OpenDART {mask(self.dart_api_key, 3)}"
        else:
            head += " · 키 없음(수동 목록만)"
        if self.disclosure_block:
            n = len([t for t in self.disclosure_block.replace("\n", ",").split(",") if t.strip()])
            head += f" · 수동 차단 {n}건"
        return head

    def econ_summary(self) -> str:
        """화면·로그 한 줄 — 경제캘린더 필터 상태."""
        if not self.econ_filter_enabled:
            return "꺼짐"
        action = {"warn": "경고만", "reduce": f"비중 {self.econ_reduce_pct:.0f}%로 축소", "hold": "신규 진입 보류"}.get(
            self.econ_caution_action, "경고만")
        return f"켜짐 · FOMC·미 CPI·고용·금통위 · {action}" + (" · 전날도 경고" if self.econ_prev_day else "")

    # ── 파생 값 (스캐너) ─────────────────────────────
    def volume_bonus_summary(self) -> str:
        """화면·로그 한 줄 — 거래량 3배↑ 양봉 스캐너 가산점 상태."""
        if not self.volume_bonus_enabled:
            return "꺼짐"
        return (f"켜짐 · 거래량 {self.volume_bonus_ratio:.1f}배 이상 + 양봉(종가>시가)이면 "
                f"팩터 점수에 +{self.volume_bonus_points:.0f}점 (스캐너 순위 전용)")

    def scanner_summary(self) -> str:
        """화면·로그 한 줄 — 스캐너 상태와 관심종목 요약."""
        if not self.scanner_enabled:
            return "꺼짐 (TOSS_SYMBOL 한 종목만)"
        if not self.watchlist:
            return "켜짐 · 관심종목 없음 → TOSS_SYMBOL 한 종목"
        names = ", ".join(it.label for it in self.watchlist[:3])
        more = f" 외 {len(self.watchlist) - 3}개" if len(self.watchlist) > 3 else ""
        return (f"켜짐 · 관심종목 {len(self.watchlist)}개 ({names}{more}) · "
                f"{self.scan_interval_seconds:.0f}초 간격 · 팩터 1등 진입")

    @property
    def watchlist_text(self) -> str:
        """WATCHLIST 환경변수에 그대로 넣을 문자열."""
        return watchlist_text(self.watchlist)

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
            trend_filter_enabled=_bool(get("TREND_FILTER_ENABLED"), True),
            trend_mode=normalize_trend_mode(get("TREND_MODE"), DEFAULT_TREND_MODE),
            volume_filter_enabled=_bool(get("VOLUME_FILTER_ENABLED"), True),
            volume_surge_ratio=max(0.1, _float(get("VOLUME_SURGE_RATIO"), 1.1)),
            volume_lookback_days=max(2, _int(get("VOLUME_LOOKBACK_DAYS"), 20)),
            trend_ma_short=max(2, _int(get("TREND_MA_SHORT"), 20)),
            trend_ma_mid=max(3, _int(get("TREND_MA_MID"), 60)),
            trend_ma_long=max(0, _int(get("TREND_MA_LONG"), 150)),
            qlib_factor_enabled=_bool(get("QLIB_FACTOR_ENABLED"), True),
            qlib_min_score=min(100.0, max(0.0, _float(get("QLIB_MIN_SCORE"), 50.0))),
            filter_cache_seconds=max(0.0, _float(get("FILTER_CACHE_SECONDS"), 300.0)),
            buy_window_enabled=_bool(get("BUY_WINDOW_ENABLED"), True),
            buy_window_start=_hhmm(get("BUY_WINDOW_START"), DEFAULT_BUY_WINDOW_START),
            buy_window_end=_hhmm(get("BUY_WINDOW_END"), DEFAULT_BUY_WINDOW_END),
            open_gap_enabled=_bool(get("OPEN_GAP_ENABLED"), True),
            max_open_gap_pct=max(0.0, _float(get("MAX_OPEN_GAP_PCT"), DEFAULT_MAX_OPEN_GAP_PCT)),
            premarket_enabled=_bool(get("PREMARKET_ENABLED"), True),
            premarket_start=_hhmm(get("PREMARKET_START"), DEFAULT_PREMARKET_START),
            premarket_end=_hhmm(get("PREMARKET_END"), DEFAULT_PREMARKET_END),
            premarket_top=max(1, min(20, _int(get("PREMARKET_TOP"), DEFAULT_PREMARKET_TOP))),
            premarket_interval_seconds=max(0.0, _float(get("PREMARKET_INTERVAL_SECONDS"), DEFAULT_PREMARKET_INTERVAL)),
            supply_filter_enabled=_bool(get("SUPPLY_FILTER_ENABLED"), True),
            supply_bonus_points=max(0.0, _float(get("SUPPLY_BONUS_POINTS"), 8.0)),
            supply_lookback_days=max(1, _int(get("SUPPLY_LOOKBACK_DAYS"), 5)),
            supply_cache_seconds=max(0.0, _float(get("SUPPLY_CACHE_SECONDS"), 900.0)),
            supply_check_trading_status=_bool(get("SUPPLY_CHECK_TRADING_STATUS"), True),
            shorts_avoid_enabled=_bool(get("SHORTS_AVOID_ENABLED"), True),
            shorts_avoid=(get("SHORTS_AVOID") or "").strip(),
            shorts_max_ratio=max(0.0, _float(get("SHORTS_MAX_RATIO"), 10.0)),
            shorts_data_file=(get("SHORTS_DATA_FILE") or "").strip(),
            shorts_data_url=(get("SHORTS_DATA_URL") or "").strip(),
            dart_filter_enabled=_bool(get("DART_FILTER_ENABLED"), True),
            dart_api_key=(get("DART_API_KEY") or "").strip(),
            dart_lookback_days=max(1, _int(get("DART_LOOKBACK_DAYS"), 7)),
            dart_cache_seconds=max(0.0, _float(get("DART_CACHE_SECONDS"), 1800.0)),
            disclosure_block=(get("DISCLOSURE_BLOCK") or "").strip(),
            econ_filter_enabled=_bool(get("ECON_FILTER_ENABLED"), True),
            econ_caution_action=(get("ECON_CAUTION_ACTION") or "warn").strip().lower(),
            econ_reduce_pct=min(100.0, max(5.0, _float(get("ECON_REDUCE_PCT"), 50.0))),
            econ_prev_day=_bool(get("ECON_PREV_DAY"), True),
            econ_events=(get("ECON_EVENTS") or "").strip(),
            guard_timeout_seconds=max(0.5, _float(get("GUARD_TIMEOUT_SECONDS"), 4.0)),
            scanner_enabled=_bool(get("SCANNER_ENABLED"), True),
            watchlist=_watchlist(get("WATCHLIST")),
            scan_interval_seconds=max(0.0, _float(get("SCAN_INTERVAL_SECONDS"), 180.0)),
            scan_request_interval=max(0.05, _float(get("SCAN_REQUEST_INTERVAL"), 0.15)),
            volume_bonus_enabled=_bool(get("VOLUME_BONUS_ENABLED"), True),
            volume_bonus_points=max(0.0, _float(get("VOLUME_BONUS_POINTS"), 6.0)),
            volume_bonus_ratio=max(0.0, _float(get("VOLUME_BONUS_RATIO"), 3.0)),
            trailing=_bool(get("TRAILING_STOP"), True),
            trailing_pct=abs(_float(get("TRAILING_PCT"), 1.2)),
            breakeven=_bool(get("BREAKEVEN_PROTECT"), True),
            breakeven_trigger_pct=abs(_float(get("BREAKEVEN_TRIGGER_PCT"), 1.5)),
            breakeven_buffer_pct=_float(get("BREAKEVEN_BUFFER_PCT"), 0.2),
            partial_tp=_bool(get("PARTIAL_TAKE_PROFIT"), True),
            partial_tp_pct=abs(_float(get("PARTIAL_TP_PCT"), 3.0)),
            poll_seconds=max(3.0, _float(get("POLL_SECONDS"), 20.0)),
            min_request_interval=max(0.05, _float(get("MIN_REQUEST_INTERVAL"), 0.15)),
            market_hours_only=_bool(get("MARKET_HOURS_ONLY"), True),
            close_before_minutes=max(0, _int(get("CLOSE_BEFORE_MINUTES"), 10)),
            fee_bps=_float(get("FEE_BPS"), 1.5),
            sell_tax_bps=_float(get("SELL_TAX_BPS"), 15.0),
            slippage_bps=_float(get("SLIPPAGE_BPS"), 5.0),
            state_dir=(get("STATE_DIR") or "state").strip(),
            telegram_enabled=_bool(get("TELEGRAM_ENABLED"), True),
            telegram_bot_token=(get("TELEGRAM_BOT_TOKEN") or "").strip(),
            telegram_chat_id=(get("TELEGRAM_CHAT_ID") or "").strip(),
        )
        s.validate()
        return s

    def state_path(self, name: str) -> Path:
        d = Path(self.state_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d / name
