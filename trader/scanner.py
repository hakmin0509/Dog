"""다종목 스캐너 (Watchlist Scanner) — 한 종목만 보지 않고 관심종목을 훑어 '지금 가장 좋은 한 종목'을 고른다.

왜 필요한가
- 지금까지 엔진은 `TOSS_SYMBOL` 한 종목만 봤다. 그 종목이 오늘 하락 추세면 필터가 진입을 막고,
  봇은 하루 종일 아무것도 하지 않는다. 종목 선택은 사람이 했고, 그 선택이 틀리면 규칙이 아무리 좋아도 소용이 없다.
- 그래서 매 사이클(기본 120초) 관심종목(WATCHLIST)을 순서대로 훑어, **필터를 통과한 종목 중
  qlib 팩터 점수가 가장 높은 하나**를 골라 그 종목으로 진입한다.

한 종목당 판단 순서 (요구사항 ①~④)
  ① 현재가 ≤ 1회 주문 한도(PER_ORDER_KRW) — 1주라도 살 수 있어야 후보. 넘으면 `price_over` 로 제외.
  ② 상승 추세 필터 — 현재가 > 20일선 > 60일선(가능하면 150일선 위). `filters.evaluate_trend`.
  ③ 거래량 급증 필터 — 오늘 거래량(장중이면 환산) ≥ 20일 평균 × 1.3. `filters.evaluate_volume`.
  ④ qlib 팩터 점수 0~100 — 모멘텀 40 · 효율 30 · 레인지 30. `filters.factor_score`.
  ②③④ 를 모두 통과한 종목만 후보가 되고, 그중 ④ 점수가 가장 높은 종목이 1등(winner)이다.
  (②③④ 의 판정 로직은 `filters.py` 한 곳에만 있다 — 스캐너는 그것을 종목마다 부르는 역할만 한다.)

지키는 선
- **보유 중이면 스캔하지 않는다.** 포지션이 있으면 그 종목의 익절·손절·트레일링·장마감 청산이 우선이다.
  (엔진이 `position().qty > 0` 이면 스캔을 건너뛴다 — `Engine._maybe_scan`.)
- rate-limit: 종목 사이에 `SCAN_REQUEST_INTERVAL`(기본 0.15초) 만큼 쉰다. 15종목이면 약 2.3초.
  일봉은 `FILTER_CACHE_SECONDS`(기본 300초) 동안 재사용하므로 실제 호출은 훨씬 적다.
- 조회 실패한 종목은 후보에서 빼되 **표에는 남긴다**(error). 한 종목의 오류로 스캔 전체를 세우지 않는다.
- 스캔은 네트워크 없이 검증할 수 있게 `quote`/`candles` 함수를 주입받는다(테스트·데모).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # 패키지 실행과 단독 실행(python bot.py)을 모두 지원
    from .filters import FilterDecision, evaluate, factor_score, now_kst
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import FilterDecision, evaluate, factor_score, now_kst

log = logging.getLogger("dog.scanner")

# ── 기본 관심종목 ─────────────────────────────────────
# 조건: ① 국내 유동성 상위(코스피 시가총액 상위권) ② 1회 주문 한도 5만 원으로 **1주 이상 살 수 있는 가격대**.
# 종목코드는 2026-12-11 종가 기준으로 확인했고, 그날 종가(원)를 주석으로 남긴다.
#   삼성전자(005930)·SK하이닉스(000660)·현대차(005380)·하나금융지주(086790, 114,000원)처럼
#   한 주가 5만 원을 넘는 종목은 기본 목록에서 뺐다 — 넣어 두면 매번 가격 조건에서 떨어져
#   순위표만 채운다. 비싼 종목을 넣고 싶으면 PER_ORDER_KRW·MAX_ORDER_KRW 를 함께 올리세요.
DEFAULT_WATCHLIST: Tuple[Tuple[str, str], ...] = (
    ("001440", "대한전선"),        # 20,350  전선·전력기기
    ("034020", "두산에너빌리티"),   # 47,750  원전·발전설비
    ("010140", "삼성중공업"),      # 15,530  조선
    ("015760", "한국전력"),        # 26,500  전력
    ("003490", "대한항공"),        # 31,300  항공
    ("011200", "HMM"),             # 23,800  해운
    ("035720", "카카오"),          # 30,350  인터넷
    ("032640", "LG유플러스"),      # 15,340  통신
    ("088350", "한화생명"),        #  3,690  보험
    ("316140", "우리금융지주"),    # 30,750  은행
    ("024110", "기업은행"),        # 18,370  은행
    ("175330", "JB금융지주"),      # 23,450  은행
    ("241560", "두산밥캣"),        # 46,400  건설기계
    ("047040", "대우건설"),        # 11,370  건설
    ("006800", "미래에셋증권"),    # 24,450  증권
)

# 2026-12-11 종가 (원) — 문서·데모 시세의 기준값. 실주문 판단에는 쓰이지 않는다(스캐너가 현재가를 조회한다).
DEFAULT_PRICES: Dict[str, float] = {
    "001440": 20_350,
    "034020": 47_750,
    "010140": 15_530,
    "015760": 26_500,
    "003490": 31_300,
    "011200": 23_800,
    "035720": 30_350,
    "032640": 15_340,
    "088350": 3_690,
    "316140": 30_750,
    "024110": 18_370,
    "175330": 23_450,
    "241560": 46_400,
    "047040": 11_370,
    "006800": 24_450,
}


# ── 관심종목 표기 ─────────────────────────────────────
@dataclass(frozen=True)
class WatchItem:
    """관심종목 한 줄 — 코드 6자리 + (선택) 이름."""

    code: str
    name: str = ""

    @property
    def label(self) -> str:
        return f"{self.name}({self.code})" if self.name else self.code

    def as_dict(self) -> Dict[str, str]:
        return {"code": self.code, "name": self.name}


def default_watchlist() -> List[WatchItem]:
    return [WatchItem(code, name) for code, name in DEFAULT_WATCHLIST]


def _clean_code(raw: Any) -> str:
    """'A001440', '001440 ' 같은 표기를 6자리 코드로 정리. 형식이 아니면 빈 문자열."""
    code = "".join(ch for ch in str(raw or "").upper() if ch.isalnum())
    if code.startswith("A") and len(code) == 7:      # 한국거래소 표기(A001440) 허용
        code = code[1:]
    return code if len(code) == 6 else ""


def parse_watchlist(text: Any) -> List[WatchItem]:
    """WATCHLIST 문자열 → 관심종목 목록.

    지원 표기 (쉼표 · 세미콜론 · 줄바꿈 · 공백 모두 구분자)
        001440:대한전선, 034020:두산에너빌리티
        001440=대한전선
        001440 034020 010140          # 코드만
    중복 코드는 처음 것만 남기고, 형식이 아닌 토큰은 조용히 버린다(경고 로그만).
    """
    if isinstance(text, WatchItem):
        return [text]
    if isinstance(text, (list, tuple, set)):
        items: List[WatchItem] = []
        for part in text:
            items.extend(parse_watchlist(part))
        return _dedupe(items)
    if text is None:
        return []

    out: List[WatchItem] = []
    for token in str(text).replace("\n", ",").replace(";", ",").replace("\t", ",").split(","):
        token = token.strip()
        if not token:
            continue
        name = ""
        for sep in (":", "=", "/"):
            if sep in token:
                left, _, right = token.partition(sep)
                # 이름:코드 순서로 쓴 경우도 받아 준다
                if _clean_code(left):
                    token, name = left.strip(), right.strip()
                else:
                    token, name = right.strip(), left.strip()
                break
        code = _clean_code(token)
        if not code:
            log.debug("관심종목 표기를 건너뜀: %r", token)
            continue
        out.append(WatchItem(code, name.strip()[:24]))
    return _dedupe(out)


def _dedupe(items: Iterable[WatchItem]) -> List[WatchItem]:
    """중복 코드는 하나로 — 앞의 항목이 기준이고, 이름이 비어 있으면 뒤에서 채운다."""
    seen: Dict[str, int] = {}
    out: List[WatchItem] = []
    for it in items:
        if it.code in seen:
            pos = seen[it.code]
            if not out[pos].name and it.name:
                out[pos] = WatchItem(out[pos].code, it.name)
            continue
        seen[it.code] = len(out)
        out.append(it)
    return out


def watchlist_text(items: Sequence[WatchItem]) -> str:
    """관심종목 목록 → .env 에 그대로 넣을 수 있는 문자열(`코드:이름`)."""
    return ",".join(f"{it.code}:{it.name}" if it.name else it.code for it in items)


# ── 후보 한 줄 ────────────────────────────────────────
@dataclass
class Candidate:
    """한 종목의 스캔 결과 — 순위표 한 줄과 같은 내용."""

    symbol: str
    name: str = ""
    price: float = 0.0
    ok: bool = False                  # ①~④ 모두 통과 = 후보
    code: str = ""                    # pass | price_over | trend_fail | volume_fail | factor_fail | multi_fail | error
    reason: str = ""
    affordable: bool = True
    trend_ok: bool = True
    volume_ok: bool = True
    factor_ok: bool = True
    factor_score: Optional[float] = None
    volume_ratio: Optional[float] = None
    ma_short: Optional[float] = None
    ma_mid: Optional[float] = None
    parts: Dict[str, float] = field(default_factory=dict)
    decision: Optional[FilterDecision] = None
    error: str = ""

    @property
    def label(self) -> str:
        return f"{self.name}({self.symbol})" if self.name else self.symbol

    @property
    def score(self) -> float:
        return float(self.factor_score) if self.factor_score is not None else -1.0

    @property
    def trend_label(self) -> str:
        if not self.affordable:
            return "—"
        return "통과" if self.trend_ok else "막힘"

    def sort_key(self) -> Tuple[float, float, str]:
        """1등 판정 — 팩터 점수 ↓, 동점이면 거래량 배수 ↓, 그다음 코드(결정적 순서)."""
        return (-self.score, -(self.volume_ratio or 0.0), self.symbol)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "price": round(float(self.price or 0), 2),
            "ok": self.ok,
            "code": self.code,
            "reason": self.reason,
            "affordable": self.affordable,
            "trend_ok": self.trend_ok,
            "volume_ok": self.volume_ok,
            "factor_ok": self.factor_ok,
            "factor_score": self.factor_score,
            "volume_ratio": self.volume_ratio,
            "ma_short": self.ma_short,
            "ma_mid": self.ma_mid,
            "parts": dict(self.parts),
            "error": self.error,
        }


@dataclass
class ScanResult:
    """한 번의 스캔 결과 — 순위표 + 1등 종목."""

    at: str = ""
    per_order_krw: int = 0
    candidates: List[Candidate] = field(default_factory=list)
    winner: Optional[Candidate] = None
    elapsed: float = 0.0
    skipped: str = ""

    @property
    def passers(self) -> List[Candidate]:
        return sorted([c for c in self.candidates if c.ok], key=lambda c: c.sort_key())

    @property
    def ranking(self) -> List[Candidate]:
        """후보 먼저(점수 순), 그다음 탈락 — 화면 표 순서."""
        passed = self.passers
        failed = sorted([c for c in self.candidates if not c.ok], key=lambda c: c.sort_key())
        return passed + failed

    def as_dict(self, top: int = 6) -> Dict[str, Any]:
        return {
            "at": self.at,
            "per_order_krw": self.per_order_krw,
            "elapsed": round(self.elapsed, 2),
            "skipped": self.skipped,
            "count": len(self.candidates),
            "passed": len(self.passers),
            "winner": self.winner.as_dict() if self.winner else None,
            "top": [c.as_dict() for c in self.ranking[:max(1, top)]],
        }


# ── 스캐너 ────────────────────────────────────────────
class Scanner:
    """관심종목을 훑어 1등 종목을 고른다 (순수 로직 — 네트워크는 주입받은 함수가 담당)."""

    def __init__(
        self,
        watchlist: Sequence[WatchItem],
        *,
        quote: Callable[[str], float],
        candles: Callable[[str], List[Dict[str, Any]]],
        trend_enabled: bool = True,
        volume_enabled: bool = True,
        factor_enabled: bool = True,
        volume_surge_ratio: float = 1.3,
        factor_min_score: float = 55.0,
        lookback: int = 20,
        ma_short: int = 20,
        ma_mid: int = 60,
        ma_long: int = 150,
        cache_seconds: float = 300.0,
        request_interval: float = 0.15,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = now_kst,
        request_sleep: bool = True,
    ) -> None:
        self.watchlist: List[WatchItem] = _dedupe(list(watchlist))
        self.quote = quote
        self.fetch_candles = candles
        self.trend_enabled = bool(trend_enabled)
        self.volume_enabled = bool(volume_enabled)
        self.factor_enabled = bool(factor_enabled)
        self.volume_surge_ratio = float(volume_surge_ratio)
        self.factor_min_score = float(factor_min_score)
        self.lookback = int(lookback)
        self.ma_short = int(ma_short)
        self.ma_mid = int(ma_mid)
        self.ma_long = int(ma_long)
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.request_interval = max(0.0, float(request_interval))
        self._sleep = sleep
        self._clock = clock
        self._now = now
        self.request_sleep = bool(request_sleep)   # 테스트에서는 끌 수 있다
        self._cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self.calls = 0                              # 조회한 종목 수(진단용)
        self.last: Optional[ScanResult] = None

    # ── 설정 ──
    @property
    def enabled(self) -> bool:
        return bool(self.watchlist)

    def candles_needed(self) -> int:
        return max(self.ma_long, self.ma_mid, self.lookback + 2, self.ma_short, 22) + 5

    def reset(self) -> None:
        self._cache.clear()

    # ── 일봉 (캐시) ──
    def _candles(self, symbol: str, force: bool = False) -> List[Dict[str, Any]]:
        hit = self._cache.get(symbol)
        if hit and not force and (self._clock() - hit[0]) < self.cache_seconds:
            return hit[1]
        rows = list(self.fetch_candles(symbol) or [])
        self._cache[symbol] = (self._clock(), rows)
        return rows

    # ── 판단 ──
    def evaluate_symbol(
        self,
        item: WatchItem,
        per_order_krw: int,
        *,
        now: Optional[datetime] = None,
        force: bool = False,
    ) -> Candidate:
        """한 종목을 ①~④ 순서로 판단한다. 네트워크·캐시 상태에 따라 예외를 던질 수 있다."""
        cand = Candidate(symbol=item.code, name=item.name)
        price = float(self.quote(item.code) or 0.0)
        cand.price = price
        if price <= 0:
            cand.ok = False
            cand.code = "error"
            cand.reason = "현재가를 받지 못했습니다"
            return cand

        candle_rows = self._candles(item.code, force=force)
        decision = evaluate(
            candle_rows,
            price,
            trend_enabled=self.trend_enabled,
            volume_enabled=self.volume_enabled,
            factor_enabled=self.factor_enabled,
            volume_surge_ratio=self.volume_surge_ratio,
            factor_min_score=self.factor_min_score,
            lookback=self.lookback,
            ma_short=self.ma_short,
            ma_mid=self.ma_mid,
            ma_long=self.ma_long,
            now=now,
        )
        cand.decision = decision
        cand.trend_ok = bool(decision.trend_ok)
        cand.volume_ok = bool(decision.volume_ok)
        cand.factor_ok = bool(decision.factor_ok)
        cand.volume_ratio = decision.volume_ratio
        cand.ma_short = decision.ma_short
        cand.ma_mid = decision.ma_mid
        cand.parts = dict(decision.factor_parts)
        # 팩터 필터를 꺼 두어도 순위는 매길 수 있어야 한다 — 표시·정렬용 점수는 따로 계산한다.
        score = decision.factor_score
        if score is None:
            try:
                score = factor_score(candle_rows, price, self.lookback, 0.0).get("score")
            except Exception:  # noqa: BLE001 - 점수 없이도 스캔은 계속
                score = None
        cand.factor_score = score

        # ① 1주라도 살 수 있는가
        cand.affordable = per_order_krw <= 0 or price <= per_order_krw
        if not cand.affordable:
            cand.ok = False
            cand.code = "price_over"
            cand.reason = (f"현재가 {price:,.0f}원 > 1회 한도 {per_order_krw:,}원 — 1주도 살 수 없음")
            return cand

        # ②③④ 필터
        cand.ok = bool(decision.ok)
        cand.code = decision.code
        cand.reason = decision.reason
        return cand

    def scan(
        self,
        per_order_krw: int,
        *,
        now: Optional[datetime] = None,
        force: bool = False,
    ) -> ScanResult:
        """관심종목 전체를 훑어 1등을 고른다. `force` 면 일봉 캐시를 무시하고 다시 받는다."""
        started = self._clock()
        when = now or self._now()
        res = ScanResult(
            at=when.strftime("%Y-%m-%d %H:%M:%S"),
            per_order_krw=int(per_order_krw),
        )
        if not self.watchlist:
            res.skipped = "관심종목이 비어 있습니다"
            self.last = res
            return res

        for i, item in enumerate(self.watchlist):
            if i and self.request_sleep and self.request_interval:
                self._sleep(self.request_interval)      # 종목 사이 rate-limit
            self.calls += 1
            try:
                cand = self.evaluate_symbol(item, int(per_order_krw), now=when, force=force)
            except Exception as e:  # noqa: BLE001 - 한 종목 오류로 스캔을 세우지 않는다
                log.warning("스캔 실패 %s: %s", item.code, e)
                cand = Candidate(symbol=item.code, name=item.name, ok=False,
                                 code="error", reason=f"조회 실패({e})", error=str(e))
            res.candidates.append(cand)

        passers = res.passers
        res.winner = passers[0] if passers else None
        if res.winner is None:
            res.skipped = "필터를 통과한 종목이 없습니다"
        res.elapsed = max(0.0, self._clock() - started)
        self.last = res
        return res


# ── 데모 시세 (오프라인) ──────────────────────────────
class DemoMarket:
    """네트워크 없이 `--demo --scan` 이 돌도록, 종목코드에서 만든 **결정적** 가격 경로를 준다.

    같은 코드는 언제나 같은 경로·같은 가격이 나온다(테스트·설명에 유용). 실제 시세가 아니다.
    """

    def __init__(self, base_prices: Optional[Dict[str, float]] = None, days: int = 200, seed: int = 20261215):
        self.base_prices = dict(base_prices or {})
        self.days = max(30, int(days))
        self.seed = int(seed)
        self._series: Dict[str, List[Dict[str, Any]]] = {}

    @staticmethod
    def _hash(text: str, seed: int) -> int:
        h = 2166136261 ^ (seed & 0xFFFFFFFF)
        for ch in text:
            h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
        return h

    def _build(self, symbol: str) -> List[Dict[str, Any]]:
        state = [self._hash(symbol, self.seed)]

        def rnd() -> float:
            state[0] = (state[0] * 1664525 + 1013904223) & 0xFFFFFFFF
            return state[0] / 4294967296.0

        start = float(self.base_prices.get(symbol) or (3_000 + rnd() * 40_000))
        drift = -0.0035 + rnd() * 0.007       # 하루 -0.35% ~ +0.35% — 상승·하락이 고르게 섞이게
        vol = 0.008 + rnd() * 0.012
        base_volume = 200_000 + rnd() * 3_000_000
        price = start
        rows: List[Dict[str, Any]] = []
        for d in range(self.days):
            shock = (rnd() - 0.5) * 2 * vol
            nxt = max(100.0, price * (1 + drift + shock))
            open_ = price
            close = nxt
            high = max(open_, close) * (1 + 0.002 + rnd() * 0.006)
            low = min(open_, close) * (1 - 0.002 - rnd() * 0.006)
            volume = base_volume * (0.6 + rnd() * 0.9)
            rows.append({"open": round(open_, 2), "high": round(high, 2), "low": round(low, 2),
                         "close": round(close, 2), "volume": round(volume, 0)})
            price = nxt
        # 마지막 봉 거래량은 오늘 봉 — 일부 종목은 급증(2배 이상)하도록 흔들어 둔다
        rows[-1]["volume"] = round(base_volume * (0.5 + rnd() * 2.2), 0)
        # 기준가가 있으면 '마지막 종가 = 그 가격'이 되도록 전체 경로를 맞춘다(표시가 현실과 가깝게)
        target = self.base_prices.get(symbol)
        if target and rows and rows[-1]["close"] > 0:
            k = float(target) / rows[-1]["close"]
            for r in rows:
                for key in ("open", "high", "low", "close"):
                    r[key] = round(max(1.0, r[key] * k), 2)
        return rows

    def candles(self, symbol: str, count: int = 0) -> List[Dict[str, Any]]:
        rows = self._series.get(symbol)
        if rows is None:
            rows = self._build(symbol)
            self._series[symbol] = rows
        return rows[-count:] if count and len(rows) > count else list(rows)

    def price(self, symbol: str) -> float:
        return float(self.candles(symbol)[-1]["close"])


# ── 엔진·CLI 에 붙이는 공장 함수 ──────────────────────
def build_scanner(settings, broker: Any = None, *, demo: bool = False,
                  sleep: Callable[[float], None] = time.sleep) -> Optional[Scanner]:
    """Settings(+브로커)로 스캐너를 만든다. 관심종목이 없으면 None.

    · 토스 브로커(TossBroker) → 실시세: `client.price` / `client.candles`
    · demo 이거나 브로커가 없을 때 → DemoMarket(결정적 가상 시세)
    """
    items = list(getattr(settings, "watchlist", None) or [])
    if not items:
        return None

    params = dict(
        trend_enabled=bool(getattr(settings, "trend_filter_enabled", True)),
        volume_enabled=bool(getattr(settings, "volume_filter_enabled", True)),
        factor_enabled=bool(getattr(settings, "qlib_factor_enabled", True)),
        volume_surge_ratio=float(getattr(settings, "volume_surge_ratio", 1.3)),
        factor_min_score=float(getattr(settings, "qlib_factor_min_score", getattr(settings, "qlib_min_score", 55.0))),
        lookback=int(getattr(settings, "volume_lookback_days", 20)),
        ma_short=int(getattr(settings, "trend_ma_short", 20)),
        ma_mid=int(getattr(settings, "trend_ma_mid", 60)),
        ma_long=int(getattr(settings, "trend_ma_long", 150)),
        cache_seconds=float(getattr(settings, "filter_cache_seconds", 300.0)),
        request_interval=float(getattr(settings, "scan_request_interval", 0.15)),
        sleep=sleep,
    )

    client = getattr(broker, "client", None) if broker is not None else None
    if client is not None and not demo:
        count = max(params["ma_long"], params["ma_mid"], params["lookback"] + 2, 22) + 5
        return Scanner(
            items,
            quote=lambda symbol: client.price(symbol),
            candles=lambda symbol: client.candles(symbol, "1d", count),
            **params,
        )

    market = DemoMarket(base_prices=dict(DEFAULT_PRICES))
    return Scanner(
        items,
        quote=market.price,
        candles=lambda symbol: market.candles(symbol),
        **params,
    )
