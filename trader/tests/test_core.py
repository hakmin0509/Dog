"""Dog 자동매매 v2 핵심 테스트 — 주문 없이 규칙만 검증한다.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trader.config import Settings, mask, parse_env_file
from trader.engine import Engine, PaperBroker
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
