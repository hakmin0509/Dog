"""텔레그램 매매 알림 테스트 — 실제 네트워크·실제 토큰 없이 모킹으로만 검증한다.

여기의 토큰·Chat ID 는 전부 가짜 자리표시자(TEST_TOKEN · TEST_CHAT)다.
실제 값은 절대 코드·테스트·문서에 넣지 않고 .env 에만 적는다.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from trader.bot import (
    market_closed_for_day,
    maybe_send_close_summary,
    notify_start,
    summarize_day,
)
from trader.config import Settings, parse_env_file
from trader.engine import Engine, PaperBroker
from trader.notifier import (
    DEFAULT_TIMEOUT,
    TELEGRAM_API,
    TelegramNotifier,
    mode_tag,
    notifier_from_settings,
    sell_kind_label,
)
from trader.scanner import Candidate, ScanResult


# ── 공통 도우미 ────────────────────────────────────────
class _FakeResp:
    def __init__(self, status: int = 200):
        self.status = status
        self.closed = False

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True


class _RecordingOpener:
    """urllib.request.urlopen 대역 — 요청 URL · 본문 · timeout 을 기록한다."""

    def __init__(self, status: int = 200, error: Exception | None = None):
        self.status = status
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, req, timeout=None):
        self.calls.append({
            "url": req.full_url,
            "body": json.loads(req.data.decode("utf-8")),
            "timeout": timeout,
            "method": req.get_method(),
        })
        if self.error is not None:
            raise self.error
        return _FakeResp(self.status)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="test-id",
        client_secret="test-secret",
        account_seq="1",
        symbol="005930",
        symbol_name="테스트전자",
        strategy="simons",
        base_price=10_000,
        per_order_krw=50_000,
        per_buy_krw=50_000,
        daily_limit_krw=300_000,
        state_dir=tempfile.mkdtemp(prefix="dog-tg-test-"),
        min_request_interval=0.0,
        scanner_enabled=False,
        trend_filter_enabled=False,
        volume_filter_enabled=False,
        qlib_factor_enabled=False,
    )
    base.update(kw)
    return Settings(**base)


class _NoGuards:
    """안전장치 없이 엔진 경로만 보기 위한 스텁 — 네트워크를 타지 않는다."""

    def as_dict(self):
        return {"enabled": False}

    def check_entry(self, *args, **kwargs):
        return SimpleNamespace(blocked=False, code="ok", reason="", size_factor=1.0, as_dict=lambda: {})


# ── 설정 (.env) ────────────────────────────────────────
class TelegramConfigTests(unittest.TestCase):
    def test_defaults_are_enabled_but_quietly_inactive_without_token_or_chat(self):
        s = Settings()
        self.assertTrue(s.telegram_enabled, "TELEGRAM_ENABLED 기본값은 true")
        self.assertFalse(s.telegram_active, "토큰·Chat ID 가 비면 자동으로 꺼진다")
        self.assertIn("꺼짐", s.telegram_summary())

    def test_env_file_loads_telegram_settings(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "TELEGRAM_ENABLED=true\nTELEGRAM_BOT_TOKEN=TEST_TOKEN\nTELEGRAM_CHAT_ID=TEST_CHAT\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(env)
        self.assertTrue(s.telegram_enabled)
        self.assertTrue(s.telegram_active)
        self.assertEqual(s.telegram_bot_token, "TEST_TOKEN")
        self.assertEqual(s.telegram_chat_id, "TEST_CHAT")
        summ = dict(s.summary())["텔레그램 알림"]
        self.assertIn("켜짐", summ)
        self.assertNotIn("TEST_TOKEN", summ, "토큰 원문이 요약에 드러나면 안 된다")
        self.assertNotIn("TEST_CHAT", summ, "Chat ID 원문이 요약에 드러나면 안 된다")

    def test_only_one_of_token_or_chat_is_inactive(self):
        only_token = Settings(telegram_enabled=True, telegram_bot_token="TEST_TOKEN", telegram_chat_id="")
        only_chat = Settings(telegram_enabled=True, telegram_bot_token="", telegram_chat_id="TEST_CHAT")
        disabled = Settings(telegram_enabled=False, telegram_bot_token="TEST_TOKEN", telegram_chat_id="TEST_CHAT")
        self.assertFalse(only_token.telegram_active)
        self.assertFalse(only_chat.telegram_active)
        self.assertFalse(disabled.telegram_active)
        self.assertIn("꺼짐", disabled.telegram_summary())
        self.assertIn("TELEGRAM_ENABLED=false", disabled.telegram_summary())

    def test_env_example_has_empty_telegram_placeholders(self):
        """.env.example 은 공개 파일 — 토큰·Chat ID 자리표시자는 비어 있어야 한다."""
        example = Path(__file__).resolve().parent.parent / ".env.example"
        vals = parse_env_file(example)
        self.assertEqual(vals.get("TELEGRAM_ENABLED"), "true")
        self.assertEqual(vals.get("TELEGRAM_BOT_TOKEN"), "")
        self.assertEqual(vals.get("TELEGRAM_CHAT_ID"), "")
        with patch.dict("os.environ", {}, clear=True):
            s = Settings.load(example)
        self.assertFalse(s.telegram_active)


# ── TelegramNotifier ───────────────────────────────────
class TelegramNotifierTests(unittest.TestCase):
    def test_token_unset_skips_without_network(self):
        opener = _RecordingOpener()
        n = TelegramNotifier(token="", chat_id="", enabled=True, opener=opener)
        self.assertFalse(n.active)
        self.assertFalse(n.send("안녕"))
        self.assertEqual(opener.calls, [])
        # 둘 중 하나만 있어도, 스위치가 꺼져 있어도 조용히 꺼진다
        self.assertFalse(TelegramNotifier(token="TEST_TOKEN", chat_id="", opener=opener).active)
        self.assertFalse(TelegramNotifier(token="", chat_id="TEST_CHAT", opener=opener).active)
        self.assertFalse(TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", enabled=False, opener=opener).active)
        self.assertFalse(TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", enabled=False, opener=opener).send("x"))
        self.assertEqual(opener.calls, [])

    def test_send_posts_to_telegram_api_with_5_second_timeout(self):
        opener = _RecordingOpener()
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=opener)
        self.assertTrue(n.active)
        self.assertTrue(n.send("[모의] 안녕"))
        self.assertEqual(len(opener.calls), 1)
        call = opener.calls[0]
        self.assertEqual(call["url"], TELEGRAM_API.format(token="TEST_TOKEN"))
        self.assertEqual(call["url"], "https://api.telegram.org/botTEST_TOKEN/sendMessage")
        self.assertEqual(call["body"]["chat_id"], "TEST_CHAT")
        self.assertEqual(call["body"]["text"], "[모의] 안녕")
        self.assertEqual(call["timeout"], 5.0)
        self.assertEqual(call["timeout"], DEFAULT_TIMEOUT)
        self.assertEqual(call["method"], "POST")

    def test_network_error_is_swallowed_and_logged(self):
        opener = _RecordingOpener(error=urllib.error.URLError("network down"))
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=opener)
        with self.assertLogs("dog.notifier", level="WARNING") as cm:
            self.assertFalse(n.send("안녕"))
        self.assertTrue(any("텔레그램 알림 실패" in line for line in cm.output))
        self.assertEqual(len(opener.calls), 1)

    def test_http_error_status_returns_false_without_raising(self):
        opener = _RecordingOpener(status=500)
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=opener)
        with self.assertLogs("dog.notifier", level="WARNING"):
            self.assertFalse(n.send("안녕"))

    def test_http_error_exception_is_swallowed(self):
        err = urllib.error.HTTPError("https://api.telegram.org/x", 401, "Unauthorized", {}, None)
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=_RecordingOpener(error=err))
        with self.assertLogs("dog.notifier", level="WARNING"):
            self.assertFalse(n.send("안녕"))

    def test_timeout_exception_is_swallowed(self):
        def boom(req, timeout=None):
            raise TimeoutError("timed out")

        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=boom)
        with self.assertLogs("dog.notifier", level="WARNING"):
            self.assertFalse(n.send("안녕"))


# ── [모의] / [실전] 태그 ────────────────────────────────
class ModeTagTests(unittest.TestCase):
    def test_paper_vs_live_tag(self):
        paper = Settings(dry_run=True, live_orders_flag=False)
        dry_open = Settings(dry_run=False, live_orders_flag=False)   # 주문 잠금 — 실전 아님
        live = Settings(dry_run=False, live_orders_flag=True)
        self.assertEqual(mode_tag(paper), "[모의]")
        self.assertEqual(mode_tag(dry_open), "[모의]")
        self.assertEqual(mode_tag(live), "[실전]")
        self.assertEqual(notifier_from_settings(paper).tag, "[모의]")
        self.assertEqual(notifier_from_settings(dry_open).tag, "[모의]")
        self.assertEqual(notifier_from_settings(live).tag, "[실전]")

    def test_message_head_starts_with_tag(self):
        paper_n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", live=False)
        live_n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", live=True)
        paper_msgs = [
            paper_n.start_message("모의"),
            paper_n.buy_message(name="대한전선", symbol="001440", qty=1, price=1_000),
            paper_n.sell_message(kind="손절", name="대한전선", symbol="001440", qty=1, price=900,
                                 pnl=-100, pnl_pct=-10.0),
            paper_n.close_summary_message("2026-12-21", buy_count=1, sell_count=1, realized_pnl=-100),
            paper_n.error_message("매수 주문 실패", "현금 부족"),
        ]
        live_msgs = [
            live_n.start_message("실거래"),
            live_n.buy_message(name="대한전선", symbol="001440", qty=1, price=1_000),
            live_n.sell_message(kind="트레일링 익절", name="대한전선", symbol="001440", qty=1, price=1_100,
                                pnl=100, pnl_pct=10.0),
        ]
        for msg in paper_msgs:
            self.assertTrue(msg.startswith("[모의] "), msg)
        for msg in live_msgs:
            self.assertTrue(msg.startswith("[실전] "), msg)


# ── 문구 ──────────────────────────────────────────────
class MessageFormatTests(unittest.TestCase):
    def _n(self, live: bool = False) -> TelegramNotifier:
        return TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", live=live)

    def test_start_message_fields(self):
        n = self._n()
        msg = n.start_message(
            "모의(주문 잠금)", dry_run=True, live_orders_flag=False, watch_count=52, scanner=True,
            per_order_krw=50_000, daily_limit_krw=300_000, strategy_label="짐 사이먼스식 분할매수",
        )
        self.assertIn("[모의] 🐶 Dog 자동매매 시작", msg)
        self.assertIn("실행 모드: 모의(주문 잠금)", msg)
        self.assertIn("DRY_RUN=true", msg)
        self.assertIn("TOSS_LIVE_ORDERS=false", msg)
        self.assertIn("감시 종목: 52개", msg)
        self.assertIn("1회 주문금액: 50,000원", msg)
        self.assertIn("하루 한도: 300,000원", msg)

    def test_start_message_live_fields(self):
        n = self._n(live=True)
        msg = n.start_message("실거래", dry_run=False, live_orders_flag=True, watch_count=0,
                              scanner=False, per_order_krw=50_000, daily_limit_krw=300_000,
                              symbol_label="대한전선(001440)")
        self.assertIn("[실전] 🐶 Dog 자동매매 시작", msg)
        self.assertIn("실행 모드: 실전 (실거래)", msg)
        self.assertIn("DRY_RUN=false", msg)
        self.assertIn("TOSS_LIVE_ORDERS=true", msg)
        self.assertIn("감시 종목: 1개 (대한전선(001440))", msg)

    def test_buy_message_fields(self):
        n = self._n()
        msg = n.buy_message(
            name="대한전선", symbol="001440", qty=5, price=26_000, reason="1차 분할매수",
            score="팩터 92점 + 수급 +6.0 + 거래량 3배↑ 양봉 +6 = 104.0점 · 정배열 20일선 > 60일선",
        )
        self.assertIn("[모의] 🟢 매수 체결", msg)
        self.assertIn("대한전선 (001440)", msg)
        self.assertIn("5주", msg)
        self.assertIn("매수가: 26,000원", msg)
        self.assertIn("총액: 130,000원", msg)
        self.assertIn("사유: 1차 분할매수", msg)
        self.assertIn("스캐너: 팩터 92점", msg)

    def test_sell_kind_labels(self):
        self.assertEqual(sell_kind_label("PARTIAL_TP", "[PARTIAL_TP] 1차 분할 익절 (+3.0% 절반)"), "+3% 절반익절")
        self.assertEqual(sell_kind_label("TRAIL", "트레일링 스탑"), "트레일링 익절")
        self.assertEqual(sell_kind_label("BREAKEVEN", "본전 보호"), "본전 보호")
        self.assertEqual(sell_kind_label("SL", "손절 -5.0%"), "손절")
        self.assertEqual(sell_kind_label("TP", "익절 +3.0%"), "익절")
        self.assertEqual(sell_kind_label("TIME", "시간 청산 60분"), "시간 청산")
        self.assertEqual(sell_kind_label("CLOSE", "장 마감 전 정리"), "장마감 청산")
        self.assertEqual(sell_kind_label("KILL", "킬스위치 청산"), "킬스위치 청산")
        self.assertEqual(sell_kind_label("PARTIAL_TP", "", partial_pct=2.5), "+2.5% 절반익절")

    def test_sell_message_fields(self):
        n = self._n()
        msg = n.sell_message(kind="+3% 절반익절", name="대한전선", symbol="001440", qty=2,
                             price=26_780, pnl=1_560, pnl_pct=3.0, remaining=3)
        self.assertIn("[모의] 🔴 매도 체결 · +3% 절반익절", msg)
        self.assertIn("대한전선 (001440)", msg)
        self.assertIn("2주", msg)
        self.assertIn("매도가: 26,780원", msg)
        self.assertIn("실현손익: +1,560원 (+3.00%)", msg)
        self.assertIn("남은 보유: 3주", msg)
        loss = n.sell_message(kind="손절", name="대한전선", symbol="001440", qty=5,
                              price=9_400, pnl=-2_900, pnl_pct=-5.0)
        self.assertIn("실현손익: -2,900원 (-5.00%)", loss)

    def test_close_summary_and_error_messages(self):
        n = self._n()
        close = n.close_summary_message("2026-12-21", buy_count=2, sell_count=2, realized_pnl=3_120, open_qty=0)
        self.assertIn("[모의] 🔔 장 마감 요약 — 2026-12-21", close)
        self.assertIn("매수 2건 · 매도 2건 (총 4건)", close)
        self.assertIn("+3,120원", close)
        err = n.error_message("매수 주문 실패", "대한전선(001440) 5주 · 현금 부족")
        self.assertIn("[모의] ⚠️ 매수 주문 실패", err)
        self.assertIn("현금 부족", err)


# ── 엔진 연동 ──────────────────────────────────────────
class EngineNotifyTests(unittest.TestCase):
    def _engine(self, price=10_000, cash=1_000_000, opener=None, live=False, **kw):
        opener = opener or _RecordingOpener()
        s = make_settings(base_price=price, **kw)
        broker = PaperBroker(cash=cash, price=price, symbol="005930", name="테스트전자")
        notifier = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", live=live, opener=opener)
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_NoGuards(), notifier=notifier)
        return s, broker, engine, notifier, opener

    def test_buy_notification_includes_symbol_qty_price_total_and_scanner_score(self):
        s, broker, engine, notifier, opener = self._engine()
        engine.last_scan = ScanResult(winner=Candidate(
            symbol="005930", name="테스트전자", price=10_000, ok=True,
            factor_score=88.0, bonus=6.0, volume_bonus=6.0,
            reason="정배열 20일선 > 60일선 · 거래량 3.00배 ≥ 3.0배 + 양봉",
        ))
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 5)
        buys = [a for a in snap["actions"] if a.get("action") == "BUY"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(len(opener.calls), 1)
        text = opener.calls[0]["body"]["text"]
        self.assertTrue(text.startswith("[모의] 🟢 매수 체결"), text)
        self.assertIn("테스트전자 (005930)", text)
        self.assertIn("5주", text)
        self.assertIn(f"매수가: {int(round(buys[0]['price'])):,}원", text)
        self.assertIn(f"총액: {int(round(buys[0]['price'] * 5)):,}원", text)
        self.assertIn("사유: 1차 분할매수", text)
        self.assertIn("스캐너: 팩터 88점 + 수급 +6.0 + 거래량 3배↑ 양봉 +6 = 100.0점", text)
        self.assertIn("정배열 20일선 > 60일선", text)

    def test_partial_take_profit_notification(self):
        s, broker, engine, notifier, opener = self._engine()
        engine.cycle(force=True)                     # 5주 매수
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.031)                # +3.1% → 절반(2주) 익절
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 3)
        self.assertEqual(len(opener.calls), 2)
        text = opener.calls[1]["body"]["text"]
        self.assertTrue(text.startswith("[모의] 🔴 매도 체결 · +3% 절반익절"), text)
        self.assertIn("테스트전자 (005930)", text)
        self.assertIn("2주", text)
        self.assertIn("매도가:", text)
        self.assertIn("실현손익: +", text)
        self.assertIn("(+", text)
        self.assertIn("%", text)
        self.assertIn("남은 보유: 3주", text)

    def test_stop_loss_notification(self):
        s, broker, engine, notifier, opener = self._engine()
        engine.cycle(force=True)                     # 5주 매수
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 0.94)                 # -6% → 손절(-5%)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        text = opener.calls[-1]["body"]["text"]
        self.assertTrue(text.startswith("[모의] 🔴 매도 체결 · 손절"), text)
        self.assertIn("테스트전자 (005930)", text)
        self.assertIn("5주", text)
        self.assertIn("실현손익: -", text)
        self.assertIn("(-5.", text)

    def test_live_settings_produce_live_tag_in_engine_message(self):
        opener = _RecordingOpener()
        s = make_settings(base_price=10_000, dry_run=False, live_orders_flag=True,
                          telegram_bot_token="TEST_TOKEN", telegram_chat_id="TEST_CHAT")
        notifier = notifier_from_settings(s, opener=opener)
        self.assertEqual(notifier.tag, "[실전]")
        broker = PaperBroker(cash=1_000_000, price=10_000, symbol="005930", name="테스트전자")
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_NoGuards(), notifier=notifier)
        engine.cycle(force=True)
        self.assertEqual(len(opener.calls), 1)
        self.assertTrue(opener.calls[0]["body"]["text"].startswith("[실전] 🟢 매수 체결"))

    def test_network_error_never_blocks_trading(self):
        opener = _RecordingOpener(error=urllib.error.URLError("down"))
        s, broker, engine, notifier, opener = self._engine(opener=opener)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 5, "알림이 실패해도 매수는 그대로 된다")
        self.assertTrue(any(a.get("action") == "BUY" for a in snap["actions"]))
        avg = engine.risk.position.avg_price
        broker.set_price(avg * 1.031)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 3, "알림이 실패해도 매도는 그대로 된다")
        self.assertEqual(len(opener.calls), 2, "두 번 시도했지만 모두 조용히 실패")

    def test_broken_notifier_never_blocks_trading(self):
        class _Broken:
            active = True
            configured = True

            def __getattr__(self, name):
                def _boom(*a, **k):
                    raise RuntimeError("notifier bug")
                return _boom

        s = make_settings(base_price=10_000)
        broker = PaperBroker(cash=1_000_000, price=10_000, symbol="005930", name="테스트전자")
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=_NoGuards(), notifier=_Broken())
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 5)
        self.assertTrue(any(a.get("action") == "BUY" for a in snap["actions"]))

    def test_order_failure_sends_error_alert_and_keeps_running(self):
        s, broker, engine, notifier, opener = self._engine(cash=0)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertTrue(any(a.get("action") == "ERROR" for a in snap["actions"]))
        text = opener.calls[-1]["body"]["text"]
        self.assertTrue(text.startswith("[모의] ⚠️ 매수 주문 실패"), text)
        self.assertIn("현금 부족", text)

    def test_kill_switch_sends_alert_and_exit_notification(self):
        s, broker, engine, notifier, opener = self._engine()
        snap = engine.cycle(force=True)              # 5주 매수
        self.assertEqual(snap["qty"], 5)
        equity = broker.equity(10_000)
        engine.risk.day_start_equity = equity / 0.965   # 지금 자산이면 -3.5% → 킬스위치
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        texts = [c["body"]["text"] for c in opener.calls]
        self.assertTrue(any("⚠️ 킬스위치 작동" in t for t in texts), texts)
        self.assertTrue(any("🔴 매도 체결 · 킬스위치 청산" in t for t in texts), texts)

    def test_status_snapshot_reports_telegram_state_without_secrets(self):
        s, broker, engine, notifier, opener = self._engine()
        engine.cycle(force=True)
        status = json.loads((Path(s.state_dir) / "status.json").read_text(encoding="utf-8"))
        tg = status["notify"]["telegram"]
        self.assertTrue(tg["enabled"])
        self.assertTrue(tg["configured"])
        self.assertTrue(tg["active"])
        blob = json.dumps(status, ensure_ascii=False)
        self.assertNotIn("TEST_TOKEN", blob)
        self.assertNotIn("TEST_CHAT", blob)


# ── 봇 시작 · 장 마감 요약 ─────────────────────────────
class BotNotifyHelperTests(unittest.TestCase):
    def test_notify_start_summary(self):
        opener = _RecordingOpener()
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=opener)
        s = make_settings(per_order_krw=50_000, daily_limit_krw=300_000)
        watch = [SimpleNamespace(code="005930", name="삼성전자")] * 5
        engine = SimpleNamespace(scanner=SimpleNamespace(watchlist=watch),
                                 rule=SimpleNamespace(label="짐 사이먼스식 분할매수"))
        self.assertTrue(notify_start(n, s, engine))
        text = opener.calls[0]["body"]["text"]
        self.assertTrue(text.startswith("[모의] 🐶 Dog 자동매매 시작"), text)
        self.assertIn("실행 모드: 모의", text)
        self.assertIn("감시 종목: 5개", text)
        self.assertIn("1회 주문금액: 50,000원", text)
        self.assertIn("전략: 짐 사이먼스식 분할매수", text)

        # 스캐너가 없으면 고정 종목 1개로
        engine2 = SimpleNamespace(scanner=None, rule=SimpleNamespace(label="짐 사이먼스식 분할매수"))
        self.assertTrue(notify_start(n, s, engine2))
        text2 = opener.calls[1]["body"]["text"]
        self.assertIn("감시 종목: 1개", text2)
        self.assertIn("테스트전자(005930)", text2)

        # 알림이 없으면(None) 아무 일도 없다
        self.assertFalse(notify_start(None, s, engine2))
        self.assertEqual(len(opener.calls), 2)

    def test_summarize_day_counts_only_today_trades(self):
        s = make_settings()
        rows = [
            {"at": "2026-12-21 09:10:00", "side": "BUY", "price": 10_000, "qty": 5},
            {"at": "2026-12-21 09:40:00", "side": "SELL", "price": 10_300, "qty": 2, "pnl": 600},
            {"at": "2026-12-21 10:05:00", "side": "SELL", "price": 10_250, "qty": 3, "pnl": 750},
            {"at": "2026-12-21 10:10:00", "side": "SCAN", "price": 10_000, "qty": 0},
            {"at": "2026-12-20 10:00:00", "side": "SELL", "price": 9_000, "qty": 1, "pnl": -999},
        ]
        (Path(s.state_dir) / "journal.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        summ = summarize_day(s.state_dir, "2026-12-21")
        self.assertEqual(summ["buys"], 1)
        self.assertEqual(summ["sells"], 2)
        self.assertEqual(summ["trades"], 3)
        self.assertEqual(summ["pnl"], 1_350)

    def test_close_summary_once_after_market_close(self):
        opener = _RecordingOpener()
        n = TelegramNotifier(token="TEST_TOKEN", chat_id="TEST_CHAT", opener=opener)
        s = make_settings()
        engine = SimpleNamespace(state_dir=Path(s.state_dir),
                                 risk=SimpleNamespace(position=SimpleNamespace(qty=0)))
        rows = [
            {"at": "2026-12-21 09:10:00", "side": "BUY", "price": 10_000, "qty": 5},
            {"at": "2026-12-21 09:40:00", "side": "SELL", "price": 10_300, "qty": 2, "pnl": 600},
            {"at": "2026-12-21 10:05:00", "side": "SELL", "price": 10_250, "qty": 3, "pnl": 750},
        ]
        (Path(s.state_dir) / "journal.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        state: dict = {}
        before_close = datetime(2026, 12, 21, 14, 0)      # 월요일 장중
        self.assertFalse(maybe_send_close_summary(n, s, engine, state, now=before_close))
        self.assertEqual(opener.calls, [])
        self.assertFalse(state.get("close_day"))
        after_close = datetime(2026, 12, 21, 15, 35)      # 월요일 장 마감 뒤
        self.assertTrue(maybe_send_close_summary(n, s, engine, state, now=after_close))
        self.assertEqual(len(opener.calls), 1)
        text = opener.calls[0]["body"]["text"]
        self.assertIn("[모의] 🔔 장 마감 요약 — 2026-12-21", text)
        self.assertIn("매수 1건 · 매도 2건 (총 3건)", text)
        self.assertIn("+1,350원", text)
        # 같은 날 두 번 보내지 않는다
        self.assertFalse(maybe_send_close_summary(n, s, engine, state, now=after_close))
        self.assertEqual(len(opener.calls), 1)

    def test_close_summary_inactive_notifier_skips(self):
        s = make_settings()
        engine = SimpleNamespace(state_dir=Path(s.state_dir),
                                 risk=SimpleNamespace(position=SimpleNamespace(qty=0)))
        state: dict = {}
        after_close = datetime(2026, 12, 21, 15, 35)
        n = TelegramNotifier(token="", chat_id="")
        self.assertFalse(maybe_send_close_summary(n, s, engine, state, now=after_close))

    def test_weekend_is_not_market_close(self):
        self.assertFalse(market_closed_for_day(datetime(2026, 12, 20, 16, 0)))   # 일요일
        self.assertTrue(market_closed_for_day(datetime(2026, 12, 21, 15, 30)))    # 월요일 15:30
        self.assertFalse(market_closed_for_day(datetime(2026, 12, 21, 15, 29)))


if __name__ == "__main__":
    unittest.main()
