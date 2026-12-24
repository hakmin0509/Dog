"""다종목 스캐너 (Watchlist Scanner) — 한 종목만 보지 않고 관심종목을 훑어 '지금 가장 좋은 한 종목'을 고른다.

왜 필요한가
- 지금까지 엔진은 `TOSS_SYMBOL` 한 종목만 봤다. 그 종목이 오늘 하락 추세면 필터가 진입을 막고,
  봇은 하루 종일 아무것도 하지 않는다. 종목 선택은 사람이 했고, 그 선택이 틀리면 규칙이 아무리 좋아도 소용이 없다.
- 그래서 매 사이클(기본 180초) 관심종목(WATCHLIST, 기본 52종목)을 순서대로 훑어, **필터를 통과한 종목 중
  (qlib 팩터 점수 + 가산점)이 가장 높은 하나**를 골라 그 종목으로 진입한다.

한 종목당 판단 순서 (요구사항 ①~④)
  ① 현재가 ≤ 1회 주문 한도(PER_ORDER_KRW) — 1주라도 살 수 있어야 후보. 넘으면 `price_over` 로 제외.
  ② 상승 추세 필터 — 기본(TREND_MODE=above_short_mid)은 현재가 > 20일선 그리고 현재가 > 60일선
     (TREND_MODE=strict 면 현재가 > 20일선 > 60일선 + 150일선 위). `filters.evaluate_trend`.
  ③ 거래량 급증 필터 — 오늘 거래량(장중이면 환산) ≥ 20일 평균 × 1.1. `filters.evaluate_volume`.
  ④ qlib 팩터 점수 0~100 — 모멘텀 40 · 효율 30 · 레인지 30, 기준 50점. `filters.factor_score`.
  ②③④ 를 모두 통과한 종목만 후보가 되고, 그중 ④ 점수가 가장 높은 종목이 1등(winner)이다.
  (②③④ 의 판정 로직은 `filters.py` 한 곳에만 있다 — 스캐너는 그것을 종목마다 부르는 역할만 한다.)
  ⑤ 안전장치(`guards.py`) — DART 악재 공시·거래정지·공매도 경고면 제외하고, 외국인·기관 순매수면
     팩터 점수에 **가산점**을 더해 순위를 정한다(`SUPPLY_BONUS_POINTS`, 기본 최대 +8점).
     조회 실패는 제외가 아니라 '판단 보류'다 — API 한 번 끊겼다고 후보를 버리지 않는다.
  ⑥ 거래량 3배↑ 양봉 가산점 — 통과 종목의 **순위 점수**에만 더한다(필터·손절 규칙은 그대로).
     오늘 거래량(장중 환산)이 20일 평균의 `VOLUME_BONUS_RATIO`(기본 3.0)배 이상이면서
     당일 봉이 양봉(현재가 > 시가)이면 +`VOLUME_BONUS_POINTS`(기본 6점).

지키는 선
- **보유 중이면 스캔하지 않는다.** 포지션이 있으면 그 종목의 익절·손절·트레일링·장마감 청산이 우선이다.
  (엔진이 `position().qty > 0` 이면 스캔을 건너뛴다 — `Engine._maybe_scan`.)
- rate-limit: 종목 사이에 `SCAN_REQUEST_INTERVAL`(기본 0.15초) 만큼 쉰다. 52종목이면 약 7.8초.
  일봉은 `FILTER_CACHE_SECONDS`(기본 300초) 동안 재사용하므로 실제 호출은 훨씬 적다.
  한 바퀴가 7.5초이므로 스캔 주기(`SCAN_INTERVAL_SECONDS`, 기본 180초)는 호출 점유율 4% 수준으로
  토스 429 한도에 여유가 있다(종목 수 × 간격이 주기의 절반을 넘으면 설정 검증이 경고한다).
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
    from .filters import (
        FilterDecision,
        evaluate,
        evaluate_open_gap,
        evaluate_volume_bonus,
        factor_score,
        gap_context_from_candles,
        now_kst,
    )
    from .guards import SymbolGuard
    from .supply import ShortsWatch
    from .disclosure import DartDisclosure, parse_block_list
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import (
        FilterDecision,
        evaluate,
        evaluate_open_gap,
        evaluate_volume_bonus,
        factor_score,
        gap_context_from_candles,
        now_kst,
    )
    from guards import SymbolGuard
    from supply import ShortsWatch
    from disclosure import DartDisclosure, parse_block_list

log = logging.getLogger("dog.scanner")

# ── 기본 관심종목 (52종목) ───────────────────────────
# 조건: ① 코스피·코스닥 주요 섹터의 유동성 종목(일 거래대금 20억 원 이상이 대부분)
#       ② 1회 주문 한도 5만 원으로 **1주 이상 살 수 있는 가격대**(종가 50,000원 이하).
# 종목코드·종목명·종가는 2026-12-14 종가를 네이버 금융과 야후 파이낸스 두 곳에서 교차 확인했다
#   (두 곳 종가 차이는 1.5% 안쪽 — 애프터마켓·호가 차이). 각 줄 끝 주석이 그날 종가(원)와 섹터다.
#   2026-12-18 추가한 방산 2종목(비츠로셀 082920 · RF머트리얼즈 327260)은 2026-12-18 종가를
#   네이버 금융·다음 금융에서 교차 확인한 값이다 — 1회 5만 원으로 1주 이상 살 수 있고 거래대금이
#   각각 42억·257억 원으로 유동성이 있다(한국항공우주 96,900원·LIG 391,500원·현대로템 68,000원·
#   한화시스템 67,200원·풍산 52,600원·RFHIC 80,900원은 5만 원을 넘어 제외).
#   삼성전자(005930)·SK하이닉스(000660)·현대차(005380)·하나금융지주(086790)·한화오션(042660, 51,400원)처럼
#   한 주가 5만 원을 넘는 종목은 기본 목록에서 뺐다 — 넣어 두면 매번 가격 조건에서 떨어져
#   순위표만 채운다. 비싼 종목을 넣고 싶으면 PER_ORDER_KRW·MAX_ORDER_KRW 를 함께 올리세요.
# 섹터 구성(52종목): 전력·전선·원전 4 · 조선·기자재 3 · 방산 3 · 반도체·소부장 5 · 2차전지 3 ·
#   금융 8 · 통신 2 · 건설 3 · 해운 2 · 항공 3 · IT·인터넷·게임 4 · 엔터 2 · 바이오 2 ·
#   자동차부품 2 · 철강 1 · 디스플레이 1 · 에너지 1 · 미디어·지주·기계 3
DEFAULT_WATCHLIST: Tuple[Tuple[str, str], ...] = (
    # 전력 · 전선 · 원전 · 발전정비
    ("001440", "대한전선"),        # 20,450  전력·전선
    ("015760", "한국전력"),        # 28,050  전력
    ("051600", "한전KPS"),         # 36,550  발전정비
    ("034020", "두산에너빌리티"),   # 48,250  원전·발전설비
    # 조선 · 기자재
    ("010140", "삼성중공업"),      # 15,570  조선
    ("082740", "한화엔진"),        # 28,600  조선기자재·방산엔진
    ("071970", "HD현대마린엔진"),  # 39,600  조선기자재
    # 방산
    ("003570", "SNT다이내믹스"),   # 31,150  방산
    ("082920", "비츠로셀"),        # 23,900  방산 특수전지 · 유도무기 열전지 (2026-12-18 종가)
    ("327260", "RF머트리얼즈"),    # 35,900  방산 반도체 패키지 · 군용 레이더/천광 레이저 (2026-12-18 종가)
    # 반도체 · 소부장
    ("403870", "HPSP"),            # 40,700  반도체장비
    ("067310", "하나마이크론"),    # 22,300  반도체후공정
    ("036540", "SFA반도체"),       #  8,210  반도체후공정
    ("005290", "동진쎄미켐"),      # 33,550  반도체소재
    ("183300", "코미코"),          # 15,800  반도체부품
    # 2차전지
    ("020150", "롯데에너지머티리얼즈"),  # 47,700  이차전지 소재
    ("005070", "코스모신소재"),    # 36,250  이차전지 소재
    ("137400", "피엔티"),          # 27,250  이차전지 장비
    # 금융 (은행 · 인터넷은행 · 증권 · 보험)
    ("316140", "우리금융지주"),    # 30,500  은행
    ("175330", "JB금융지주"),      # 23,400  은행
    ("024110", "기업은행"),        # 18,580  은행
    ("323410", "카카오뱅크"),      # 22,250  인터넷은행
    ("006800", "미래에셋증권"),    # 24,300  증권
    ("005940", "NH투자증권"),      # 24,950  증권
    ("001450", "현대해상"),        # 36,400  보험
    ("088350", "한화생명"),        #  3,635  보험
    # 통신
    ("030200", "KT"),              # 45,900  통신
    ("032640", "LG유플러스"),      # 15,320  통신
    # 건설
    ("047040", "대우건설"),        # 11,540  건설
    ("006360", "GS건설"),          # 30,350  건설
    ("375500", "DL이앤씨"),        # 48,350  건설
    # 해운
    ("011200", "HMM"),             # 23,200  해운
    ("028670", "팬오션"),          #  5,340  해운
    # 항공
    ("003490", "대한항공"),        # 33,050  항공
    ("089590", "제주항공"),        # 10,630  항공
    ("272450", "진에어"),          #  9,600  항공
    # IT · 인터넷 · 게임
    ("035720", "카카오"),          # 31,900  인터넷
    ("251270", "넷마블"),          # 32,450  게임
    ("293490", "카카오게임즈"),    # 13,000  게임
    ("078340", "컴투스"),          # 31,750  게임
    # 엔터
    ("035900", "JYP Ent."),        # 48,850  엔터
    ("122870", "와이지엔터테인먼트"),  # 49,600  엔터
    # 바이오
    ("028300", "HLB"),             # 27,500  바이오
    ("068760", "셀트리온제약"),    # 42,350  바이오
    # 자동차부품
    ("204320", "HL만도"),          # 39,750  자동차부품
    ("018880", "한온시스템"),      #  3,545  자동차부품
    # 철강 · 소재
    ("004020", "현대제철"),        # 30,200  철강
    # 디스플레이
    ("034220", "LG디스플레이"),    #  7,020  디스플레이
    # 에너지 · 유틸리티
    ("036460", "한국가스공사"),    # 36,650  에너지
    # 미디어 · 지주 · 건설기계
    ("079160", "CJ CGV"),          #  5,810  미디어
    ("001120", "LX인터내셔널"),    # 35,200  지주·무역
    ("241560", "두산밥캣"),        # 48,150  건설기계
)

# 2026-12-14 종가 (원) — 문서·데모 시세의 기준값. 실주문 판단에는 쓰이지 않는다(스캐너가 현재가를 조회한다).
DEFAULT_PRICES: Dict[str, float] = {
    "001440": 20_450,
    "015760": 28_050,
    "051600": 36_550,
    "034020": 48_250,
    "010140": 15_570,
    "082740": 28_600,
    "071970": 39_600,
    "003570": 31_150,
    "082920": 23_900,
    "327260": 35_900,
    "403870": 40_700,
    "067310": 22_300,
    "036540": 8_210,
    "005290": 33_550,
    "183300": 15_800,
    "020150": 47_700,
    "005070": 36_250,
    "137400": 27_250,
    "316140": 30_500,
    "175330": 23_400,
    "024110": 18_580,
    "323410": 22_250,
    "006800": 24_300,
    "005940": 24_950,
    "001450": 36_400,
    "088350": 3_635,
    "030200": 45_900,
    "032640": 15_320,
    "047040": 11_540,
    "006360": 30_350,
    "375500": 48_350,
    "011200": 23_200,
    "028670": 5_340,
    "003490": 33_050,
    "089590": 10_630,
    "272450": 9_600,
    "035720": 31_900,
    "251270": 32_450,
    "293490": 13_000,
    "078340": 31_750,
    "035900": 48_850,
    "122870": 49_600,
    "028300": 27_500,
    "068760": 42_350,
    "204320": 39_750,
    "018880": 3_545,
    "004020": 30_200,
    "034220": 7_020,
    "036460": 36_650,
    "079160": 5_810,
    "001120": 35_200,
    "241560": 48_150,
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
    bonus: float = 0.0                 # 수급 가산점 (팩터 점수에 더한다)
    volume_bonus: float = 0.0          # 거래량 3배↑ 양봉 가산점 (팩터 점수에 더한다)
    supply_label: str = "—"            # '순매수 +6.0' 같은 표시
    volume_bonus_reason: str = ""      # '거래량 3.20배 ≥ 3.0배 + 양봉 → 가산 +6점'
    gap_pct: Optional[float] = None    # 전일 종가 대비 갭 (시가·현재가 중 큰 쪽, %)
    open_gap_pct: Optional[float] = None    # 당일 시가 갭 (%)
    price_gap_pct: Optional[float] = None   # 현재가 등락률 (%)
    guard: Optional[SymbolGuard] = None
    error: str = ""

    @property
    def label(self) -> str:
        return f"{self.name}({self.symbol})" if self.name else self.symbol

    @property
    def score(self) -> float:
        return float(self.factor_score) if self.factor_score is not None else -1.0

    @property
    def total_bonus(self) -> float:
        """수급 가산점 + 거래량 3배↑ 양봉 가산점."""
        return float(self.bonus or 0.0) + float(self.volume_bonus or 0.0)

    @property
    def volume_bonus_label(self) -> str:
        """'거래량 3배↑ 양봉 +6점' — 가산점이 있을 때만."""
        return f"거래량 3배↑ 양봉 +{self.volume_bonus:.0f}점" if self.volume_bonus else ""

    @property
    def total_score(self) -> float:
        """순위를 정하는 점수 — 팩터 점수 + 수급 가산점 + 거래량 3배↑ 양봉 가산점."""
        base = float(self.factor_score) if self.factor_score is not None else 0.0
        return base + self.total_bonus

    @property
    def trend_label(self) -> str:
        if not self.affordable:
            return "—"
        return "통과" if self.trend_ok else "막힘"

    def sort_key(self) -> Tuple[float, float, str]:
        """1등 판정 — (팩터+수급+거래량 3배↑ 양봉) ↓, 동점이면 거래량 배수 ↓, 그다음 코드(결정적 순서)."""
        return (-self.total_score, -(self.volume_ratio or 0.0), self.symbol)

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
            "bonus": round(float(self.bonus or 0.0), 1),
            "volume_bonus": round(float(self.volume_bonus or 0.0), 1),
            "volume_bonus_label": self.volume_bonus_label,
            "volume_bonus_reason": self.volume_bonus_reason,
            "total_bonus": round(self.total_bonus, 1),
            "total_score": round(self.total_score, 1),
            "volume_ratio": self.volume_ratio,
            "ma_short": self.ma_short,
            "ma_mid": self.ma_mid,
            "parts": dict(self.parts),
            "gap_pct": self.gap_pct,
            "open_gap_pct": self.open_gap_pct,
            "price_gap_pct": self.price_gap_pct,
            "supply": self.guard.supply.as_dict() if (self.guard and self.guard.supply) else None,
            "disclosure": (self.guard.disclosure.reason if (self.guard and self.guard.disclosure) else ""),
            "shorts": (self.guard.shorts.reason if (self.guard and self.guard.shorts) else ""),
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
        gap_blocked = sum(1 for c in self.candidates if c.code == "gap_fail")
        return {
            "at": self.at,
            "per_order_krw": self.per_order_krw,
            "elapsed": round(self.elapsed, 2),
            "skipped": self.skipped,
            "count": len(self.candidates),
            "passed": len(self.passers),
            "gap_blocked": gap_blocked,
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
        volume_surge_ratio: float = 1.1,
        factor_min_score: float = 50.0,
        trend_mode: str = "above_short_mid",
        lookback: int = 20,
        ma_short: int = 20,
        ma_mid: int = 60,
        ma_long: int = 150,
        cache_seconds: float = 300.0,
        request_interval: float = 0.15,
        guards: Any = None,
        bonus_max: float = 8.0,
        volume_bonus_points: float = 6.0,
        volume_bonus_ratio: float = 3.0,
        open_gap_enabled: bool = True,
        max_open_gap_pct: float = 5.0,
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
        self.trend_mode = str(trend_mode or "above_short_mid")
        self.lookback = int(lookback)
        self.ma_short = int(ma_short)
        self.ma_mid = int(ma_mid)
        self.ma_long = int(ma_long)
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.request_interval = max(0.0, float(request_interval))
        self.guards = guards          # GuardSet — 없으면 ⑤ 단계를 건너뛴다(기존 동작 그대로)
        self.bonus_max = float(bonus_max)
        self.volume_bonus_points = max(0.0, float(volume_bonus_points or 0.0))
        self.volume_bonus_ratio = float(volume_bonus_ratio or 0.0)
        self.open_gap_enabled = bool(open_gap_enabled)
        self.max_open_gap_pct = max(0.0, float(max_open_gap_pct or 0.0))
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
            trend_mode=self.trend_mode,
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

        # ①-2 시초가 갭상승(+5% 이상) 추격 방지 — 시가·현재가가 전일 종가 대비 +5% 이상이면 SKIP
        if self.open_gap_enabled and self.max_open_gap_pct > 0:
            prev_close, day_open = gap_context_from_candles(candle_rows)
            gap = evaluate_open_gap(price, prev_close, day_open, enabled=True,
                                    max_gap_pct=self.max_open_gap_pct)
            cand.gap_pct = gap.gap_pct
            cand.open_gap_pct = gap.open_gap_pct
            cand.price_gap_pct = gap.price_gap_pct
            if gap.blocked:
                cand.ok = False
                cand.code = "gap_fail"
                cand.reason = gap.reason
                return cand

        # ②③④ 필터
        cand.ok = bool(decision.ok)
        cand.code = decision.code
        cand.reason = decision.reason

        # ⑤ 안전장치 — DART 악재 공시·거래정지·공매도 경고로 제외, 외국인·기관 순매수면 가산점
        if self.guards is not None:
            try:
                g = self.guards.check_symbol(item.code, item.name, force=force)
                cand.guard = g
                cand.bonus = max(0.0, min(self.bonus_max, float(g.bonus or 0.0)))
                cand.supply_label = g.supply_label
                if not g.ok:
                    cand.ok = False
                    cand.code = g.code_name
                    cand.reason = g.reason
                    return cand
                if g.reason and cand.ok:
                    cand.reason = (cand.reason + " · " + g.reason) if cand.reason else g.reason
            except Exception as e:  # noqa: BLE001 - 안전장치 오류로 스캔을 세우지 않는다
                log.warning("안전장치 확인 실패 %s: %s", item.code, e)
                cand.guard = None

        # ⑥ 거래량 3배↑ + 양봉 가산점 — 통과 종목의 순위 점수에만 더한다(필터·손절은 그대로)
        if cand.ok and self.volume_bonus_points > 0 and self.volume_bonus_ratio > 0:
            try:
                vb = evaluate_volume_bonus(
                    candle_rows,
                    price,
                    ratio=decision.volume_ratio if decision is not None else None,
                    threshold=self.volume_bonus_ratio,
                    points=self.volume_bonus_points,
                    lookback=self.lookback,
                    now=now,
                )
            except Exception as e:  # noqa: BLE001 - 가산점 오류로 스캔을 세우지 않는다
                log.debug("거래량 3배↑ 양봉 가산점 계산 실패 %s: %s", item.code, e)
                vb = None
            if vb and vb.get("ok"):
                cand.volume_bonus = float(vb.get("points") or 0.0)
                cand.volume_bonus_reason = str(vb.get("reason") or "")
                if cand.volume_bonus_reason:
                    cand.reason = (cand.reason + " · " + cand.volume_bonus_reason) if cand.reason else cand.volume_bonus_reason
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

    def guard_state(self) -> Dict[str, Any]:
        """status.json 에 실을 안전장치 상태."""
        if self.guards is None:
            return {"enabled": False}
        try:
            return {"enabled": True, **(self.guards.as_dict() or {})}
        except Exception as e:  # noqa: BLE001
            return {"enabled": True, "error": str(e)}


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
        # 마지막 봉 거래량은 오늘 봉 — 일부 종목은 급증(2~4배)하도록 흔들어 둔다
        # (거래량 3배↑ 양봉 가산점도 데모에서 확인할 수 있게 3배 이상이 몇 종목 나온다)
        rows[-1]["volume"] = round(base_volume * (0.5 + rnd() * 3.5), 0)
        # 일부 종목은 시초가가 전일 종가 대비 +5% 이상 갭상승으로 열린 것으로 만든다 —
        # 시초가 갭상승 추격 방지(SKIP gap_fail)를 데모에서도 확인할 수 있게.
        if len(rows) >= 2 and rnd() < 0.12:
            gap_open = round(rows[-2]["close"] * (1.0 + 0.055 + rnd() * 0.03), 2)
            rows[-1]["open"] = gap_open
            rows[-1]["high"] = max(rows[-1]["high"], gap_open)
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
                  sleep: Callable[[float], None] = time.sleep,
                  guards: Any = None) -> Optional[Scanner]:
    """Settings(+브로커)로 스캐너를 만든다. 관심종목이 없으면 None.

    · 토스 브로커(TossBroker) → 실시세: `client.price` / `client.candles`
    · demo 이거나 브로커가 없을 때 → DemoMarket(결정적 가상 시세)
    · 안전장치(수급·공시·경제캘린더)는 `guards.build_guards` 가 settings 로 만든다.
    """
    try:
        from .guards import build_guards
    except ImportError:  # pragma: no cover - 단독 실행 경로
        from guards import build_guards

    items = list(getattr(settings, "watchlist", None) or [])
    if not items:
        return None

    params = dict(
        trend_enabled=bool(getattr(settings, "trend_filter_enabled", True)),
        volume_enabled=bool(getattr(settings, "volume_filter_enabled", True)),
        factor_enabled=bool(getattr(settings, "qlib_factor_enabled", True)),
        volume_surge_ratio=float(getattr(settings, "volume_surge_ratio", 1.1)),
        factor_min_score=float(getattr(settings, "qlib_factor_min_score", getattr(settings, "qlib_min_score", 50.0))),
        trend_mode=str(getattr(settings, "trend_mode", "above_short_mid") or "above_short_mid"),
        lookback=int(getattr(settings, "volume_lookback_days", 20)),
        ma_short=int(getattr(settings, "trend_ma_short", 20)),
        ma_mid=int(getattr(settings, "trend_ma_mid", 60)),
        ma_long=int(getattr(settings, "trend_ma_long", 150)),
        cache_seconds=float(getattr(settings, "filter_cache_seconds", 300.0)),
        request_interval=float(getattr(settings, "scan_request_interval", 0.15)),
        guards=guards if guards is not None else build_guards(settings, demo=demo),
        bonus_max=float(getattr(settings, "supply_bonus_points", 8.0) or 0.0)
        if bool(getattr(settings, "supply_filter_enabled", True)) else 0.0,
        volume_bonus_points=float(getattr(settings, "volume_bonus_points", 6.0) or 0.0)
        if bool(getattr(settings, "volume_bonus_enabled", True)) else 0.0,
        volume_bonus_ratio=float(getattr(settings, "volume_bonus_ratio", 3.0) or 0.0),
        open_gap_enabled=bool(getattr(settings, "open_gap_enabled", True)),
        max_open_gap_pct=float(getattr(settings, "max_open_gap_pct", 5.0) or 0.0),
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
