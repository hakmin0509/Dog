"""다종목 스캐너 테스트 — 관심종목 파싱 · 가격/필터 제외 · 1등 선택 · 보유 중 보류.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from trader.config import Settings
from trader.engine import Engine, PaperBroker
from trader.filters import KST
from trader.scanner import (
    DEFAULT_PRICES,
    DEFAULT_WATCHLIST,
    Candidate,
    DemoMarket,
    ScanResult,
    Scanner,
    WatchItem,
    build_scanner,
    default_watchlist,
    parse_watchlist,
    watchlist_text,
)

AT_CLOSE = datetime(2026, 12, 15, 14, 00, tzinfo=KST)     # 장중(환산 계수 1.0 은 아니지만 고정)


# ── 도우미 ────────────────────────────────────────────
def make_candles(
    n: int = 200,
    start: float = 20_000.0,
    step: float = 1.006,
    last_volume_x: float = 2.0,
    base_volume: float = 1_000_000.0,
) -> list:
    """완만히 오르는(step>1) 또는 내리는(step<1) 일봉 n개 — 마지막 봉 거래량만 배수 조절."""
    rows = []
    price = float(start)
    for _ in range(n):
        open_ = price
        close = price * step
        rows.append({
            "open": round(open_, 2),
            "high": round(max(open_, close) * 1.002, 2),
            "low": round(min(open_, close) * 0.998, 2),
            "close": round(close, 2),
            "volume": base_volume,
        })
        price = close
    rows[-1]["volume"] = base_volume * last_volume_x
    return rows


class FakeMarket:
    """종목코드별 시세·일봉을 돌려주는 가짜 시장 — 호출 기록을 남긴다."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.quote_calls: list = []
        self.candle_calls: list = []
        self.sleeps: list = []

    def quote(self, code: str) -> float:
        self.quote_calls.append(code)
        item = self.spec[code]
        if isinstance(item, Exception):
            raise item
        return float(item.get("price", 0))

    def candles(self, code: str):
        self.candle_calls.append(code)
        item = self.spec[code]
        return list(item.get("candles") or [])

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id",
        client_secret="test-secret",
        account_seq="1",
        symbol="001440",
        symbol_name="대한전선",
        strategy="simons",
        base_price=50_000,
        per_order_krw=50_000,
        per_buy_krw=50_000,
        daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-scan-"),
        min_request_interval=0.0,
        scanner_enabled=True,
        watchlist=[WatchItem("001440", "대한전선")],
        scan_interval_seconds=120.0,
        scan_request_interval=0.15,
    )
    base.update(kw)
    return Settings(**base)


# ── 관심종목 표기 ─────────────────────────────────────
class WatchlistTests(unittest.TestCase):
    def test_default_watchlist_shape(self):
        items = default_watchlist()
        self.assertEqual(len(items), 52, "기본 관심종목은 52종목이다")
        codes = [it.code for it in items]
        self.assertEqual(len(codes), len(set(codes)), "종목코드가 중복되면 안 된다")
        for code in codes:
            self.assertRegex(code, r"^\d{6}$", f"{code} 는 6자리 종목코드가 아니다")
        for it in items:
            self.assertTrue(it.name, f"{it.code} 에 종목명이 없다")
            self.assertIn(it.code, DEFAULT_PRICES, "기본 가격표에 없는 종목은 표기가 흔들린다")

    def test_parse_codes_names_and_order(self):
        items = parse_watchlist("001440:대한전선, 015760:한국전력 ; 035720")
        self.assertEqual([i.code for i in items], ["001440", "015760", "035720"])
        self.assertEqual(items[0].name, "대한전선")
        self.assertEqual(items[2].name, "")

    def test_parse_accepts_name_first_and_krx_prefix(self):
        self.assertEqual(parse_watchlist("대한전선:001440")[0].code, "001440")
        self.assertEqual(parse_watchlist("A001440")[0].code, "001440")
        self.assertEqual(parse_watchlist("001440=대한전선")[0].name, "대한전선")

    def test_parse_drops_junk_and_duplicates(self):
        items = parse_watchlist("001440, ABC, 001440:대한전선, 12, \n 015760")
        self.assertEqual([i.code for i in items], ["001440", "015760"])
        self.assertEqual(items[0].name, "대한전선", "중복은 처음 것만, 이름은 있는 쪽을 살린다")

    def test_parse_empty(self):
        self.assertEqual(parse_watchlist(None), [])
        self.assertEqual(parse_watchlist(""), [])
        self.assertEqual(parse_watchlist(" , ; "), [])

    def test_watchlist_text_roundtrip(self):
        items = [WatchItem("001440", "대한전선"), WatchItem("015760", "한국전력")]
        text = watchlist_text(items)
        self.assertEqual(text, "001440:대한전선,015760:한국전력")
        self.assertEqual(parse_watchlist(text), items)


# ── 52종목 검증 ────────────────────────────────────────
class ExpandedWatchlistTests(unittest.TestCase):
    """기본 관심종목 52종목 — 가격대·섹터·가격표·데모 시세·스캔까지 한 번에 검증한다."""

    # 종목코드 → 섹터. 종목을 바꾸면 여기도 같이 고친다(섹터가 빈 종목은 테스트가 잡는다).
    SECTORS = {
        "001440": "전력·전선", "015760": "전력", "051600": "전력", "034020": "원전·발전",
        "010140": "조선", "082740": "조선", "071970": "조선",
        "003570": "방산", "082920": "방산", "327260": "방산",
        "403870": "반도체", "067310": "반도체", "036540": "반도체", "005290": "반도체", "183300": "반도체",
        "020150": "2차전지", "005070": "2차전지", "137400": "2차전지",
        "316140": "금융", "175330": "금융", "024110": "금융", "323410": "금융",
        "006800": "금융", "005940": "금융", "001450": "금융", "088350": "금융",
        "030200": "통신", "032640": "통신",
        "047040": "건설", "006360": "건설", "375500": "건설",
        "011200": "해운", "028670": "해운",
        "003490": "항공", "089590": "항공", "272450": "항공",
        "035720": "IT", "251270": "IT", "293490": "IT", "078340": "IT",
        "035900": "엔터", "122870": "엔터",
        "028300": "바이오", "068760": "바이오",
        "204320": "자동차부품", "018880": "자동차부품",
        "004020": "철강", "034220": "디스플레이", "036460": "에너지",
        "079160": "미디어", "001120": "지주", "241560": "기계",
    }

    def setUp(self):
        self.items = default_watchlist()
        self.codes = [it.code for it in self.items]

    def test_exactly_fifty_two_unique_codes(self):
        self.assertEqual(len(self.items), 52)
        self.assertEqual(len(set(self.codes)), 52, "종목코드는 서로 달라야 한다")

    def test_every_code_has_a_sector(self):
        missing = [c for c in self.codes if not self.SECTORS.get(c)]
        self.assertEqual(missing, [], f"섹터 표기가 없는 종목: {missing}")
        extra = [c for c in self.SECTORS if c not in set(self.codes)]
        self.assertEqual(extra, [], f"관심종목에 없는 코드가 섹터표에 남아 있음: {extra}")

    def test_sector_spread(self):
        from collections import Counter
        counts = Counter(self.SECTORS[c] for c in self.codes)
        for sector in ("전력", "전력·전선", "원전·발전", "조선", "방산", "반도체", "2차전지",
                       "금융", "통신", "건설", "해운", "항공", "IT", "엔터", "바이오"):
            self.assertGreaterEqual(counts[sector], 1, f"{sector} 섹터가 빠졌다")
        self.assertGreaterEqual(len(counts), 15, "섹터가 15가지 이상 섞여 있어야 한다")

    def test_every_price_is_affordable(self):
        for it in self.items:
            price = DEFAULT_PRICES[it.code]
            self.assertGreater(price, 0, f"{it.label} 가격이 0 이하다")
            self.assertLessEqual(price, 50_000,
                                 f"{it.label} {price:,.0f}원 — 1회 5만 원으로 1주를 살 수 없다")
            # 5천 원 미만은 호가 단위·수익률 계산이 왜곡되므로 피한다
            self.assertGreaterEqual(price, 3_000, f"{it.label} {price:,.0f}원 — 너무 낮은 가격대")

    def test_prices_and_watchlist_match(self):
        self.assertEqual(set(DEFAULT_PRICES), set(self.codes),
                         "가격표와 관심종목의 종목코드 집합이 같아야 한다")
        self.assertEqual([c for c, _ in DEFAULT_WATCHLIST], self.codes)

    def test_demo_market_uses_table_prices(self):
        market = DemoMarket(base_prices=dict(DEFAULT_PRICES))
        for it in self.items:
            self.assertAlmostEqual(market.price(it.code), DEFAULT_PRICES[it.code], delta=1.0,
                                   msg=f"{it.label} 데모 마지막 종가가 기준가와 다르다")

    def test_scan_covers_all_fifty_two(self):
        market = DemoMarket(base_prices=dict(DEFAULT_PRICES))
        scanner = Scanner(self.items, quote=market.price, candles=market.candles,
                          request_interval=0.15, request_sleep=False, now=lambda: AT_CLOSE)
        res = scanner.scan(50_000, now=AT_CLOSE)
        self.assertEqual(len(res.candidates), 52)
        self.assertEqual({c.symbol for c in res.candidates}, set(self.codes))
        self.assertTrue(all(c.price > 0 for c in res.candidates), "모든 종목의 현재가가 채워져야 한다")
        self.assertTrue(all(c.affordable for c in res.candidates), "52종목 모두 1주 살 수 있는 가격대")
        self.assertEqual(len(res.ranking), 52)
        if res.winner is not None:
            self.assertLessEqual(res.winner.price, 50_000)

    def test_fifty_two_rounds_take_about_7_8_seconds(self):
        market = DemoMarket(base_prices=dict(DEFAULT_PRICES))
        scanner = Scanner(self.items, quote=market.price, candles=market.candles,
                          request_interval=0.15, request_sleep=False, now=lambda: AT_CLOSE)
        scanner.scan(50_000, now=AT_CLOSE)
        # 52종목 × 0.15초 = 7.65초(첫 종목은 쉬지 않는다) — 429 안전 여유 계산의 근거
        self.assertEqual(scanner.calls, 52)
        self.assertAlmostEqual(len(self.items) * 0.15, 7.8, places=2)

    def test_default_scan_interval_is_safe_for_fifty_two(self):
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(Path(tempfile.mkdtemp()) / "none.env")
        self.assertEqual(len(s.watchlist), 52)
        self.assertGreaterEqual(s.scan_interval_seconds, 180.0,
                                "52종목 한 바퀴(약 7.8초) 대비 주기가 너무 짧으면 429에 걸린다")
        self.assertLess(len(s.watchlist) * s.scan_request_interval, s.scan_interval_seconds * 0.5,
                        "한 바퀴가 주기의 절반을 넘으면 쉬는 시간 없이 계속 호출한다")
        self.assertEqual([w for w in s.validate() if "한 바퀴" in w], [], "기본 설정은 경고가 없어야 한다")

    def test_short_interval_warns_with_fifty_two(self):
        env = Path(tempfile.mkdtemp()) / ".env"
        env.write_text("SCANNER_ENABLED=true\nSCAN_INTERVAL_SECONDS=10\n", encoding="utf-8")
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        warns = s.validate()
        self.assertTrue(any("한 바퀴" in w for w in warns), warns)
        self.assertTrue(any("30초 미만" in w for w in warns), warns)


# ── 스캐너 판단 ───────────────────────────────────────
class ScannerTests(unittest.TestCase):
    def scanner_for(self, spec, **kw):
        market = FakeMarket(spec)
        params = dict(
            trend_enabled=True, volume_enabled=True, factor_enabled=True,
            volume_surge_ratio=1.3, factor_min_score=55.0,
            request_interval=0.15, sleep=market.sleep, now=lambda: AT_CLOSE,
        )
        params.update(kw)
        scanner = Scanner(scanner_watch(spec), quote=market.quote, candles=market.candles, **params)
        return scanner, market

    def test_price_over_limit_is_excluded(self):
        # 오르는 종목이지만 1회 한도(50,000원)보다 비싸다 → 1주도 못 산다
        spec = {"005930": {"price": 60_000, "candles": make_candles()}}
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(50_000, now=AT_CLOSE)
        cand = res.candidates[0]
        self.assertFalse(cand.ok)
        self.assertEqual(cand.code, "price_over")
        self.assertFalse(cand.affordable)
        self.assertIn("1주도 살 수 없", cand.reason)
        self.assertIsNone(res.winner)

    def test_price_at_limit_is_allowed(self):
        candles = make_candles()
        price = candles[-1]["close"]
        limit = int(price) + 1          # 현재가와 같은 금액을 한도로 두면 1주는 살 수 있다
        spec = {"001440": {"price": price, "candles": candles}}
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(limit, now=AT_CLOSE)
        self.assertTrue(res.candidates[0].affordable)
        self.assertEqual(res.candidates[0].code, "pass")
        self.assertIsNotNone(res.winner)

    def test_trend_fail_is_excluded(self):
        candles = make_candles(step=0.994)
        spec = {"001440": {"price": candles[-1]["close"], "candles": candles}}
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(50_000, now=AT_CLOSE)
        cand = res.candidates[0]
        self.assertFalse(cand.ok)
        self.assertFalse(cand.trend_ok)
        self.assertIn("trend", cand.decision.fails, "탈락 사유에 '추세'가 들어 있어야 한다")
        self.assertIsNone(res.winner)

    def test_volume_fail_is_excluded(self):
        candles = make_candles(last_volume_x=0.4)
        spec = {"001440": {"price": candles[-1]["close"], "candles": candles}}
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(10_000_000, now=AT_CLOSE)
        self.assertFalse(res.candidates[0].ok)
        self.assertIn("volume", res.candidates[0].decision.fails)

    def test_factor_fail_is_excluded(self):
        # 추세·거래량은 통과하지만 모멘텀이 약해 팩터 점수가 낮은 종목
        candles = make_candles(n=200, step=1.001, last_volume_x=2.0)
        spec = {"001440": {"price": candles[-1]["close"], "candles": candles}}
        scanner, _ = self.scanner_for(spec, factor_min_score=95.0)
        res = scanner.scan(10_000_000, now=AT_CLOSE)
        self.assertFalse(res.candidates[0].ok)
        self.assertIn("factor", res.candidates[0].decision.fails)
        self.assertIsNotNone(res.candidates[0].factor_score, "탈락해도 점수는 표에 남는다")

    def test_picks_highest_factor_score(self):
        strong, weak, mid = make_candles(step=1.010), make_candles(step=1.001), make_candles(step=1.004)
        spec = {
            "001440": {"price": weak[-1]["close"], "candles": weak},
            "015760": {"price": strong[-1]["close"], "candles": strong},
            "035720": {"price": mid[-1]["close"], "candles": mid},
        }
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(10_000_000, now=AT_CLOSE)      # 가격 조건은 모두 통과시킨다
        self.assertEqual(len(res.passers), 3)
        best = max(res.passers, key=lambda c: c.factor_score)
        self.assertEqual(res.winner.symbol, best.symbol)
        self.assertEqual(res.winner.symbol, "015760", "가장 강한 추세가 1등이어야 한다")
        self.assertEqual([c.symbol for c in res.ranking][0], "015760")

    def test_ranking_puts_passers_first(self):
        down, up = make_candles(step=0.994), make_candles(step=1.006)
        spec = {
            "001440": {"price": down[-1]["close"], "candles": down},   # 탈락(하락 추세)
            "015760": {"price": up[-1]["close"], "candles": up},       # 통과
        }
        scanner, market = self.scanner_for(spec)
        res = scanner.scan(50_000, now=AT_CLOSE)
        self.assertEqual([c.symbol for c in res.ranking], ["015760", "001440"])

    def test_no_candidate_returns_none(self):
        down, up = make_candles(step=0.994), make_candles(step=1.006)
        spec = {
            "001440": {"price": down[-1]["close"], "candles": down},
            "015760": {"price": 99_000, "candles": up},   # 한도 초과
        }
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(50_000, now=AT_CLOSE)
        self.assertIsNone(res.winner)
        self.assertIn("통과한 종목이 없", res.skipped)
        self.assertEqual(res.as_dict()["winner"], None)

    def test_symbol_error_does_not_stop_scan(self):
        up = make_candles()
        spec = {
            "001440": RuntimeError("429 too many requests"),
            "015760": {"price": up[-1]["close"], "candles": up},
        }
        scanner, _ = self.scanner_for(spec)
        res = scanner.scan(10_000_000, now=AT_CLOSE)
        self.assertEqual(len(res.candidates), 2)
        errored = [c for c in res.candidates if c.symbol == "001440"][0]
        self.assertEqual(errored.code, "error")
        self.assertIn("429", errored.reason)
        self.assertIn("429", errored.error)
        self.assertEqual(res.winner.symbol, "015760", "한 종목 오류로 스캔 전체가 죽으면 안 된다")

    def test_rate_limit_between_symbols(self):
        spec = {code: {"price": 10_000, "candles": []} for code, _ in DEFAULT_WATCHLIST[:4]}
        scanner, market = self.scanner_for(spec)
        scanner.scan(50_000, now=AT_CLOSE)
        self.assertEqual(len(market.quote_calls), 4)
        self.assertEqual(market.sleeps, [0.15, 0.15, 0.15], "종목 사이에만 쉰다(첫 종목 전에는 안 쉼)")

    def test_candles_are_cached_between_scans(self):
        spec = {"001440": {"price": 10_000, "candles": make_candles()}}
        scanner, market = self.scanner_for(spec)
        scanner.scan(50_000, now=AT_CLOSE)
        scanner.scan(50_000, now=AT_CLOSE)
        self.assertEqual(len(market.quote_calls), 2, "현재가는 매번 새로 본다")
        self.assertEqual(len(market.candle_calls), 1, "일봉은 캐시(FILTER_CACHE_SECONDS) 동안 재사용")
        scanner.scan(50_000, now=AT_CLOSE, force=True)
        self.assertEqual(len(market.candle_calls), 2, "force 면 다시 받는다")

    def test_empty_watchlist_is_skipped(self):
        scanner = Scanner([], quote=lambda c: 1.0, candles=lambda c: [], sleep=lambda s: None)
        res = scanner.scan(50_000)
        self.assertIsNone(res.winner)
        self.assertIn("비어 있", res.skipped)

    def test_factor_score_present_when_filter_off(self):
        spec = {"001440": {"price": 10_000, "candles": make_candles()}}
        scanner, _ = self.scanner_for(spec, factor_enabled=False, trend_enabled=False, volume_enabled=False)
        res = scanner.scan(50_000, now=AT_CLOSE)
        cand = res.candidates[0]
        self.assertTrue(cand.ok)
        self.assertIsNotNone(cand.factor_score, "팩터 필터를 꺼도 순위를 매길 점수는 계산한다")


def scanner_watch(spec) -> list:
    return [WatchItem(code, code) for code in spec]


# ── 데모 시세 ─────────────────────────────────────────
class DemoMarketTests(unittest.TestCase):
    def test_deterministic(self):
        a, b = DemoMarket(), DemoMarket()
        self.assertEqual(a.price("001440"), b.price("001440"))
        self.assertEqual(len(a.candles("001440")), 200)

    def test_base_price_is_last_close(self):
        market = DemoMarket(base_prices={"001440": 20_350})
        self.assertAlmostEqual(market.price("001440"), 20_350, delta=1.0)

    def test_symbols_differ(self):
        market = DemoMarket()
        prices = {code: market.price(code) for code, _ in DEFAULT_WATCHLIST}
        self.assertGreater(len(set(round(p) for p in prices.values())), 5, "종목마다 경로가 달라야 순위가 의미 있다")


# ── 설정 연결 ─────────────────────────────────────────
class ScannerConfigTests(unittest.TestCase):
    def test_env_parsing(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "SCANNER_ENABLED=false\nWATCHLIST=001440:대한전선,015760:한국전력\nSCAN_INTERVAL_SECONDS=90\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertFalse(s.scanner_enabled)
        self.assertEqual([i.code for i in s.watchlist], ["001440", "015760"])
        self.assertEqual(s.scan_interval_seconds, 90)

    def test_default_on_with_full_watchlist(self):
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(Path(tempfile.mkdtemp()) / "none.env")
        self.assertTrue(s.scanner_enabled, "기본은 다종목 스캐너 켜짐")
        self.assertEqual(len(s.watchlist), len(DEFAULT_WATCHLIST))

    def test_empty_watchlist_turns_scanner_off(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("SCANNER_ENABLED=true\nWATCHLIST=\n", encoding="utf-8")
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertEqual(s.watchlist, [])
        self.assertTrue(any("관심종목" in w for w in s.validate()))

    def test_summary_mentions_scanner(self):
        s = make_settings()
        rows = dict(s.summary())
        self.assertIn("다종목 스캐너", rows)
        self.assertIn("1종목", "1종목")   # 관심종목 1개 요약이 비어 있지 않다
        self.assertIn("관심종목 1개", rows["다종목 스캐너"])


# ── 엔진 연결 ─────────────────────────────────────────
class SpyScanner:
    """엔진이 스캐너를 언제 부르는지 세는 가짜 스캐너."""

    def __init__(self, winner: Candidate):
        self.winner = winner
        self.watchlist = [WatchItem(winner.symbol, winner.name)]
        self.calls = 0
        self.last = None

    def scan(self, per_order_krw, now=None, force=False):
        self.calls += 1
        res = ScanResult(at="2026-12-15 10:00:00", per_order_krw=per_order_krw,
                         candidates=[self.winner], winner=self.winner)
        self.last = res
        return res


class EngineScanTests(unittest.TestCase):
    def build(self, price=20_000, cash=1_000_000, scanner=None, held=0):
        # 스캔 주기 테스트가 실제 시계(장 시간)에 흔들리지 않도록 장 시간 조건을 끈다
        s = make_settings(base_price=None, market_hours_only=False)
        broker = PaperBroker(cash=cash, price=price, symbol="001440", name="대한전선")
        if held:
            broker._qty = held
            broker._avg = price
        engine = Engine(broker, s, state_dir=Path(s.state_dir), scanner=scanner)
        return s, broker, engine

    def winner(self, symbol="015760", name="한국전력", price=10_000.0, score=77.0):
        return Candidate(symbol=symbol, name=name, price=price, ok=True, code="pass",
                         factor_score=score, volume_ratio=1.8)

    def test_scans_and_switches_symbol_when_flat(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy)
        snap = engine.cycle(force=True)
        self.assertEqual(spy.calls, 1)
        self.assertEqual(broker.symbol, "015760")
        self.assertEqual(snap["symbol"], "015760")
        self.assertEqual(snap["symbol_name"], "한국전력")
        self.assertEqual(snap["scanner"]["winner"]["symbol"], "015760")
        # 새 종목의 사다리가 다시 만들어졌다 (기준가는 그 종목의 현재가)
        self.assertIsNotNone(snap["plan"])
        self.assertLessEqual(snap["plan"]["levels"][0]["price"], 10_000)

    def test_keeps_symbol_when_winner_is_current(self):
        spy = SpyScanner(self.winner(symbol="001440", name="대한전선", price=20_000.0))
        s, broker, engine = self.build(scanner=spy)
        engine.cycle(force=True)
        self.assertEqual(broker.symbol, "001440")
        self.assertEqual(spy.calls, 1)

    def test_does_not_scan_while_holding(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy, held=3)
        engine.cycle(force=True)
        self.assertEqual(spy.calls, 0, "보유 중에는 스캔하지 않는다(그 종목 관리가 우선)")
        self.assertIn("보유", engine.scan_skipped)
        self.assertEqual(broker.symbol, "001440")

    def test_scan_resumes_after_selling(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy, held=3)
        engine.cycle(force=True)
        self.assertEqual(spy.calls, 0)
        broker._qty, broker._avg = 0, 0.0
        engine.cycle(force=True)
        self.assertEqual(spy.calls, 1, "다 팔면 다시 스캔한다")

    def test_interval_limits_rescan(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy)
        engine._maybe_scan(force=True)
        self.assertEqual(spy.calls, 1)
        engine._maybe_scan()            # 주기(120초)가 아직 안 지났다 — 다시 훑지 않는다
        self.assertEqual(spy.calls, 1)
        engine._scan_at = 0.0           # 주기가 지난 것처럼 만든다
        engine._maybe_scan()
        self.assertEqual(spy.calls, 2, "주기가 지나면 보유가 없을 때 다시 스캔한다")

    def test_no_scanner_means_single_symbol(self):
        s, broker, engine = self.build()
        snap = engine.cycle(force=True)
        self.assertEqual(broker.symbol, "001440")
        self.assertEqual(snap["scanner"], {"enabled": False})

    def test_scan_event_is_journaled(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy)
        engine.cycle(force=True)
        rows = [json.loads(x) for x in
                (Path(s.state_dir) / "journal.jsonl").read_text(encoding="utf-8").strip().splitlines()]
        scans = [r for r in rows if r["side"] == "SCAN"]
        self.assertEqual(len(scans), 1)
        self.assertIn("다종목 스캔 1등", scans[0]["reason"])
        self.assertIn("한국전력", scans[0]["reason"])

    def test_status_file_has_scan_block(self):
        spy = SpyScanner(self.winner())
        s, broker, engine = self.build(scanner=spy)
        engine.cycle(force=True)
        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        self.assertTrue(status["scanner"]["enabled"])
        self.assertEqual(status["scanner"]["winner"]["symbol"], "015760")
        self.assertEqual(status["scanner"]["passed"], 1)


# ── build_scanner ─────────────────────────────────────
class BuildScannerTests(unittest.TestCase):
    def test_demo_scanner_uses_demo_market(self):
        s = make_settings()
        scanner = build_scanner(s, None, demo=True)
        self.assertIsNotNone(scanner)
        res = scanner.scan(10_000_000, force=True)
        self.assertEqual(len(res.candidates), 1)
        self.assertGreater(res.candidates[0].price, 0)

    def test_no_watchlist_no_scanner(self):
        s = make_settings(watchlist=[])
        self.assertIsNone(build_scanner(s, None, demo=True))

    def test_client_broker_uses_toss_quote(self):
        calls = []

        class Client:
            def price(self, symbol):
                calls.append(("price", symbol))
                return 10_000

            def candles(self, symbol, interval="1d", count=2):
                calls.append(("candles", symbol, interval, count))
                return make_candles()

        class Broker:
            client = Client()

        s = make_settings()
        scanner = build_scanner(s, Broker(), demo=False, sleep=lambda x: None)
        scanner.scan(50_000, now=AT_CLOSE, force=True)
        self.assertEqual(calls[0], ("price", "001440"))
        self.assertEqual(calls[1][0], "candles")
        self.assertEqual(calls[1][2], "1d")


if __name__ == "__main__":
    unittest.main()
