"""시초가 갭상승(+5% 이상) 추격 방지 필터 테스트 — MAX_OPEN_GAP_PCT.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v

확인하는 것
- 순수 함수: 시초가 갭 +6% 차단(gap_fail · '시초가 갭상승 과열(+6.0% >= +5%)') · +2% 통과 ·
  현재가 등락률 +6% 차단 · 시가 갭만 +6%여도 차단 · 기준 경계(+5.0% 포함) · 끄면 통과
- 설정(.env): OPEN_GAP_ENABLED · MAX_OPEN_GAP_PCT 기본값과 파싱
- 스캐너: 갭상승 종목은 SKIP(gap_fail)으로 1등이 되지 않고 사유가 상태에 남는다
- 엔진: 갭상승이면 FILTER(gap_fail)로 진입 차단 · +2%면 매수 · 끄면 갭상승도 매수
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from trader.config import Settings
from trader.engine import Engine, PaperBroker, Quote
from trader.filters import (
    DEFAULT_MAX_OPEN_GAP_PCT,
    KST,
    evaluate_open_gap,
    gap_context_from_candles,
)
from trader.guards import GuardSet
from trader.scanner import Scanner, WatchItem
from trader.supply import ShortsWatch


def make_candles(n: int = 200, start: float = 20_000.0, step: float = 1.006,
                 last_open_mult: float | None = None) -> list:
    """완만히 오르는 일봉 n개. last_open_mult 를 주면 마지막 봉 시가를 직전 종가 × 그 배수로 둔다."""
    rows = []
    price = float(start)
    for _ in range(n):
        open_ = price
        close = price * step
        rows.append({
            "open": round(open_, 2), "high": round(max(open_, close) * 1.002, 2),
            "low": round(min(open_, close) * 0.998, 2), "close": round(close, 2),
            "volume": 1_000_000.0,
        })
        price = close
    if rows and last_open_mult:
        rows[-1]["open"] = round(rows[-2]["close"] * last_open_mult, 2)
        rows[-1]["high"] = max(rows[-1]["high"], rows[-1]["open"])
    return rows


def _guards() -> GuardSet:
    return GuardSet(supply=None, disclosure=None, shorts=ShortsWatch(),
                    events=[], econ_enabled=False, supply_enabled=False,
                    disclosure_enabled=False, shorts_enabled=False)


class GapBroker(PaperBroker):
    """전일 종가·당일 시가를 지정할 수 있는 모의 브로커 (PaperBroker 는 둘 다 현재가로 고정)."""

    def __init__(self, price: float, prev_close: float, day_open: float, **kw):
        super().__init__(cash=1_000_000, price=price, symbol="005930", name="테스트", **kw)
        self.prev_close = float(prev_close)
        self.day_open = float(day_open)

    def quote(self) -> Quote:
        return Quote(price=self._price, prev_close=self.prev_close,
                     prev_range=self.prev_close * 0.02, day_open=self.day_open)


# ── 순수 함수 ─────────────────────────────────────────
class OpenGapFunctionTests(unittest.TestCase):
    def test_gap_6pct_is_blocked_with_reason(self):
        d = evaluate_open_gap(10_600, prev_close=10_000, day_open=10_600)
        self.assertFalse(d.ok)
        self.assertEqual(d.code, "gap_fail")
        self.assertEqual(d.label(), "갭과열")
        self.assertEqual(d.reason, "시초가 갭상승 과열(+6.0% >= +5%)")
        self.assertEqual(d.gap_pct, 6.0)
        self.assertEqual(d.open_gap_pct, 6.0)
        self.assertEqual(d.price_gap_pct, 6.0)

    def test_gap_2pct_passes(self):
        d = evaluate_open_gap(10_200, prev_close=10_000, day_open=10_200)
        self.assertTrue(d.ok)
        self.assertEqual(d.code, "pass")
        self.assertIn("+2.0%", d.reason)

    def test_exactly_5pct_is_blocked(self):
        d = evaluate_open_gap(10_500, prev_close=10_000, day_open=10_500)
        self.assertFalse(d.ok)
        self.assertEqual(d.code, "gap_fail")
        self.assertIn(">= +5%", d.reason)

    def test_price_gap_blocks_when_open_was_small(self):
        # 시가 +1% 로 열었지만 현재가가 +6% 로 올라온 경우 — 고점 추격 금지
        d = evaluate_open_gap(10_600, prev_close=10_000, day_open=10_100)
        self.assertFalse(d.ok)
        self.assertEqual(d.code, "gap_fail")
        self.assertEqual(d.open_gap_pct, 1.0)
        self.assertEqual(d.price_gap_pct, 6.0)
        self.assertEqual(d.gap_pct, 6.0)

    def test_open_gap_blocks_even_after_price_falls_back(self):
        # 시초가 +6% 갭으로 뜬 종목 — 지금 +2% 로 내려왔어도 갭상승 과열
        d = evaluate_open_gap(10_200, prev_close=10_000, day_open=10_600)
        self.assertFalse(d.ok)
        self.assertEqual(d.open_gap_pct, 6.0)
        self.assertEqual(d.price_gap_pct, 2.0)

    def test_day_open_missing_uses_price_change(self):
        d = evaluate_open_gap(10_600, prev_close=10_000, day_open=None)
        self.assertFalse(d.ok)
        self.assertIsNone(d.open_gap_pct)
        self.assertEqual(d.price_gap_pct, 6.0)
        ok = evaluate_open_gap(10_200, prev_close=10_000, day_open=None)
        self.assertTrue(ok.ok)

    def test_no_prev_close_is_no_data_pass(self):
        d = evaluate_open_gap(10_600, prev_close=None, day_open=None)
        self.assertTrue(d.ok)
        self.assertEqual(d.code, "no_data")
        self.assertIn("판단 보류", d.reason)

    def test_disabled_or_zero_threshold_is_off(self):
        off = evaluate_open_gap(10_600, prev_close=10_000, day_open=10_600, enabled=False)
        self.assertTrue(off.ok)
        self.assertEqual(off.code, "off")
        zero = evaluate_open_gap(10_600, prev_close=10_000, day_open=10_600, max_gap_pct=0)
        self.assertTrue(zero.ok)
        self.assertEqual(zero.code, "off")

    def test_custom_threshold(self):
        d = evaluate_open_gap(10_600, prev_close=10_000, day_open=10_600, max_gap_pct=7.0)
        self.assertTrue(d.ok)
        self.assertIn("< +7%", d.reason)
        self.assertEqual(d.max_gap_pct, 7.0)

    def test_gap_context_from_candles(self):
        rows = make_candles(5, 10_000, 1.0)
        rows[-1]["open"] = rows[-2]["close"] * 1.06
        prev_close, day_open = gap_context_from_candles(rows)
        self.assertAlmostEqual(prev_close, rows[-2]["close"])
        self.assertAlmostEqual(day_open, rows[-2]["close"] * 1.06)
        self.assertEqual(gap_context_from_candles(rows[:1]), (None, None))
        self.assertEqual(gap_context_from_candles([]), (None, None))

    def test_default_is_5_percent(self):
        self.assertEqual(DEFAULT_MAX_OPEN_GAP_PCT, 5.0)


# ── 설정(.env) ────────────────────────────────────────
class OpenGapConfigTests(unittest.TestCase):
    def test_defaults(self):
        s = Settings()
        self.assertTrue(s.open_gap_enabled)
        self.assertEqual(s.max_open_gap_pct, 5.0)
        self.assertIn("+5.0%", s.open_gap_summary())
        self.assertIn("시초가 갭상승 필터", dict(s.summary()))

    def test_env_keys_are_read(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("MAX_OPEN_GAP_PCT=7.5\nOPEN_GAP_ENABLED=true\n", encoding="utf-8")
        s = Settings.load(env)
        self.assertEqual(s.max_open_gap_pct, 7.5)
        self.assertIn("+7.5%", s.open_gap_summary())

    def test_env_can_turn_off(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("OPEN_GAP_ENABLED=false\n", encoding="utf-8")
        s = Settings.load(env)
        self.assertFalse(s.open_gap_enabled)
        self.assertIn("꺼짐", s.open_gap_summary())

    def test_validate_warns_zero_threshold(self):
        s = Settings(open_gap_enabled=True, max_open_gap_pct=0.0)
        w = s.validate()
        self.assertTrue(any("MAX_OPEN_GAP_PCT" in x for x in w), w)


# ── 스캐너 ────────────────────────────────────────────
class OpenGapScannerTests(unittest.TestCase):
    def _scanner(self, candles_by_code, **kw):
        quote = lambda code: candles_by_code[code][-1]["close"]
        candles = lambda code: candles_by_code[code]
        base = dict(trend_enabled=False, volume_enabled=False, factor_enabled=False,
                    volume_bonus_points=0.0, volume_bonus_ratio=0.0,
                    request_sleep=False, sleep=lambda s: None)
        base.update(kw)
        items = [WatchItem(c, n) for c, n in (("111111", "갭상승주"), ("222222", "정상주"))]
        return Scanner(items, quote=quote, candles=candles, **base)

    def test_gap_up_symbol_is_skipped(self):
        gapped = make_candles(10, 10_000, 1.0, last_open_mult=1.06)   # 시가 +6% 갭상승
        normal = make_candles(10, 10_000, 1.0)
        candles = {"111111": gapped, "222222": normal}
        sc = self._scanner(candles)
        res = sc.scan(per_order_krw=50_000, force=True)
        by_code = {c.symbol: c for c in res.candidates}
        gap = by_code["111111"]
        self.assertFalse(gap.ok)
        self.assertEqual(gap.code, "gap_fail")
        self.assertEqual(gap.reason, "시초가 갭상승 과열(+6.0% >= +5%)")
        self.assertEqual(gap.gap_pct, 6.0)
        self.assertTrue(by_code["222222"].ok)
        self.assertEqual(res.winner.symbol, "222222")
        d = res.as_dict()
        self.assertEqual(d["gap_blocked"], 1)
        self.assertEqual(d["passed"], 1)

    def test_minus_gap_or_small_gap_passes(self):
        gapped = make_candles(10, 10_000, 1.0, last_open_mult=1.02)   # +2% — 통과
        normal = make_candles(10, 10_000, 1.0)
        candles = {"111111": gapped, "222222": normal}
        res = self._scanner(candles).scan(per_order_krw=50_000, force=True)
        by_code = {c.symbol: c for c in res.candidates}
        self.assertTrue(by_code["111111"].ok, by_code["111111"].reason)
        self.assertIn(by_code["111111"].code, ("pass", "off"))

    def test_disabled_pass_filter_admits_gap_up(self):
        gapped = make_candles(10, 10_000, 1.0, last_open_mult=1.06)
        normal = make_candles(10, 10_000, 1.0)
        candles = {"111111": gapped, "222222": normal}
        res = self._scanner(candles, open_gap_enabled=False).scan(per_order_krw=50_000, force=True)
        by_code = {c.symbol: c for c in res.candidates}
        self.assertTrue(by_code["111111"].ok)
        self.assertEqual(res.as_dict()["gap_blocked"], 0)


# ── 엔진 ──────────────────────────────────────────────
DAY = (2026, 12, 18)   # 금요일


def at(hh: int, mm: int) -> datetime:
    return datetime(DAY[0], DAY[1], DAY[2], hh, mm)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id", client_secret="test-secret", account_seq="1",
        symbol="005930", symbol_name="테스트", strategy="simons", base_price=None,
        per_order_krw=50_000, per_buy_krw=50_000, daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-gap-"), min_request_interval=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _journal(state_dir) -> list:
    path = Path(state_dir) / "journal.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class OpenGapEngineTests(unittest.TestCase):
    def build(self, prev_close: float, day_open: float, price: float | None = None, **kw):
        s = make_settings(**kw)
        px = price if price is not None else day_open
        broker = GapBroker(px, prev_close, day_open)
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_guards())
        return s, broker, engine

    def test_6pct_gap_is_blocked_and_recorded(self):
        s, broker, engine = self.build(prev_close=10_000, day_open=10_600)
        snap = engine.cycle(now=at(9, 10))
        self.assertEqual(snap["qty"], 0)
        self.assertEqual(broker.fills, [])
        gap_filters = [a for a in snap["actions"] if a.get("action") == "FILTER" and a.get("code") == "gap_fail"]
        self.assertEqual(len(gap_filters), 1, snap["actions"])
        self.assertEqual(gap_filters[0]["reason"], "시초가 갭상승 과열(+6.0% >= +5%)")
        self.assertEqual(snap["filters"]["code"], "gap_fail")
        self.assertEqual(snap["filters"]["label"], "갭과열")
        self.assertEqual(snap["open_gap"]["code"], "gap_fail")
        self.assertFalse(snap["open_gap"]["ok"])
        self.assertEqual(snap["open_gap"]["max_pct"], 5.0)

        rows = _journal(s.state_dir)
        gap_rows = [r for r in rows if r.get("side") == "FILTER" and r.get("code") == "gap_fail"]
        self.assertEqual(len(gap_rows), 1)
        self.assertIn("시초가 갭상승 과열", gap_rows[0]["reason"])

        # 같은 날 같은 코드의 FILTER 일지는 한 번만 남는다
        engine.cycle(now=at(9, 11))
        rows = _journal(s.state_dir)
        self.assertEqual(sum(1 for r in rows if r.get("side") == "FILTER" and r.get("code") == "gap_fail"), 1)

        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["filters"]["code"], "gap_fail")
        self.assertEqual(status["open_gap"]["gap_pct"], 6.0)

    def test_2pct_gap_buys(self):
        s, broker, engine = self.build(prev_close=10_000, day_open=10_200)
        snap = engine.cycle(now=at(9, 10))
        self.assertEqual(snap["qty"], 4, snap["actions"])
        self.assertTrue(any(a.get("action") == "BUY" for a in snap["actions"]))
        self.assertTrue(snap["open_gap"]["ok"])
        self.assertAlmostEqual(snap["open_gap"]["gap_pct"], 2.0)

    def test_disabled_allows_gap_up_buy(self):
        s, broker, engine = self.build(prev_close=10_000, day_open=10_600, open_gap_enabled=False)
        snap = engine.cycle(now=at(9, 10))
        self.assertEqual(snap["qty"], 4, snap["actions"])
        self.assertFalse(snap["open_gap"]["enabled"])

    def test_custom_threshold_blocks(self):
        s, broker, engine = self.build(prev_close=10_000, day_open=10_400)   # +4%
        snap = engine.cycle(now=at(9, 10))
        self.assertEqual(snap["qty"], 4, "기본 +5% 기준에서는 +4% 갭상승을 산다")

        s2, broker2, engine2 = self.build(prev_close=10_000, day_open=10_400, max_open_gap_pct=3.0)
        snap2 = engine2.cycle(now=at(9, 10))
        self.assertEqual(snap2["qty"], 0)
        self.assertEqual(snap2["filters"]["code"], "gap_fail")
        self.assertIn(">= +3%", snap2["filters"]["reason"])


if __name__ == "__main__":
    unittest.main()
