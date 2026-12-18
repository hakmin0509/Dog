"""안전장치 테스트 — ① 수급·공매도 ② DART 악재 공시 ③ 경제캘린더.

실행 (저장소 루트에서)
    python -m unittest discover -s trader/tests -t . -v

네트워크는 쓰지 않는다. 조회 함수(fetch/fetch_bytes)를 가짜로 갈아 끼워
'응답이 왔을 때 / 실패했을 때 / 응답이 이상할 때'를 모두 확인한다.
"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from datetime import date, datetime
from pathlib import Path

from trader.config import Settings
from trader.disclosure import (
    BLOCK_KEYWORDS,
    DartDisclosure,
    DemoDisclosure,
    classify,
    parse_block_list,
    parse_corp_map,
    summarize_items,
)
from trader.econcal import (
    HIGH,
    MID,
    EconEvent,
    coverage,
    default_events,
    evaluate as econ_evaluate,
    parse_extra,
    quarterly_expiry,
)
from trader.engine import Engine, PaperBroker
from trader.filters import KST
from trader.guards import GuardSet, build_guards
from trader.scanner import Candidate, Scanner, WatchItem
from trader.supply import (
    ShortsWatch,
    SupplyInfo,
    SupplySource,
    evaluate_supply,
    parse_naver_rows,
    parse_quant,
    trading_state,
)
from trader.strategies import round_tick


# ── 도우미 ────────────────────────────────────────────
def make_candles(
    n: int = 200,
    start: float = 20_000.0,
    step: float = 1.006,
    last_volume_x: float = 1.8,
    base_volume: float = 1_000_000.0,
) -> list:
    rows = []
    price = float(start)
    for _ in range(n):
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


def naver_payload(foreign=(1000, 2000, 3000, 4000, 5000), organ=(500, 600, 700, 800, 900),
                  volume=100_000.0) -> str:
    rows = []
    for i, (f, o) in enumerate(zip(foreign, organ)):
        rows.append(
            {
                "itemCode": "001440",
                "bizdate": f"202612{14 - i:02d}",
                "foreignerPureBuyQuant": f"{f:+,}",
                "organPureBuyQuant": f"{o:+,}",
                "individualPureBuyQuant": "0",
                "closePrice": "20000",
                "accumulatedTradingVolume": f"{volume:,.0f}",
            }
        )
    return json.dumps(rows, ensure_ascii=False)


def basic_payload(status="tradable", note="운영.Trading") -> str:
    return json.dumps(
        {"itemCode": "001440", "tradableStatus": status,
         "tradeStopType": {"code": "1", "text": note, "name": "TRADING"}},
        ensure_ascii=False,
    )


class FakeHTTP:
    """url → 응답 문자열. 등록되지 않은 url 은 KeyError(실패 시험용)."""

    def __init__(self, mapping=None):
        self.mapping = dict(mapping or {})
        self.calls = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        for key, value in self.mapping.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise RuntimeError(f"등록되지 않은 요청: {url}")


class StubSupply:
    """보너스·거래상태를 그대로 돌려주는 가짜 수급 조회기."""

    def __init__(self, bonus=0.0, trading_ok=True, note="", ok=True, raise_error=False):
        self.bonus = bonus
        self.trading_ok = trading_ok
        self.note = note
        self.ok = ok
        self.raise_error = raise_error
        self.lookback_days = 5
        self.bonus_max = 8.0
        self.source = "stub"
        self.calls = 0

    def get(self, code, *, name="", force=False):
        self.calls += 1
        if self.raise_error:
            raise RuntimeError("수급 조회 실패")
        return SupplyInfo(code=code, name=name, ok=self.ok, source="stub", bonus=self.bonus,
                          trading_ok=self.trading_ok, trading_note=self.note,
                          verdict="inflow" if self.bonus else "unknown",
                          reason="[stub] 수급")


# ── ① 수급 ────────────────────────────────────────────
class ParseQuantTests(unittest.TestCase):
    def test_korean_finance_numbers(self):
        self.assertEqual(parse_quant("+26,493"), 26493.0)
        self.assertEqual(parse_quant("-191,833"), -191833.0)
        self.assertEqual(parse_quant(191_833), 191833.0)
        self.assertEqual(parse_quant("N/A"), 0.0)
        self.assertEqual(parse_quant(None), 0.0)
        self.assertEqual(parse_quant(""), 0.0)


class SupplyEvaluationTests(unittest.TestCase):
    def test_inflow_gets_bonus(self):
        rows = [{"date": "20261214", "foreign": 30_000, "organ": 20_000, "volume": 500_000}] * 5
        info = evaluate_supply(rows, lookback_days=5, bonus_max=8.0)
        self.assertTrue(info.ok)
        self.assertEqual(info.verdict, "inflow")
        self.assertGreater(info.bonus, 0.0)
        self.assertLessEqual(info.bonus, 8.0)

    def test_outflow_gets_no_bonus(self):
        rows = [{"date": "20261214", "foreign": -30_000, "organ": -20_000, "volume": 500_000}] * 5
        info = evaluate_supply(rows, lookback_days=5, bonus_max=8.0)
        self.assertEqual(info.verdict, "outflow")
        self.assertEqual(info.bonus, 0.0)

    def test_bonus_is_capped(self):
        rows = [{"date": "20261214", "foreign": 400_000, "organ": 400_000, "volume": 500_000}] * 5
        info = evaluate_supply(rows, lookback_days=5, bonus_max=8.0)
        self.assertEqual(info.bonus, 8.0)

    def test_no_data_is_pass_not_block(self):
        info = evaluate_supply([], lookback_days=5)
        self.assertFalse(info.ok)
        self.assertEqual(info.bonus, 0.0)
        self.assertIn("판단 보류", info.reason)

    def test_naver_rows_parsed(self):
        rows = parse_naver_rows(json.loads(naver_payload()))
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["foreign"], 1000.0)
        self.assertEqual(rows[0]["volume"], 100_000.0)


class SupplySourceTests(unittest.TestCase):
    def test_reads_supply_and_trading_state(self):
        http = FakeHTTP({"trend": naver_payload(), "basic": basic_payload()})
        src = SupplySource(http, lookback_days=5)
        info = src.get("001440", name="대한전선")
        self.assertTrue(info.ok)
        self.assertTrue(info.trading_ok)
        self.assertGreater(info.foreign_net, 0)
        self.assertEqual(len(http.calls), 2)

    def test_trading_halt_detected(self):
        http = FakeHTTP({"trend": naver_payload(),
                         "basic": basic_payload("halted", "거래정지")})
        info = SupplySource(http).get("001440")
        self.assertFalse(info.trading_ok)
        self.assertIn("거래정지", info.reason)

    def test_fetch_failure_is_graceful(self):
        http = FakeHTTP({"trend": RuntimeError("네트워크 끊김")})
        src = SupplySource(http)
        info = src.get("001440")            # 예외가 나오면 안 된다
        self.assertFalse(info.ok)
        self.assertEqual(info.bonus, 0.0)
        self.assertIn("판단 보류", info.reason)
        self.assertEqual(src.errors, 1)

    def test_broken_json_is_graceful(self):
        http = FakeHTTP({"trend": "<html>차단</html>", "basic": "{}"})
        info = SupplySource(http).get("001440")
        self.assertFalse(info.ok)
        self.assertIn("판단 보류", info.reason)

    def test_cache_avoids_repeat_calls(self):
        http = FakeHTTP({"trend": naver_payload(), "basic": basic_payload()})
        src = SupplySource(http, cache_seconds=600)
        src.get("001440")
        src.get("001440")
        self.assertEqual(len(http.calls), 2, "캐시가 살아 있으면 다시 부르지 않는다")
        src.get("001440", force=True)
        self.assertEqual(len(http.calls), 4)

    def test_candle_health_note_helper(self):
        ok, note = trading_state({"tradableStatus": "tradable"})
        self.assertTrue(ok)
        bad, note2 = trading_state({"tradableStatus": "halted", "tradeStopType": {"text": "거래정지"}})
        self.assertFalse(bad)
        self.assertEqual(note2, "거래정지")
        self.assertTrue(trading_state({})[0], "모르면 막지 않는다")


# ── ① 공매도 ──────────────────────────────────────────
class ShortsWatchTests(unittest.TestCase):
    def test_manual_list_blocks(self):
        w = ShortsWatch(manual={"001440": "공매도잔고 급증"})
        info = w.check("001440")
        self.assertTrue(info.block)
        self.assertIn("공매도잔고", info.reason)

    def test_ratio_threshold(self):
        w = ShortsWatch(ratios={"001440": 12.5}, threshold=10.0, source="file")
        self.assertTrue(w.check("001440").block)
        w2 = ShortsWatch(ratios={"001440": 3.0}, threshold=10.0, source="file")
        self.assertFalse(w2.check("001440").block)

    def test_no_data_does_not_block(self):
        w = ShortsWatch()
        info = w.check("001440")
        self.assertFalse(info.block)
        self.assertFalse(info.warn)
        self.assertIn("판단 보류", w.summary())

    def test_avoid_off_warns_only(self):
        w = ShortsWatch(manual={"001440": "지정"}, avoid=False)
        info = w.check("001440")
        self.assertTrue(info.warn)
        self.assertFalse(info.block)

    def test_parse_manual_and_data(self):
        manual = ShortsWatch.parse_manual("001440:잔고급증, 005930")
        self.assertIn("001440", manual)
        self.assertEqual(manual["001440"], "잔고급증")
        self.assertIn("005930", manual)

        csv = "종목코드,공매도비중\n001440,11.2\n005930,4.4\n"
        data = ShortsWatch.parse_data(csv)
        self.assertAlmostEqual(data["001440"], 11.2)
        self.assertAlmostEqual(data["005930"], 4.4)

        js = json.dumps([{"code": "001440", "ratio": 9.9}])
        self.assertAlmostEqual(ShortsWatch.parse_data(json.loads(js))["001440"], 9.9)

    def test_settings_manual_list(self):
        s = Settings(shorts_avoid="001440:공매도 주의", shorts_max_ratio=10.0)
        w = ShortsWatch.from_settings(s)
        self.assertTrue(w.check("001440").block)


# ── ② DART 공시 ───────────────────────────────────────
class DisclosureClassifyTests(unittest.TestCase):
    def test_block_keywords(self):
        for name in ("주요사항보고서(유상증자결정)", "전환사채권발행결정",
                     "불성실공시법인지정", "관리종목지정", "주식등의대량보유상황보고서(약식)"):
            level = classify(name)
            if "유상증자" in name or "전환사채" in name or "불성실" in name or "관리종목" in name:
                self.assertEqual(level, "block", name)

    def test_warn_keywords(self):
        self.assertEqual(classify("소송등의제기"), "warn")
        self.assertEqual(classify("공급계약 해지"), "warn")
        self.assertEqual(classify("채무불이행"), "warn")

    def test_cb_repricing_and_owner_change_are_blocked(self):
        # warn 에서 block 으로 승격 — CB 오버행·지배구조 리스크는 자동 매수하지 않는다
        for name in ("전환가액의조정", "전환가액의조정 (제6회차)", "전환가액 조정",
                     "전환주식의전환가액조정 (전환우선주)",
                     "최대주주변경", "최대주주 변경",
                     "최대주주변경을수반하는주식양수도계약체결"):
            self.assertEqual(classify(name), "block", name)

    def test_routine_major_shareholder_holding_report_is_not_blocked(self):
        # '최대주주등소유주식변동신고서'(단순 지분 변동 신고)는 루틴 공시 — 막지 않는다
        self.assertEqual(classify("최대주주등소유주식변동신고서"), "ok")

    def test_normal_report(self):
        self.assertEqual(classify("분기보고서 (2026.09)"), "ok")

    def test_keyword_list_has_cb_and_rights(self):
        keys = " ".join(k for k, _ in BLOCK_KEYWORDS)
        for word in ("유상증자", "전환사채", "신주인수권부사채", "불성실공시", "관리종목", "거래정지",
                     "전환가액", "최대주주변경"):
            self.assertIn(word, keys)


class DartDisclosureTests(unittest.TestCase):
    def test_without_key_only_manual_list(self):
        d = DartDisclosure(api_key="", block_list=parse_block_list("005930:실적 악화"))
        self.assertEqual(d.mode, "manual")
        self.assertTrue(d.check("005930").block)
        info = d.check("001440")
        self.assertFalse(info.block)
        self.assertIn("DART 키 없음", info.reason)

    def test_with_key_reads_list_and_blocks(self):
        payload = json.dumps({
            "status": "000", "message": "정상",
            "list": [
                {"corp_code": "00126380", "report_nm": "주요사항보고서(유상증자결정)",
                 "rcept_dt": "20261212", "stock_code": "001440"},
                {"corp_code": "00126380", "report_nm": "분기보고서 (2026.09)",
                 "rcept_dt": "20261211", "stock_code": "001440"},
            ],
        }, ensure_ascii=False)
        http = FakeHTTP({"list.json": payload})
        d = DartDisclosure(api_key="KEY", fetch=http,
                           corp_map={"001440": "00126380"},
                           today=lambda: date(2026, 12, 15))
        info = d.check("001440")
        self.assertTrue(info.ok)
        self.assertTrue(info.block)
        self.assertIn("유상증자", info.reason)
        self.assertEqual(len(info.items), 1, "정상 공시(분기보고서)는 담지 않는다")

    def test_no_disclosure_status_013(self):
        http = FakeHTTP({"list.json": json.dumps({"status": "013", "message": "조회된 데이터가 없습니다."})})
        d = DartDisclosure(api_key="KEY", fetch=http, corp_map={"001440": "00126380"},
                           today=lambda: date(2026, 12, 15))
        info = d.check("001440")
        self.assertTrue(info.ok)
        self.assertFalse(info.block)
        self.assertIn("공시 없음", info.reason)

    def test_bad_key_status_010_is_graceful(self):
        http = FakeHTTP({"list.json": json.dumps({"status": "010", "message": "등록되지 않은 인증키입니다."})})
        d = DartDisclosure(api_key="BAD", fetch=http, corp_map={"001440": "00126380"},
                           today=lambda: date(2026, 12, 15))
        info = d.check("001440")
        self.assertFalse(info.block)
        self.assertIn("판단 보류", info.reason)
        self.assertIn("010", d.last_error)

    def test_fetch_failure_is_graceful(self):
        http = FakeHTTP({"list.json": RuntimeError("타임아웃")})
        d = DartDisclosure(api_key="KEY", fetch=http, corp_map={"001440": "00126380"})
        info = d.check("001440")
        self.assertFalse(info.block)
        self.assertIn("판단 보류", info.reason)

    def test_unknown_code_is_pass(self):
        d = DartDisclosure(api_key="KEY", fetch=FakeHTTP({}), corp_map={})
        info = d.check("999999")
        self.assertFalse(info.block)
        self.assertIn("고유번호", info.reason)

    def test_cache(self):
        payload = json.dumps({"status": "013", "message": "없음"})
        http = FakeHTTP({"list.json": payload})
        d = DartDisclosure(api_key="KEY", fetch=http, corp_map={"001440": "00126380"}, cache_seconds=600)
        d.check("001440")
        d.check("001440")
        self.assertEqual(len(http.calls), 1)

    def test_corp_map_parsing(self):
        xml = ("<result><list><corp_code>00126380</corp_code><corp_name>삼성전자</corp_name>"
               "<stock_code>005930</stock_code><modify_date>20260101</modify_date></list>"
               "<list><corp_code>00164779</corp_code><corp_name>비상장사</corp_name>"
               "<stock_code> </stock_code><modify_date>20260101</modify_date></list></result>")
        parsed = parse_corp_map(xml)
        self.assertEqual(parsed.get("005930"), "00126380")
        self.assertEqual(len(parsed), 1, "종목코드가 없는(비상장) 회사는 담지 않는다")

    def test_corp_map_downloaded_from_zip(self):
        xml = ("<?xml version=\"1.0\"?><result><list><corp_code>00126380</corp_code>"
               "<corp_name>삼성전자</corp_name><stock_code>005930</stock_code></list></result>")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("CORPCODE.xml", xml)
        tmp = Path(tempfile.mkdtemp(prefix="dart-"))
        d = DartDisclosure(
            api_key="KEY",
            fetch=FakeHTTP({"list.json": json.dumps({"status": "013"})}),
            fetch_bytes=lambda url: buf.getvalue(),
            corp_map_file=tmp / "dart_corp.json",
        )
        info = d.check("005930")
        self.assertIn("공시 없음", info.reason)
        self.assertTrue((tmp / "dart_corp.json").exists(), "고유번호표를 캐시로 남긴다")

    def test_demo_disclosure_only_manual(self):
        d = DemoDisclosure(parse_block_list("001440:테스트"))
        self.assertTrue(d.check("001440").block)
        self.assertFalse(d.check("005930").block)


# ── ③ 경제캘린더 ──────────────────────────────────────
class EconCalendarTests(unittest.TestCase):
    def test_builtin_events_sorted_and_cover_2027(self):
        evs = default_events()
        self.assertEqual(evs, sorted(evs, key=lambda e: e.date))
        first, last = coverage(evs)
        self.assertEqual(first, "2026-01-15")
        self.assertGreaterEqual(last, "2027-12-23")

    def test_known_event_dates(self):
        evs = {}
        for e in default_events():
            evs.setdefault(e.date, []).append(e.label)
        self.assertTrue(any("FOMC" in x for x in evs["2026-12-10"]))
        self.assertTrue(any("CPI" in x for x in evs["2026-12-11"]))
        self.assertTrue(any("고용" in x for x in evs["2026-12-07"]))
        self.assertTrue(any("금통위" in x for x in evs["2027-01-14"]))
        self.assertTrue(any("FOMC" in x for x in evs["2027-01-28"]))

    def test_quarterly_expiry_is_second_thursday(self):
        evs = quarterly_expiry([2026, 2027])
        dates = [e.date for e in evs]
        self.assertIn("2026-03-12", dates)
        self.assertIn("2026-12-10", dates)
        self.assertIn("2027-12-09", dates)
        for e in evs:
            self.assertEqual(date.fromisoformat(e.date).weekday(), 3, e.date)

    def test_hold_action_blocks_entry(self):
        evs = [EconEvent("2026-12-10", "FOMC 금리 결정", HIGH)]
        d = econ_evaluate(date(2026, 12, 10), evs, action="hold")
        self.assertTrue(d.caution)
        self.assertTrue(d.blocked)
        self.assertEqual(d.size_factor, 0.0)
        self.assertEqual(d.level, HIGH)

    def test_reduce_action_halves_size(self):
        evs = [EconEvent("2026-12-10", "FOMC", HIGH)]
        d = econ_evaluate(date(2026, 12, 10), evs, action="reduce", reduce_pct=50)
        self.assertFalse(d.blocked)
        self.assertAlmostEqual(d.size_factor, 0.5)

    def test_warn_action_keeps_size(self):
        evs = [EconEvent("2026-12-10", "FOMC", HIGH)]
        d = econ_evaluate(date(2026, 12, 10), evs, action="warn")
        self.assertTrue(d.caution)
        self.assertEqual(d.size_factor, 1.0)

    def test_prev_day_warning(self):
        evs = [EconEvent("2026-12-10", "FOMC", HIGH)]
        d = econ_evaluate(date(2026, 12, 9), evs, action="hold", prev_day=True)
        self.assertTrue(d.caution)
        self.assertFalse(d.blocked, "전날은 경고만 — 진입을 막지는 않는다")
        self.assertEqual(d.level, MID)
        d2 = econ_evaluate(date(2026, 12, 9), evs, prev_day=False)
        self.assertFalse(d2.caution)

    def test_quiet_day(self):
        d = econ_evaluate(date(2026, 12, 15), default_events(), action="reduce")
        self.assertFalse(d.caution)
        self.assertEqual(d.size_factor, 1.0)

    def test_disabled(self):
        d = econ_evaluate(date(2026, 12, 10), default_events(), enabled=False)
        self.assertFalse(d.caution)
        self.assertFalse(d.blocked)

    def test_out_of_range(self):
        d = econ_evaluate(date(2028, 3, 2), default_events())
        self.assertTrue(d.out_of_range)

    def test_custom_events(self):
        evs = parse_extra("2026-12-16:FOMC:high, 2027-01-05:미국 ISM")
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0].level, HIGH)
        d = econ_evaluate(date(2026, 12, 16), evs, action="hold")
        self.assertTrue(d.blocked)


# ── 안전장치 묶음 ─────────────────────────────────────
class GuardSetTests(unittest.TestCase):
    def test_supply_bonus_ignored_when_blocked(self):
        gs = GuardSet(supply=StubSupply(bonus=6.0),
                      disclosure=DartDisclosure(block_list=parse_block_list("001440:악재")),
                      shorts=ShortsWatch())
        g = gs.check_symbol("001440")
        self.assertFalse(g.ok)
        self.assertEqual(g.code_name, "disclosure_fail")

    def test_trading_halt_blocks(self):
        gs = GuardSet(supply=StubSupply(trading_ok=False, note="거래정지"), shorts=ShortsWatch())
        g = gs.check_symbol("001440")
        self.assertFalse(g.ok)
        self.assertEqual(g.code_name, "trading_halt")

    def test_supply_failure_does_not_block(self):
        gs = GuardSet(supply=StubSupply(raise_error=True), shorts=ShortsWatch())
        g = gs.check_symbol("001440")
        self.assertTrue(g.ok)
        self.assertEqual(g.bonus, 0.0)

    def test_entry_blocked_on_econ_hold(self):
        today = date.today().isoformat()
        gs = GuardSet(events=[EconEvent(today, "테스트 FOMC", HIGH)],
                      econ_action="hold", supply=None, disclosure=None, shorts=ShortsWatch())
        d = gs.check_entry("001440", "대한전선")
        self.assertTrue(d.blocked)
        self.assertEqual(d.code, "econ_hold")

    def test_entry_size_factor_on_reduce(self):
        today = date.today().isoformat()
        gs = GuardSet(events=[EconEvent(today, "테스트 CPI", HIGH)],
                      econ_action="reduce", econ_reduce_pct=40,
                      supply=None, disclosure=None, shorts=ShortsWatch())
        d = gs.check_entry("001440", "대한전선")
        self.assertFalse(d.blocked)
        self.assertAlmostEqual(d.size_factor, 0.4)

    def test_state_dict_shape(self):
        gs = GuardSet(supply=StubSupply(), disclosure=DartDisclosure(), shorts=ShortsWatch())
        st = gs.as_dict()
        for key in ("supply", "shorts", "disclosure", "econ"):
            self.assertIn(key, st)
        self.assertIn("caution", st["econ"])

    def test_build_guards_demo_has_no_network(self):
        s = Settings(state_dir=tempfile.mkdtemp(prefix="dog-guard-"))
        gs = build_guards(s, demo=True)
        self.assertIsNotNone(gs.supply)
        self.assertEqual(getattr(gs.supply, "source", ""), "demo")
        self.assertIsNotNone(gs.econ())


# ── 스캐너에 붙였을 때 ────────────────────────────────
class ScannerGuardTests(unittest.TestCase):
    def build(self, guards, bonuses=None, prices=None):
        prices = prices or {}
        bonuses = bonuses or {}
        items = [WatchItem(code, name) for code, name in (("001440", "대한전선"), ("005930", "삼성전자"))]
        rows = make_candles(200, 20_000, 1.006, last_volume_x=3.0)
        holder = {}

        class PerCode:
            def get(self, code, *, name="", force=False):
                return SupplyInfo(code=code, name=name, ok=True, bonus=bonuses.get(code, 0.0),
                                  verdict="inflow" if bonuses.get(code) else "unknown",
                                  reason="stub")

        if guards is None:
            guards = GuardSet(supply=PerCode(), disclosure=DemoDisclosure(), shorts=ShortsWatch())
        holder["g"] = guards
        return Scanner(
            items,
            quote=lambda code: prices.get(code, rows[-1]["close"]),
            candles=lambda code: rows,
            guards=guards,
            request_sleep=False,
        )

    def test_supply_bonus_changes_winner(self):
        sc = self.build(None, bonuses={"001440": 0.0, "005930": 0.0})
        base = sc.scan(1_000_000)
        self.assertIsNotNone(base.winner)
        # 팩터 점수가 같으므로 5만 원 한도·bonus 로 순위가 갈린다: 005930 에 가산점을 주면 1등이 바뀐다
        sc2 = self.build(None, bonuses={"005930": 8.0})
        res = sc2.scan(1_000_000)
        self.assertEqual(res.winner.symbol, "005930")
        self.assertEqual(res.winner.bonus, 8.0)
        self.assertGreater(res.winner.total_score, base.winner.total_score - 100)

    def test_disclosure_block_excludes(self):
        guards = GuardSet(supply=StubSupply(), disclosure=DartDisclosure(block_list=parse_block_list("005930:유상증자")),
                          shorts=ShortsWatch())
        sc = self.build(guards)
        res = sc.scan(1_000_000)
        row = {c.symbol: c for c in res.candidates}["005930"]
        self.assertFalse(row.ok)
        self.assertEqual(row.code, "disclosure_fail")

    def test_shorts_block_excludes(self):
        guards = GuardSet(supply=StubSupply(), disclosure=DemoDisclosure(),
                          shorts=ShortsWatch(manual={"001440": "공매도 과열"}))
        sc = self.build(guards)
        res = sc.scan(1_000_000)
        row = {c.symbol: c for c in res.candidates}["001440"]
        self.assertEqual(row.code, "shorts_fail")

    def test_guard_error_does_not_stop_scan(self):
        class Boom:
            def get(self, code, *, name="", force=False):
                raise RuntimeError("수급 API 폭발")

        guards = GuardSet(supply=Boom(), disclosure=DemoDisclosure(), shorts=ShortsWatch())
        sc = self.build(guards)
        res = sc.scan(1_000_000)
        self.assertEqual(len(res.candidates), 2)
        self.assertTrue(all(c.code != "error" for c in res.candidates))

    def test_no_guards_keeps_old_behaviour(self):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=3.0)
        sc = Scanner([WatchItem("001440", "대한전선")], quote=lambda c: rows[-1]["close"],
                     candles=lambda c: rows, request_sleep=False)
        res = sc.scan(1_000_000)
        self.assertIsNotNone(res.winner)
        self.assertEqual(res.winner.bonus, 0.0)


# ── 엔진에 붙였을 때 ──────────────────────────────────
class EngineGuardTests(unittest.TestCase):
    def build(self, guards, **settings_kw):
        rows = make_candles(200, 20_000, 1.006, last_volume_x=1.8)
        price = float(round_tick(rows[-1]["close"], "down"))
        base = dict(
            client_id="test-id", client_secret="test-secret", account_seq="1",
            symbol="001440", symbol_name="대한전선", strategy="simons",
            base_price=int(price),
            per_order_krw=200_000, per_buy_krw=200_000, daily_limit_krw=1_000_000,
            state_dir=tempfile.mkdtemp(prefix="dog-guard-engine-"),
            min_request_interval=0.0,
        )
        base.update(settings_kw)
        s = Settings(**base)
        broker = PaperBroker(cash=1_000_000, price=price, symbol="001440", name="대한전선", candles=rows)
        engine = Engine(broker, s, state_dir=Path(s.state_dir), guards=guards)
        return s, broker, engine

    def test_guard_hold_blocks_entry(self):
        today = date.today().isoformat()
        guards = GuardSet(events=[EconEvent(today, "테스트 FOMC", HIGH)], econ_action="hold",
                          supply=None, disclosure=None, shorts=ShortsWatch())
        s, broker, engine = self.build(guards)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertTrue(any(a["action"] == "GUARD" for a in snap["actions"]), snap["actions"])
        self.assertEqual(snap["guards"]["econ"]["action"], "hold")

    def test_guard_reduce_halves_quantity(self):
        today = date.today().isoformat()
        guards = GuardSet(events=[EconEvent(today, "테스트 CPI", HIGH)], econ_action="reduce",
                          econ_reduce_pct=50, supply=None, disclosure=None, shorts=ShortsWatch())
        s, broker, engine = self.build(guards)
        full = engine.cycle(force=True)
        self.assertGreater(full["qty"], 0, full.get("actions"))
        expected_level_qty = engine.plan.levels[0].qty
        self.assertLessEqual(full["qty"], max(1, int(round(expected_level_qty * 0.5))))
        self.assertAlmostEqual(full["guards"]["econ"]["size_factor"], 0.5)

    def test_disclosure_block_prevents_buy(self):
        guards = GuardSet(supply=None,
                          disclosure=DartDisclosure(block_list=parse_block_list("001440:유상증자")),
                          shorts=ShortsWatch())
        s, broker, engine = self.build(guards)
        snap = engine.cycle(force=True)
        self.assertEqual(snap["qty"], 0)
        self.assertEqual(snap["guards"]["last"]["code"], "disclosure_fail")

    def test_status_includes_guards(self):
        guards = GuardSet(supply=None, disclosure=DemoDisclosure(), shorts=ShortsWatch())
        s, broker, engine = self.build(guards)
        snap = engine.cycle(force=True)
        self.assertTrue(snap["guards"]["enabled"])
        self.assertIn("econ", snap["guards"])
        self.assertIn("size_factor", snap["guards"])


# ── 설정 ──────────────────────────────────────────────
class GuardSettingsTests(unittest.TestCase):
    def test_env_keys(self):
        d = Path(tempfile.mkdtemp())
        env = d / ".env"
        env.write_text(
            "SUPPLY_FILTER_ENABLED=false\n"
            "SUPPLY_BONUS_POINTS=5\n"
            "SUPPLY_LOOKBACK_DAYS=3\n"
            "SHORTS_AVOID=001440:과열,005930\n"
            "SHORTS_MAX_RATIO=8\n"
            "DART_API_KEY=mykey\n"
            "DART_LOOKBACK_DAYS=10\n"
            "DISCLOSURE_BLOCK=000660:횡령\n"
            "ECON_CAUTION_ACTION=hold\n"
            "ECON_REDUCE_PCT=30\n"
            "ECON_PREV_DAY=false\n"
            "ECON_EVENTS=2026-12-16:FOMC:high\n"
            "GUARD_TIMEOUT_SECONDS=2.5\n",
            encoding="utf-8",
        )
        s = Settings.load(env)
        self.assertFalse(s.supply_filter_enabled)
        self.assertAlmostEqual(s.supply_bonus_points, 5.0)
        self.assertEqual(s.supply_lookback_days, 3)
        self.assertIn("001440", s.shorts_avoid)
        self.assertAlmostEqual(s.shorts_max_ratio, 8.0)
        self.assertEqual(s.dart_api_key, "mykey")
        self.assertEqual(s.dart_lookback_days, 10)
        self.assertIn("000660", s.disclosure_block)
        self.assertEqual(s.econ_caution_action, "hold")
        self.assertAlmostEqual(s.econ_reduce_pct, 30.0)
        self.assertFalse(s.econ_prev_day)
        self.assertIn("2026-12-16", s.econ_events)
        self.assertAlmostEqual(s.guard_timeout_seconds, 2.5)

    def test_defaults_are_safe(self):
        s = Settings()
        self.assertTrue(s.supply_filter_enabled)
        self.assertTrue(s.dart_filter_enabled)
        self.assertEqual(s.econ_caution_action, "warn")
        self.assertGreater(s.guard_timeout_seconds, 0)

    def test_warns_when_shorts_enabled_without_data(self):
        s = Settings(shorts_avoid_enabled=True, shorts_avoid="", shorts_data_file="",
                     shorts_data_url="", dart_api_key="", disclosure_block="")
        s.validate()
        joined = " ".join(s.warnings)
        self.assertIn("공매도", joined)
        self.assertIn("DART", joined)

    def test_bad_econ_action_falls_back(self):
        s = Settings(econ_caution_action="stop")
        s.validate()
        self.assertEqual(s.econ_caution_action, "warn")
        self.assertTrue(any("경제캘린더" in w for w in s.warnings))

    def test_summary_mentions_guards(self):
        keys = [k for k, _ in Settings().summary()]
        for key in ("수급 필터(①)", "공매도 회피(①)", "DART 공시(②)", "경제캘린더(③)"):
            self.assertIn(key, keys)

    def test_dart_key_is_masked(self):
        s = Settings(dart_api_key="abcdef1234567890")
        text = dict(s.summary())["DART 공시(②)"]
        self.assertNotIn("abcdef1234567890", text)
        self.assertIn("…", text)


if __name__ == "__main__":
    unittest.main()
