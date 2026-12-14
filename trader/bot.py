"""Dog 자동매매 v2 — 토스증권 국내주식 단타 자동매매 (명령줄).

사용법
  python bot.py --check            # 설정·토큰·계좌·시세 점검 (주문 없음)
  python bot.py --plan             # 오늘의 매수 사다리만 계산해서 보여 줌
  python bot.py --backtest         # 섀도 계좌 20일 (--days 60 으로 60일)
  python bot.py --run              # 실시간 루프 (기본은 모의 실행)
  python bot.py --once             # 한 사이클만
  python bot.py --status           # 마지막 상태 출력
  python bot.py --reset            # 오늘 상태 초기화
  python bot.py --demo             # 오프라인 가상 시세로 화면 확인
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import List, Optional

try:  # 패키지 실행과 단독 실행(python bot.py)을 모두 지원
    from .config import Settings, mask
    from .engine import Engine, build_engine, is_market_open
    from .risk import now_kst
    from .shadow import compare, simulate
    from .strategies import PRESETS, ORDER, build_plan, get_rule
except ImportError:  # pragma: no cover - 단독 실행 경로
    from config import Settings, mask
    from engine import Engine, build_engine, is_market_open
    from risk import now_kst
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


def print_settings(s: Settings) -> None:
    head("설정 (.env)")
    for k, v in s.summary():
        print(f"   {k:<20}: {v}")
    if s.warnings:
        print()
        for w in s.warnings:
            print(f"   ⚠ {w}")


def print_plan(plan, rule, s: Optional[Settings] = None) -> None:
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


# ── 명령들 ────────────────────────────────────────────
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
    multi = multi_path(rule.key, base_price=base, per_buy_krw=s.per_buy_krw, days=days, paths=20)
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
        for c in compare(base, s.per_buy_krw, 20):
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


def cmd_run(s: Settings, demo: bool = False, loops: int = 0) -> int:
    engine = build_engine(s, demo=demo)
    print_settings(s)
    head(f"자동매매 시작 — {s.mode_label}{' (데모)' if demo else ''}")
    print(f"   {s.symbol_name}({s.symbol}) · {engine.rule.emoji} {engine.rule.label}")
    print(f"   1회 {fmt_won(s.per_order_krw)} · 하루 {fmt_won(s.daily_limit_krw)} · "
          f"손실 -{s.daily_loss_limit_pct:.1f}% 정지 · 폴링 {s.poll_seconds:.0f}초")
    print("   중지: Ctrl+C")
    line()
    i = 0
    try:
        while True:
            i += 1
            snap = engine.cycle(force=demo)
            ts = now_kst().strftime("%H:%M:%S")
            if snap.get("skipped"):
                print(f"[{ts}] {snap['skipped']} — {fmt_won(snap.get('price', 0))}")
            else:
                acts = snap.get("actions") or []
                tail = ", ".join(f"{a.get('action')} {a.get('reason', a.get('level', ''))}".strip() for a in acts) or "대기"
                print(f"[{ts}] {fmt_won(snap.get('price', 0))} · 평가 {fmt_won(snap.get('equity', 0))} · "
                      f"{snap.get('qty', 0)}주 · 오늘 {snap.get('day_pnl_pct', 0):+.2f}% · {tail}")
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
    if args.status:
        return cmd_status(s)
    if args.reset:
        return cmd_reset(s)
    if args.once:
        return cmd_once(s, demo=args.demo)
    if args.run:
        return cmd_run(s, demo=args.demo, loops=args.loops)

    # 인자 없이 실행하면 안내 + 한 사이클
    print_settings(s)
    head("Dog 자동매매 v2")
    print("   --check     설정·토스 API 점검")
    print("   --plan      오늘의 매수 사다리")
    print("   --backtest  섀도 계좌 20/60일")
    print("   --run       자동매매 시작 (기본 모의)")
    print("   --demo      오프라인 가상 시세로 한 사이클")
    return 0


if __name__ == "__main__":
    sys.exit(main())
