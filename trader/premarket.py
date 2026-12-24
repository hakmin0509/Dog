"""장전 후보 미리 뽑기 (Pre-market Briefing) — 08:30~09:00 KST.

틱톡 단타 고수 장전 전략: 장이 열리기 전 08:30~09:00 에 관심종목 52개의 **전일 종가** 기준
추세·거래량·팩터 점수를 미리 훑어 '오늘의 장전 관심 후보 상위 5~10개'를 준비한다.

지키는 선
- 장전에는 **절대 주문하지 않는다** — 후보만 준비한다. 신규 매수 창은 09:05~11:30 그대로다.
- 전일 종가 기준이다 — 장전에 오늘 봉(거래량 0)이 섞여 오면 떼어 내고 전일 봉까지로 판단한다.
- 결과는 `state/premarket.json` · `status.json` 의 `premarket` 절 · `server.py /api/premarket`
  · `index.html` 대시보드에 남는다.
- 텔레그램이 설정돼 있으면 요약 한 통을 보낸다(미설정이면 조용히 넘어간다).
- 조회 실패한 종목은 후보에서 빼되 error 로 남긴다 — 한 종목 오류로 브리핑 전체를 세우지 않는다.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

try:  # 패키지 실행과 단독 실행(python bot.py)을 모두 지원
    from .filters import (
        evaluate,
        evaluate_volume_bonus,
        factor_score,
        format_hhmm,
        now_kst,
        parse_hhmm,
        split_candles,
    )
except ImportError:  # pragma: no cover - 단독 실행 경로
    from filters import (
        evaluate,
        evaluate_volume_bonus,
        factor_score,
        format_hhmm,
        now_kst,
        parse_hhmm,
        split_candles,
    )

log = logging.getLogger("dog.premarket")

DEFAULT_PREMARKET_START = "08:30"
DEFAULT_PREMARKET_END = "09:00"
DEFAULT_PREMARKET_TOP = 10
DEFAULT_PREMARKET_INTERVAL = 300.0

PREMARKET_NOTE = (
    "장전 후보 — 08:30~09:00 에는 주문하지 않습니다. "
    "신규 매수는 09:05~11:30 집중 매수 시간대에만 냅니다."
)


# ── 시간 창 ───────────────────────────────────────────
def in_premarket_window(
    now: Optional[datetime] = None,
    start: str = DEFAULT_PREMARKET_START,
    end: str = DEFAULT_PREMARKET_END,
) -> bool:
    """평일 08:30~09:00 KST 인가 — 분 단위, 끝 시각(09:00)은 포함하지 않는다(장 시작)."""
    now = now or now_kst()
    if now.weekday() >= 5:
        return False
    s_min = parse_hhmm(start, 8 * 60 + 30)
    e_min = parse_hhmm(end, 9 * 60)
    hm = now.hour * 60 + now.minute
    return s_min <= hm < e_min


def premarket_window(
    now: Optional[datetime] = None,
    start: str = DEFAULT_PREMARKET_START,
    end: str = DEFAULT_PREMARKET_END,
) -> Dict[str, Any]:
    """상태·화면용 창 정보 — 지금 장전 시간인지까지."""
    now = now or now_kst()
    s_min = parse_hhmm(start, 8 * 60 + 30)
    e_min = parse_hhmm(end, 9 * 60)
    return {
        "start": format_hhmm(s_min),
        "end": format_hhmm(e_min),
        "now": f"{now.hour:02d}:{now.minute:02d}",
        "active": in_premarket_window(now, start, end),
        "weekday": now.weekday() < 5,
    }


# ── 전일 종가 기준 판단 ─────────────────────────────────
def completed_candles(candles: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """장전에 섞여 오는 '오늘 봉'(거래량 0)을 떼고 전일 봉까지 돌려준다."""
    rows = [r for r in (candles or []) if isinstance(r, dict)]
    if len(rows) >= 2:
        try:
            vol = float(rows[-1].get("volume") or 0.0)
        except (TypeError, ValueError):
            vol = 0.0
        if vol <= 0:
            return rows[:-1]
    return rows


def evaluate_premarket(
    candles: Optional[Sequence[Dict[str, Any]]],
    *,
    code: str = "",
    name: str = "",
    trend_enabled: bool = True,
    volume_enabled: bool = True,
    factor_enabled: bool = True,
    volume_surge_ratio: float = 1.1,
    factor_min_score: float = 50.0,
    lookback: int = 20,
    ma_short: int = 20,
    ma_mid: int = 60,
    ma_long: int = 150,
    trend_mode: str = "above_short_mid",
    volume_bonus_points: float = 0.0,
    volume_bonus_ratio: float = 3.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """전일 종가 기준으로 한 종목을 미리 판단한다(순수 함수 — 네트워크 없음).

    `filters.evaluate(candles, 전일 종가)` 를 그대로 부른다 — 마지막 봉(전일)의 종가를
    '현재가' 자리에 놓으면 추세(20·60일선)·거래량 배수·팩터 점수가 전일 종가 기준이 된다.
    """
    rows = completed_candles(candles)
    closes, _vols = split_candles(rows)
    out: Dict[str, Any] = {
        "code": code, "name": name,
        "ok": False, "prev_close": None, "prev_change_pct": None,
        "trend_ok": True, "volume_ok": True, "factor_ok": True,
        "volume_ratio": None, "factor_score": None,
        "volume_bonus": 0.0, "total_score": 0.0,
        "reason": "", "error": "",
    }
    if not closes:
        out.update(ok=True, reason="일봉 없음 — 판단 보류")
        return out

    prev_close = float(closes[-1])
    prev_prev = float(closes[-2]) if len(closes) >= 2 and closes[-2] > 0 else None
    prev_chg = round((prev_close / prev_prev - 1.0) * 100.0, 2) if prev_prev else None

    d = evaluate(
        rows,
        prev_close,
        trend_enabled=trend_enabled,
        volume_enabled=volume_enabled,
        factor_enabled=factor_enabled,
        volume_surge_ratio=volume_surge_ratio,
        factor_min_score=factor_min_score,
        lookback=lookback,
        ma_short=ma_short,
        ma_mid=ma_mid,
        ma_long=ma_long,
        trend_mode=trend_mode,
        now=now,
    )
    score = d.factor_score
    if score is None:
        try:
            score = factor_score(rows, prev_close, lookback, 0.0).get("score")
        except Exception:  # noqa: BLE001 - 점수 없이도 브리핑은 계속
            score = None

    vbonus = 0.0
    if volume_bonus_points and volume_bonus_points > 0 and volume_bonus_ratio and volume_bonus_ratio > 0:
        try:
            vb = evaluate_volume_bonus(
                rows, prev_close, ratio=d.volume_ratio,
                threshold=float(volume_bonus_ratio), points=float(volume_bonus_points),
                lookback=lookback, now=now,
            )
            if vb.get("ok"):
                vbonus = float(vb.get("points") or 0.0)
        except Exception:  # noqa: BLE001
            vbonus = 0.0

    out.update(
        ok=bool(d.ok),
        prev_close=round(prev_close, 2),
        prev_change_pct=prev_chg,
        trend_ok=bool(d.trend_ok),
        volume_ok=bool(d.volume_ok),
        factor_ok=bool(d.factor_ok),
        volume_ratio=d.volume_ratio,
        factor_score=round(float(score), 1) if score is not None else None,
        volume_bonus=round(vbonus, 1),
        total_score=round(float(score or 0.0) + vbonus, 1),
        reason=d.reason,
    )
    return out


def _sort_key(row: Dict[str, Any]):
    """통과 종목 먼저, 그 안에서 (팩터+가산) 점수 ↓, 동점이면 거래량 배수 ↓, 코드 순."""
    return (0 if row.get("ok") else 1,
            -float(row.get("total_score") or 0.0),
            -float(row.get("volume_ratio") or 0.0),
            str(row.get("code") or ""))


# ── 장전 브리핑 ────────────────────────────────────────
@dataclass
class PremarketBriefing:
    """관심종목을 전일 종가로 미리 훑어 장전 관심 후보 상위 N개를 만든다."""

    watchlist: Sequence[Any]
    candles: Callable[[str], List[Dict[str, Any]]]
    filter_params: Dict[str, Any] = field(default_factory=dict)
    top_n: int = DEFAULT_PREMARKET_TOP
    start: str = DEFAULT_PREMARKET_START
    end: str = DEFAULT_PREMARKET_END
    interval_seconds: float = DEFAULT_PREMARKET_INTERVAL
    volume_bonus_points: float = 0.0
    volume_bonus_ratio: float = 3.0
    request_interval: float = 0.0
    state_dir: Optional[Path] = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    now_fn: Callable[[], datetime] = now_kst
    last: Optional[Dict[str, Any]] = None
    _at: Optional[float] = None

    # ── 주기 ──
    def due(self) -> bool:
        if self._at is None:
            return True
        return (self.clock() - self._at) >= max(0.0, float(self.interval_seconds))

    def window(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        return premarket_window(now or self.now_fn(), self.start, self.end)

    # ── 실행 ──
    def run(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """관심종목 전체를 전일 종가로 훑어 장전 후보를 만든다(주문 없음)."""
        now = now or self.now_fn()
        started = self.clock()
        fp = dict(self.filter_params or {})
        fp.pop("cache_seconds", None)   # evaluate() 는 받지 않는다

        rows: List[Dict[str, Any]] = []
        evaluated = 0
        for i, item in enumerate(self.watchlist):
            code = str(getattr(item, "code", "") or "")
            name = str(getattr(item, "name", "") or "")
            if i and self.request_interval:
                self.sleep(self.request_interval)
            try:
                candles = self.candles(code) or []
                row = evaluate_premarket(
                    candles, code=code, name=name, now=now,
                    volume_bonus_points=float(self.volume_bonus_points or 0.0),
                    volume_bonus_ratio=float(self.volume_bonus_ratio or 0.0),
                    **fp,
                )
                evaluated += 1
            except Exception as e:  # noqa: BLE001 - 한 종목 오류로 브리핑을 세우지 않는다
                log.warning("장전 후보 조회 실패 %s: %s", code, e)
                row = {"code": code, "name": name, "ok": False, "prev_close": None,
                       "prev_change_pct": None, "trend_ok": False, "volume_ok": False,
                       "factor_ok": False, "volume_ratio": None, "factor_score": None,
                       "volume_bonus": 0.0, "total_score": 0.0, "reason": f"조회 실패({e})",
                       "error": str(e)}
            rows.append(row)

        rows.sort(key=_sort_key)
        top = rows[:max(1, int(self.top_n))]
        for i, row in enumerate(top, 1):
            row["rank"] = i
        passed = sum(1 for r in rows if r.get("ok"))
        result: Dict[str, Any] = {
            "at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "window": self.window(now),
            "count": len(self.watchlist),
            "evaluated": evaluated,
            "passed": passed,
            "top_n": len(top),
            "top": top,
            "elapsed": round(max(0.0, self.clock() - started), 2),
            "note": PREMARKET_NOTE,
        }
        self.last = result
        self._at = self.clock()
        self.save(result)
        return result

    def maybe_run(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """장전 창(08:30~09:00) 안이고 주기가 됐을 때만 새로 뽑는다."""
        now = now or self.now_fn()
        if not in_premarket_window(now, self.start, self.end):
            return self.last
        if not self.due():
            return self.last
        return self.run(now)

    # ── 저장 ──
    def path(self) -> Optional[Path]:
        if self.state_dir is None:
            return None
        d = Path(self.state_dir)
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return d / "premarket.json"

    def save(self, result: Dict[str, Any]) -> None:
        p = self.path()
        if p is None:
            return
        try:
            p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass


def build_premarket(settings, broker: Any = None, *, demo: bool = False,
                    sleep: Callable[[float], None] = time.sleep) -> Optional[PremarketBriefing]:
    """Settings(+브로커)로 장전 브리핑을 만든다. 관심종목이 없거나 꺼져 있으면 None.

    · 토스 브로커(TossBroker) → 실시세 일봉: `client.candles(symbol, '1d', count)`
    · demo 이거나 브로커가 없을 때 → DemoMarket(결정적 가상 시세)
    """
    if not bool(getattr(settings, "premarket_enabled", True)):
        return None
    items = list(getattr(settings, "watchlist", None) or [])
    if not items:
        return None

    try:
        from .filters import filter_settings
        from .scanner import DemoMarket, DEFAULT_PRICES
    except ImportError:  # pragma: no cover - 단독 실행 경로
        from filters import filter_settings
        from scanner import DemoMarket, DEFAULT_PRICES

    fp = filter_settings(settings)
    count = max(int(fp.get("ma_long", 150)), int(fp.get("ma_mid", 60)),
                int(fp.get("lookback", 20)) + 2, 22) + 5

    client = getattr(broker, "client", None) if broker is not None else None
    if client is not None and not demo:
        candles = lambda symbol: client.candles(symbol, "1d", count)
    else:
        market = DemoMarket(base_prices=dict(DEFAULT_PRICES))
        candles = lambda symbol: market.candles(symbol, count)

    top_n = int(getattr(settings, "premarket_top", DEFAULT_PREMARKET_TOP) or DEFAULT_PREMARKET_TOP)
    return PremarketBriefing(
        watchlist=items,
        candles=candles,
        filter_params=fp,
        top_n=max(1, min(20, top_n)),
        start=str(getattr(settings, "premarket_start", DEFAULT_PREMARKET_START) or DEFAULT_PREMARKET_START),
        end=str(getattr(settings, "premarket_end", DEFAULT_PREMARKET_END) or DEFAULT_PREMARKET_END),
        interval_seconds=float(getattr(settings, "premarket_interval_seconds", DEFAULT_PREMARKET_INTERVAL) or 0.0),
        volume_bonus_points=float(getattr(settings, "volume_bonus_points", 6.0) or 0.0)
        if bool(getattr(settings, "volume_bonus_enabled", True)) else 0.0,
        volume_bonus_ratio=float(getattr(settings, "volume_bonus_ratio", 3.0) or 0.0),
        request_interval=float(getattr(settings, "scan_request_interval", 0.15) or 0.0),
        state_dir=Path(getattr(settings, "state_dir", "state") or "state"),
        sleep=sleep,
    )
