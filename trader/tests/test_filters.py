"""진입 필터 테스트 — 상승 추세 · 거래량 급증 · qlib 팩터 점수.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from trader.config import Settings
from trader.engine import Engine, PaperBroker
from trader.filters import (
    DEFAULT_TREND_MODE,
    KST,
    MarketFilter,
    evaluate,
    evaluate_trend,
    evaluate_volume,
    factor_score,
    moving_average,
    session_fraction,
    volume_ratio,
)
from trader.shadow import simulate
from trader.strategies import round_tick


# ── 도우미 ────────────────────────────────────────────
def make_candles(
    n: int = 200,
    start: float = 20_000.0,
    step: float = 1.006,
    last_volume_x: float = 1.0,
    base_volume: float = 1_000_000.0,
) -> list:
    """완만히 오르는(step>1) 또는 내리는(step<1) 일봉 n개. 마지막 봉 거래량만 배수 조절."""
    rows = []
    price = float(start)
    for i in range(n):
        open_ = price
        close = price * step
        rows.append(
            {
                "open": round(open_, 2),
                "high": round(max(open_, close) * 1.002, 2),
                "low": round(min(open_, close) * 0.998, 2),
                "close": round(close, 2),
                "volume": base_volume,
            }
        )
        price = close
    if rows:
        rows[-1]["volume"] = base_volume * last_volume_x
    return rows


def flat_candles(n: int = 200, price: float = 20_000.0, volume: float = 1_000_000.0) -> list:
    return [
        {"open": price, "high": price * 1.002, "low": price * 0.998, "close": price, "volume": volume}
        for _ in range(n)
    ]


AT_CLOSE = datetime(2026, 12, 15, 15, 30, tzinfo=KST)     # 장 마감 시점(환산 없음)


# ── 추세 필터 ─────────────────────────────────────────
class TrendFilterTests(unittest.TestCase):
    def test_moving_average_needs_enough_values(self):
        self.assertIsNone(moving_average([1, 2, 3], 5))
        self.assertAlmostEqual(moving_average([1, 2, 3, 4], 2), 3.5)

    def test_rising_series_passes(self):
        rows = make_candles(200, 20_000, 1.006)
        price = rows[-1]["close"]
        d = evaluate_trend([r["close"] for r in rows[:-1]], price, 20, 60, 150)
        self.assertTrue(d["ok"], d["reason"])
        self.assertGreater(d["ma_short"], d["ma_mid"])
        self.assertGreater(price, d["ma_long"])

    def test_falling_series_is_blocked(self):
        rows = make_candles(200, 20_000, 0.994)
        price = rows[-1]["close"]
        d = evaluate_trend([r["close"] for r in rows[:-1]], price, 20, 60, 150)
        self.assertFalse(d["ok"])
        self.assertEqual(d["code"], "trend_fail")
        self.assertIn("역배열", d["reason"])

    def test_price_below_short_ma_is_blocked(self):
        rows = make_candles(200, 20_000, 1.006)
        closes = [r["close"] for r in rows[:-1]]
        # 정배열이지만 현재가만 20일선 아래로 떨어진 경우
        price = closes[-1] * 0.90
        d = evaluate_trend(closes, price, 20, 60, 150)
        self.assertFalse(d["ok"])
        self.assertIn("20일선", d["reason"])

    def test_below_long_ma_is_blocked_when_data_is_enough(self):
        rows = make_candles(200, 20_000, 1.02)
        closes = [r["close"] for r in rows[:-1]]
        ma_long = moving_average(closes + [closes[-1]], 150)
        price = ma_long * 0.97          # 20·60일선보다는 위, 150일선보다는 아래
        d = evaluate_trend(closes, price, 20, 60, 150)
        self.assertLess(price, ma_long)
        self.assertEqual(d["code"], "trend_fail")
        self.assertIn("150일선", d["reason"])

    def test_short_ma_only_when_mid_data_missing(self):
        rows = make_candles(25, 20_000, 1.01)
        closes = [r["close"] for r in rows[:-1]]
        up = evaluate_trend(closes, closes[-1] * 1.01, 20, 60)
        self.assertTrue(up["ok"])
        self.assertIn("데이터 부족", up["reason"])
        down = evaluate_trend(closes, closes[-1] * 0.90, 20, 60)
        self.assertFalse(down["ok"])
        self.assertEqual(down["code"], "trend_short")

    # ── 2026-12-21 완화: TREND_MODE ─────────────────────
    @staticmethod
    def _reversed_but_reclaimed():
        """오래 오르다 꺾인 뒤 반등 — 20일선 < 60일선(역배열)이지만 현재가는 둘 다 위."""
        up = [20_000 * 1.004 ** i for i in range(120)]
        down = [up[-1] * 0.993 ** i for i in range(1, 81)]
        closes = up + down
        ma_s = moving_average(closes, 20)
        ma_m = moving_average(closes, 60)
        return closes, ma_s, ma_m

    def test_above_short_mid_passes_reversed_ma_if_price_above_both(self):
        closes, ma_s, ma_m = self._reversed_but_reclaimed()
        self.assertLess(ma_s, ma_m, "테스트 전제: 역배열")
        price = ma_m * 1.01
        strict = evaluate_trend(closes, price, 20, 60, 150, mode="strict")
        self.assertFalse(strict["ok"])
        loose = evaluate_trend(closes, price, 20, 60, 150, mode="above_short_mid")
        self.assertTrue(loose["ok"], loose["reason"])
        self.assertIn("상승 추세", loose["reason"])

    def test_above_short_mid_blocks_below_mid_ma(self):
        closes, ma_s, ma_m = self._reversed_but_reclaimed()
        price = (ma_s + ma_m) / 2.0      # 20일선 위지만 60일선 아래
        d = evaluate_trend(closes, price, 20, 60, 150, mode="above_short_mid")
        self.assertFalse(d["ok"])
        self.assertIn("60일선", d["reason"])
        short = evaluate_trend(closes, price, 20, 60, 150, mode="short")
        self.assertTrue(short["ok"], short["reason"])

    def test_default_trend_mode_is_relaxed(self):
        self.assertEqual(DEFAULT_TREND_MODE, "above_short_mid")
        self.assertEqual(Settings().trend_mode, "above_short_mid")
        self.assertIn("정배열 요구 안 함", dict(Settings().summary())["상승 추세 필터"])

    def test_trend_mode_env_and_invalid_value(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("TREND_MODE=strict\n", encoding="utf-8")
        self.assertEqual(Settings.load(env).trend_mode, "strict")
        env.write_text("TREND_MODE=bogus\n", encoding="utf-8")
        s = Settings.load(env)
        self.assertEqual(s.trend_mode, "above_short_mid")
        s.validate()
        self.assertEqual(s.trend_mode, "above_short_mid")


    def test_too_few_bars_passes_with_note(self):
        d = evaluate_trend([20_000, 20_100], 20_200, 20, 60)
        self.assertTrue(d["ok"], "데이터가 없으면 막지 않고 보류한다")
        self.assertEqual(d["code"], "no_data")
        self.assertIn("보류", d["reason"])


# ── 거래량 필터 ───────────────────────────────────────
class VolumeFilterTests(unittest.TestCase):
    def test_surge_passes(self):
        vols = [1_000_000.0] * 20 + [1_500_000.0]
        d = evaluate_volume(vols, ratio=1.3, now=AT_CLOSE)
        self.assertTrue(d["ok"])
        self.assertAlmostEqual(d["ratio"], 1.5, places=2)

    def test_thin_volume_blocks(self):
        vols = [1_000_000.0] * 20 + [800_000.0]
        d = evaluate_volume(vols, ratio=1.3, now=AT_CLOSE)
        self.assertFalse(d["ok"])
        self.assertEqual(d["code"], "volume_fail")

    def test_intraday_volume_is_projected_to_full_day(self):
        # 10:18 = 장 20% 경과. 지금까지 300,000주 → 하루로 환산 1,500,000주(평균 1,000,000)
        vols = [1_000_000.0] * 20 + [300_000.0]
        now = datetime(2026, 12, 15, 10, 18, tzinfo=KST)
        self.assertAlmostEqual(session_fraction(now), 0.2, places=3)
        d = evaluate_volume(vols, ratio=1.3, now=now)
        self.assertTrue(d["ok"], d["reason"])
        self.assertAlmostEqual(d["ratio"], 1.5, places=2)
        # 같은 거래량을 장 마감 뒤에 보면 환산 없이 0.3배 → 미달
        d2 = evaluate_volume(vols, ratio=1.3, now=AT_CLOSE)
        self.assertFalse(d2["ok"])

    def test_session_fraction_edges(self):
        self.assertEqual(session_fraction(datetime(2026, 12, 15, 8, 30, tzinfo=KST)), 1.0)
        self.assertEqual(session_fraction(datetime(2026, 12, 15, 16, 0, tzinfo=KST)), 1.0)
        self.assertEqual(session_fraction(datetime(2026, 12, 19, 11, 0, tzinfo=KST)), 1.0)  # 토요일
        self.assertAlmostEqual(session_fraction(datetime(2026, 12, 15, 9, 39, tzinfo=KST)), 0.15)

    def test_thin_history_passes_with_note(self):
        d = evaluate_volume([1_000_000.0, 100_000.0], ratio=1.3, now=AT_CLOSE)
        self.assertTrue(d["ok"])
        self.assertEqual(d["code"], "no_data")

    def test_volume_ratio_helper(self):
        self.assertIsNone(volume_ratio([], 100.0))
        self.assertAlmostEqual(volume_ratio([100.0, 100.0], 150.0), 1.5)


# ── qlib 팩터 점수 ────────────────────────────────────
class FactorScoreTests(unittest.TestCase):
    def test_uptrend_scores_high(self):
        rows = make_candles(60, 20_000, 1.01)
        price = rows[-1]["close"]
        f = factor_score(rows, price, 20, 55.0)
        self.assertIsNotNone(f["score"])
        self.assertGreaterEqual(f["score"], 55.0, f)
        self.assertTrue(f["ok"])
        self.assertEqual(f["code"], "factor_pass")

    def test_downtrend_scores_low(self):
        rows = make_candles(60, 20_000, 0.99)
        price = rows[-1]["close"]
        f = factor_score(rows, price, 20, 55.0)
        self.assertLess(f["score"], 55.0, f)
        self.assertFalse(f["ok"])
        self.assertEqual(f["code"], "factor_fail")

    def test_flat_series_is_near_neutral(self):
        rows = flat_candles(60, 20_000)
        f = factor_score(rows, 20_000, 20, 55.0)
        # 모멘텀 없음(50) · 레인지 중간(50) → 기준 55 미만
        self.assertLess(f["score"], 55.0)
        self.assertEqual(set(f["parts"]), {"momentum", "efficiency", "range"})

    def test_score_is_weighted_average_of_parts(self):
        rows = make_candles(60, 20_000, 1.008)
        f = factor_score(rows, rows[-1]["close"], 20, 55.0)
        parts = f["parts"]
        expect = (parts["momentum"] * 0.40 + parts["efficiency"] * 0.30 + parts["range"] * 0.30) / 1.0
        self.assertAlmostEqual(f["score"], round(expect, 1), places=1)
        self.assertGreaterEqual(f["score"], 0.0)
        self.assertLessEqual(f["score"], 100.0)

    def test_score_bounds_and_threshold(self):
        rows = make_candles(80, 20_000, 1.002)    # 완만한 상승
        price = rows[-1]["close"]
        f = factor_score(rows, price, 20, 55.0)
        self.assertLessEqual(f["score"], 100.0)
        self.assertEqual(f["code"], "factor_pass")
        f2 = factor_score(rows, price, 20, 95.0)
        self.assertFalse(f2["ok"], "기준 점수를 올리면 같은 자리도 막힌다")

    def test_no_data_passes(self):
        f = factor_score([], 20_000, 20, 55.0)
        self.assertTrue(f["ok"])
        self.assertEqual(f["code"], "no_data")
        self.assertIsNone(f["score"])


# ── 결합 판단 ─────────────────────────────────────────
class CombinedFilterTests(unittest.TestCase):
    def test_all_off_passes(self):
        d = evaluate([], 20_000, trend_enabled=False, volume_enabled=False, factor_enabled=False)
        self.assertTrue(d["ok"] if isinstance(d, dict) else d.ok)
        self.assertEqual(d.code, "off")

    def test_uptrend_with_surge_passes(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)
        d = evaluate(rows, rows[-1]["close"], now=AT_CLOSE)
        self.assertTrue(d.ok, d.reason)
        self.assertEqual(d.code, "pass")
        self.assertTrue(d.trend_ok and d.volume_ok and d.factor_ok)

    def test_downtrend_is_blocked(self):
        rows = make_candles(200, 20_000, 0.994, last_volume_x=1.8)
        d = evaluate(rows, rows[-1]["close"], now=AT_CLOSE)
        self.assertFalse(d.ok)
        self.assertIn("trend", d.fails)

    def test_two_fails_reported_as_multi(self):
        rows = make_candles(200, 20_000, 0.994, last_volume_x=0.5)
        d = evaluate(rows, rows[-1]["close"], now=AT_CLOSE)
        self.assertEqual(d.code, "multi_fail")
        self.assertIn("trend", d.fails)
        self.assertIn("volume", d.fails)

    def test_decision_dict_is_json_ready(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)
        d = evaluate(rows, rows[-1]["close"], now=AT_CLOSE)
        payload = json.dumps(d.as_dict(), ensure_ascii=False)
        self.assertIn("factor_score", payload)
        self.assertIn("fails", payload)


# ── 캐시 · 오류 처리 ──────────────────────────────────
class MarketFilterTests(unittest.TestCase):
    def test_candles_are_cached(self):
        calls = {"n": 0}
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)

        def fetch(count):
            calls["n"] += 1
            return rows

        now = {"t": 1000.0}
        f = MarketFilter(fetch, cache_seconds=300, clock=lambda: now["t"])
        f.evaluate(rows[-1]["close"], now=AT_CLOSE)
        f.evaluate(rows[-1]["close"], now=AT_CLOSE)
        self.assertEqual(calls["n"], 1, "캐시 시간 안에서는 다시 받지 않는다")
        now["t"] += 301
        f.evaluate(rows[-1]["close"], now=AT_CLOSE)
        self.assertEqual(calls["n"], 2)

    def test_fetch_error_fails_open(self):
        def boom(count):
            raise RuntimeError("네트워크 끊김")

        f = MarketFilter(boom)
        d = f.evaluate(20_000, now=AT_CLOSE)
        self.assertTrue(d.ok, "조회 실패로 매매를 세우지는 않는다")
        self.assertIn("네트워크 끊김", d.error)
        self.assertIn("조회 실패", d.reason)

    def test_disabled_filter_reports_off(self):
        f = MarketFilter(lambda count: [], trend_enabled=False, volume_enabled=False, factor_enabled=False)
        d = f.evaluate(20_000)
        self.assertEqual(d.code, "off")
        self.assertTrue(d.ok)


# ── 설정 ──────────────────────────────────────────────
class FilterConfigTests(unittest.TestCase):
    def test_defaults_are_on(self):
        s = Settings()
        self.assertTrue(s.trend_filter_enabled)
        self.assertTrue(s.volume_filter_enabled)
        self.assertTrue(s.qlib_factor_enabled)
        self.assertAlmostEqual(s.volume_surge_ratio, 1.1)
        self.assertAlmostEqual(s.qlib_min_score, 50.0)

    def test_env_keys_are_read(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "TREND_FILTER_ENABLED=false\n"
            "VOLUME_FILTER_ENABLED=true\n"
            "VOLUME_SURGE_RATIO=2.2\n"
            "QLIB_FACTOR_ENABLED=false\n"
            "QLIB_MIN_SCORE=62\n"
            "TREND_MA_SHORT=10\n"
            "TREND_MA_MID=40\n",
            encoding="utf-8",
        )
        s = Settings.load(env)
        self.assertFalse(s.trend_filter_enabled)
        self.assertTrue(s.volume_filter_enabled)
        self.assertAlmostEqual(s.volume_surge_ratio, 2.2)
        self.assertFalse(s.qlib_factor_enabled)
        self.assertAlmostEqual(s.qlib_min_score, 62.0)
        self.assertEqual(s.trend_ma_short, 10)
        self.assertEqual(s.trend_ma_mid, 40)

    def test_summary_shows_filters(self):
        keys = [k for k, _ in Settings().summary()]
        self.assertIn("상승 추세 필터", keys)
        self.assertIn("거래량 급증 필터", keys)
        self.assertIn("qlib 팩터 점수", keys)


# ── 엔진 ──────────────────────────────────────────────
class EngineFilterTests(unittest.TestCase):
    def build(self, candles, price=20_000.0, **settings_kw):
        price = float(round_tick(price, "down"))   # 사다리 1차 가격에 딱 닿게 맞춘다
        base = dict(
            client_id="test-id",
            client_secret="test-secret",
            account_seq="1",
            symbol="001440",
            symbol_name="대한전선",
            strategy="simons",
            base_price=int(price),
            # 장기 상승 시계열은 가격대가 높아진다 — 1주라도 사도록 금액을 크게 둔다
            per_order_krw=200_000,
            per_buy_krw=200_000,
            daily_limit_krw=1_000_000,
            state_dir=tempfile.mkdtemp(prefix="dog-filter-"),
            min_request_interval=0.0,
        )
        base.update(settings_kw)
        s = Settings(**base)
        broker = PaperBroker(cash=1_000_000, price=price, symbol="001440", name="대한전선", candles=candles)
        engine = Engine(broker, s, state_dir=Path(s.state_dir))
        return s, broker, engine

    def test_uptrend_entry_is_allowed(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)
        price = rows[-1]["close"]
        s, broker, engine = self.build(rows, price=price)
        snap = engine.cycle(force=True)
        self.assertGreater(snap["qty"], 0, snap.get("actions"))
        self.assertEqual(snap["filters"]["label"], "통과")

    def test_downtrend_entry_is_blocked(self):
        rows = make_candles(200, 30_000, 0.994, last_volume_x=1.8)
        price = rows[-1]["close"]
        s, broker, engine = self.build(rows, price=price)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0, "하락 추세에서는 진입하지 않는다")
        self.assertTrue(any(a["action"] == "FILTER" for a in snap["actions"]), snap["actions"])
        self.assertFalse(snap["filters"]["ok"])
        journal = (Path(s.state_dir) / "journal.jsonl").read_text(encoding="utf-8")
        self.assertIn("FILTER", journal)

    def test_thin_volume_blocks_in_uptrend(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=0.4)
        price = rows[-1]["close"]
        s, broker, engine = self.build(rows, price=price)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertTrue(snap["filters"]["trend_ok"])
        self.assertFalse(snap["filters"]["volume_ok"])

    def test_low_factor_score_blocks(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)
        price = rows[-1]["close"]
        s, broker, engine = self.build(rows, price=price, qlib_min_score=100.0)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertFalse(snap["filters"]["factor_ok"])

    def test_filters_can_be_turned_off(self):
        rows = make_candles(200, 30_000, 0.994, last_volume_x=0.4)
        price = rows[-1]["close"]
        s, broker, engine = self.build(
            rows, price=price,
            trend_filter_enabled=False, volume_filter_enabled=False, qlib_factor_enabled=False,
        )
        snap = engine.cycle(force=True)
        self.assertIsNone(engine.filters)
        self.assertGreater(snap["qty"], 0, "필터를 끄면 예전처럼 산다")

    def test_no_candles_passes(self):
        s, broker, engine = self.build([])
        snap = engine.cycle(force=True)
        self.assertGreater(snap["qty"], 0)
        self.assertEqual(snap["filters"]["code"], "no_data")


# ── 섀도 계좌 ─────────────────────────────────────────
class ShadowFilterTests(unittest.TestCase):
    def test_filter_metadata_present(self):
        r = simulate("simons", 26_000, 50_000, days=20)
        self.assertTrue(r["filters"]["trend"])
        self.assertTrue(r["filters"]["volume"])
        self.assertTrue(r["filters"]["factor"])
        self.assertIn("filter_blocks", r)
        self.assertIn("filter_days", r)

    def test_filters_cut_trades(self):
        off = simulate("mahaseven", 26_000, 50_000, days=60,
                       trend_filter=False, volume_filter=False, factor_filter=False)
        on = simulate("mahaseven", 26_000, 50_000, days=60)
        self.assertLessEqual(on["trades"], off["trades"], "필터를 켜면 진입이 줄어야 한다")
        self.assertGreaterEqual(off["trades"], 1)

    def test_filter_off_runs_stay_deterministic(self):
        a = simulate("simons", 26_000, 50_000, days=20,
                     trend_filter=False, volume_filter=False, factor_filter=False)
        b = simulate("simons", 26_000, 50_000, days=20,
                     trend_filter=False, volume_filter=False, factor_filter=False)
        self.assertEqual(a["equity"], b["equity"])
        self.assertEqual(a["trades"], b["trades"])

    def test_high_threshold_blocks_more(self):
        low = simulate("breakout", 26_000, 50_000, days=60, factor_min_score=0.0)
        high = simulate("breakout", 26_000, 50_000, days=60, factor_min_score=99.0)
        self.assertLessEqual(high["trades"], low["trades"])


if __name__ == "__main__":
    unittest.main()
