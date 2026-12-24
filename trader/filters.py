"""진입 필터 3종 — '들어가도 되는 자리'만 통과시킨다.

세계적 트레이더들이 공통으로 말하는 원칙과, 마이크로소프트 `qlib`(Alpha158)의 팩터
사고방식에서 **실전에 바로 쓸 수 있는 것만** 뽑아 규칙으로 옮겼다.

1. **상승 추세에서만 산다 (이평선 위)** — `TREND_FILTER_ENABLED`
   - 리버모어·오닐·미너비니: 하락 추세에서 사면 아무리 분할해도 물타기만 남는다.
   - `TREND_MODE` 로 강도를 고른다.
       · `above_short_mid` (기본·완화): 현재가 > 20일선 이고 현재가 > 60일선
         (정배열 20>60·150일선은 요구하지 않는다 — 약세장에서도 단기 상승 종목을 찾는다)
       · `strict`: 현재가 > 20일선 > 60일선(가능하면 150일선 위) — 정배열까지 요구
       · `short`: 현재가 > 20일선만
   - 20일·60일선 아래 구간은 **신규 진입을 막는다**. 청산은 막지 않는다.

2. **거래량이 붙을 때만 산다** — `VOLUME_FILTER_ENABLED`
   - 오닐의 CAN SLIM, '거래량 없는 돌파는 가짜' — 거래량이 없는 상승은 되돌아오기 쉽고,
     횡보장에서 사고팔면 수수료만 쌓인다.
   - 규칙: 오늘 거래량(장중이면 남은 시간만큼 환산)이 최근 20일 평균의
     `VOLUME_SURGE_RATIO`(기본 1.1)배 이상일 때만 진입.

3. **팩터 점수 50점 이상** — `QLIB_FACTOR_ENABLED` (qlib Alpha158 경량판)
   - Alpha158 은 158개 팩터를 기계학습으로 섞는다. 여기서는 단타에 바로 쓸 수 있는 3개만
     골라 0~100점으로 합산한다(가중치: 모멘텀 40 · 효율 30 · 레인지 위치 30).
       · 단기 모멘텀 강도 — 5일·20일 수익률 (`ROC5`·`ROC20` 계열)
       · 변동성 대비 수익 효율 — 20일 수익률 ÷ 일간 변동성 (`STD`·`RSQR` 계열의 사고)
       · 20일 고저 레인지 내 현재가 위치 — 상단 돌파권이면 높은 점수 (`RSV` 계열)
   - `QLIB_MIN_SCORE`(기본 50) 미만이면 진입하지 않는다.

설계 원칙
- 데이터가 모자라면 **판단 보류(통과)** 로 두고 그 사실을 숨기지 않는다. 새 종목·첫
  실행에서 필터 하나 때문에 봇이 아무것도 못 하게 만들지 않는다. 대신 reason 에 남긴다.
- 조회 실패도 통과로 처리하되 reason 에 남긴다(장중 API 한 번 끊겼다고 매매를 세우지 않는다).
- 일봉은 하루에 몇 번만 바뀌므로 `cache_seconds` 동안 재사용한다(토스 429 보호).
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

log = logging.getLogger("dog.filters")

KST = timezone(timedelta(hours=9))

SESSION_OPEN_MIN = 9 * 60          # 09:00
SESSION_CLOSE_MIN = 15 * 60 + 30   # 15:30
SESSION_MINUTES = SESSION_CLOSE_MIN - SESSION_OPEN_MIN   # 390분

# 장 초반에는 환산 배수가 무한정 커진다. 최소 15%(약 59분)까지만 앞당겨 본다.
MIN_SESSION_FRACTION = 0.15

# ── 집중 매수 시간대 (신규 진입 전용) ─────────────────
# 장 초반 09:00~09:05 의 출렁임을 피하고, 거래가 붙는 09:05~11:30 에만 **신규 매수(진입)** 를
# 허용한다. 이 필터는 진입에만 걸린다 — 손절·본전 보호·+3% 절반 익절·트레일링·장 마감
# 청산은 엔진의 청산 판단이 먼저 끝나므로 시간대와 무관하게 장중 내내 돈다.
# 분 단위 포함 범위다: 09:05:00 ~ 11:30:59 허용, 09:04:59 · 11:31:00 차단.
# 2026-12-21 완화: 10:30 → 11:30 (하루 진입이 0건이던 모의 테스트에서 진입 기회를 넓힘).
DEFAULT_BUY_WINDOW_START = "09:05"
DEFAULT_BUY_WINDOW_END = "11:30"

# ── 추세 필터 강도 (TREND_MODE) ────────────────────────
# 2026-12-21 완화: 약세장(52종목 전부 차단)에서 하루 0건이던 진입을 2~4건으로 만들기 위해
# 기본값을 'above_short_mid'(현재가 > 20일선 · 현재가 > 60일선)로 두었다.
# 더 엄격하게(정배열 20>60 + 150일선 위) 돌리려면 TREND_MODE=strict, 더 느슨하게는 short.
DEFAULT_TREND_MODE = "above_short_mid"
TREND_MODES = ("strict", "above_short_mid", "short")


def normalize_trend_mode(value: Optional[str], default: str = DEFAULT_TREND_MODE) -> str:
    v = str(value or "").strip().lower()
    return v if v in TREND_MODES else default


def trend_mode_label(mode: Optional[str], short: int = 20, mid: int = 60, long: int = 150) -> str:
    """화면·로그 한 줄 — 추세 필터 강도 설명."""
    m = normalize_trend_mode(mode)
    if m == "strict":
        tail = f" + {int(long)}일 위" if long else ""
        return f"정배열 {int(short)}일 > {int(mid)}일{tail}"
    if m == "short":
        return f"현재가 > {int(short)}일선"
    return f"현재가 > {int(short)}일선 · {int(mid)}일선 (정배열 요구 안 함)"

# ── 시초가 갭상승(+5% 이상) 추격 방지 (MAX_OPEN_GAP_PCT) ──
# 틱톡 단타 고수 장전 전략: 시초가가 전일 종가 대비 +5% 이상 갭상승으로 뜬 종목은 이미 오른
# 자리라 고점 추격 매수를 하지 않는다. 당일 시가와 현재가 중 전일 종가 대비 더 크게 오른 쪽을
# 기준으로 본다(시가 갭을 아직 모르면 현재가 등락률만 본다).
# 2026-12-25 추가 — 기본 5.0%, OPEN_GAP_ENABLED=false 로 끌 수 있다.
DEFAULT_MAX_OPEN_GAP_PCT = 5.0

# 팩터 가중치 (합 1.0) — qlib Alpha158 을 그대로 옮기지 않고 단타용 3개만 남긴 값
W_MOMENTUM = 0.40
W_EFFICIENCY = 0.30
W_RANGE = 0.30

FAIL_LABEL = {"trend": "추세", "volume": "거래량", "factor": "팩터"}


def now_kst() -> datetime:
    return datetime.now(KST)


# ── 기본 계산 ─────────────────────────────────────────
def moving_average(values: Sequence[float], n: int) -> Optional[float]:
    """최근 n개의 단순 이동평균. 값이 n개보다 적으면 None(판단 불가)."""
    if n <= 0:
        return None
    vals = [float(v) for v in values]
    if len(vals) < n:
        return None
    window = vals[-n:]
    return sum(window) / n


def parse_hhmm(value: Optional[str], default_minutes: int = 9 * 60 + 5) -> int:
    """'09:05' · '9:05' · '0905' → 자정부터의 분(0~1439). 잘못된 값이면 default_minutes."""
    if value is None:
        return default_minutes
    text = str(value).strip().replace(":", "").replace(".", "")
    if len(text) == 3:
        text = "0" + text
    if len(text) != 4 or not text.isdigit():
        return default_minutes
    hh, mm = int(text[:2]), int(text[2:])
    if hh > 23 or mm > 59:
        return default_minutes
    return hh * 60 + mm


def format_hhmm(minutes: int) -> str:
    """분(0~1439) → 'HH:MM'."""
    minutes = max(0, min(23 * 60 + 59, int(minutes)))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def in_buy_window(now: Optional[datetime], start_minutes: int, end_minutes: int) -> bool:
    """집중 매수 시간대 안인가 — 분 단위 포함(09:05:00 ~ 11:30:59 허용, 11:31:00 차단)."""
    now = now or now_kst()
    hm = now.hour * 60 + now.minute
    return int(start_minutes) <= hm <= int(end_minutes)


def session_fraction(now: Optional[datetime] = None) -> float:
    """오늘 장이 얼마나 지났는가(0~1). 장 밖이면 1.0 — 마지막 봉을 완성봉으로 본다."""
    now = now or now_kst()
    if now.weekday() >= 5:
        return 1.0
    minutes = now.hour * 60 + now.minute
    if minutes < SESSION_OPEN_MIN or minutes >= SESSION_CLOSE_MIN:
        return 1.0
    return max(MIN_SESSION_FRACTION, min(1.0, (minutes - SESSION_OPEN_MIN) / SESSION_MINUTES))


def split_candles(candles: Optional[Sequence[Dict[str, Any]]]) -> tuple:
    """일봉 목록 → (종가 목록, 거래량 목록). 과거 → 최신 순서를 그대로 유지한다."""
    closes: List[float] = []
    volumes: List[float] = []
    for c in candles or []:
        try:
            close = float(c.get("close") or 0.0)
            vol = float(c.get("volume") or 0.0)
        except (TypeError, ValueError, AttributeError):
            continue
        closes.append(close)
        volumes.append(max(0.0, vol))
    return closes, volumes


def _high_low(candles: Optional[Sequence[Dict[str, Any]]], lookback: int) -> tuple:
    """최근 lookback 봉의 (고가, 저가). 값이 없으면 (0, 0)."""
    rows = list(candles or [])[-max(1, lookback):]
    highs: List[float] = []
    lows: List[float] = []
    for r in rows:
        try:
            h = float(r.get("high") or 0.0)
            lo = float(r.get("low") or 0.0)
        except (TypeError, ValueError, AttributeError):
            continue
        if h > 0:
            highs.append(h)
        if lo > 0:
            lows.append(lo)
    if not highs or not lows:
        return 0.0, 0.0
    return max(highs), min(lows)


def _stdev(values: Sequence[float]) -> float:
    vals = [float(v) for v in values]
    if len(vals) < 2:
        return 0.0
    mu = sum(vals) / len(vals)
    var = sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)
    return math.sqrt(max(0.0, var))


def _score_curve(x: float, scale: float) -> float:
    """0~100점 곡선 — 0이면 50점, scale 만큼 움직이면 약 76점(95점은 1.83×scale)."""
    if scale <= 0:
        return 50.0
    return 50.0 + 50.0 * math.tanh(x / scale)


# ── 추세 ──────────────────────────────────────────────
def evaluate_trend(
    closes: Sequence[float],
    price: float,
    short: int = 20,
    mid: int = 60,
    long: int = 150,
    mode: str = "strict",
) -> Dict[str, Any]:
    """현재가가 이평선 위에 있고 정배열인지 본다.

    closes 는 **오늘 이전** 일봉 종가 목록이어야 한다(오늘은 진행 중이므로 현재가를 쓴다).
    mode — strict(정배열 20>60 + 150일선 위) | above_short_mid(현재가 > 20일선·60일선) | short(현재가 > 20일선).
    """
    series = [float(c) for c in closes if c and float(c) > 0]
    if price and float(price) > 0:
        series.append(float(price))

    ma_s = moving_average(series, short)
    ma_m = moving_average(series, mid)
    ma_l = moving_average(series, long)
    out: Dict[str, Any] = {
        "ok": True,
        "code": "pass",
        "reason": "",
        "ma_short": round(ma_s, 2) if ma_s else None,
        "ma_mid": round(ma_m, 2) if ma_m else None,
        "ma_long": round(ma_l, 2) if ma_l else None,
        "bars": len(series),
    }

    if ma_m is None:
        # 중기선을 그릴 데이터가 없다 — 단기선만 볼 수 있으면 그것만 본다
        if ma_s is not None:
            ok = float(price) > ma_s
            out.update(
                ok=ok,
                code="pass" if ok else "trend_short",
                reason=(
                    f"{short}일선 위({ma_s:,.0f}) · {mid}일선 데이터 부족"
                    if ok
                    else f"{short}일선 아래({ma_s:,.0f}) — {mid}일선 데이터 부족"
                ),
            )
            return out
        out.update(ok=True, code="no_data", reason=f"일봉 {len(series)}개 — 추세 판단 보류(통과)")
        return out

    m = normalize_trend_mode(mode, "strict")
    fails: List[str] = []
    if m == "short":
        if float(price) <= ma_s:
            fails.append(f"현재가 {float(price):,.0f} ≤ {short}일선 {ma_s:,.0f}")
        if fails:
            out.update(ok=False, code="trend_fail", reason=" · ".join(fails))
        else:
            out.update(ok=True, code="pass", reason=f"상승 추세 — 현재가 > {short}일선 {ma_s:,.0f}")
        return out
    if m == "above_short_mid":
        if float(price) <= ma_s:
            fails.append(f"현재가 {float(price):,.0f} ≤ {short}일선 {ma_s:,.0f}")
        if float(price) <= ma_m:
            fails.append(f"현재가 {float(price):,.0f} ≤ {mid}일선 {ma_m:,.0f}")
        if fails:
            out.update(ok=False, code="trend_fail", reason=" · ".join(fails))
        else:
            out.update(ok=True, code="pass",
                       reason=f"상승 추세 — 현재가 > {short}일선 {ma_s:,.0f} · {mid}일선 {ma_m:,.0f}")
        return out

    if float(price) <= ma_s:
        fails.append(f"현재가 {float(price):,.0f} < {short}일선 {ma_s:,.0f}")
    if ma_s <= ma_m:
        fails.append(f"{short}일선 {ma_s:,.0f} ≤ {mid}일선 {ma_m:,.0f} (역배열)")
    if ma_l is not None and float(price) <= ma_l:
        fails.append(f"현재가 < {long}일선 {ma_l:,.0f}")

    if fails:
        out.update(ok=False, code="trend_fail", reason=" · ".join(fails))
    else:
        tail = f" · {long}일선 위" if ma_l is not None else ""
        out.update(ok=True, code="pass", reason=f"정배열 {short}일선 {ma_s:,.0f} > {mid}일선 {ma_m:,.0f}{tail}")
    return out


# ── 거래량 ────────────────────────────────────────────
def volume_ratio(prior_volumes: Sequence[float], today_volume: float, lookback: int = 20) -> Optional[float]:
    """오늘 거래량이 직전 lookback일 평균의 몇 배인가. 비교할 평균이 없으면 None."""
    prior = [float(v) for v in prior_volumes if v is not None]
    if not prior:
        return None
    window = prior[-lookback:] if lookback > 0 else prior
    avg = sum(window) / len(window)
    if avg <= 0:
        return None
    return max(0.0, float(today_volume)) / avg


# ── 거래량 3배↑ 양봉 가산점 (스캐너 순위 전용) ─────────
# 진입 필터(거래량 배수·팩터·추세)와 손절 규칙은 그대로 두고, **통과 종목의 순위**만 높인다.
# 오늘 거래량(장중이면 환산)이 20일 평균의 3.0배 이상이면서 당일 봉이 양봉(종가 > 시가)이면
# 팩터 점수에 +6점을 더한다.
DEFAULT_VOLUME_BONUS_RATIO = 3.0
DEFAULT_VOLUME_BONUS_POINTS = 6.0


def is_bullish_candle(candles: Optional[Sequence[Dict[str, Any]]], price: float) -> bool:
    """오늘 봉이 양봉인가 — 당일 종가(현재가) > 당일 시가. 시가를 모르면 양봉으로 보지 않는다."""
    if not candles:
        return False
    try:
        last = candles[-1]
        open_ = float(last.get("open") or 0.0)
        close = float(price or 0.0)
    except (TypeError, ValueError, AttributeError):
        return False
    return open_ > 0 and close > open_


def evaluate_volume_bonus(
    candles: Optional[Sequence[Dict[str, Any]]],
    price: float,
    *,
    ratio: Optional[float] = None,
    threshold: float = DEFAULT_VOLUME_BONUS_RATIO,
    points: float = DEFAULT_VOLUME_BONUS_POINTS,
    lookback: int = 20,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """'거래량 3배 이상 + 양봉' 스캐너 가산점을 판정한다(순수 함수 — 필터·손절과 무관).

    · ratio 를 넘기면 그 값을 쓴다(장중 환산 배수 포함). 없으면 일봉 거래량으로 계산한다.
    · 조건: ratio ≥ threshold(기본 3.0) **그리고** 당일 종가(현재가) > 시가(양봉).
    · 조건을 만족할 때만 points(기본 6점)를 돌려주고, 아니면 0점이다.
    """
    out: Dict[str, Any] = {
        "ok": False,
        "points": 0.0,
        "threshold": float(threshold),
        "ratio": ratio,
        "bullish": False,
        "reason": "",
    }
    if points <= 0 or threshold <= 0:
        out["reason"] = "거래량 3배↑ 양봉 가산점 꺼짐"
        return out
    r = ratio
    if r is None:
        _closes, volumes = split_candles(candles)
        r = evaluate_volume(volumes, threshold, lookback, now).get("ratio")
    r = float(r) if r is not None else None
    bullish = is_bullish_candle(candles, price)
    out["ratio"] = r
    out["bullish"] = bullish
    if r is not None and r >= float(threshold) and bullish:
        out.update(
            ok=True,
            points=float(points),
            reason=f"거래량 {r:.2f}배 ≥ {float(threshold):.1f}배 + 양봉 → 가산 +{float(points):.0f}점",
        )
    elif r is not None and r >= float(threshold):
        out["reason"] = f"거래량 {r:.2f}배지만 음봉 — 가산점 없음"
    return out


def evaluate_volume(
    volumes: Sequence[float],
    ratio: float = 1.1,
    lookback: int = 20,
    now: Optional[datetime] = None,
    min_days: int = 5,
) -> Dict[str, Any]:
    """오늘(장중이면 환산) 거래량이 20일 평균의 ratio 배 이상인지 본다.

    volumes 의 마지막 값이 오늘 봉이다. 장중이면 아직 하루가 덜 찼으므로 지난 비율로
    환산해 '오늘 마감하면 이 정도'로 비교한다 — 안 그러면 장 초반엔 언제나 미달이 된다.
    """
    vols = [max(0.0, float(v)) for v in volumes]
    out: Dict[str, Any] = {
        "ok": True,
        "code": "pass",
        "reason": "",
        "ratio": None,
        "today_volume": vols[-1] if vols else 0.0,
        "avg_volume": None,
    }
    if not vols:
        out.update(code="no_data", reason="거래량 데이터 없음 — 판단 보류(통과)")
        return out

    today = vols[-1]
    prior = vols[:-1]
    if len(prior) < max(1, min_days):
        out.update(code="no_data", reason=f"거래량 이력 {max(0, len(prior))}일 — 판단 보류(통과)")
        return out

    window = prior[-lookback:] if lookback > 0 else prior
    avg = sum(window) / len(window)
    if avg <= 0:
        out.update(code="no_data", reason="평균 거래량 0 — 판단 보류(통과)")
        return out

    frac = session_fraction(now)
    projected = today / max(frac, MIN_SESSION_FRACTION)
    r = projected / avg
    out.update(
        ratio=round(r, 2),
        avg_volume=round(avg, 2),
        today_volume=round(today, 2),
        projected_volume=round(projected, 2),
    )
    if r >= ratio:
        out.update(ok=True, code="pass", reason=f"거래량 {r:.2f}배 ≥ {ratio:.2f}배")
    else:
        out.update(ok=False, code="volume_fail", reason=f"거래량 {r:.2f}배 < {ratio:.2f}배 (20일 평균 대비)")
    return out


# ── qlib Alpha158 경량 팩터 점수 ──────────────────────
def factor_score(
    candles: Optional[Sequence[Dict[str, Any]]],
    price: float,
    lookback: int = 20,
    min_score: float = 50.0,
) -> Dict[str, Any]:
    """0~100점 팩터 점수 — 모멘텀 40% · 변동성 대비 효율 30% · 20일 레인지 위치 30%.

    qlib Alpha158 의 158개 팩터 중, 단타에서 해석이 명확하고 일봉 몇 개로 계산되는
    세 가지만 남겼다. 값이 모자라면 있는 항목만으로 가중 평균한다(그 사실을 남긴다).
    """
    closes, _vols = split_candles(candles)
    series = [c for c in closes if c > 0]
    if series:
        series = series[:-1]          # 오늘 봉은 진행 중 — 종가는 현재가로 대신 쓴다
    if not series:
        return {"ok": True, "code": "no_data", "score": None, "reason": "일봉 없음 — 팩터 판단 보류(통과)",
                "parts": {}, "r5": None, "r20": None, "vol20": None, "pos": None, "used": []}
    if price and float(price) > 0:
        series.append(float(price))
    px = float(price)

    parts: Dict[str, float] = {}
    used: List[str] = []

    # ① 단기 모멘텀 (5일·20일 수익률)
    r5 = (px / series[-6] - 1.0) if len(series) >= 6 and series[-6] > 0 else None
    r20 = (px / series[-21] - 1.0) if len(series) >= 21 and series[-21] > 0 else None
    if r5 is not None and r20 is not None:
        parts["momentum"] = round(0.4 * _score_curve(r5, 0.03) + 0.6 * _score_curve(r20, 0.08), 1)
        used.append("모멘텀")
    elif r5 is not None:
        parts["momentum"] = round(_score_curve(r5, 0.03), 1)
        used.append("모멘텀(5일만)")
    elif r20 is not None:
        parts["momentum"] = round(_score_curve(r20, 0.08), 1)
        used.append("모멘텀(20일만)")

    # ② 변동성 대비 수익 효율 (20일 수익률 ÷ 일간 변동성)
    vol20 = None
    if len(series) >= 22:
        window = series[-21:]
        rets = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window)) if window[i - 1] > 0]
        vol20 = _stdev(rets)
        if vol20 > 0 and r20 is not None:
            eff = r20 / vol20
            parts["efficiency"] = round(_score_curve(eff, 1.2), 1)
            used.append("효율")
        elif vol20 == 0:
            parts["efficiency"] = 50.0
            used.append("효율(변동성 0)")

    # ③ 20일 고저 레인지 안에서 현재가 위치 (상단 돌파권 = 높은 점수)
    hi, lo = _high_low(candles, lookback)
    pos = None
    if hi > 0 and lo > 0 and hi > lo:
        pos = max(0.0, min(1.0, (px - lo) / (hi - lo)))
        parts["range"] = round(pos * 100.0, 1)
        used.append("레인지")
    elif hi > 0 and hi == lo:
        pos = 1.0
        parts["range"] = 100.0
        used.append("레인지(고저 동일)")

    if not parts:
        return {"ok": True, "code": "no_data", "score": None,
                "reason": "팩터를 계산할 일봉이 부족 — 판단 보류(통과)",
                "parts": {}, "r5": None, "r20": None, "vol20": None, "pos": None, "used": []}

    weights = {"momentum": W_MOMENTUM, "efficiency": W_EFFICIENCY, "range": W_RANGE}
    wsum = sum(weights[k] for k in parts)
    score = sum(parts[k] * weights[k] for k in parts) / wsum if wsum > 0 else 50.0
    score = max(0.0, min(100.0, score))
    ok = score >= min_score
    bits = []
    if "momentum" in parts:
        bits.append(f"모멘텀 {parts['momentum']:.0f}")
    if "efficiency" in parts:
        bits.append(f"효율 {parts['efficiency']:.0f}")
    if "range" in parts:
        bits.append(f"레인지 {parts['range']:.0f}")
    return {
        "ok": ok,
        "code": "factor_pass" if ok else "factor_fail",
        "score": round(score, 1),
        "min_score": float(min_score),
        "reason": f"팩터 {score:.0f}점 {'≥' if ok else '<'} {min_score:.0f}점 ({' · '.join(bits)})",
        "parts": parts,
        "r5": round(r5 * 100, 2) if r5 is not None else None,
        "r20": round(r20 * 100, 2) if r20 is not None else None,
        "vol20": round(vol20 * 100, 2) if vol20 else None,
        "pos": round(pos, 3) if pos is not None else None,
        "used": used,
    }


# ── 결합 결과 ─────────────────────────────────────────
@dataclass
class FilterDecision:
    """이번 사이클에 신규 진입을 해도 되는가 — 화면·로그·저널에 그대로 싣는다."""

    ok: bool = True
    code: str = "off"                 # off | pass | trend_fail | volume_fail | factor_fail | multi_fail | no_data
    reason: str = "필터 꺼짐"
    price: float = 0.0
    trend_enabled: bool = False
    volume_enabled: bool = False
    factor_enabled: bool = False
    trend_ok: bool = True
    volume_ok: bool = True
    factor_ok: bool = True
    trend_reason: str = ""
    volume_reason: str = ""
    factor_reason: str = ""
    ma_short: Optional[float] = None
    ma_mid: Optional[float] = None
    ma_long: Optional[float] = None
    volume_ratio: Optional[float] = None
    volume_avg: Optional[float] = None
    volume_today: Optional[float] = None
    factor_score: Optional[float] = None
    factor_min_score: Optional[float] = None
    factor_parts: Dict[str, float] = field(default_factory=dict)
    bars: int = 0
    fails: List[str] = field(default_factory=list)
    stale: bool = False               # 캐시된 일봉을 쓴 경우
    error: str = ""
    # 집중 매수 시간대(신규 진입 전용) — 시간대 밖이면 code="time_fail"
    window_enabled: bool = False
    window_ok: bool = True
    window_start: str = ""
    window_end: str = ""
    window_reason: str = ""
    # 시초가 갭상승(+5% 이상) 추격 방지 — +5% 이상 갭이면 code="gap_fail"
    gap_enabled: bool = False
    gap_ok: bool = True
    gap_pct: Optional[float] = None          # 전일 종가 대비 가장 큰 갭(시가·현재가 중 큰 쪽, %)
    open_gap_pct: Optional[float] = None     # 당일 시가 갭 (%)
    price_gap_pct: Optional[float] = None    # 현재가 등락률 (%)
    max_gap_pct: Optional[float] = None
    gap_reason: str = ""

    @property
    def blocked(self) -> bool:
        return not self.ok

    def label(self) -> str:
        if self.code == "off":
            return "필터 꺼짐"
        if self.code == "time_fail":
            return "시간대 대기"
        if self.code == "gap_fail":
            return "갭과열"
        return "통과" if self.ok else "차단"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "label": self.label(),
            "code": self.code,
            "reason": self.reason,
            "price": round(float(self.price or 0), 2),
            "trend_enabled": self.trend_enabled,
            "volume_enabled": self.volume_enabled,
            "factor_enabled": self.factor_enabled,
            "trend_ok": self.trend_ok,
            "volume_ok": self.volume_ok,
            "factor_ok": self.factor_ok,
            "trend_reason": self.trend_reason,
            "volume_reason": self.volume_reason,
            "factor_reason": self.factor_reason,
            "ma_short": self.ma_short,
            "ma_mid": self.ma_mid,
            "ma_long": self.ma_long,
            "volume_ratio": self.volume_ratio,
            "volume_avg": self.volume_avg,
            "volume_today": self.volume_today,
            "factor_score": self.factor_score,
            "factor_min_score": self.factor_min_score,
            "factor_parts": dict(self.factor_parts),
            "bars": self.bars,
            "fails": list(self.fails),
            "stale": self.stale,
            "error": self.error,
            "window_enabled": self.window_enabled,
            "window_ok": self.window_ok,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_reason": self.window_reason,
            "gap_enabled": self.gap_enabled,
            "gap_ok": self.gap_ok,
            "gap_pct": self.gap_pct,
            "open_gap_pct": self.open_gap_pct,
            "price_gap_pct": self.price_gap_pct,
            "max_gap_pct": self.max_gap_pct,
            "gap_reason": self.gap_reason,
        }


# ── 집중 매수 시간대 (신규 진입 전용) ──────────────────
def evaluate_entry_window(
    now: Optional[datetime] = None,
    *,
    enabled: bool = True,
    start: str = DEFAULT_BUY_WINDOW_START,
    end: str = DEFAULT_BUY_WINDOW_END,
) -> FilterDecision:
    """집중 매수 시간대 판정 — 시간대 밖이면 신규 진입만 막는다.

    순수 함수(네트워크 없음). 엔진은 청산(손절·본전·분할 익절·트레일링·장 마감)을 이 판정보다
    먼저 처리하므로, 여기서 차단돼도 보유 포지션의 청산은 장중 내내 그대로 돈다.
    """
    now = now or now_kst()
    s_min = parse_hhmm(start, parse_hhmm(DEFAULT_BUY_WINDOW_START, 0))
    e_min = parse_hhmm(end, parse_hhmm(DEFAULT_BUY_WINDOW_END, 0))
    start_txt, end_txt = format_hhmm(s_min), format_hhmm(e_min)
    hm = f"{now.hour:02d}:{now.minute:02d}"
    common = dict(
        price=0.0,
        window_enabled=bool(enabled),
        window_start=start_txt,
        window_end=end_txt,
    )
    if not enabled:
        return FilterDecision(
            ok=True, code="off",
            reason="집중 매수 시간대 필터 꺼짐 — 장중 내내 신규 매수",
            window_ok=True, window_reason="꺼짐", **common,
        )
    if in_buy_window(now, s_min, e_min):
        return FilterDecision(
            ok=True, code="pass",
            reason=f"집중 매수 시간대 {start_txt}~{end_txt} 안({hm}) — 신규 매수 가능",
            window_ok=True, window_reason=f"{start_txt}~{end_txt} 안", **common,
        )
    return FilterDecision(
        ok=False, code="time_fail",
        reason=f"집중 매수 시간대 대기 — {start_txt}~{end_txt} 밖({hm})이라 신규 매수 보류 · 보유 청산은 계속",
        window_ok=False, window_reason=f"{start_txt}~{end_txt} 밖", **common,
    )


# ── 시초가 갭상승(+5% 이상) 추격 방지 ─────────────────
PCT = 100.0


def gap_context_from_candles(
    candles: Optional[Sequence[Dict[str, Any]]],
) -> tuple:
    """일봉 목록 → (전일 종가, 당일 시가).

    마지막 봉을 오늘 봉(장중이면 진행 중)으로 본다 — 봉이 2개 미만이면 (None, None).
    필터의 `evaluate` 와 같은 가정이다(마지막 봉 = 오늘).
    """
    rows = list(candles or [])
    if len(rows) < 2:
        return None, None
    try:
        prev_close = float(rows[-2].get("close") or 0.0)
    except (TypeError, ValueError, AttributeError):
        prev_close = 0.0
    try:
        day_open = float(rows[-1].get("open") or 0.0)
    except (TypeError, ValueError, AttributeError):
        day_open = 0.0
    return (prev_close if prev_close > 0 else None), (day_open if day_open > 0 else None)


def evaluate_open_gap(
    price: float,
    prev_close: Optional[float] = None,
    day_open: Optional[float] = None,
    *,
    enabled: bool = True,
    max_gap_pct: float = DEFAULT_MAX_OPEN_GAP_PCT,
) -> FilterDecision:
    """시초가 갭상승(+5% 이상) 추격 방지 — 순수 함수(네트워크 없음).

    전일 종가 대비 당일 시가 갭과 현재가 등락률 중 **더 크게 오른 쪽**을 기준으로 본다.
    · 시가 갭을 아직 모르면(day_open 없음) 현재가 등락률만 본다.
    · 둘 다 전일 종가가 없으면 '판단 보류(통과)'로 둔다.
    기준(기본 +5.0%) 이상이면 ok=False, code="gap_fail",
    reason="시초가 갭상승 과열(+X.X% >= +5%)".
    """
    out = FilterDecision(
        ok=True, code="pass", price=float(price or 0.0), gap_enabled=bool(enabled),
        gap_ok=True, max_gap_pct=float(max_gap_pct),
    )
    if not enabled or float(max_gap_pct or 0.0) <= 0:
        out.code = "off"
        out.reason = "시초가 갭상승 필터 꺼짐 — 추격 방지 안 함"
        out.gap_reason = "꺼짐"
        return out

    px = float(price or 0.0)
    pc = float(prev_close or 0.0)
    do = float(day_open or 0.0)
    open_gap = ((do / pc - 1.0) * PCT) if (pc > 0 and do > 0) else None
    price_gap = ((px / pc - 1.0) * PCT) if (pc > 0 and px > 0) else None
    out.open_gap_pct = round(open_gap, 2) if open_gap is not None else None
    out.price_gap_pct = round(price_gap, 2) if price_gap is not None else None

    vals = [v for v in (open_gap, price_gap) if v is not None]
    if not vals:
        out.code = "no_data"
        out.reason = "전일 종가 없음 — 시초가 갭상승 판단 보류(통과)"
        out.gap_reason = "판단 보류"
        return out
    gap = max(vals)
    out.gap_pct = round(gap, 2)
    limit = float(max_gap_pct)
    if gap >= limit:
        out.ok = False
        out.gap_ok = False
        out.code = "gap_fail"
        out.reason = f"시초가 갭상승 과열(+{gap:.1f}% >= +{limit:g}%)"
        out.gap_reason = out.reason
        return out
    out.reason = f"시초가 갭 과열 아님({gap:+.1f}% < +{limit:g}%)"
    out.gap_reason = out.reason
    return out


def evaluate(
    candles: Optional[Sequence[Dict[str, Any]]],
    price: float,
    *,
    trend_enabled: bool = True,
    volume_enabled: bool = True,
    factor_enabled: bool = True,
    volume_surge_ratio: float = 1.1,
    factor_min_score: float = 50.0,
    lookback: int = 20,
    ma_short: int = 20,
    ma_mid: int = 60,
    ma_long: int = 150,
    trend_mode: str = DEFAULT_TREND_MODE,
    now: Optional[datetime] = None,
) -> FilterDecision:
    """일봉과 현재가로 진입 가부를 판단한다(순수 함수 — 네트워크 없음)."""
    if not (trend_enabled or volume_enabled or factor_enabled):
        return FilterDecision(ok=True, code="off", reason="필터 꺼짐", price=float(price))

    closes, volumes = split_candles(candles)
    # 오늘 봉은 진행 중이다 — 종가는 현재가를 쓰고, 거래량은 오늘 봉(마지막)을 그대로 쓴다
    history = closes[:-1] if closes else []
    today_volume = volumes[-1] if volumes else 0.0

    t = evaluate_trend(history, float(price), ma_short, ma_mid, ma_long, trend_mode) if trend_enabled else {
        "ok": True, "code": "pass", "reason": "추세 필터 꺼짐",
        "ma_short": None, "ma_mid": None, "ma_long": None, "bars": 0,
    }
    v = evaluate_volume(volumes, volume_surge_ratio, lookback, now) if volume_enabled else {
        "ok": True, "code": "pass", "reason": "거래량 필터 꺼짐", "ratio": None,
        "avg_volume": None, "today_volume": today_volume,
    }
    f = factor_score(candles, price, lookback, factor_min_score) if factor_enabled else {
        "ok": True, "code": "pass", "reason": "팩터 필터 꺼짐", "score": None, "parts": {},
    }

    fails = []
    if not t["ok"]:
        fails.append("trend")
    if not v["ok"]:
        fails.append("volume")
    if not f["ok"]:
        fails.append("factor")
    ok = not fails

    judged = [x for x in (t, v, f) if x.get("code") not in ("no_data", None)]
    if ok:
        # 아무 항목도 판단하지 못했으면 '통과'가 아니라 '판단 보류'로 남긴다
        code = "pass" if judged else "no_data"
    elif len(fails) == 1:
        code = f"{fails[0]}_fail"
    else:
        code = "multi_fail"

    parts = [x for x in (t.get("reason"), v.get("reason"), f.get("reason")) if x]
    return FilterDecision(
        ok=ok,
        code=code,
        reason=" · ".join(parts) if parts else ("통과" if ok else "차단"),
        price=float(price),
        trend_enabled=trend_enabled,
        volume_enabled=volume_enabled,
        factor_enabled=factor_enabled,
        trend_ok=bool(t["ok"]),
        volume_ok=bool(v["ok"]),
        factor_ok=bool(f["ok"]),
        trend_reason=t.get("reason", ""),
        volume_reason=v.get("reason", ""),
        factor_reason=f.get("reason", ""),
        ma_short=t.get("ma_short"),
        ma_mid=t.get("ma_mid"),
        ma_long=t.get("ma_long"),
        volume_ratio=v.get("ratio"),
        volume_avg=v.get("avg_volume"),
        volume_today=v.get("today_volume"),
        factor_score=f.get("score"),
        factor_min_score=f.get("min_score", factor_min_score if factor_enabled else None),
        factor_parts=dict(f.get("parts") or {}),
        bars=int(t.get("bars") or 0),
        fails=fails,
    )


# ── 캐시 붙은 필터 (엔진이 쓰는 것) ────────────────────
class MarketFilter:
    """일봉을 필요할 때만 받아 캐시하고, 진입 가부를 판단한다.

    fetch: (count) 또는 () 를 받아 일봉 목록(과거→최신)을 돌려주는 함수.
    같은 일봉을 20초마다 다시 받으면 토스 429만 늘어난다 — cache_seconds 동안 재사용.
    """

    def __init__(
        self,
        fetch: Callable[..., List[Dict[str, Any]]],
        *,
        trend_enabled: bool = True,
        volume_enabled: bool = True,
        factor_enabled: bool = True,
        volume_surge_ratio: float = 1.1,
        factor_min_score: float = 50.0,
        trend_mode: str = DEFAULT_TREND_MODE,
        lookback: int = 20,
        ma_short: int = 20,
        ma_mid: int = 60,
        ma_long: int = 150,
        cache_seconds: float = 300.0,
        count: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.fetch = fetch
        self.trend_enabled = bool(trend_enabled)
        self.volume_enabled = bool(volume_enabled)
        self.factor_enabled = bool(factor_enabled)
        self.volume_surge_ratio = float(volume_surge_ratio)
        self.factor_min_score = float(factor_min_score)
        self.trend_mode = normalize_trend_mode(trend_mode)
        self.lookback = int(lookback)
        self.ma_short = int(ma_short)
        self.ma_mid = int(ma_mid)
        self.ma_long = int(ma_long)
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.count = int(count or self.candles_needed())
        self.clock = clock
        self._candles: Optional[List[Dict[str, Any]]] = None
        self._fetched_at: float = 0.0
        self._error: str = ""
        self.last: Optional[FilterDecision] = None

    # ── 설정 ──
    @property
    def enabled(self) -> bool:
        return self.trend_enabled or self.volume_enabled or self.factor_enabled

    def candles_needed(self) -> int:
        return max(self.ma_long, self.ma_mid, self.lookback + 2, self.ma_short, 22) + 5

    def reset(self) -> None:
        self._candles = None
        self._fetched_at = 0.0
        self._error = ""
        self.last = None

    # ── 일봉 ──
    def candles(self, force: bool = False) -> List[Dict[str, Any]]:
        fresh = self._candles is not None and (self.clock() - self._fetched_at) < self.cache_seconds
        if fresh and not force:
            return self._candles or []
        try:
            rows = self.fetch(self.count) if _accepts_count(self.fetch) else self.fetch()
            self._candles = list(rows or [])
            self._fetched_at = self.clock()
            self._error = ""
        except Exception as e:  # noqa: BLE001 - 필터 때문에 봇이 멈추면 안 된다
            self._error = str(e)
            log.warning("일봉 조회 실패 — 필터 판단 보류: %s", e)
            if self._candles is None:
                self._candles = []
        return self._candles or []

    @property
    def stale(self) -> bool:
        return self._candles is not None and (self.clock() - self._fetched_at) >= self.cache_seconds

    # ── 판단 ──
    def evaluate(self, price: float, now: Optional[datetime] = None, force: bool = False) -> FilterDecision:
        if not self.enabled:
            self.last = FilterDecision(ok=True, code="off", reason="필터 꺼짐", price=float(price))
            return self.last
        candles = self.candles(force=force)
        d = evaluate(
            candles,
            price,
            trend_enabled=self.trend_enabled,
            volume_enabled=self.volume_enabled,
            factor_enabled=self.factor_enabled,
            volume_surge_ratio=self.volume_surge_ratio,
            factor_min_score=self.factor_min_score,
            lookback=self.lookback,
            ma_short=self.ma_short,
            ma_mid=self.ma_mid,
            ma_long=self.ma_long,
            trend_mode=self.trend_mode,
            now=now,
        )
        d.stale = self.stale and bool(candles)
        d.error = self._error
        if self._error and not candles:
            d.reason = f"일봉 조회 실패({self._error}) — 판단 보류(통과)"
        self.last = d
        return d


def _accepts_count(fn: Callable[..., Any]) -> bool:
    """fetch 가 count 인자를 받는지 확인(callable 스펙을 강제하지 않기 위해)."""
    try:
        import inspect

        return "count" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def filter_settings(settings) -> Dict[str, Any]:
    """Settings 에서 필터 파라미터만 뽑는다(엔진·봇·테스트 공용)."""
    return dict(
        trend_enabled=bool(getattr(settings, "trend_filter_enabled", True)),
        volume_enabled=bool(getattr(settings, "volume_filter_enabled", True)),
        factor_enabled=bool(getattr(settings, "qlib_factor_enabled", True)),
        volume_surge_ratio=float(getattr(settings, "volume_surge_ratio", 1.1)),
        factor_min_score=float(getattr(settings, "qlib_min_score", 50.0)),
        trend_mode=normalize_trend_mode(getattr(settings, "trend_mode", DEFAULT_TREND_MODE)),
        lookback=int(getattr(settings, "volume_lookback_days", 20)),
        ma_short=int(getattr(settings, "trend_ma_short", 20)),
        ma_mid=int(getattr(settings, "trend_ma_mid", 60)),
        ma_long=int(getattr(settings, "trend_ma_long", 150)),
        cache_seconds=float(getattr(settings, "filter_cache_seconds", 300.0)),
    )
