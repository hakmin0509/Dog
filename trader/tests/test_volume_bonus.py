"""'거래량 3배↑ + 양봉' 스캐너 가산점 테스트.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v

확인하는 것
- 순수 함수: 거래량 3배 이상 + 양봉이면 +6점, 음봉이면 0, 3배 미만이면 0
- 스캐너: 통과 종목의 순위 점수(팩터 + 수급 + 거래량 3배↑ 양봉)에 반영되고 1등이 바뀐다
- 가산점을 꺼 두면(0점) 예전처럼 팩터 점수만으로 순위를 정한다
- 상태·저널·--scan 출력에 '거래량 3배↑ 양봉' 가산 내역이 드러난다
- 설정(.env): VOLUME_BONUS_ENABLED · VOLUME_BONUS_POINTS · VOLUME_BONUS_RATIO
"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from trader.bot import print_scan
from trader.config import Settings
from trader.engine import Engine, PaperBroker
from trader.filters import (
    DEFAULT_VOLUME_BONUS_POINTS,
    DEFAULT_VOLUME_BONUS_RATIO,
    KST,
    evaluate_volume_bonus,
    is_bullish_candle,
)
from trader.guards import GuardSet
from trader.scanner import Candidate, ScanResult, Scanner, WatchItem, build_scanner
from trader.supply import ShortsWatch, SupplyInfo

# 장 마감 뒤(환산 계수 1.0) — 거래량 배수가 마지막 봉 거래량 배수와 그대로 같다
AFTER_CLOSE = datetime(2026, 12, 15, 16, 00, tzinfo=KST)


# ── 도우미 ────────────────────────────────────────────
def make_candles(
    n: int = 200,
    start: float = 10_000.0,
    step: float = 1.006,
    last_volume_x: float = 2.0,
    base_volume: float = 1_000_000.0,
    last_open_above: bool = False,
    drop_last_open: bool = False,
) -> list:
    """완만히 오르는(step>1) 일봉 n개.

    last_open_above=True 면 오늘 봉을 **음봉**(시가 > 종가)으로,
    drop_last_open=True 면 오늘 봉에서 시가(open)를 아예 지운다.
    """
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
    if last_open_above:
        close = rows[-1]["close"]
        rows[-1]["open"] = round(close * 1.02, 2)
        rows[-1]["high"] = round(max(rows[-1]["high"], rows[-1]["open"]) * 1.001, 2)
    if drop_last_open:
        rows[-1].pop("open", None)
    return rows


class FakeMarket:
    def __init__(self, spec: dict):
        self.spec = spec

    def quote(self, code: str) -> float:
        return float(self.spec[code]["price"])

    def candles(self, code: str):
        return list(self.spec[code]["candles"])


def scanner_for(spec: dict, **kw) -> Scanner:
    market = FakeMarket(spec)
    params = dict(
        trend_enabled=True, volume_enabled=True, factor_enabled=True,
        volume_surge_ratio=1.3, factor_min_score=55.0,
        request_sleep=False, now=lambda: AFTER_CLOSE,
    )
    params.update(kw)
    return Scanner([WatchItem(code, code) for code in spec],
                   quote=market.quote, candles=market.candles, **params)


class StubSupply:
    """외국인·기관 순매수 가산점만 주는 가짜 수급."""

    def __init__(self, bonus: float = 0.0):
        self.bonus = float(bonus)

    def get(self, code, *, name="", force=False):
        return SupplyInfo(code=code, name=name, ok=True, source="stub", bonus=self.bonus,
                          verdict="inflow" if self.bonus else "unknown", reason="stub")


def _guards(supply_bonus: float = 0.0) -> GuardSet:
    return GuardSet(supply=StubSupply(supply_bonus), disclosure=None, shorts=ShortsWatch())


# ── 순수 함수 ─────────────────────────────────────────
class VolumeBonusFunctionTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULT_VOLUME_BONUS_RATIO, 3.0)
        self.assertEqual(DEFAULT_VOLUME_BONUS_POINTS, 6.0)

    def test_three_x_bullish_gives_points(self):
        rows = make_candles(last_volume_x=3.0)
        price = rows[-1]["close"]
        vb = evaluate_volume_bonus(rows, price)
        self.assertTrue(vb["ok"])
        self.assertEqual(vb["points"], 6.0)
        self.assertTrue(vb["bullish"])
        self.assertAlmostEqual(vb["ratio"], 3.0, places=2)
        self.assertIn("양봉", vb["reason"])
        self.assertIn("+6", vb["reason"])

    def test_three_x_bearish_gives_zero(self):
        rows = make_candles(last_volume_x=3.0, last_open_above=True)
        vb = evaluate_volume_bonus(rows, rows[-1]["close"])
        self.assertFalse(vb["ok"])
        self.assertEqual(vb["points"], 0.0)
        self.assertFalse(vb["bullish"])
        self.assertIn("음봉", vb["reason"])

    def test_below_three_x_bullish_gives_zero(self):
        for x in (1.4, 2.0, 2.99):
            rows = make_candles(last_volume_x=x)
            vb = evaluate_volume_bonus(rows, rows[-1]["close"])
            self.assertFalse(vb["ok"], f"{x}배는 가산점이 없어야 한다")
            self.assertEqual(vb["points"], 0.0)

    def test_doji_and_missing_open_give_zero(self):
        rows = make_candles(last_volume_x=3.0)
        price = rows[-1]["close"]
        rows[-1]["open"] = price                      # 시가 == 종가 (도지)
        self.assertFalse(is_bullish_candle(rows, price))
        self.assertEqual(evaluate_volume_bonus(rows, price)["points"], 0.0)

        rows = make_candles(last_volume_x=3.0, drop_last_open=True)
        self.assertFalse(is_bullish_candle(rows, rows[-1]["close"]))
        self.assertEqual(evaluate_volume_bonus(rows, rows[-1]["close"])["points"], 0.0)
        self.assertEqual(evaluate_volume_bonus([], 10_000)["points"], 0.0)

    def test_given_ratio_is_used(self):
        rows = make_candles(last_volume_x=1.5)
        price = rows[-1]["close"]
        vb = evaluate_volume_bonus(rows, price, ratio=3.5)
        self.assertTrue(vb["ok"])
        self.assertEqual(vb["points"], 6.0)
        vb = evaluate_volume_bonus(rows, price, ratio=2.99)
        self.assertFalse(vb["ok"])

    def test_points_and_threshold_are_configurable(self):
        rows = make_candles(last_volume_x=2.5)
        price = rows[-1]["close"]
        vb = evaluate_volume_bonus(rows, price, threshold=2.5, points=8.0)
        self.assertTrue(vb["ok"])
        self.assertEqual(vb["points"], 8.0)
        self.assertEqual(evaluate_volume_bonus(rows, price, points=0)["points"], 0.0)


# ── 스캐너 ────────────────────────────────────────────
class ScannerVolumeBonusTests(unittest.TestCase):
    def test_three_x_bullish_candidate_gets_bonus(self):
        rows = make_candles(last_volume_x=3.0)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec).scan(50_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertTrue(cand.ok)
        self.assertAlmostEqual(cand.volume_ratio, 3.0, places=2)
        self.assertEqual(cand.volume_bonus, 6.0)
        self.assertEqual(cand.total_bonus, 6.0)
        self.assertAlmostEqual(cand.total_score, cand.factor_score + 6.0, places=2)
        self.assertIn("거래량 3배↑ 양봉", cand.volume_bonus_label)
        self.assertIn("양봉 → 가산 +6점", cand.reason)
        row = res.as_dict()["winner"]
        self.assertEqual(row["volume_bonus"], 6.0)
        self.assertEqual(row["volume_bonus_label"], "거래량 3배↑ 양봉 +6점")
        self.assertIn("거래량", row["volume_bonus_reason"])

    def test_three_x_bearish_candidate_gets_no_bonus(self):
        rows = make_candles(last_volume_x=3.0, last_open_above=True)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec).scan(50_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertTrue(cand.ok, "음봉이어도 진입 필터 자체는 그대로 통과한다")
        self.assertEqual(cand.volume_ratio, 3.0)
        self.assertEqual(cand.volume_bonus, 0.0)
        self.assertEqual(cand.volume_bonus_label, "")
        self.assertAlmostEqual(cand.total_score, cand.factor_score, places=2)

    def test_below_three_x_bullish_gets_no_bonus(self):
        rows = make_candles(last_volume_x=2.9)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec).scan(50_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertTrue(cand.ok)
        self.assertEqual(cand.volume_bonus, 0.0)

    def test_bonus_raises_priority_and_changes_winner(self):
        # A: 팩터 94.4 + 거래량 3배↑ 양봉 +6 = 100.4 / B: 팩터 95.3 + 가산 없음
        a = make_candles(step=1.0045, last_volume_x=3.0)
        b = make_candles(step=1.0050, last_volume_x=1.5)
        spec = {
            "001440": {"price": a[-1]["close"], "candles": a},
            "015760": {"price": b[-1]["close"], "candles": b},
        }
        on = scanner_for(spec).scan(10_000_000, now=AFTER_CLOSE)
        self.assertEqual([c.symbol for c in on.passers], ["001440", "015760"])
        self.assertEqual(on.winner.symbol, "001440")
        self.assertEqual(on.winner.volume_bonus, 6.0)
        self.assertLess(
            {c.symbol: c for c in on.candidates}["001440"].factor_score,
            {c.symbol: c for c in on.candidates}["015760"].factor_score,
            "보너스 종목의 팩터 점수는 더 낮아야 가산점 효과를 확인할 수 있다",
        )

        # 가산점을 끄면(0점) 예전처럼 팩터 점수가 높은 B 가 1등
        off = scanner_for(spec, volume_bonus_points=0.0).scan(10_000_000, now=AFTER_CLOSE)
        self.assertEqual(off.winner.symbol, "015760")
        self.assertEqual(off.winner.volume_bonus, 0.0)

    def test_volume_bonus_stacks_with_supply_bonus(self):
        rows = make_candles(last_volume_x=3.0)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec, guards=_guards(8.0)).scan(50_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertEqual(cand.bonus, 8.0)
        self.assertEqual(cand.volume_bonus, 6.0)
        self.assertEqual(cand.total_bonus, 14.0)
        self.assertAlmostEqual(cand.total_score, cand.factor_score + 14.0, places=2)

    def test_bonus_does_not_change_filters_or_failed_candidates(self):
        # 거래량 3배 양봉이지만 추세가 무너진 종목은 여전히 탈락이고 가산점도 없다
        rows = make_candles(step=0.994, last_volume_x=3.0)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec).scan(10_000_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertFalse(cand.ok)
        self.assertIn("trend", cand.decision.fails)
        self.assertEqual(cand.volume_bonus, 0.0)

    def test_bonus_uses_given_ratio_even_when_volume_filter_off(self):
        # 거래량 필터를 꺼도 가산점은 거래량 배수를 직접 계산해 판단한다
        rows = make_candles(last_volume_x=3.0)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec, volume_enabled=False).scan(50_000, now=AFTER_CLOSE)
        cand = res.candidates[0]
        self.assertTrue(cand.ok)
        self.assertIsNone(cand.decision.volume_ratio)
        self.assertEqual(cand.volume_bonus, 6.0)


# ── 설정 ──────────────────────────────────────────────
class VolumeBonusSettingsTests(unittest.TestCase):
    def test_defaults(self):
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(Path(tempfile.mkdtemp()) / "none.env")
        self.assertTrue(s.volume_bonus_enabled)
        self.assertEqual(s.volume_bonus_points, 6.0)
        self.assertEqual(s.volume_bonus_ratio, 3.0)
        self.assertIn("양봉", dict(s.summary())["거래량 3배↑ 양봉 가산점"])
        self.assertIn("3.0배", dict(s.summary())["거래량 3배↑ 양봉 가산점"])
        self.assertEqual([w for w in s.validate() if "양봉" in w], [])

    def test_env_keys(self):
        env = Path(tempfile.mkdtemp()) / ".env"
        env.write_text(
            "VOLUME_BONUS_ENABLED=false\nVOLUME_BONUS_POINTS=8\nVOLUME_BONUS_RATIO=2.5\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertFalse(s.volume_bonus_enabled)
        self.assertEqual(s.volume_bonus_points, 8.0)
        self.assertEqual(s.volume_bonus_ratio, 2.5)
        self.assertEqual(dict(s.summary())["거래량 3배↑ 양봉 가산점"], "꺼짐")

    def test_zero_points_warns(self):
        env = Path(tempfile.mkdtemp()) / ".env"
        env.write_text("VOLUME_BONUS_POINTS=0\n", encoding="utf-8")
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertTrue(any("양봉 가산점" in w for w in s.validate()), s.validate())

    def test_build_scanner_wires_settings(self):
        d = Path(tempfile.mkdtemp())
        s = Settings(
            state_dir=str(d),
            watchlist=[WatchItem("001440", "대한전선")],
            volume_bonus_enabled=True, volume_bonus_points=8.0, volume_bonus_ratio=2.5,
        )
        sc = build_scanner(s, None, demo=True)
        self.assertEqual(sc.volume_bonus_points, 8.0)
        self.assertEqual(sc.volume_bonus_ratio, 2.5)

        s.volume_bonus_enabled = False
        sc_off = build_scanner(s, None, demo=True)
        self.assertEqual(sc_off.volume_bonus_points, 0.0)


# ── 상태 · 저널 · 출력 ────────────────────────────────
class _SpyScanner:
    def __init__(self, winner: Candidate):
        self.winner = winner
        self.watchlist = [WatchItem(winner.symbol, winner.name)]
        self.last = None

    def scan(self, per_order_krw, now=None, force=False):
        res = ScanResult(at="2026-12-15 16:00:00", per_order_krw=per_order_krw,
                         candidates=[self.winner], winner=self.winner)
        self.last = res
        return res


class VolumeBonusDisplayTests(unittest.TestCase):
    def test_engine_journal_and_status_show_volume_bonus(self):
        s = Settings(
            client_id="test-id", client_secret="test-secret", account_seq="1",
            symbol="001440", symbol_name="대한전선", strategy="simons",
            base_price=20_000, per_order_krw=200_000, per_buy_krw=200_000,
            daily_limit_krw=1_000_000, state_dir=tempfile.mkdtemp(prefix="dog-volbonus-"),
            min_request_interval=0.0, market_hours_only=False,
        )
        broker = PaperBroker(cash=1_000_000, price=10_000, symbol="001440", name="대한전선")
        winner = Candidate(symbol="015760", name="한국전력", price=10_000.0, ok=True,
                           code="pass", factor_score=82.0, volume_ratio=3.4, volume_bonus=6.0,
                           volume_bonus_reason="거래량 3.40배 ≥ 3.0배 + 양봉 → 가산 +6점")
        engine = Engine(broker, s, state_dir=Path(s.state_dir), scanner=_SpyScanner(winner))
        snap = engine.cycle(force=True)

        row = snap["scanner"]["winner"]
        self.assertEqual(row["volume_bonus"], 6.0)
        self.assertEqual(row["volume_bonus_label"], "거래량 3배↑ 양봉 +6점")
        self.assertAlmostEqual(row["total_score"], 88.0, places=1)

        rows = [json.loads(x) for x in
                (Path(s.state_dir) / "journal.jsonl").read_text(encoding="utf-8").strip().splitlines()]
        scans = [r for r in rows if r["side"] == "SCAN"]
        self.assertEqual(len(scans), 1)
        self.assertIn("거래량 3배↑ 양봉 +6점", scans[0]["reason"])

    def test_print_scan_shows_bonus(self):
        rows = make_candles(last_volume_x=3.0)
        spec = {"001440": {"price": rows[-1]["close"], "candles": rows}}
        res = scanner_for(spec).scan(50_000, now=AFTER_CLOSE)
        s = Settings(state_dir=tempfile.mkdtemp(prefix="dog-volbonus-"))
        out = io.StringIO()
        with redirect_stdout(out):
            print_scan(res, s)
        text = out.getvalue()
        self.assertIn("거래량 3배↑ 양봉", text)
        self.assertIn("순위 가산", text)
        self.assertIn("가산 +6점", text)


if __name__ == "__main__":
    unittest.main()
