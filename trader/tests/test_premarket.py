"""장전 후보 미리 뽑기 테스트 — 08:30~09:00 KST · 전일 종가 기준 · 주문 없음.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v

확인하는 것
- 창: 평일 08:29 차단 · 08:30 허용 · 08:59 허용 · 09:00(장 시작) 차단 · 주말 차단
- 전일 종가 기준: 마지막 봉(전일) 종가를 현재가 자리에 놓고 추세·거래량·팩터 점수를 계산한다
- 브리핑: 52(또는 N)종목 중 상위 10개 · 통과 종목 먼저 · state/premarket.json 저장 · 주기(기본 300초) 지키기
- 엔진: 08:30~09:00 사이 cycle 은 주문하지 않고 후보만 준비(status.premarket · skipped='장전 …')
- 텔레그램 요약 문구 · CLI `--premarket` (데모)
"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

from trader.bot import cmd_premarket
from trader.config import Settings
from trader.engine import Engine, PaperBroker
from trader.guards import GuardSet
from trader.notifier import TelegramNotifier
from trader.premarket import (
    DEFAULT_PREMARKET_END,
    DEFAULT_PREMARKET_START,
    DEFAULT_PREMARKET_TOP,
    PremarketBriefing,
    build_premarket,
    completed_candles,
    evaluate_premarket,
    in_premarket_window,
    premarket_window,
)
from trader.scanner import WatchItem
from trader.supply import ShortsWatch


def rising_candles(n: int = 200, start: float = 20_000.0, step: float = 1.006,
                   last_volume_x: float = 2.0) -> list:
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
    if rows:
        rows[-1]["volume"] = 1_000_000.0 * last_volume_x
    return rows


def falling_candles(n: int = 200, start: float = 20_000.0, step: float = 0.994) -> list:
    return rising_candles(n, start, step, last_volume_x=1.0)


def at(day: tuple, hh: int, mm: int) -> datetime:
    return datetime(day[0], day[1], day[2], hh, mm)


FRI = (2026, 12, 25)      # 금요일
SAT = (2026, 12, 26)      # 토요일


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id", client_secret="test-secret", account_seq="1",
        symbol="005930", symbol_name="테스트", strategy="simons", base_price=None,
        per_order_krw=50_000, per_buy_krw=50_000, daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-premarket-"), min_request_interval=0.0,
        watchlist=[WatchItem("111111", "상승주"), WatchItem("222222", "하락주")],
    )
    base.update(kw)
    return Settings(**base)


def _guards() -> GuardSet:
    return GuardSet(supply=None, disclosure=None, shorts=ShortsWatch(),
                    events=[], econ_enabled=False, supply_enabled=False,
                    disclosure_enabled=False, shorts_enabled=False)


# ── 시간 창 ───────────────────────────────────────────
class PremarketWindowTests(unittest.TestCase):
    def test_boundaries(self):
        self.assertFalse(in_premarket_window(at(FRI, 8, 29)))
        self.assertTrue(in_premarket_window(at(FRI, 8, 30)))
        self.assertTrue(in_premarket_window(at(FRI, 8, 59)))
        self.assertFalse(in_premarket_window(at(FRI, 9, 0)), "09:00 은 장 시작 — 장전 창 아님")
        self.assertFalse(in_premarket_window(at(FRI, 7, 0)))

    def test_weekend_is_not_premarket(self):
        self.assertFalse(in_premarket_window(at(SAT, 8, 45)))

    def test_window_dict(self):
        w = premarket_window(at(FRI, 8, 45))
        self.assertEqual(w["start"], DEFAULT_PREMARKET_START)
        self.assertEqual(w["end"], DEFAULT_PREMARKET_END)
        self.assertEqual(w["start"], "08:30")
        self.assertEqual(w["end"], "09:00")
        self.assertEqual(w["now"], "08:45")
        self.assertTrue(w["active"])
        self.assertFalse(premarket_window(at(FRI, 9, 5))["active"])


# ── 전일 종가 기준 ────────────────────────────────────
class PremarketEvaluateTests(unittest.TestCase):
    def test_completed_candles_drops_zero_volume_today_bar(self):
        rows = rising_candles(5)
        zero = dict(rows[-1])
        zero.update(open=rows[-1]["close"], close=rows[-1]["close"], volume=0.0)
        trimmed = completed_candles(rows + [zero])
        self.assertEqual(len(trimmed), len(rows))
        self.assertEqual(trimmed[-1], rows[-1])
        self.assertEqual(len(completed_candles(rows)), len(rows))

    def test_evaluate_uses_prev_close(self):
        rows = rising_candles(200, 20_000, 1.006, 2.0)
        r = evaluate_premarket(rows, code="111111", name="상승주", now=at(FRI, 8, 45),
                               factor_min_score=0.0)
        self.assertEqual(r["prev_close"], rows[-1]["close"])
        self.assertAlmostEqual(r["prev_change_pct"], 0.6, places=1)
        self.assertTrue(r["trend_ok"], r["reason"])
        self.assertTrue(r["volume_ok"], r["reason"])
        self.assertIsNotNone(r["factor_score"])
        self.assertTrue(r["ok"])

    def test_falling_series_fails_trend(self):
        rows = falling_candles(200)
        r = evaluate_premarket(rows, code="222222", name="하락주", now=at(FRI, 8, 45))
        self.assertFalse(r["ok"])
        self.assertFalse(r["trend_ok"])

    def test_empty_candles_is_judgement_pending(self):
        r = evaluate_premarket([], code="000000", now=at(FRI, 8, 45))
        self.assertTrue(r["ok"])
        self.assertIn("판단 보류", r["reason"])


# ── 브리핑 ────────────────────────────────────────────
class PremarketBriefingTests(unittest.TestCase):
    def _brief(self, tmp: Path | None = None, top_n: int = 10, clock=None, **kw):
        items = [WatchItem(f"{i:06d}", f"종목{i}") for i in range(1, 13)]
        data = {}
        for i, it in enumerate(items):
            data[it.code] = rising_candles(200, 20_000, 1.006, 2.0) if i < 4 else falling_candles(200)
        calls = {"n": 0}

        def candles(code):
            calls["n"] += 1
            return data[code]

        brief = PremarketBriefing(watchlist=items, candles=candles,
                                  filter_params=dict(trend_enabled=True, volume_enabled=True,
                                                     factor_enabled=True, volume_surge_ratio=1.1,
                                                     factor_min_score=50.0, lookback=20,
                                                     ma_short=20, ma_mid=60, ma_long=150,
                                                     trend_mode="above_short_mid"),
                                  top_n=top_n, state_dir=tmp, request_interval=0.0,
                                  sleep=lambda s: None, clock=clock or (lambda: 0.0), **kw)
        return brief, calls, data

    def test_run_returns_top_n_ranked(self):
        tmp = Path(tempfile.mkdtemp())
        brief, calls, _data = self._brief(tmp)
        res = brief.run(now=at(FRI, 8, 45))
        self.assertEqual(res["count"], 12)
        self.assertEqual(res["evaluated"], 12)
        self.assertEqual(res["passed"], 4)
        self.assertEqual(len(res["top"]), 10)
        self.assertEqual(res["top_n"], 10)
        self.assertEqual(calls["n"], 12)
        # 통과 종목이 먼저, 그 안에서 (팩터+가산) 점수 내림차순
        self.assertTrue(all(r["ok"] for r in res["top"][:4]))
        self.assertFalse(any(r["ok"] for r in res["top"][4:]))
        scores = [r["total_score"] for r in res["top"][4:]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual([r["rank"] for r in res["top"]], list(range(1, 11)))
        self.assertEqual(res["window"]["start"], "08:30")
        self.assertIn("주문하지 않습니다", res["note"])
        # 파일 저장
        saved = json.loads((tmp / "premarket.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["date"], "2026-12-25")
        self.assertEqual(len(saved["top"]), 10)

    def test_top_n_setting_limits_rows(self):
        brief, _calls, _d = self._brief(Path(tempfile.mkdtemp()), top_n=5)
        res = brief.run(now=at(FRI, 8, 45))
        self.assertEqual(len(res["top"]), 5)

    def test_maybe_run_only_in_window_and_interval(self):
        t = {"now": 0.0}
        brief, calls, _d = self._brief(Path(tempfile.mkdtemp()), clock=lambda: t["now"], interval_seconds=300.0)
        self.assertIsNone(brief.maybe_run(now=at(FRI, 8, 29)), "08:30 전에는 뽑지 않는다")
        self.assertEqual(calls["n"], 0)
        res = brief.maybe_run(now=at(FRI, 8, 30))
        self.assertIsNotNone(res)
        self.assertEqual(calls["n"], 12)
        t["now"] = 100.0
        brief.maybe_run(now=at(FRI, 8, 40))
        self.assertEqual(calls["n"], 12, "주기(300초) 안에는 다시 훑지 않는다")
        t["now"] = 301.0
        brief.maybe_run(now=at(FRI, 8, 45))
        self.assertEqual(calls["n"], 24, "주기가 지나면 다시 훑는다")
        t["now"] = 700.0
        brief.maybe_run(now=at(FRI, 9, 5))
        self.assertEqual(calls["n"], 24, "09:00 이후(장중)에는 장전 브리핑을 다시 돌리지 않는다")

    def test_candle_error_is_recorded_not_fatal(self):
        items = [WatchItem("111111", "상승주"), WatchItem("222222", "고장주")]
        data = {"111111": rising_candles(200, 20_000, 1.006, 2.0)}

        def candles(code):
            if code not in data:
                raise RuntimeError("API 끊김")
            return data[code]

        brief = PremarketBriefing(watchlist=items, candles=candles,
                                  filter_params=dict(trend_enabled=True, volume_enabled=True,
                                                     factor_enabled=True, volume_surge_ratio=1.1,
                                                     factor_min_score=0.0, lookback=20,
                                                     ma_short=20, ma_mid=60, ma_long=150,
                                                     trend_mode="above_short_mid"),
                                  top_n=10, request_interval=0.0, sleep=lambda s: None)
        res = brief.run(now=at(FRI, 8, 45))
        by_code = {r["code"]: r for r in res["top"]}
        self.assertIn("조회 실패", by_code["222222"]["reason"])
        self.assertEqual(res["evaluated"], 1)


# ── 엔진 ──────────────────────────────────────────────
class _FakeNotifier:
    def __init__(self):
        self.active = True
        self.premarket = []

    def notify_premarket(self, day, rows=None, **kw):
        self.premarket.append((day, rows, kw))
        return True

    def __getattr__(self, name):
        if name.startswith("notify_"):
            return lambda *a, **k: True
        raise AttributeError(name)


class PremarketEngineTests(unittest.TestCase):
    def build(self, **kw):
        s = make_settings(**kw)
        broker = PaperBroker(cash=1_000_000, price=10_000, symbol="111111", name="상승주")
        data = {"111111": rising_candles(200, 20_000, 1.006, 2.0),
                "222222": falling_candles(200)}
        brief = PremarketBriefing(
            watchlist=s.watchlist, candles=lambda code: data[code],
            filter_params=dict(trend_enabled=True, volume_enabled=True, factor_enabled=True,
                               volume_surge_ratio=1.1, factor_min_score=0.0, lookback=20,
                               ma_short=20, ma_mid=60, ma_long=150, trend_mode="above_short_mid"),
            top_n=10, state_dir=Path(s.state_dir), request_interval=0.0,
            sleep=lambda x: None, interval_seconds=300.0, clock=lambda: self.t[0],
        )
        notifier = _FakeNotifier()
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_guards(),
                        premarket=brief, notifier=notifier)
        return s, broker, engine, notifier

    t = [0.0]

    def test_premarket_cycle_prepares_candidates_without_orders(self):
        self.t[0] = 0.0
        s, broker, engine, notifier = self.build()
        snap = engine.cycle(now=at(FRI, 8, 45))
        self.assertEqual(snap["skipped"], "장전 — 후보만 준비(주문 없음)")
        self.assertEqual(broker.fills, [], "장전에는 절대 주문하지 않는다")
        self.assertEqual(engine.risk.position.qty, 0)
        pm = snap["premarket"]
        self.assertTrue(pm["enabled"])
        self.assertTrue(pm["window"]["active"])
        self.assertTrue(pm["order_none"])
        self.assertEqual(pm["count"], 2)
        self.assertEqual(len(pm["top"]), 2)
        self.assertEqual(pm["top"][0]["code"], "111111")
        self.assertTrue(pm["top"][0]["ok"])
        self.assertEqual(pm["passed"], 1)

        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["premarket"]["top"][0]["code"], "111111")
        self.assertEqual(status["premarket"]["window"]["start"], "08:30")
        self.assertTrue((Path(s.state_dir) / "premarket.json").exists())

        # 텔레그램 요약은 하루 한 번
        self.assertEqual(len(notifier.premarket), 1)
        self.t[0] = 400.0
        engine.cycle(now=at(FRI, 8, 55))
        self.assertEqual(len(notifier.premarket), 1, "같은 날 두 번째 브리핑은 알림을 다시 보내지 않는다")

    def test_no_premarket_outside_window(self):
        self.t[0] = 0.0
        s, broker, engine, notifier = self.build()
        snap = engine.cycle(now=at(FRI, 9, 5))
        self.assertNotEqual(snap.get("skipped"), "장전 — 후보만 준비(주문 없음)")
        self.assertEqual(len(notifier.premarket), 0)
        self.assertEqual(engine.premarket_state(at(FRI, 9, 5))["top"], [])

    def test_premarket_never_blocks_day_entry_window(self):
        # 장전 브리핑이 끝난 뒤 09:05 에는 평소대로 매수 창이 열려 있다
        self.t[0] = 0.0
        s, broker, engine, _n = self.build()
        engine.cycle(now=at(FRI, 8, 45))
        snap = engine.cycle(now=at(FRI, 9, 5))
        self.assertTrue(snap["entry_window"]["active"])
        self.assertEqual(snap["entry_window"]["code"], "pass")


# ── 설정 · 알림 · CLI ─────────────────────────────────
class PremarketMiscTests(unittest.TestCase):
    def test_settings_defaults_and_env(self):
        s = Settings()
        self.assertTrue(s.premarket_enabled)
        self.assertEqual(s.premarket_start, "08:30")
        self.assertEqual(s.premarket_end, "09:00")
        self.assertEqual(s.premarket_top, DEFAULT_PREMARKET_TOP)
        self.assertIn("장전 후보 미리 뽑기", dict(s.summary()))

        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("PREMARKET_ENABLED=true\nPREMARKET_START=8:20\nPREMARKET_END=9:00\n"
                       "PREMARKET_TOP=7\nPREMARKET_INTERVAL_SECONDS=120\n", encoding="utf-8")
        s2 = Settings.load(env)
        self.assertEqual(s2.premarket_start, "08:20")
        self.assertEqual(s2.premarket_top, 7)
        self.assertEqual(s2.premarket_interval_seconds, 120.0)

        env.write_text("PREMARKET_ENABLED=false\n", encoding="utf-8")
        self.assertIn("꺼짐", Settings.load(env).premarket_summary())

    def test_validate_warns_bad_window(self):
        s = Settings(premarket_enabled=True, premarket_start="09:00", premarket_end="08:30")
        w = s.validate()
        self.assertTrue(any("장전 후보 시간대" in x for x in w), w)

    def test_build_premarket_none_when_disabled(self):
        self.assertIsNone(build_premarket(make_settings(premarket_enabled=False)))
        self.assertIsNone(build_premarket(make_settings(watchlist=[])))

    def test_notifier_premarket_message(self):
        n = TelegramNotifier(token="t", chat_id="c")
        msg = n.premarket_message("2026-12-25", [
            {"rank": 1, "code": "111111", "name": "상승주", "prev_close": 20_000,
             "prev_change_pct": 1.2, "factor_score": 78.0, "total_score": 84.0, "ok": True},
            {"rank": 2, "code": "222222", "name": "하락주", "prev_close": 10_000,
             "prev_change_pct": -0.5, "factor_score": 40.0, "total_score": 40.0, "ok": False},
        ], passed=1, count=52)
        self.assertIn("[모의] 🌅 Dog 장전 관심 후보 — 2026-12-25", msg)
        self.assertIn("관심종목 52개 · 필터 통과 1개", msg)
        self.assertIn("1. 상승주(111111)", msg)
        self.assertIn("전일 20,000원 +1.2%", msg)
        self.assertIn("장전에는 주문하지 않습니다", msg)

    def test_cmd_premarket_demo_writes_state(self):
        s = make_settings(watchlist=[WatchItem("111111", "상승주"), WatchItem("222222", "하락주")],
                          state_dir=tempfile.mkdtemp(prefix="dog-premarket-cli-"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cmd_premarket(s, demo=True)
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("장전 관심 후보", out)
        self.assertIn("주문 없음", out)
        self.assertIn("상위 2개", out)
        self.assertTrue((Path(s.state_dir) / "premarket.json").exists())


if __name__ == "__main__":
    unittest.main()
