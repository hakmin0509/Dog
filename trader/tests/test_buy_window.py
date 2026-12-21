"""집중 매수 시간대(09:05~11:30) 테스트 — 신규 매수만 제한하고 청산은 장중 내내.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v

확인하는 것
- 순수 함수: 09:04 차단 · 09:05 허용 · 11:30 허용 · 11:31 차단, 옵션 끄면 하루 종일 허용
- 설정(.env): BUY_WINDOW_ENABLED · BUY_WINDOW_START · BUY_WINDOW_END 기본값과 파싱
- 엔진: 시간대 밖 신규 매수는 FILTER(time_fail)로 보류되고 이유가 상태·일지에 남는다
- 엔진: 11:31 에도 보유 포지션의 +3% 절반 익절 · 손절 · 트레일링 · 장 마감 청산은 정상 동작한다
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
    DEFAULT_BUY_WINDOW_END,
    DEFAULT_BUY_WINDOW_START,
    evaluate_entry_window,
    format_hhmm,
    in_buy_window,
    parse_hhmm,
)
from trader.guards import GuardSet
from trader.supply import ShortsWatch

# 2026-12-18 금요일(거래일) — 시간대 판단만 보므로 장 시간(09:00~15:30) 안의 평일을 쓴다
DAY = (2026, 12, 18)


def at(hh: int, mm: int, second: int = 0) -> datetime:
    return datetime(DAY[0], DAY[1], DAY[2], hh, mm, second)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id",
        client_secret="test-secret",
        account_seq="1",
        symbol="005930",
        symbol_name="테스트",
        strategy="simons",
        base_price=10_000,
        per_order_krw=50_000,
        per_buy_krw=50_000,
        daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-window-"),
        min_request_interval=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _guards() -> GuardSet:
    """경제캘린더·수급·공시를 끈 빈 안전장치 — 시간대 필터만 따로 본다."""
    return GuardSet(supply=None, disclosure=None, shorts=ShortsWatch(),
                    events=[], econ_enabled=False, supply_enabled=False,
                    disclosure_enabled=False, shorts_enabled=False)


def _journal(state_dir) -> list:
    path = Path(state_dir) / "journal.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ── 순수 함수 ─────────────────────────────────────────
class BuyWindowFunctionTests(unittest.TestCase):
    def test_parse_and_format_hhmm(self):
        self.assertEqual(parse_hhmm("09:05", 0), 9 * 60 + 5)
        self.assertEqual(parse_hhmm("9:05", 0), 9 * 60 + 5)
        self.assertEqual(parse_hhmm("0905", 0), 9 * 60 + 5)
        self.assertEqual(parse_hhmm("1030", 0), 10 * 60 + 30)
        self.assertEqual(parse_hhmm("24:00", 123), 123)   # 잘못된 값 → 기본값
        self.assertEqual(parse_hhmm("abc", 123), 123)
        self.assertEqual(parse_hhmm(None, 123), 123)
        self.assertEqual(format_hhmm(9 * 60 + 5), "09:05")
        self.assertEqual(format_hhmm(10 * 60 + 30), "10:30")

    def test_boundaries_0904_0905_1030_1031(self):
        start, end = parse_hhmm("09:05", 0), parse_hhmm("10:30", 0)
        self.assertFalse(in_buy_window(at(9, 4), start, end))
        self.assertFalse(in_buy_window(at(9, 4, 59), start, end))
        self.assertTrue(in_buy_window(at(9, 5), start, end))
        self.assertTrue(in_buy_window(at(10, 30), start, end))
        self.assertTrue(in_buy_window(at(10, 30, 59), start, end))
        self.assertFalse(in_buy_window(at(10, 31), start, end))

    def test_evaluate_entry_window_codes(self):
        blocked = evaluate_entry_window(at(9, 4), enabled=True, start="09:05", end="10:30")
        self.assertTrue(blocked.blocked)
        self.assertEqual(blocked.code, "time_fail")
        self.assertEqual(blocked.label(), "시간대 대기")
        self.assertFalse(blocked.window_ok)
        self.assertIn("09:05~10:30", blocked.reason)
        self.assertIn("신규 매수", blocked.reason)
        self.assertIn("청산", blocked.reason)

        allowed = evaluate_entry_window(at(9, 5), enabled=True, start="09:05", end="10:30")
        self.assertFalse(allowed.blocked)
        self.assertEqual(allowed.code, "pass")
        self.assertEqual(allowed.label(), "통과")
        self.assertTrue(allowed.window_ok)

        off = evaluate_entry_window(at(9, 4), enabled=False, start="09:05", end="10:30")
        self.assertFalse(off.blocked)
        self.assertEqual(off.code, "off")
        self.assertIn("꺼짐", off.reason)

    def test_defaults_are_0905_to_1130(self):
        self.assertEqual(DEFAULT_BUY_WINDOW_START, "09:05")
        self.assertEqual(DEFAULT_BUY_WINDOW_END, "11:30")


# ── 설정(.env) ────────────────────────────────────────
class BuyWindowConfigTests(unittest.TestCase):
    def test_defaults_are_on_with_0905_1130(self):
        s = Settings()
        self.assertTrue(s.buy_window_enabled)
        self.assertEqual(s.buy_window_start, "09:05")
        self.assertEqual(s.buy_window_end, "11:30")
        self.assertIn("09:05~11:30", s.buy_window_summary())
        self.assertIn("집중 매수 시간대", dict(s.summary()))

    def test_env_keys_are_read(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "BUY_WINDOW_ENABLED=true\n"
            "BUY_WINDOW_START=9:05\n"
            "BUY_WINDOW_END=1030\n",
            encoding="utf-8",
        )
        s = Settings.load(env)
        self.assertTrue(s.buy_window_enabled)
        self.assertEqual(s.buy_window_start, "09:05")     # 9:05 → 09:05 로 정규화
        self.assertEqual(s.buy_window_end, "10:30")

    def test_env_can_turn_window_off(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("BUY_WINDOW_ENABLED=false\n", encoding="utf-8")
        s = Settings.load(env)
        self.assertFalse(s.buy_window_enabled)
        self.assertIn("꺼짐", s.buy_window_summary())
        self.assertFalse(any("집중 매수 시간대 시작" in w for w in s.warnings))

    def test_env_defaults_when_missing(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("DRY_RUN=true\n", encoding="utf-8")
        s = Settings.load(env)
        self.assertTrue(s.buy_window_enabled)
        self.assertEqual(s.buy_window_start, "09:05")
        self.assertEqual(s.buy_window_end, "11:30")

    def test_validate_warns_when_start_after_end(self):
        s = make_settings(buy_window_start="10:30", buy_window_end="09:05")
        w = s.validate()
        self.assertTrue(any("집중 매수 시간대" in x for x in w), w)


# ── 엔진 ──────────────────────────────────────────────
class BuyWindowEngineTests(unittest.TestCase):
    def build(self, price: float = 10_000, **kw):
        s = make_settings(base_price=int(price), **kw)
        broker = PaperBroker(cash=1_000_000, price=price, symbol="005930", name="테스트")
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_guards())
        return s, broker, engine

    @staticmethod
    def _codes(actions, action):
        return [a for a in actions if a.get("action") == action]

    # ── 신규 매수 경계 ─────────────────────────────
    def test_0904_blocks_new_buy_with_reason(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 4))
        self.assertEqual(snap["qty"], 0, "09:04 에는 신규 매수를 보류한다")
        self.assertTrue(broker.fills == [])
        filters = self._codes(snap["actions"], "FILTER")
        self.assertEqual(len(filters), 1, snap["actions"])
        self.assertEqual(filters[0]["code"], "time_fail")
        self.assertIn("집중 매수 시간대", filters[0]["reason"])
        self.assertEqual(snap["filters"]["code"], "time_fail")
        self.assertEqual(snap["filters"]["label"], "시간대 대기")

        win = snap["entry_window"]
        self.assertTrue(win["enabled"])
        self.assertFalse(win["active"])
        self.assertEqual(win["start"], "09:05")
        self.assertEqual(win["end"], "11:30")
        self.assertEqual(win["now"], "09:04")
        self.assertIn("청산", win["scope"])

        rows = _journal(s.state_dir)
        blocked_rows = [r for r in rows if r.get("side") == "FILTER" and r.get("code") == "time_fail"]
        self.assertEqual(len(blocked_rows), 1)
        self.assertIn("집중 매수 시간대", blocked_rows[0]["reason"])

        # status.json 에도 이유와 시간대가 남는다
        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["entry_window"]["code"], "time_fail")
        self.assertFalse(status["entry_window"]["active"])
        self.assertEqual(status["filters"]["label"], "시간대 대기")

        # 같은 날 같은 코드의 FILTER 일지는 한 번만 남는다
        engine.cycle(now=at(9, 4))
        rows = _journal(s.state_dir)
        self.assertEqual(sum(1 for r in rows if r.get("side") == "FILTER" and r.get("code") == "time_fail"), 1)

    def test_0905_allows_new_buy(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 5))
        self.assertEqual(snap["qty"], 5, snap["actions"])
        self.assertTrue(self._codes(snap["actions"], "BUY"))
        self.assertFalse(self._codes(snap["actions"], "FILTER"))
        self.assertTrue(snap["entry_window"]["active"])
        self.assertEqual(snap["entry_window"]["code"], "pass")

    def test_1130_allows_new_buy(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(11, 30))
        self.assertEqual(snap["qty"], 5, snap["actions"])
        self.assertTrue(self._codes(snap["actions"], "BUY"))
        self.assertTrue(snap["entry_window"]["active"])

    def test_1131_blocks_new_buy(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(11, 31))
        self.assertEqual(snap["qty"], 0, "11:31 에는 신규 매수를 보류한다")
        self.assertEqual(broker.fills, [])
        filters = self._codes(snap["actions"], "FILTER")
        self.assertEqual(filters[0]["code"], "time_fail")
        self.assertFalse(snap["entry_window"]["active"])
        self.assertEqual(snap["entry_window"]["now"], "11:31")
        rows = _journal(s.state_dir)
        self.assertTrue(any(r.get("side") == "FILTER" and r.get("code") == "time_fail" for r in rows))

    def test_disabled_allows_entry_all_day(self):
        s, broker, engine = self.build(buy_window_enabled=False)
        snap = engine.cycle(now=at(9, 4))
        self.assertEqual(snap["qty"], 5, "옵션을 끄면 09:04 에도 산다")
        self.assertFalse(self._codes(snap["actions"], "FILTER"))
        self.assertFalse(snap["entry_window"]["enabled"])
        self.assertTrue(snap["entry_window"]["active"])
        self.assertEqual(snap["entry_window"]["code"], "off")

        # 다른 엔진으로 11:31 (장중 마감 전) 도 허용되는지
        s2, broker2, engine2 = self.build(buy_window_enabled=False)
        snap2 = engine2.cycle(now=at(11, 31))
        self.assertEqual(snap2["qty"], 5, "옵션을 끄면 11:31 에도 산다")
        self.assertFalse(self._codes(snap2["actions"], "FILTER"))
        self.assertEqual(snap2["entry_window"]["code"], "off")

    def test_custom_window_times(self):
        kw = dict(buy_window_start="09:30", buy_window_end="11:00")
        s, broker, engine = self.build(**kw)
        snap = engine.cycle(now=at(9, 10))
        self.assertEqual(snap["qty"], 0)
        self.assertEqual(_first_code(snap["actions"]), "time_fail")

        s2, broker2, engine2 = self.build(**kw)
        self.assertEqual(engine2.cycle(now=at(9, 30))["qty"], 5)

        s3, broker3, engine3 = self.build(**kw)
        self.assertEqual(engine3.cycle(now=at(11, 0))["qty"], 5)

        s4, broker4, engine4 = self.build(**kw)
        snap4 = engine4.cycle(now=at(11, 1))
        self.assertEqual(snap4["qty"], 0)
        self.assertEqual(_first_code(snap4["actions"]), "time_fail")

    def test_force_true_bypasses_window_for_demo_and_tests(self):
        s, broker, engine = self.build()
        snap = engine.cycle(force=True, now=at(11, 31))
        self.assertEqual(snap["qty"], 5, "force=True(데모·테스트)는 장 시간과 시간대 필터를 건너뛴다")

    # ── 11:31 이후에도 청산은 계속 ───────────────────
    def test_1131_partial_take_profit_still_works(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 5))
        self.assertEqual(snap["qty"], 5)
        avg = engine.risk.position.avg_price

        broker.set_price(avg * 1.031)          # +3.1% → 절반(2주) 분할 익절
        snap = engine.cycle(now=at(11, 31))
        self.assertEqual(snap["qty"], 3, snap["actions"])
        sells = self._codes(snap["actions"], "SELL")
        self.assertEqual(len(sells), 1, snap["actions"])
        self.assertEqual(sells[0].get("code"), "PARTIAL_TP")
        self.assertEqual(sells[0].get("qty"), 2)
        self.assertTrue(engine.risk.position.partial_taken)
        # 신규 매수는 여전히 막혀 있다
        self.assertEqual(_first_code(snap["actions"]), "time_fail")

    def test_1131_stop_loss_still_works(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 5))
        self.assertEqual(snap["qty"], 5)
        avg = engine.risk.position.avg_price

        broker.set_price(avg * 0.94)           # -6% → 손절(-5%)
        snap = engine.cycle(now=at(11, 31))
        self.assertEqual(snap["qty"], 0, "11:31 에도 손절은 그대로 돈다")
        sells = self._codes(snap["actions"], "SELL")
        self.assertEqual(len(sells), 1, snap["actions"])
        self.assertIn("손절", sells[0]["reason"])
        self.assertEqual(_first_code(snap["actions"]), "time_fail")

    def test_1131_trailing_stop_still_works(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 5))
        self.assertEqual(snap["qty"], 5)
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.045)          # 고점 (+4.5%) — 트레일링·본전 준비
        snap = engine.cycle(now=at(11, 31))
        # simons 는 +3% 에서 절반(2주)을 먼저 익절하고 남은 3주를 보호선이 따라간다
        self.assertEqual(snap["qty"], 3, snap["actions"])
        high = avg * 1.045
        broker.set_price(high * (1 - 0.0121))  # 고점 대비 -1.21% → 트레일링
        snap = engine.cycle(now=at(11, 40))
        self.assertEqual(snap["qty"], 0)
        sells = self._codes(snap["actions"], "SELL")
        self.assertTrue(any(a.get("reason") == "트레일링 스탑" for a in sells), snap["actions"])
        self.assertEqual(_first_code(snap["actions"]), "time_fail")

    def test_1525_close_before_market_close_still_works(self):
        s, broker, engine = self.build()
        snap = engine.cycle(now=at(9, 5))
        self.assertEqual(snap["qty"], 5)
        avg = engine.risk.position.avg_price
        broker.set_price(avg)                   # 손익 없음 — 보호선·손절·익절 아님
        snap = engine.cycle(now=at(15, 25))     # 마감 10분 전
        self.assertEqual(snap["qty"], 0, "장 마감 전 정리는 시간대 밖에도 돈다")
        sells = self._codes(snap["actions"], "SELL")
        self.assertEqual(len(sells), 1, snap["actions"])
        self.assertIn("장 마감", sells[0]["reason"])
        self.assertEqual(_first_code(snap["actions"]), "time_fail")


def _first_code(actions) -> str:
    for a in actions or []:
        if a.get("action") == "FILTER":
            return a.get("code", "")
    return ""


if __name__ == "__main__":
    unittest.main()
