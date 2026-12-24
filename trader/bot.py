"""Dog 자동매매 v2 — 토스증권 국내주식 단타 자동매매 (명령줄).

사용법
  python bot.py --check            # 설정·토큰·계좌·시세 점검 (주문 없음)
  python bot.py --plan             # 오늘의 매수 사다리만 계산해서 보여 줌
  python bot.py --scan             # 다종목 스캐너 — 관심종목 순위표 (1등 종목 표시)
  python bot.py --guards           # 안전장치 점검 — 수급·DART 공시·경제캘린더
  python bot.py --backtest         # 섀도 계좌 20일 (--days 60 으로 60일)
  python bot.py --run              # 실시간 루프 (기본은 모의 실행)
  python bot.py --once             # 한 사이클만
  python bot.py --status           # 마지막 상태 출력
  python bot.py --reset            # 오늘 상태 초기화
  python bot.py --premarket        # 장전 후보 미리 뽑기 — 전일 종가 기준 상위 후보(주문 없음)
  python bot.py --demo             # 오프라인 가상 시세로 화면 확인 (--demo --scan 포함)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional

try:  # 패키지 실행과 단독 실행(python bot.py)을 모두 지원
    from .config import Settings, mask
    from .econcal import calendar_lines as econcal_lines
    from .engine import Engine, build_engine, is_market_open
    from .filters import evaluate_open_gap, trend_mode_label
    from .guards import build_guards
    from .premarket import build_premarket, in_premarket_window, premarket_window
    from .risk import now_kst
    from .scanner import build_scanner
    from .shadow import compare, multi_path, simulate
    from .strategies import PRESETS, ORDER, build_plan, get_rule, plan_warnings
except ImportError:  # pragma: no cover - 단독 실행 경로
    from config import Settings, mask
    from econcal import calendar_lines as econcal_lines
    from engine import Engine, build_engine, is_market_open
    from filters import evaluate_open_gap, trend_mode_label
    from guards import build_guards
    from premarket import build_premarket, in_premarket_window, premarket_window
    from risk import now_kst
    from scanner import build_scanner
    from shadow import compare, multi_path, simulate
    from strategies import PRESETS, ORDER, build_plan, get_rule, plan_warnings

log = logging.getLogger("dog")


# ── 출력 도우미 ────────────────────────────────────────
def line(char: str = "─", n: int = 66) -> None:
    print(char * n)


def head(title: str) -> None:
    line()
    print(f" {title}")
    line()


def fmt_won(v: float) -> str:
    return f"{int(round(v)):,}원"


def _width(text: str) -> int:
    """터미널 표시 폭 — 한글·전각 문자는 2칸."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))


def pad(text: str, width: int, align: str = "<") -> str:
    gap = max(0, width - _width(text))
    if align == ">":
        return " " * gap + str(text)
    if align == "^":
        left = gap // 2
        return " " * left + str(text) + " " * (gap - left)
    return str(text) + " " * gap


def print_settings(s: Settings) -> None:
    head("설정 (.env)")
    for k, v in s.summary():
        print(f"   {k:<20}: {v}")
    if s.warnings:
        print()
        for w in s.warnings:
            print(f"   ⚠ {w}")


def print_scan(res, s: Settings, *, demo: bool = False, title: Optional[str] = None) -> None:
    """다종목 스캐너 순위표 — 종목명·현재가·추세·거래량 배수·팩터 점수·판정."""
    head(title or f"다종목 스캐너 — 관심종목 {len(res.candidates)}개 · 1회 한도 {fmt_won(s.per_order_krw)}")
    if demo:
        print("   ※ 오프라인 가상 시세입니다(실제 시세·수익 예측 아님). 같은 종목코드는 언제나 같은 결과가 나옵니다.")
    guards_note = "DART 연동" if s.dart_api_key else "수동 목록만"
    print("   필터: "
          f"추세 {'켜짐' if s.trend_filter_enabled else '꺼짐'}({trend_mode_label(s.trend_mode, s.trend_ma_short, s.trend_ma_mid, s.trend_ma_long)}) · "
          f"거래량 {'켜짐' if s.volume_filter_enabled else '꺼짐'}(×{s.volume_surge_ratio:.2f}) · "
          f"팩터 {'켜짐' if s.qlib_factor_enabled else '꺼짐'}({s.qlib_min_score:.0f}점)")
    print("   안전장치: "
          f"수급 {'켜짐' if s.supply_filter_enabled else '꺼짐'}(+{s.supply_bonus_points:.0f}점) · "
          f"공시 {'켜짐' if s.dart_filter_enabled else '꺼짐'}({guards_note})")
    print("   추격 방지: "
          f"시초가 갭상승 {'켜짐' if s.open_gap_enabled else '꺼짐'}"
          f"(+{s.max_open_gap_pct:.1f}% 이상이면 SKIP gap_fail)")
    print("   순위 가산: "
          f"수급 최대 +{s.supply_bonus_points:.0f}점 · "
          f"거래량 3배↑ 양봉 {'켜짐' if s.volume_bonus_enabled else '꺼짐'}"
          f"(+{s.volume_bonus_points:.0f}점, ×{s.volume_bonus_ratio:.1f})")
    line()
    print("   " + pad("순위", 5) + pad("종목", 22) + pad("현재가", 11, ">") + "  " +
          pad("추세", 6) + pad("거래량", 8, ">") + "  " + pad("팩터+가산", 10, ">") + "  판정")
    line()
    rank = 0
    for c in res.ranking:
        rank = rank + 1 if c.ok else rank
        mark = "★" if res.winner is not None and c.symbol == res.winner.symbol else " "
        pos = f"{rank}{mark}" if c.ok else "— "
        if c.ok:
            verdict = "1등 진입" if mark == "★" else "후보(2순위 이하)"
            if c.volume_bonus:
                verdict += " · 거래량 3배↑ 양봉"
        elif c.code == "price_over":
            verdict = "제외 — 1회 한도 초과"
        elif c.code == "error":
            verdict = "제외 — 조회 실패"
        elif c.code == "disclosure_fail":
            verdict = "제외 — 악재 공시"
        elif c.code == "shorts_fail":
            verdict = "제외 — 공매도 주의"
        elif c.code == "trading_halt":
            verdict = "제외 — 거래정지"
        elif c.code == "gap_fail":
            verdict = "SKIP — " + (c.reason or "시초가 갭상승 과열")
        else:
            bits = []
            if not c.trend_ok:
                bits.append("추세")
            if not c.volume_ok:
                bits.append("거래량")
            if not c.factor_ok:
                bits.append("팩터")
            verdict = "제외 — " + ("·".join(bits) if bits else "필터")
        ratio = f"{c.volume_ratio:.2f}배" if c.volume_ratio is not None else "—"
        score = f"{c.factor_score:.0f}점" if c.factor_score is not None else "—"
        if c.total_bonus:
            score += f"+{c.total_bonus:.0f}"
        print("   " + pad(pos, 5) + pad(c.label, 22) + pad(fmt_won(c.price), 11, ">") + "  " +
              pad(c.trend_label, 6) + pad(ratio, 8, ">") + "  " + pad(score, 10, ">") + "  " + verdict)
    line()
    if res.winner is not None:
        w = res.winner
        qty = int(s.per_order_krw // w.price) if w.price > 0 else 0
        score = f"{w.factor_score:.0f}점" if w.factor_score is not None else "—"
        parts = []
        if w.bonus:
            parts.append(f"수급 {w.bonus:.1f}점")
        if w.volume_bonus:
            parts.append(f"거래량 3배↑ 양봉 {w.volume_bonus:.1f}점")
        if parts:
            score += " + " + " + ".join(parts) + f" = {w.total_score:.1f}점"
        print(f"   → 1등 {w.label} {fmt_won(w.price)} · 팩터 {score} · "
              f"1회 한도로 {qty}주까지 매수 가능")
        if w.decision is not None and w.decision.reason:
            print(f"     근거: {w.decision.reason}")
        if w.volume_bonus:
            print(f"     가산: {w.volume_bonus_label} — {w.volume_bonus_reason}")
        print("   → --run 으로 돌리면 이 종목으로 진입합니다. "
              "보유 중이면 스캔을 멈추고 그 종목의 익절·손절·트레일링만 관리합니다.")
    else:
        print("   → 필터를 통과한 종목이 없습니다. 오늘은 진입하지 않습니다(규칙이 막은 것이니 오류가 아닙니다).")
        print("     QLIB_MIN_SCORE(55) · VOLUME_SURGE_RATIO(1.3)를 낮추거나 필터 하나를 끄면 후보가 생깁니다.")
        if res.skipped and "관심종목" in res.skipped:
            print("     WATCHLIST 가 비어 있습니다 — .env 에 종목코드를 채우세요(예: 001440:대한전선,015760:한국전력).")
    if res.elapsed:
        print(f"   (스캔 {res.elapsed:.1f}초 · 종목 간 {s.scan_request_interval:.2f}초 간격)")


# ── 명령들 ────────────────────────────────────────────
def cmd_scan(s: Settings, demo: bool = False) -> int:
    """관심종목 전체 순위표 — 1등 종목이 지금 무엇인지 눈으로 확인하는 명령."""
    if not s.watchlist:
        head("다종목 스캐너")
        print("   관심종목(WATCHLIST)이 비어 있습니다. .env 에 종목코드를 채우세요.")
        print("   예) WATCHLIST=001440:대한전선,015760:한국전력,035720:카카오")
        return 1
    virtual = demo or not s.has_credentials
    if virtual and not demo:
        print("   (키가 없어 가상 시세로 계산합니다 — 실제 순위가 아닙니다. .env 에 키를 넣으면 실시세로 돕니다.)")
    broker = None
    if not virtual:
        try:
            from .toss_client import TossClient
        except ImportError:  # pragma: no cover
            from toss_client import TossClient

        client = TossClient(s.client_id, s.client_secret, s.account_seq, s.base_url,
                            live_orders=False, min_interval=s.min_request_interval,
                            token_cache=s.state_path("toss_token.json"))
        broker = SimpleNamespace(client=client)
    scanner = build_scanner(s, broker, demo=virtual)
    if scanner is None:
        print("   관심종목이 비어 스캐너를 만들 수 없습니다.")
        return 1
    try:
        res = scanner.scan(s.per_order_krw, force=True)
    except Exception as e:  # noqa: BLE001
        head("다종목 스캐너")
        print(f"   스캔 실패: {getattr(e, 'friendly', lambda: str(e))()}")
        return 1
    print_scan(res, s, demo=virtual)
    return 0 if res.winner is not None else 2


def print_plan(plan, rule, s: Optional[Settings] = None) -> None:
    head(f"오늘의 매수 사다리 — {rule.emoji} {rule.label}")
    head(f"오늘의 매수 사다리 — {rule.emoji} {rule.label}")
    print(f"   기준가 {fmt_won(plan.base_price)} · 1회 {fmt_won(plan.per_buy_krw)} · "
          f"익절 +{plan.take_profit_pct:.1f}% · 손절 -{plan.stop_loss_pct:.1f}%")
    line()
    print(f"   {'차수':<5}{'가격':>12}{'하락':>9}{'수량':>8}{'금액':>13}{'누적':>14}")
    for lv in plan.levels:
        if lv.skipped:
            why = lv.note or "제외"
            print(f"   {lv.n:<5}{fmt_won(lv.price):>12}{lv.drop_pct:>8.1f}%{'—':>8}{why:>13}{fmt_won(lv.cumulative):>14}")
            continue
        print(f"   {lv.n:<5}{fmt_won(lv.price):>12}{lv.drop_pct:>8.1f}%{lv.qty:>8,}{fmt_won(lv.amount):>13}{fmt_won(lv.cumulative):>14}")
    line()
    print(f"   평균 단가 {fmt_won(plan.avg_price)} · 목표 익절가 {fmt_won(plan.target_price)} "
          f"(+{fmt_won(plan.expected_profit)})")
    print(f"   손절가 {fmt_won(plan.stop_price)} (최대 손실 -{fmt_won(plan.expected_loss)})")
    if s is not None:
        for w in plan_warnings(plan, s.per_order_krw, s.daily_limit_krw):
            print(f"   ⚠ {w}")


# ── 장전 후보 미리 뽑기 ─────────────────────────────
def print_premarket(res, s: Settings, *, demo: bool = False) -> None:
    """장전 관심 후보 표 — 전일 종가·전일 등락·추세·거래량·팩터·판정."""
    w = res.get("window") or {}
    title = (f"장전 관심 후보 — {res.get('date', '')} {str(res.get('at', ''))[11:16]} · "
             f"{w.get('start', s.premarket_start)}~{w.get('end', s.premarket_end)} · "
             f"관심종목 {res.get('count', 0)}개 · 주문 없음")
    head(title)
    if demo:
        print("   ※ 오프라인 가상 시세입니다(실제 시세 아님). 같은 종목코드는 언제나 같은 결과가 나옵니다.")
    print("   전일 종가 기준: "
          f"추세 {'켜짐' if s.trend_filter_enabled else '꺼짐'}({trend_mode_label(s.trend_mode, s.trend_ma_short, s.trend_ma_mid, s.trend_ma_long)}) · "
          f"거래량 {'켜짐' if s.volume_filter_enabled else '꺼짐'}(×{s.volume_surge_ratio:.2f}) · "
          f"팩터 {'켜짐' if s.qlib_factor_enabled else '꺼짐'}({s.qlib_min_score:.0f}점)")
    print("   ※ 08:30~09:00 장전에는 주문하지 않습니다 — 후보만 준비합니다(신규 매수는 09:05~11:30).")
    line()
    print("   " + pad("순위", 5) + pad("종목", 24) + pad("전일 종가", 11, ">") + pad("전일 등락", 10, ">") + "  " +
          pad("추세", 6) + pad("거래량", 7, ">") + pad("팩터+가산", 10, ">") + "  판정")
    line()
    for r in res.get("top") or []:
        label = f"{r.get('name', '')}({r.get('code', '')})" if r.get("name") else str(r.get("code", ""))
        px = f"{float(r['prev_close']):,.0f}원" if r.get("prev_close") is not None else "—"
        chg = f"{float(r['prev_change_pct']):+.1f}%" if r.get("prev_change_pct") is not None else "—"
        ratio = f"{float(r['volume_ratio']):.2f}배" if r.get("volume_ratio") is not None else "—"
        score = f"{float(r['factor_score']):.0f}점" if r.get("factor_score") is not None else "—"
        if r.get("volume_bonus"):
            score += f"+{float(r['volume_bonus']):.0f}"
        verdict = "관심 후보 ✓" if r.get("ok") else "조건 미달 — " + ("·".join(
            [n for n, ok in (("추세", r.get("trend_ok")), ("거래량", r.get("volume_ok")), ("팩터", r.get("factor_ok"))) if not ok]) or "제외")
        if r.get("error"):
            verdict = "제외 — 조회 실패"
        print("   " + pad(str(r.get("rank", "")), 5) + pad(label, 24) + pad(px, 11, ">") + pad(chg, 10, ">") + "  " +
              pad("통과" if r.get("trend_ok") else "막힘", 6) + pad(ratio, 7, ">") + pad(score, 10, ">") + "  " + verdict)
    line()
    print(f"   → 필터 통과 {res.get('passed', 0)}/{res.get('evaluated', 0)}종목 · 상위 {len(res.get('top') or [])}개 준비"
          f" (장전 주문 없음 · {res.get('elapsed', 0):.1f}초)")
    print("   → 오늘 09:05 매수 창이 열리면 이 후보들이 스캐너(추세·거래량·팩터·갭상승)를 통과해야 실제 진입합니다.")


def cmd_premarket(s: Settings, demo: bool = False) -> int:
    """장전 후보 미리 뽑기 — 관심종목을 전일 종가로 훑어 상위 후보를 만든다(주문 없음)."""
    if not s.watchlist:
        head("장전 관심 후보")
        print("   관심종목(WATCHLIST)이 비어 있습니다. .env 에 종목코드를 채우세요.")
        return 1
    virtual = demo or not s.has_credentials
    if virtual and not demo:
        print("   (키가 없어 가상 시세로 계산합니다 — 실제 순위가 아닙니다. .env 에 키를 넣으면 실시세로 돕니다.)")
    broker = None
    if not virtual:
        try:
            from .toss_client import TossClient
        except ImportError:  # pragma: no cover
            from toss_client import TossClient

        client = TossClient(s.client_id, s.client_secret, s.account_seq, s.base_url,
                            live_orders=False, min_interval=s.min_request_interval,
                            token_cache=s.state_path("toss_token.json"))
        broker = SimpleNamespace(client=client)
    brief = build_premarket(s, broker, demo=virtual)
    if brief is None:
        head("장전 관심 후보")
        print("   장전 후보가 꺼져 있거나(PREMARKET_ENABLED=false) 관심종목이 없습니다.")
        return 1
    try:
        res = brief.run()
    except Exception as e:  # noqa: BLE001
        head("장전 관심 후보")
        print(f"   장전 후보 실패: {getattr(e, 'friendly', lambda: str(e))()}")
        return 1
    print_premarket(res, s, demo=virtual)
    # 텔레그램 설정 시 요약 1통 — 미설정이면 조용히 넘어간다.
    try:
        from .notifier import notifier_from_settings
    except ImportError:  # pragma: no cover
        from notifier import notifier_from_settings
    notifier = notifier_from_settings(s)
    if getattr(notifier, "active", False):
        notifier.notify_premarket(res.get("date", ""), res.get("top") or [],
                                  passed=int(res.get("passed") or 0), count=int(res.get("count") or 0))
    return 0 if res.get("top") else 2


# ── 명령들 ───────────────────────────────────────────────
def cmd_guards(s: Settings, demo: bool = False) -> int:
    """안전장치 점검 — 수급 · 공시 · 경제캘린더가 오늘 무엇을 보는지 한 번에.

    수급(네이버 금융)·경제캘린더는 **토스 키가 없어도** 실제로 조회됩니다.
    가상값을 쓰는 것은 --demo 일 때뿐입니다(공시는 DART_API_KEY 가 있을 때만 실제 조회).
    """
    virtual = bool(demo)
    try:
        guards = build_guards(s, demo=virtual)
    except Exception as e:  # noqa: BLE001
        head("안전장치 점검")
        print(f"   안전장치를 만들지 못했습니다: {e}")
        return 1
    head(f"안전장치 점검 — {now_kst():%Y-%m-%d %H:%M} KST" + (" (가상)" if virtual else ""))

    # ① 수급
    print("─ ① 수급 · 공매도 · 거래상태")
    if guards.supply is None:
        print("   수급 필터: 꺼짐 (SUPPLY_FILTER_ENABLED=false)")
    else:
        print(f"   수급 필터: 켜짐 · 외국인·기관 {getattr(guards.supply, 'lookback_days', '?')}일 합계 · "
              f"가산 최대 +{getattr(guards.supply, 'bonus_max', 0):.0f}점 · "
              f"{getattr(guards.supply, 'source', 'naver')}"
              + (f" · 캐시 {getattr(guards.supply, 'cache_seconds', 0):.0f}초"
                 if hasattr(guards.supply, "cache_seconds") else ""))
        info = guards.supply.get(s.symbol, name=s.symbol_name)
        mark = "✓" if info.ok else "·"
        print(f"   {mark} {s.symbol_name}({s.symbol}): {info.reason}")
        if not info.trading_ok:
            print(f"     ⚠ 거래상태 {info.trading_note or '거래 불가'} — 오늘 주문이 막힙니다.")
    print(f"   공매도: {guards.shorts.summary()}")

    # ② 공시
    print("─ ② DART 악재 공시")
    if guards.disclosure is None:
        print("   공시 필터: 꺼짐 (DART_FILTER_ENABLED=false)")
    else:
        mode = getattr(guards.disclosure, "mode", "manual")
        print(f"   공시 필터: 켜짐 · {'OpenDART 연동' if mode == 'opendart' else '수동 목록만(DART 키 없음)'} · "
              f"최근 {getattr(guards.disclosure, 'lookback_days', s.dart_lookback_days)}일")
        info = guards.disclosure.check(s.symbol, s.symbol_name, force=True)
        mark = "✓" if info.ok else "·"
        print(f"   {mark} {s.symbol_name}({s.symbol}): {info.reason}")
        if not s.dart_api_key:
            print("     → DART_API_KEY 를 넣으면 유상증자·CB·불성실공시를 자동으로 거릅니다"
                  " (opendart.fss.or.kr 에서 무료 발급).")
        if s.disclosure_block:
            print(f"     수동 차단: {s.disclosure_block}")

    # ③ 경제캘린더
    print("─ ③ 경제캘린더 변동성 주의")
    econ = guards.econ()
    if not econ.enabled:
        print("   경제캘린더 필터: 꺼짐 (ECON_FILTER_ENABLED=false)")
    else:
        state = "주의" if econ.caution else "평온"
        print(f"   오늘({econ.today}): {state} · {econ.reason}")
        print(f"   대응: {econ.action} · 1회 비중 {econ.size_factor * 100:.0f}% · "
              f"내장 일정 {econ.coverage_from} ~ {econ.coverage_to}")
        for ln in econcal_lines(econ):
            print(f"   · {ln}")
        if econ.out_of_range:
            print(f"   ⚠ 내장 일정이 끝났습니다({econ.coverage_to}). ECON_EVENTS 로 날짜를 더하세요.")
    print()
    print("   ※ 이 명령은 진입을 막는 것이 아니라, 무엇이 막을지 눈으로 확인하는 점검입니다.")
    return 0


def cmd_check(s: Settings) -> int:
    print_settings(s)
    if not s.has_credentials:
        head("토스 API 점검")
        print("   .env 에 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 이 없습니다.")
        print("   키 발급: PC 웹 https://wts.tossinvest.com → 설정 → Open API")
        print("   (모바일 앱에는 없습니다. 허용 IP 등록도 같은 화면입니다.)")
        print("   지금은 모의(dry-run)로 백테스트·사다리 계산만 할 수 있습니다.")
        return 0

    try:
        from .toss_client import TossAPIError, TossClient
    except ImportError:  # pragma: no cover
        from toss_client import TossAPIError, TossClient

    client = TossClient(
        s.client_id, s.client_secret, s.account_seq, s.base_url,
        live_orders=s.live_orders, min_interval=s.min_request_interval,
        token_cache=s.state_path("toss_token.json"),
    )
    head("토스 API 점검")
    try:
        client.token()
        print("   [1] 토큰 발급        ✓")
    except (TossAPIError, Exception) as e:  # noqa: BLE001
        print(f"   [1] 토큰 발급        ✗ {getattr(e, 'friendly', lambda: str(e))()}")
        return 1
    try:
        accts = client.accounts()
        print(f"   [2] 계좌 조회        ✓ {len(accts)}개")
        for a in accts:
            seq = a.get("accountSeq")
            no = str(a.get("accountNo", ""))
            print(f"        accountSeq={seq} 유형={a.get('accountType', '')} 번호={mask(no, 3)}")
        if accts and not s.account_seq:
            print(f"        → .env 의 TOSS_ACCOUNT_SEQ 에 {accts[0].get('accountSeq')} 를 넣으세요.")
    except Exception as e:  # noqa: BLE001
        print(f"   [2] 계좌 조회        ✗ {getattr(e, 'friendly', lambda: str(e))()}")
        return 1
    try:
        q = client.quote(s.symbol)
        print(f"   [3] 시세 조회        ✓ {s.symbol_name}({s.symbol}) {fmt_won(q['price'])}")
    except Exception as e:  # noqa: BLE001
        print(f"   [3] 시세 조회        ✗ {getattr(e, 'friendly', lambda: str(e))()}")
        return 1
    try:
        ctx = client.day_context(s.symbol)
        print(f"   [4] 일봉 문맥        ✓ 전일 종가 {fmt_won(ctx['prev_close'])} · 전일 변동폭 {fmt_won(ctx['prev_range'])}")
    except Exception as e:  # noqa: BLE001
        print(f"   [4] 일봉 문맥        ✗ {getattr(e, 'friendly', lambda: str(e))()}")
    try:
        cash = client.buying_power("KRW")
        print(f"   [5] 매수 가능 금액   ✓ {fmt_won(cash)}")
    except Exception as e:  # noqa: BLE001
        print(f"   [5] 매수 가능 금액   ✗ {getattr(e, 'friendly', lambda: str(e))()}")
    line()
    print(f"   실행 모드: {s.mode_label}  (실주문은 DRY_RUN=false + TOSS_LIVE_ORDERS=true 둘 다 필요)")
    print("   다음: python bot.py --plan   또는   python bot.py --run")
    return 0


def cmd_plan(s: Settings, base_override: Optional[int] = None) -> int:
    rule = get_rule(s.strategy)
    base = base_override or s.base_price
    if not base:
        if s.has_credentials:
            try:
                from .toss_client import TossClient
            except ImportError:  # pragma: no cover
                from toss_client import TossClient

            client = TossClient(s.client_id, s.client_secret, s.account_seq, s.base_url,
                                live_orders=False, min_interval=s.min_request_interval)
            base = client.price(s.symbol)
        else:
            base = 26_000
            print("   (키가 없어 기준가를 예시 26,000원으로 계산합니다. --base 로 바꿀 수 있습니다.)")
    plan = build_plan(base, rule, s.per_buy_krw, daily_limit_krw=s.daily_limit_krw)
    print_plan(plan, rule, s)
    print()
    print("   ※ 실제 주문은 RiskManager 를 통과해야 나갑니다: "
          f"1회 {fmt_won(s.per_order_krw)} · 하루 {fmt_won(s.daily_limit_krw)} · "
          f"손실 -{s.daily_loss_limit_pct:.1f}% 에서 정지")
    return 0


def cmd_backtest(s: Settings, days: int = 20, base_override: Optional[int] = None) -> int:
    base = base_override or s.base_price or 26_000
    rule = get_rule(s.strategy)
    multi = multi_path(
        rule.key, base_price=base, per_buy_krw=s.per_buy_krw, days=days, paths=20,
        trend_filter=s.trend_filter_enabled,
        volume_filter=s.volume_filter_enabled,
        factor_filter=s.qlib_factor_enabled,
        volume_surge_ratio=s.volume_surge_ratio,
        factor_min_score=s.qlib_min_score,
    )
    res = multi["typical"]
    head(f"섀도 계좌 {days}일 — {rule.emoji} {rule.label}")
    print(f"   자본 {fmt_won(res['capital'])} · 대표 경로 누적 손익 {res['equity']:+,}원 "
          f"({res['return_pct']:+.2f}%)")
    print(f"   가상 {multi['paths']}개 경로: 수익 {multi['profitable']}개 · 중앙 {multi['median']:+.2f}% "
          f"(25%~75% {multi['p25']:+.1f}~{multi['p75']:+.1f}%)")
    print(f"   비용 전 {res['gross_return_pct']:+.2f}% → 비용 {fmt_won(res['cost_total'])} 차감 후 {res['return_pct']:+.2f}%")
    print(f"   승률 {res['win_rate']:.1f}% ({res['wins']}승 {res['losses']}패 / {res['trades']}건) · "
          f"손익비 {res['payoff']:.2f} · MDD {res['mdd_pct']:.2f}%")
    print(f"   킬스위치 작동 {res['kills']}회 · 최고의 날 {res['best_day']:+,}원 · 최악의 날 {res['worst_day']:+,}원")
    # 필터를 끈 경우와 나란히 — 필터가 무엇을 바꾸는지 보여 준다
    off = simulate(
        rule.key, base, s.per_buy_krw, days=days,
        trend_filter=False, volume_filter=False, factor_filter=False,
    )
    f_meta = res.get("filters") or {}
    if f_meta.get("trend") or f_meta.get("volume") or f_meta.get("factor"):
        on_off = []
        if f_meta.get("trend"):
            on_off.append("추세")
        if f_meta.get("volume"):
            on_off.append(f"거래량×{f_meta.get('volume_surge_ratio')}")
        if f_meta.get("factor"):
            on_off.append(f"팩터{f_meta.get('factor_min_score')}점")
        print(f"   [진입 필터 {', '.join(on_off)}] 거래 {off['trades']}건 → {res['trades']}건 · "
              f"수익 {off['return_pct']:+.2f}% → {res['return_pct']:+.2f}% · "
              f"진입 막힌 날 {res['filter_days']}일")
        if res["trades"] == 0 and off["trades"] > 0:
            print("   → 이 경로에서는 필터가 모든 진입을 막았습니다(필터가 엄격할수록 정상입니다).")
    line()
    print(f"   {'일':<4}{'손익':>12}{'건수':>6}  비고")
    for d in res["daily"][-10:]:
        note = "킬스위치 정지" if d["halted"] else ""
        print(f"   {d['day']:<4}{d['pnl']:>+12,}{d['trades']:>6}  {note}")
    line()
    print("   최근 매매 일지")
    for t in res["journal"][-8:]:
        print(f"   {t['date_label']:<5}{t['reason_label']:<8} 평단 {fmt_won(t['entry_avg'])} → "
              f"{fmt_won(t['exit_price'])} · {t['qty']}주 · {t['pnl']:+,}원 ({t['pnl_pct']:+.2f}%)")
    if len(s.strategy) and True:
        line()
        print("   세 전략 같은 조건 비교 (20일)")
        for c in compare(base, s.per_buy_krw, 20,
                         trend_filter=s.trend_filter_enabled,
                         volume_filter=s.volume_filter_enabled,
                         factor_filter=s.qlib_factor_enabled):
            print(f"   · {c['label']:<18} 수익률 {c['return_pct']:+6.2f}%  승률 {c['win_rate']:5.1f}%  "
                  f"MDD {c['mdd_pct']:5.2f}%  거래 {c['trades']}건")
    print()
    print("   ※ 가상 경로 시뮬레이션입니다. 실제 시세·수익 예측이 아니고, 수수료·세금·슬리피지는 가정치입니다.")
    out = s.state_path(f"shadow_{rule.key}_{days}.json")
    try:
        out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"   결과 저장: {out}")
    except OSError:
        pass
    return 0


def cmd_signal(s: Settings, base_override: Optional[int] = None) -> int:
    """지금 이 종목이 필터를 통과하는 자리인가 — 진입 전에 눈으로 확인하는 명령."""
    try:
        from .filters import MarketFilter, evaluate_entry_window, filter_settings
    except ImportError:  # pragma: no cover
        from filters import MarketFilter, evaluate_entry_window, filter_settings

    head(f"지금 들어가도 되는 자리인가 — {s.symbol_name}({s.symbol})")
    fs = filter_settings(s)
    win = evaluate_entry_window(now_kst(), enabled=s.buy_window_enabled,
                                start=s.buy_window_start, end=s.buy_window_end)
    print(f"   집중 매수 시간대: {'켜짐' if s.buy_window_enabled else '꺼짐'} "
          f"({s.buy_window_start}~{s.buy_window_end}, 신규 매수만) — {win.label()}")
    if win.blocked:
        print(f"     {win.reason}")
    print(f"   상승 추세 필터 : {'켜짐' if fs['trend_enabled'] else '꺼짐'} "
          f"({trend_mode_label(fs.get('trend_mode'), fs['ma_short'], fs['ma_mid'], fs['ma_long'])})")
    print(f"   거래량 급증 필터: {'켜짐' if fs['volume_enabled'] else '꺼짐'} "
          f"({fs['lookback']}일 평균 × {fs['volume_surge_ratio']:.1f})")
    print(f"   qlib 팩터 점수 : {'켜짐' if fs['factor_enabled'] else '꺼짐'} "
          f"({fs['factor_min_score']:.0f}점 이상)")
    if not fs["trend_enabled"] and not fs["volume_enabled"] and not fs["factor_enabled"]:
        print("   → 세 필터가 모두 꺼져 있어 언제나 통과합니다.")
        return 0
    if not s.has_credentials:
        print("   .env 에 키가 없어 실제 일봉을 받을 수 없습니다. --demo 로는 판단할 수 없습니다.")
        return 1

    try:
        from .toss_client import TossClient
    except ImportError:  # pragma: no cover
        from toss_client import TossClient

    client = TossClient(s.client_id, s.client_secret, s.account_seq, s.base_url,
                        live_orders=False, min_interval=s.min_request_interval)
    price = base_override or client.price(s.symbol)
    mf = MarketFilter(lambda count=0: client.candles(s.symbol, "1d", max(2, int(count or 160))), **fs)
    d = mf.evaluate(price, force=True)
    line()
    print(f"   현재가 {fmt_won(price)}")
    print(f"   판정   : {d.label()}  ({d.code})")
    if d.trend_enabled:
        print(f"   · 추세  : {'통과' if d.trend_ok else '막힘'} — {d.trend_reason}")
        print(f"            {d.ma_short}일선 {fmt_won(d.ma_short or 0)} · {d.ma_mid}일선 {fmt_won(d.ma_mid or 0)}"
              + (f" · {d.ma_long}일선 {fmt_won(d.ma_long or 0)}" if d.ma_long else ""))
    if d.volume_enabled:
        print(f"   · 거래량: {'통과' if d.volume_ok else '막힘'} — {d.volume_reason}")
    if d.factor_enabled:
        print(f"   · 팩터  : {'통과' if d.factor_ok else '막힘'} — {d.factor_reason}")
    # 시초가 갭상승(+5% 이상) 추격 방지
    gap_ok = True
    try:
        ctx = client.day_context(s.symbol)
        gap = evaluate_open_gap(price, ctx.get("prev_close"), ctx.get("today_open"),
                                enabled=s.open_gap_enabled, max_gap_pct=s.max_open_gap_pct)
        gap_ok = bool(gap.ok)
        print(f"   · 갭상승: {'통과' if gap.ok else 'SKIP'} — {gap.reason}")
    except Exception as e:  # noqa: BLE001 - 점검 명령이 예외로 끝나지 않게
        print(f"   · 갭상승: 확인 실패({e}) — 판단 보류")
    # 안전장치 — 공시·거래정지·공매도·경제캘린더
    blocked = False
    try:
        guards = build_guards(s, demo=not s.has_credentials)
        gd = guards.check_entry(s.symbol, s.symbol_name)
        blocked = bool(gd.blocked)
        print(f"   · 안전장치: {'차단' if blocked else '통과'} — {gd.reason}")
        if 0 < gd.size_factor < 1.0:
            print(f"     오늘은 1회 매수 비중을 {gd.size_factor * 100:.0f}%로 줄입니다(경제캘린더).")
    except Exception as e:  # noqa: BLE001 - 점검 명령이 예외로 끝나지 않게
        print(f"   · 안전장치: 확인 실패({e}) — 판단 보류")
    line()
    print("   ※ 필터는 '신규 진입'만 막습니다. 보유 중이면 익절·손절·청산은 그대로 동작합니다.")
    return 0 if (d.ok and gap_ok and not blocked) else 2


def cmd_once(s: Settings, demo: bool = False) -> int:
    engine = build_engine(s, demo=demo)
    snap = engine.cycle(force=demo)
    head(f"한 사이클 — {snap.get('mode')} / {snap.get('strategy_label')}")
    if snap.get("skipped"):
        print(f"   건너뜀: {snap['skipped']}")
    print(f"   {snap.get('symbol_name')}({snap.get('symbol')}) {fmt_won(snap.get('price', 0))} · "
          f"평가 {fmt_won(snap.get('equity', 0))} · 보유 {snap.get('qty', 0)}주")
    print(f"   오늘 손익 {snap.get('day_pnl_pct', 0):+.2f}% · 킬스위치 "
          f"{'작동' if snap.get('risk', {}).get('halted') else '정상'}")
    scan = snap.get("scanner") or {}
    if scan.get("enabled"):
        if scan.get("skipped"):
            print(f"   다종목 스캔: {scan['skipped']}")
        elif scan.get("winner"):
            w = scan["winner"]
            score = f"{w['factor_score']:.0f}점" if w.get("factor_score") is not None else "—"
            if w.get("bonus") or w.get("volume_bonus"):
                bits = []
                if w.get("bonus"):
                    bits.append(f"수급 +{float(w['bonus']):.1f}")
                if w.get("volume_bonus"):
                    bits.append(f"거래량 3배↑ 양봉 +{float(w['volume_bonus']):.0f}")
                score += f" + 가산 {' · '.join(bits)} = {float(w.get('total_score') or 0):.1f}점"
            print(f"   다종목 스캔: 1등 {w['name']}({w['symbol']}) 팩터 {score} · "
                  f"통과 {scan.get('passed', 0)}/{scan.get('count', 0)}종목")
            for c in (scan.get("top") or [])[:3]:
                s2 = f"{c['factor_score']:.0f}점" if c.get("factor_score") is not None else "—"
                if c.get("bonus") or c.get("volume_bonus"):
                    s2 += f"+{float(c.get('total_bonus') or 0):.0f}"
                tag = (" · 거래량 3배↑ 양봉" if c.get("volume_bonus") else "")
                print(f"      · {'★' if c['symbol'] == w['symbol'] else ' '} {c['name']}({c['symbol']}) "
                      f"{fmt_won(c['price'])} 팩터 {s2}{tag} {'통과' if c['ok'] else '제외'}")
        elif scan.get("error"):
            print(f"   다종목 스캔: 실패({scan['error']}) — 기존 종목으로 계속")
        else:
            print("   다종목 스캔: 필터를 통과한 종목이 없습니다(진입 안 함)")
    flt = snap.get("filters") or {}
    if flt:
        print(f"   진입 필터: {flt.get('label', '—')} — {flt.get('reason', '')}")
    win = snap.get("entry_window") or {}
    if win:
        print(f"   집중 매수 시간대: {'켜짐' if win.get('enabled') else '꺼짐'} "
              f"{win.get('start')}~{win.get('end')} · 지금 {win.get('now')} — {win.get('reason')}"
              + (" (데모는 건너뜀)" if demo else ""))
    gd = snap.get("guards") or {}
    if gd.get("enabled"):
        econ = gd.get("econ") or {}
        sup = gd.get("supply") or {}
        dis = gd.get("disclosure") or {}
        sh = gd.get("shorts") or {}
        print(f"   안전장치: 수급 {'켜짐' if sup.get('enabled') else '꺼짐'} · "
              f"공시 {(dis.get('mode') or 'manual')} · "
              f"공매도 자료 {sh.get('data', 0)}종목 · 1회 비중 {gd.get('size_factor', 1) * 100:.0f}%")
        if econ.get("enabled"):
            print(f"   경제캘린더: {econ.get('today')} — {econ.get('reason')}")
        if gd.get("blocks"):
            print(f"   안전장치가 막은 사이클: {gd['blocks']}회")
    for a in snap.get("actions", []) or []:
        print(f"   · {a}")
    for e in snap.get("events", []) or []:
        print(f"   ! {e}")
    print(f"   상태 저장: {s.state_dir}/status.json")
    return 0


def cmd_status(s: Settings) -> int:
    path = Path(s.state_dir) / "status.json"
    if not path.exists():
        print("아직 상태 파일이 없습니다. 먼저 python bot.py --once 를 실행하세요.")
        return 0
    snap = json.loads(path.read_text(encoding="utf-8"))
    head(f"마지막 상태 — {snap.get('updated_at')}")
    for k in ("mode", "strategy_label", "symbol_name", "price", "equity", "qty", "avg_price",
              "unrealized", "day_pnl_pct"):
        if k in snap:
            print(f"   {k:<14}: {snap[k]}")
    risk = snap.get("risk", {})
    print(f"   킬스위치       : {'작동' if risk.get('halted') else '정상'}")
    print(f"   오늘 투입      : {risk.get('invested_today', 0):,}원 / 한도 {risk.get('limits', {}).get('daily_limit_krw', 0):,}원")
    for e in (risk.get("events") or [])[-6:]:
        print(f"   · {e['at']} {e['message']}")
    return 0


def cmd_reset(s: Settings) -> int:
    removed = []
    for name in ("risk.json", "status.json"):
        p = Path(s.state_dir) / name
        if p.exists():
            p.unlink()
            removed.append(name)
    print(f"초기화 완료: {', '.join(removed) if removed else '지울 파일 없음'}")
    return 0


# ── 텔레그램 알림 도우미 ──────────────────────────────
def notify_start(notifier, s: Settings, engine) -> bool:
    """봇 시작 알림 1통 — 실행 모드(모의/실전) · 감시 종목 수 · 1회 주문금액."""
    if notifier is None:
        return False
    scanner = getattr(engine, "scanner", None)
    watch_n = len(getattr(scanner, "watchlist", []) or []) if scanner is not None else 0
    rule = getattr(engine, "rule", None)
    try:
        return bool(notifier.notify_start(
            mode_label=str(getattr(s, "mode_label", "모의") or "모의"),
            dry_run=bool(getattr(s, "dry_run", True)),
            live_orders_flag=bool(getattr(s, "live_orders_flag", False)),
            watch_count=watch_n,
            scanner=scanner is not None,
            per_order_krw=int(getattr(s, "per_order_krw", 0) or 0),
            daily_limit_krw=int(getattr(s, "daily_limit_krw", 0) or 0),
            strategy_label=str(getattr(rule, "label", "") or ""),
            symbol_label=f"{s.symbol_name}({s.symbol})",
        ))
    except Exception as e:  # noqa: BLE001 — 알림 오류로 봇 시작을 막지 않는다
        log.warning("시작 알림 실패(무시): %s", e)
        return False


def market_closed_for_day(now: Optional[datetime] = None) -> bool:
    """그날 장이 끝났는가 — 평일 15:30 이후(휴장일 판별은 하지 않는다)."""
    now = now or now_kst()
    if now.weekday() >= 5:
        return False
    return now.hour * 60 + now.minute >= 15 * 60 + 30


def summarize_day(state_dir, day: str) -> dict:
    """journal.jsonl 에서 그날의 매수·매도 건수와 실현손익 합계를 읽는다."""
    path = Path(state_dir) / "journal.jsonl"
    out = {"buys": 0, "sells": 0, "trades": 0, "pnl": 0}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if not str(row.get("at", "")).startswith(day):
            continue
        side = str(row.get("side", "")).upper()
        if side == "BUY":
            out["buys"] += 1
        elif side == "SELL":
            out["sells"] += 1
            try:
                out["pnl"] += int(row.get("pnl") or 0)
            except (TypeError, ValueError):
                pass
    out["trades"] = out["buys"] + out["sells"]
    return out


def maybe_send_close_summary(notifier, s: Settings, engine, state: dict,
                             now: Optional[datetime] = None) -> bool:
    """장 마감 뒤 하루 한 번 오늘 거래 요약(매매 건수 · 누적 손익)을 보낸다."""
    if notifier is None or not getattr(notifier, "active", False):
        return False
    now = now or now_kst()
    if not market_closed_for_day(now):
        return False
    day = now.strftime("%Y-%m-%d")
    if state.get("close_day") == day:
        return False
    state_dir = getattr(engine, "state_dir", Path(getattr(s, "state_dir", "state")))
    summ = summarize_day(state_dir, day)
    risk = getattr(engine, "risk", None)
    pos = getattr(risk, "position", None)
    open_qty = int(getattr(pos, "qty", 0) or 0)
    try:
        sent = bool(notifier.notify_close_summary(
            day, buy_count=summ["buys"], sell_count=summ["sells"],
            realized_pnl=summ["pnl"], open_qty=open_qty,
        ))
    except Exception as e:  # noqa: BLE001 - 알림 오류로 봇을 세우지 않는다
        log.warning("장 마감 요약 알림 실패(무시): %s", e)
        sent = False
    state["close_day"] = day
    return sent


def cmd_run(s: Settings, demo: bool = False, loops: int = 0) -> int:
    engine = build_engine(s, demo=demo)
    notifier = getattr(engine, "notifier", None)
    print_settings(s)
    head(f"자동매매 시작 — {s.mode_label}{' (데모)' if demo else ''}")
    if engine.scanner is not None:
        print(f"   다종목 스캐너: 켜짐 · 관심종목 {len(engine.scanner.watchlist)}개 · "
              f"{s.scan_interval_seconds:.0f}초마다 다시 스캔 · 보유 중에는 스캔 안 함")
        print(f"   → 지금 종목을 보지 않고, 필터를 통과한 종목 중 팩터+가산 1등으로 진입합니다")
        if s.volume_bonus_enabled and s.volume_bonus_points > 0:
            print(f"   → 거래량 {s.volume_bonus_ratio:.1f}배 이상 + 양봉이면 순위 점수에 "
                  f"+{s.volume_bonus_points:.0f}점(거래량 3배↑ 양봉 가산점)")
    else:
        print(f"   {s.symbol_name}({s.symbol}) · {engine.rule.emoji} {engine.rule.label}")
    if getattr(engine, "premarket", None) is not None:
        p = engine.premarket
        print(f"   장전 후보 미리 뽑기: 켜짐 · {p.start}~{p.end} 전일 종가 기준 상위 {p.top_n}개 "
              f"(장전 주문 없음 · {p.interval_seconds:.0f}초마다 갱신)")
    if s.open_gap_enabled and s.max_open_gap_pct > 0:
        print(f"   시초가 갭상승 추격 방지: 켜짐 · +{s.max_open_gap_pct:.1f}% 이상 갭상승이면 SKIP(gap_fail)")
    else:
        print("   시초가 갭상승 추격 방지: 꺼짐 · 갭상승 종목도 추격 매수")
    print(f"   1회 {fmt_won(s.per_order_krw)} · 하루 {fmt_won(s.daily_limit_krw)} · "
          f"손실 -{s.daily_loss_limit_pct:.1f}% 정지 · 폴링 {s.poll_seconds:.0f}초")
    if engine.guards is not None:
        print(f"   안전장치: ①수급(+{s.supply_bonus_points:.0f}점) · ②공시({(engine.guards.disclosure.mode if engine.guards.disclosure else 'off')}) · "
              f"③경제캘린더({engine.guards.econ_action})")
        econ = engine.guards.econ()
        if econ.caution:
            print(f"   ⚠ {econ.reason}")
    if notifier is not None:
        print("   텔레그램 알림: " + ("켜짐 — 시작·매수·매도·장 마감 요약을 보냅니다"
                                    if getattr(notifier, "active", False) else
                                    "꺼짐 (토큰·Chat ID 없음 또는 TELEGRAM_ENABLED=false)"))
    print("   중지: Ctrl+C")
    line()
    notify_start(notifier, s, engine)
    close_state: dict = {}
    i = 0
    try:
        while True:
            i += 1
            snap = engine.cycle(force=demo)
            ts = now_kst().strftime("%H:%M:%S")
            sym = f"{snap.get('symbol_name') or ''}({snap.get('symbol') or ''}) " if engine.scanner is not None else ""
            if snap.get("skipped"):
                print(f"[{ts}] {snap['skipped']} — {fmt_won(snap.get('price', 0))}")
            else:
                acts = snap.get("actions") or []
                tail = ", ".join(f"{a.get('action')} {a.get('reason', a.get('level', ''))}".strip() for a in acts) or "대기"
                print(f"[{ts}] {sym}{fmt_won(snap.get('price', 0))} · 평가 {fmt_won(snap.get('equity', 0))} · "
                      f"{snap.get('qty', 0)}주 · 오늘 {snap.get('day_pnl_pct', 0):+.2f}% · {tail}")
                scan = snap.get("scanner") or {}
                if scan.get("enabled") and not scan.get("skipped") and scan.get("winner"):
                    w = scan["winner"]
                    if w.get("symbol") == snap.get("symbol"):
                        extra = (f" · {w.get('volume_bonus_label')}" if w.get("volume_bonus") else "")
                        print(f"        ↳ 스캔 1등 {w['name']}({w['symbol']}) · 통과 {scan.get('passed')}/{scan.get('count')}종목{extra}")
            maybe_send_close_summary(notifier, s, engine, close_state)
            if loops and i >= loops:
                break
            time.sleep(s.poll_seconds)
    except KeyboardInterrupt:
        print("\n중지했습니다. 보유 중이면 봇을 다시 켜야 관리됩니다.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Dog 자동매매 v2 — 토스증권 국내주식 단타")
    p.add_argument("--check", action="store_true", help="설정·API 점검")
    p.add_argument("--plan", action="store_true", help="오늘의 매수 사다리 출력")
    p.add_argument("--backtest", action="store_true", help="섀도 계좌 시뮬레이션")
    p.add_argument("--days", type=int, default=20, help="백테스트 일수 (20 또는 60)")
    p.add_argument("--run", action="store_true", help="자동매매 루프")
    p.add_argument("--once", action="store_true", help="한 사이클만")
    p.add_argument("--signal", action="store_true", help="지금 필터를 통과하는 자리인지 확인")
    p.add_argument("--scan", action="store_true", help="다종목 스캐너 — 관심종목 순위표와 1등 종목")
    p.add_argument("--premarket", action="store_true", help="장전 후보 미리 뽑기 — 전일 종가 기준 상위 후보(주문 없음)")
    p.add_argument("--guards", action="store_true", help="안전장치 점검 — 수급·DART 공시·경제캘린더")
    p.add_argument("--status", action="store_true", help="마지막 상태")
    p.add_argument("--reset", action="store_true", help="오늘 상태 초기화")
    p.add_argument("--demo", action="store_true", help="오프라인 가상 시세")
    p.add_argument("--base", type=int, default=None, help="기준가 직접 지정")
    p.add_argument("--loops", type=int, default=0, help="--run 반복 횟수(0=무한)")
    p.add_argument("--env", type=str, default=None, help=".env 경로")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    s = Settings.load(Path(args.env) if args.env else None)

    if args.check:
        return cmd_check(s)
    if args.plan:
        return cmd_plan(s, args.base)
    if args.backtest:
        return cmd_backtest(s, args.days, args.base)
    if args.scan:
        return cmd_scan(s, demo=args.demo)
    if args.premarket:
        return cmd_premarket(s, demo=args.demo)
    if args.guards:
        return cmd_guards(s, demo=args.demo)
    if args.status:
        return cmd_status(s)
    if args.reset:
        return cmd_reset(s)
    if args.once:
        return cmd_once(s, demo=args.demo)
    if args.signal:
        return cmd_signal(s, args.base)
    if args.run:
        return cmd_run(s, demo=args.demo, loops=args.loops)

    # 인자 없이 실행하면 안내 + 한 사이클
    print_settings(s)
    head("Dog 자동매매 v2")
    print("   --check     설정·토스 API 점검")
    print("   --plan      오늘의 매수 사다리")
    print("   --scan      다종목 스캐너 — 관심종목 순위표(1등 종목)")
    print("   --premarket 장전 후보 미리 뽑기 — 전일 종가 기준 상위 후보(주문 없음)")
    print("   --guards    안전장치 점검 — 수급·공시·경제캘린더")
    print("   --signal    지금 필터를 통과하는지(추세·거래량·팩터)")
    print("   --backtest  섀도 계좌 20/60일")
    print("   --run       자동매매 시작 (기본 모의)")
    print("   --demo      오프라인 가상 시세로 한 사이클")
    return 0


if __name__ == "__main__":
    sys.exit(main())
