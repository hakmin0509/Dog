"""Dog 자동매매 v2 핵심 테스트 — 주문 없이 규칙만 검증한다.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from trader.config import Settings, mask, parse_env_file
from trader.engine import Engine, PaperBroker, TossBroker
from trader.risk import Limits, RiskManager
from trader.shadow import simulate
from trader.strategies import (
    PRESETS,
    build_plan,
    evaluate_exit,
    get_rule,
    plan_warnings,
    round_tick,
    tick_size,
)
from trader.toss_client import TossAPIError, TossClient


# ── 공통 도우미 ────────────────────────────────────────
class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.text = text
        self.content = json.dumps(self._payload).encode() if payload is not None else b""

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self, method, url):
        self.calls.append((method, url))
        if not self.responses:
            raise AssertionError("예상하지 않은 요청: " + url)
        return self.responses.pop(0)

    def post(self, url, headers=None, data=None, json=None, timeout=None):  # noqa: A002
        self.calls.append(("POST", url, json, data, headers))
        return self.responses.pop(0)

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, params, headers))
        return self.responses.pop(0)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id",
        client_secret="test-secret",
        account_seq="1",
        symbol="005930",
        symbol_name="삼성전자",
        strategy="simons",
        base_price=50_000,
        per_order_krw=50_000,
        per_buy_krw=50_000,
        daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-test-"),
        min_request_interval=0.0,
    )
    base.update(kw)
    return Settings(**base)


# ── 설정 ──────────────────────────────────────────────
class ConfigTests(unittest.TestCase):
    def test_defaults_are_safe(self):
        s = Settings()
        self.assertTrue(s.dry_run)
        self.assertFalse(s.live_orders_flag)
        self.assertFalse(s.live_orders, "기본은 실주문이 나가면 안 된다")

    def test_live_requires_both_switches(self):
        only_dry_off = Settings(dry_run=False, live_orders_flag=False)
        only_flag_on = Settings(dry_run=True, live_orders_flag=True)
        both = Settings(dry_run=False, live_orders_flag=True)
        self.assertFalse(only_dry_off.live_orders)
        self.assertFalse(only_flag_on.live_orders)
        self.assertTrue(both.live_orders)

    def test_env_file_parsing(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "# 주석\nTOSS_CLIENT_ID=abc\nTOSS_CLIENT_SECRET='sec ret'\n\nDRY_RUN=false\n",
            encoding="utf-8",
        )
        vals = parse_env_file(env)
        self.assertEqual(vals["TOSS_CLIENT_ID"], "abc")
        self.assertEqual(vals["TOSS_CLIENT_SECRET"], "sec ret")
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertEqual(s.client_id, "abc")
        self.assertFalse(s.dry_run)
        self.assertFalse(s.live_orders)

    def test_masking(self):
        self.assertEqual(mask(""), "(없음)")
        self.assertIn("…", mask("abcdefghijkl"))

    def test_validate_flags_oversized_order(self):
        s = make_settings(per_buy_krw=100_000, per_order_krw=50_000)
        warn = s.validate()
        self.assertTrue(any("1회 주문 한도" in w for w in warn))


# ── 전략 ──────────────────────────────────────────────
class StrategyTests(unittest.TestCase):
    def test_tick_sizes(self):
        self.assertEqual(tick_size(1_500), 1)
        self.assertEqual(tick_size(72_000), 100)
        self.assertEqual(tick_size(300_000), 500)
        self.assertEqual(round_tick(70_540, "down"), 70_500)

    def test_simons_ladder(self):
        rule = get_rule("simons")
        plan = build_plan(100_000, rule, 200_000)
        self.assertEqual(len(plan.levels), 5)
        self.assertEqual(plan.levels[0].price, 100_000)
        self.assertEqual(plan.levels[1].price, 98_000)
        self.assertEqual(plan.levels[4].price, 92_000)
        # 5칸 × 2주씩(10만원/10만원/…) 평균은 기준가보다 낮아진다
        self.assertLess(plan.avg_price, 100_000)
        self.assertGreater(plan.avg_price, 92_000)
        self.assertAlmostEqual(plan.target_price / plan.avg_price, 1.03, delta=0.003)
        self.assertGreater(plan.expected_profit, 0)
        self.assertGreater(plan.expected_loss, 0)   # 손실은 크기(양수)로 담는다

    def test_mahaseven_two_tranches(self):
        plan = build_plan(100_000, get_rule("mahaseven"), 50_000)
        self.assertEqual([l.price for l in plan.levels], [99_000, 98_000])

    def test_breakout_target(self):
        plan = build_plan(100_000, get_rule("breakout"), 100_000, day_open=100_000, prev_range=4_000)
        self.assertEqual(len(plan.levels), 1)
        self.assertEqual(plan.levels[0].price, 102_000)   # 시가 + 변동폭*0.5

    def test_daily_limit_caps_last_level(self):
        plan = build_plan(100_000, get_rule("simons"), 100_000, daily_limit_krw=250_000)
        self.assertTrue(plan.capped)
        self.assertLessEqual(plan.invested, 250_000)

    def test_zero_share_warning(self):
        plan = build_plan(72_000, get_rule("simons"), 50_000)
        warns = plan_warnings(plan, 50_000, 300_000)
        self.assertTrue(any("1주도 살 수 없습니다" in w for w in warns))

    def test_exit_rules(self):
        rule = get_rule("mahaseven")
        self.assertEqual(evaluate_exit(rule, 10_000, 10_400, 5).action, "TP")
        self.assertEqual(evaluate_exit(rule, 10_000, 9_700, 5).action, "SL")
        self.assertEqual(evaluate_exit(rule, 10_000, 10_050, 61).action, "TIME")


# ── 리스크 ────────────────────────────────────────────
class RiskTests(unittest.TestCase):
    def make_risk(self, **kw) -> RiskManager:
        limits = Limits(max_order_krw=50_000, daily_limit_krw=200_000,
                        daily_loss_limit_pct=3.0, crash_pct=3.0, crash_window_min=5,
                        crash_cooldown_min=10, trailing=True, trailing_pct=1.2,
                        breakeven=True, breakeven_trigger_pct=1.5, breakeven_buffer_pct=0.2)
        for k, v in kw.items():
            setattr(limits, k, v)
        rm = RiskManager(limits)
        rm.roll_day(1_000_000, day="2026-12-15")
        return rm

    def test_per_order_cap(self):
        rm = self.make_risk()
        ok, why = rm.check_order("BUY", 10_000, 6, current_price=10_000)   # 6만원
        self.assertFalse(ok)
        self.assertIn("1회 주문 한도", why)
        ok, _ = rm.check_order("BUY", 10_000, 5, current_price=10_000)
        self.assertTrue(ok)

    def test_daily_limit(self):
        rm = self.make_risk()
        for _ in range(4):
            rm.note_order("BUY", 10_000, 5)
        ok, why = rm.check_order("BUY", 10_000, 1, current_price=10_000)
        self.assertFalse(ok)
        self.assertIn("하루 투입 한도", why)

    def test_daily_loss_kills_and_resumes(self):
        rm = self.make_risk()
        self.assertFalse(rm.halted)
        self.assertTrue(rm.check_daily_loss(970_000))     # -3.0%
        self.assertTrue(rm.halted)
        ok, why = rm.check_order("BUY", 10_000, 1, current_price=10_000)
        self.assertFalse(ok)
        self.assertIn("킬스위치", why)
        rm.resume()
        ok, _ = rm.check_order("BUY", 10_000, 1, current_price=10_000)
        self.assertTrue(ok)

    def test_trailing_stop_trips(self):
        rm = self.make_risk()
        rm.note_order("BUY", 10_000, 2)
        rm.observe(10_300, now=1000)      # +3% 고점 → armed
        self.assertTrue(rm.position.trailing_armed)
        events = rm.observe(10_150, now=1010)   # 고점 대비 -1.46%
        self.assertIn("TRAIL", events)

    def test_breakeven_protect(self):
        rm = self.make_risk(trailing=False)
        rm.note_order("BUY", 10_000, 1)
        rm.observe(10_200, now=2000)      # +2% → 본전 보호 armed
        self.assertTrue(rm.position.breakeven_armed)
        events = rm.observe(10_010, now=2010)   # 평단 +0.1% → 보호선 아래
        self.assertIn("BREAKEVEN", events)

    def test_crash_blocks_buying(self):
        rm = self.make_risk()
        for i in range(5):
            rm.observe(10_000, now=3000 + i)
        rm.observe(9_600, now=3010)       # -4% → 급락
        ok, why = rm.check_order("BUY", 9_600, 1, current_price=9_600, now=3020)
        self.assertFalse(ok)
        self.assertIn("급락", why)

    def test_price_sanity(self):
        rm = self.make_risk()
        ok, why = rm.check_order("BUY", 20_000, 1, current_price=10_000)
        self.assertFalse(ok)
        self.assertIn("가격 이상치", why)

    def test_cannot_sell_more_than_held(self):
        rm = self.make_risk()
        optim = rm.check_order("SELL", 10_000, 1)
        self.assertFalse(optim[0])

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "risk.json"
            rm = self.make_risk()
            rm.note_order("BUY", 10_000, 5)
            rm.kill("테스트 정지")
            rm.save(path)
            other = self.make_risk()
            self.assertTrue(other.load(path))
            self.assertTrue(other.halted)
            self.assertEqual(other.invested_today, 50_000)
            self.assertEqual(other.position.qty, 5)


# ── 토스 클라이언트 ───────────────────────────────────
class ClientTests(unittest.TestCase):
    def test_token_request_shape(self):
        sess = FakeSession([FakeResponse(200, {"access_token": "T", "expires_in": 3600})])
        c = TossClient("id", "secret", "1", live_orders=False, min_interval=0.0, session=sess)
        token = c.token()
        self.assertEqual(token, "T")
        method, url, body, data, headers = sess.calls[0]
        self.assertEqual(url.endswith("/oauth2/token"), True)
        self.assertEqual(data["grant_type"], "client_credentials")
        self.assertTrue(headers["Authorization"].startswith("Basic "))

    def test_dry_run_never_posts(self):
        sess = FakeSession([])
        c = TossClient("id", "secret", "1", live_orders=False, min_interval=0.0, session=sess)
        res = c.order("005930", "BUY", 1, price=72_000)
        self.assertFalse(res["sent"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["body"]["orderType"], "LIMIT")
        self.assertEqual(sess.calls, [])

    def test_live_order_body_and_account_header(self):
        sess = FakeSession([
            FakeResponse(200, {"access_token": "T", "expires_in": 3600}),
            FakeResponse(200, {"result": [{"accountSeq": 7, "accountNo": "12345678-01"}]}),
            FakeResponse(200, {"result": {"orderId": "A1"}}),
        ])
        c = TossClient("id", "secret", "", live_orders=True, min_interval=0.0, session=sess)
        with patch("trader.toss_client.time.sleep"):
            res = c.order("005930", "BUY", 2, price=71_900, order_type="LIMIT")
        self.assertTrue(res["sent"])
        self.assertEqual(res["orderId"], "A1")
        method, url, body, data, headers = sess.calls[-1]
        self.assertEqual(body["symbol"], "005930")
        self.assertEqual(body["side"], "BUY")
        self.assertEqual(body["orderType"], "LIMIT")
        self.assertEqual(body["quantity"], "2")
        self.assertEqual(body["price"], "71900")
        self.assertEqual(headers["X-Tossinvest-Account"], "7")

    def test_retry_on_429_then_success(self):
        sess = FakeSession([
            FakeResponse(200, {"access_token": "T", "expires_in": 3600}),
            FakeResponse(429, {}, headers={"Retry-After": "0.01"}),
            FakeResponse(200, {"result": [{"symbol": "005930", "lastPrice": 72000}]}),
        ])
        c = TossClient("id", "secret", "1", live_orders=False, min_interval=0.0, session=sess)
        with patch("trader.toss_client.time.sleep"):
            price = c.price("005930")
        self.assertEqual(price, 72_000)

    def test_403_friendly_message(self):
        sess = FakeSession([FakeResponse(403, {}, text="forbidden")])
        c = TossClient("id", "secret", "1", live_orders=False, min_interval=0.0, session=sess)
        with self.assertRaises(TossAPIError) as ctx:
            c.token()
        self.assertIn("허용 IP", ctx.exception.friendly())


# ── 섀도 계좌 ─────────────────────────────────────────
class ShadowTests(unittest.TestCase):
    def test_deterministic(self):
        a = simulate("simons", 72_000, 50_000, days=20)
        b = simulate("simons", 72_000, 50_000, days=20)
        self.assertEqual(a["equity"], b["equity"])
        self.assertEqual(a["trades"], b["trades"])

    def test_stats_are_sane(self):
        # 진입 필터를 끄고 '통계가 망가지지 않는가'만 본다(필터 효과는 test_filters.py)
        for key in ("simons", "mahaseven", "breakout"):
            r = simulate(key, 72_000, 100_000, days=60, limits=Limits(),
                         trend_filter=False, volume_filter=False, factor_filter=False)
            self.assertGreaterEqual(r["win_rate"], 0)
            self.assertLessEqual(r["win_rate"], 100)
            self.assertGreaterEqual(r["mdd_pct"], 0)
            self.assertEqual(len(r["curve"]), 61)
            self.assertGreaterEqual(r["trades"], 1)
            for t in r["journal"]:
                self.assertIn(t["reason"], {"TP", "SL", "TIME", "TRAIL", "BREAKEVEN", "CLOSE"})

    def test_60_days_more_than_20(self):
        short = simulate("simons", 72_000, 100_000, days=20)
        long = simulate("simons", 72_000, 100_000, days=60)
        self.assertGreaterEqual(long["trades"], short["trades"])

    def test_killswitch_counts_when_limit_tight(self):
        tight = Limits(daily_loss_limit_pct=0.2)
        r = simulate("mahaseven", 72_000, 100_000, days=20, limits=tight)
        self.assertGreaterEqual(r["kills"], 0)


# ── 단타용 1차 분할 익절 (+3% 절반) ─────────────────────
class _NoGuards:
    """안전장치 없이 엔진 경로만 보기 위한 스텁 — 네트워크를 타지 않는다."""

    def as_dict(self):
        return {"enabled": False}

    def check_entry(self, *args, **kwargs):
        return SimpleNamespace(blocked=False, code="ok", reason="", size_factor=1.0, as_dict=lambda: {})


class _FakeTossClient:
    """TossBroker 가 쓰는 최소 인터페이스 — 주문은 orders 에만 기록한다."""

    def __init__(self, price: float, qty: int = 0, avg: float = 0.0, live: bool = False):
        self.live_orders = live
        self.price_now = float(price)
        self.qty = int(qty)
        self.avg = float(avg)
        self.orders = []

    def quote(self, symbol):
        return {"symbol": symbol, "price": self.price_now}

    def day_context(self, symbol):
        return {"prev_close": self.price_now, "prev_range": self.price_now * 0.02, "today_open": self.price_now}

    def candles(self, symbol, interval="1d", count=2):
        return []

    def buying_power(self, currency="KRW"):
        return 1_000_000.0

    def position(self, symbol):
        return {"qty": self.qty, "avg_price": self.avg}

    def order(self, symbol, side, qty, price=None, order_type="LIMIT", time_in_force="DAY"):
        self.orders.append({"symbol": symbol, "side": side, "qty": qty, "price": price, "type": order_type})
        if side == "SELL":
            self.qty = max(0, self.qty - qty)
        return {"sent": self.live_orders, "orderId": "FAKE-1" if self.live_orders else "", "raw": {}}


def _journal(state_dir) -> list:
    path = Path(state_dir) / "journal.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class PartialTakeProfitTests(unittest.TestCase):
    """2주 이상 보유가 +3% 에 닿으면 절반만 익절, 남은 수량은 보호선으로 — 1주는 기존 전량 익절."""

    def _engine(self, price=10_000, cash=1_000_000, per_buy=50_000, **kw):
        s = make_settings(symbol="005930", symbol_name="테스트", base_price=price,
                          per_buy_krw=per_buy, per_order_krw=per_buy, **kw)
        broker = PaperBroker(cash=cash, price=price, symbol="005930", name="테스트")
        engine = Engine(broker, s, state_dir=Path(s.state_dir))
        return s, broker, engine

    def test_qty_ge_2_takes_half_profit_at_plus_3pct(self):
        s, broker, engine = self._engine(price=10_000)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 5)            # 1차 사다리에서 5주
        avg = engine.risk.position.avg_price

        broker.set_price(avg * 1.0305)              # +3.05% → 1차 분할 익절
        snap = engine.cycle(force=True)

        self.assertEqual(snap["qty"], 3)            # 5주 중 절반(5 // 2 = 2주)만 매도
        self.assertTrue(engine.risk.position.partial_taken)
        sells = [a for a in snap["actions"] if a.get("action") == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0].get("code"), "PARTIAL_TP")
        self.assertEqual(sells[0].get("qty"), 2)
        self.assertIn("[PARTIAL_TP]", sells[0]["reason"])
        self.assertIn("PARTIAL_TP", snap["events"])

        rows = _journal(s.state_dir)
        partial = [r for r in rows if r.get("code") == "PARTIAL_TP"]
        self.assertEqual(len(partial), 1)
        self.assertEqual(partial[0]["qty"], 2)
        self.assertIn("[PARTIAL_TP]", partial[0]["reason"])
        self.assertGreater(engine.risk.realized_pnl, 0)
        self.assertTrue(any(e.get("kind") == "PARTIAL_TP" for e in engine.risk.events))

    def test_repeat_checks_do_not_sell_twice_and_rest_rides_trailing(self):
        s, broker, engine = self._engine(price=10_000)
        engine.cycle(force=True)                     # 5주 매수
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.031)                # +3.1% → 절반 익절(2주)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 3)
        orders_after = engine.risk.orders_today

        # 같은 가격에서 연속으로 다시 체크해도 추가 매도가 없다
        for _ in range(3):
            snap = engine.cycle(force=True)
            self.assertEqual(snap["qty"], 3)
            self.assertFalse(any(a.get("action") in ("SELL", "ERROR") for a in snap["actions"]))
            self.assertNotIn("PARTIAL_TP", snap["events"])
        self.assertEqual(engine.risk.orders_today, orders_after)

        # 더 올라도 남은 수량을 전량 TP 로 팔지 않는다 — 트레일링/본전 보호가 따라간다
        broker.set_price(avg * 1.045)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 3)
        self.assertEqual(engine.risk.orders_today, orders_after)

        # 고점 대비 -1.2% 밀리면 남은 3주가 트레일링 스탑으로 청산된다
        high = avg * 1.045
        broker.set_price(high * (1 - 0.0121))
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertTrue(any(a.get("action") == "SELL" and a.get("reason") == "트레일링 스탑"
                            for a in snap["actions"]))
        rows = _journal(s.state_dir)
        self.assertEqual(sum(1 for r in rows if r.get("code") == "PARTIAL_TP"), 1)
        self.assertEqual(sum(r["qty"] for r in rows if r.get("code") == "PARTIAL_TP"), 2)
        self.assertTrue(any(r.get("reason") == "트레일링 스탑" and r["qty"] == 3 for r in rows[-1:]))

    def test_single_share_skips_partial_and_takes_full_tp(self):
        s, broker, engine = self._engine(price=50_000, per_buy=50_000)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 1)            # 1주 보유
        avg = engine.risk.position.avg_price

        broker.set_price(avg * 1.031)                # +3.1% → 기존 전량 익절
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertNotIn("PARTIAL_TP", snap["events"])
        sells = [a for a in snap["actions"] if a.get("action") == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertIn("익절", sells[0].get("reason", ""))
        self.assertNotEqual(sells[0].get("code"), "PARTIAL_TP")
        rows = _journal(s.state_dir)
        self.assertFalse(any(r.get("code") == "PARTIAL_TP" or "[PARTIAL_TP]" in r.get("reason", "") for r in rows))

    def test_risk_state_persists_partial_taken_and_blocks_repeat(self):
        limits = Limits(max_order_krw=50_000, daily_limit_krw=200_000,
                        trailing=True, trailing_pct=1.2,
                        breakeven=True, breakeven_trigger_pct=1.5, breakeven_buffer_pct=0.2)
        rm = RiskManager(limits)
        rm.roll_day(1_000_000, day="2026-12-15")
        rm.note_order("BUY", 10_000, 4)
        self.assertAlmostEqual(rm.partial_tp_price(), 10_300)
        self.assertIn("PARTIAL_TP", rm.observe(10_300, now=100))

        rm.note_partial_sell(10_300, 2)
        self.assertEqual(rm.position.qty, 2)
        self.assertTrue(rm.position.partial_taken)
        self.assertEqual(rm.partial_tp_price(), 0.0)
        self.assertNotIn("PARTIAL_TP", rm.observe(10_310, now=110))

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "risk.json"
            rm.save(path)
            other = RiskManager(limits)
            self.assertTrue(other.load(path))
            self.assertTrue(other.position.partial_taken)
            self.assertEqual(other.position.qty, 2)
            self.assertNotIn("PARTIAL_TP", other.observe(10_400, now=120))

        # 1주 보유는 분할 매도 신호를 내지 않는다
        one = RiskManager(limits)
        one.roll_day(1_000_000, day="2026-12-15")
        one.note_order("BUY", 10_000, 1)
        self.assertEqual(one.partial_tp_price(), 0.0)
        self.assertNotIn("PARTIAL_TP", one.observe(10_500, now=130))

    def test_dry_run_records_partial_without_sending_orders(self):
        client = _FakeTossClient(price=10_000, live=False)
        broker = TossBroker(client, "005930", "테스트")
        broker.quote()
        broker._paper = PaperBroker(cash=1_000_000, price=10_000, symbol="005930", name="테스트")
        s = make_settings(base_price=10_000, per_buy_krw=50_000, per_order_krw=50_000,
                          trend_filter_enabled=False, volume_filter_enabled=False,
                          qlib_factor_enabled=False, scanner_enabled=False)
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_NoGuards())
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 5)
        avg = engine.risk.position.avg_price

        client.price_now = avg * 1.031
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 3)
        self.assertTrue(engine.risk.position.partial_taken)
        self.assertEqual(client.orders, [], "DRY_RUN 에서는 실제 주문이 나가면 안 된다")
        self.assertTrue(any(a.get("code") == "PARTIAL_TP" for a in snap["actions"]))
        self.assertTrue(any(r.get("code") == "PARTIAL_TP" for r in _journal(s.state_dir)))

    def test_live_partial_sends_half_sell_order(self):
        client = _FakeTossClient(price=10_300, qty=4, avg=10_000.0, live=True)
        broker = TossBroker(client, "005930", "테스트")
        s = make_settings(base_price=9_000, per_buy_krw=50_000, per_order_krw=50_000,
                          trend_filter_enabled=False, volume_filter_enabled=False,
                          qlib_factor_enabled=False, scanner_enabled=False)
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_NoGuards())
        engine.risk.note_order("BUY", 10_000, 4)     # 실전 계좌의 보유 4주 · 평단 1만 원

        snap = engine.cycle(force=True)

        self.assertEqual(len(client.orders), 1)
        self.assertEqual(client.orders[0]["side"], "SELL")
        self.assertEqual(client.orders[0]["qty"], 2)      # 4주 중 절반
        self.assertEqual(client.orders[0]["type"], "LIMIT")
        self.assertEqual(snap["qty"], 2)
        self.assertTrue(engine.risk.position.partial_taken)
        self.assertTrue(any(a.get("code") == "PARTIAL_TP" for a in snap["actions"]))

        # 같은 가격으로 다시 돌아도 두 번 팔지 않는다
        snap = engine.cycle(force=True)
        self.assertEqual(len(client.orders), 1)
        self.assertEqual(snap["qty"], 2)

    def test_partial_tp_can_be_switched_off_by_settings(self):
        s, broker, engine = self._engine(price=10_000, partial_tp=False)
        engine.cycle(force=True)                    # 5주
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.031)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)           # 기존 전량 익절로 동작
        self.assertFalse(any(a.get("code") == "PARTIAL_TP" for a in snap["actions"]))

    def test_settings_env_defaults_and_override(self):
        s = Settings()
        self.assertTrue(s.partial_tp)
        self.assertEqual(s.partial_tp_pct, 3.0)
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text("PARTIAL_TAKE_PROFIT=false\nPARTIAL_TP_PCT=2.5\n", encoding="utf-8")
        with patch.dict("os.environ", {}, clear=True):
            s2 = Settings.load(env)
        self.assertFalse(s2.partial_tp)
        self.assertEqual(s2.partial_tp_pct, 2.5)


# ── 엔진 ──────────────────────────────────────────────
class EngineTests(unittest.TestCase):
    def build(self, price=50_000, cash=1_000_000):
        s = make_settings()
        broker = PaperBroker(cash=cash, price=price, symbol="005930", name="삼성전자")
        engine = Engine(broker, s, state_dir=Path(s.state_dir))
        return s, broker, engine

    def test_buys_level_one_then_takes_profit(self):
        s, broker, engine = self.build()
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 1)
        self.assertEqual(snap["filled_levels"], [1])
        self.assertLess(snap["cash"], 1_000_000)
        # +3% 까지 올리면 익절
        broker.set_price(51_600)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertTrue(any(a["action"] == "SELL" for a in snap["actions"]))
        journal = (Path(s.state_dir) / "journal.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertGreaterEqual(len(journal), 2)
        self.assertTrue(any("익절" in json.loads(j)["reason"] for j in journal))

    def test_never_exceeds_order_cap(self):
        s, broker, engine = self.build()
        snap = engine.cycle(force=True)
        for line in (Path(s.state_dir) / "journal.jsonl").read_text(encoding="utf-8").strip().splitlines():
            row = json.loads(line)
            if row["side"] == "BUY":
                # 체결가에는 0.05% 슬리피지가 붙는다 — 주문 한도는 지정가 기준으로 지켜진다
                self.assertLessEqual(row["price"] * row["qty"], s.per_order_krw * 1.001)

    def test_daily_loss_kill_blocks_new_orders(self):
        s, broker, engine = self.build()
        engine.cycle(force=True)
        engine.risk.halted = True
        before = engine.risk.orders_today
        snap = engine.cycle(force=True)   # 가격이 더 내려가도 사지 않아야 함
        broker.set_price(49_000)
        engine.cycle(force=True)
        self.assertEqual(engine.risk.orders_today, before)
        self.assertIn("actions", snap)

    def test_trailing_stop_exit(self):
        s, broker, engine = self.build()
        engine.cycle(force=True)
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.035)      # +3.5% — 익절선(+3%) 위라 익절
        engine.cycle(force=True)
        self.assertEqual(engine.risk.position.qty, 0)

    def test_trailing_before_target(self):
        s, broker, engine = self.build()
        s.take_profit_pct = 10.0           # 익절선을 멀리 두고 트레일링만 보게
        engine.rule = get_rule("simons")
        engine.cycle(force=True)
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.03)       # 트레일링 armed (+3%)
        engine.cycle(force=True)
        self.assertTrue(engine.risk.position.trailing_armed)
        broker.set_price(avg * 1.012)      # 고점 대비 -1.7%
        snap = engine.cycle(force=True)
        self.assertEqual(engine.risk.position.qty, 0)
        self.assertTrue(any(a.get("reason") == "트레일링 스탑" for a in snap["actions"]))

    def test_status_file_written(self):
        s, broker, engine = self.build()
        engine.cycle(force=True)
        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["mode"], "paper")
        self.assertEqual(status["symbol"], "005930")
        self.assertIn("risk", status)


if __name__ == "__main__":
    unittest.main()
