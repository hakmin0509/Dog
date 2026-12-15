"""수급 · 거래상태 · 공매도 필터 — '누가 사고 있나'를 보고 순위를 바꾼다.

왜 필요한가
- 단타에서 차트 모양만 보고 사면, 외국인·기관이 파는 물량을 개인이 받아내는 자리가 된다.
  반대로 수급이 들어오는 종목은 같은 차트라도 눌림이 얕고 되돌림이 빠르다(01 KRX 정보데이터시스템의
  '외국인·기관 순매수', '공매도 잔고'가 보여 주는 것과 같은 정보다).
- 그래서 스캐너는 ① 가격 ② 추세 ③ 거래량 ④ 팩터 를 통과한 후보에 **수급 가산점**을 더해 순위를 정하고,
  거래정지·공매도 과열 종목은 아예 후보에서 뺀다.

읽는 곳 (무료·키 불필요)
- 수급: 네이버 금융 공개 JSON `https://m.stock.naver.com/api/stock/{code}/trend`
    → 최근 영업일별 `foreignerPureBuyQuant`(외국인 순매매량) · `organPureBuyQuant`(기관) · `accumulatedTradingVolume`
- 거래상태: `https://m.stock.naver.com/api/stock/{code}/basic`
    → `tradableStatus`(tradable 여부) · `tradeStopType` · `marketStatus` — 거래정지·관리종목 진입 방지
- 공매도 비중: **무료 공개 API가 없다.** KRX 정보데이터시스템은 세션·스크립트 인증이 필요해 자동 수집이 막힌다.
    그래서 `SHORTS_AVOID`(직접 지정) · `SHORTS_DATA_FILE`(내려받은 JSON/CSV) · `SHORTS_DATA_URL` 세 가지를 받는다.
    아무것도 없으면 **막지 않고 '판단 보류'** 로 두고 그 사실을 status.json 에 남긴다.

지키는 선
- 외부 조회는 **전부 타임아웃**이 있고, 실패해도 예외를 밖으로 던지지 않는다. 실패는 '판단 보류(통과)' +
  reason 기록이다 — 수급 API 한 번 끊겼다고 매매 루프를 세우지 않는다(진입 필터 3종과 같은 원칙).
- 결과는 `cache_seconds`(기본 900초) 동안 재사용한다. 스캔 주기(180초)마다 50종목 × 2회를 다시 부르면
  네이버 쪽에도 부담이고 스캔만 느려진다.
- 순매매량은 **주식 수**다. 금액이 아니라서 종목 간 비교는 '그 종목 거래량 대비 비율'로 정규화한다.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger("dog.supply")

NAVER_TREND_URL = "https://m.stock.naver.com/api/stock/{code}/trend"
NAVER_BASIC_URL = "https://m.stock.naver.com/api/stock/{code}/basic"
UA = "Mozilla/5.0 (compatible; DogTrader/2.0; +https://hakmin0509.github.io/Dog/)"

DEFAULT_TIMEOUT = 4.0
# 거래량 대비 순매수 비율이 이 값(3%)이면 가산점을 만점으로 준다.
FULL_BONUS_RATIO = 0.03


# ── 값 읽기 ───────────────────────────────────────────
def parse_quant(value: Any) -> float:
    """'+26,493' · '-191,833' · 191833 · None → float. 못 읽으면 0.0."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace(" ", "").replace("+", "")
    if not s or s in {"-", "N/A", "nan"}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _requests_text(url: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    """기본 HTTP 조회 — requests 가 없거나 실패하면 예외를 그대로 올린다(호출부가 잡는다)."""
    import requests  # 지역 import: 테스트는 fetch 를 주입해 네트워크를 쓰지 않는다

    res = requests.get(url, timeout=timeout, headers={"User-Agent": UA, "Accept": "application/json"})
    res.raise_for_status()
    return res.text


# ── 수급 한 종목 ──────────────────────────────────────
@dataclass
class SupplyInfo:
    """한 종목의 수급·거래상태 판정."""

    code: str = ""
    name: str = ""
    ok: bool = False                   # 데이터를 실제로 읽었는가
    source: str = ""                   # naver | demo | none
    days: int = 0                      # 합산에 쓴 영업일 수
    foreign_net: float = 0.0           # 외국인 순매매량 합계(주)
    organ_net: float = 0.0             # 기관 순매매량 합계(주)
    volume_sum: float = 0.0            # 같은 기간 거래량 합계(주)
    net_ratio: Optional[float] = None  # (외국인+기관) ÷ 거래량
    foreign_ratio: Optional[float] = None
    organ_ratio: Optional[float] = None
    verdict: str = "unknown"           # inflow | outflow | mixed | flat | unknown
    bonus: float = 0.0                 # 팩터 점수에 더할 가산점
    bonus_max: float = 8.0
    trading_ok: bool = True            # 거래정지 아님
    trading_note: str = ""             # '운영.Trading' 등
    reason: str = ""
    error: str = ""
    fetched_at: float = 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "ok": self.ok,
            "source": self.source,
            "days": self.days,
            "foreign_net": int(round(self.foreign_net)),
            "organ_net": int(round(self.organ_net)),
            "net_ratio": None if self.net_ratio is None else round(self.net_ratio * 100, 2),
            "verdict": self.verdict,
            "bonus": round(self.bonus, 1),
            "trading_ok": self.trading_ok,
            "trading_note": self.trading_note,
            "reason": self.reason,
            "error": self.error,
        }


def evaluate_supply(
    rows: Sequence[Dict[str, Any]],
    *,
    lookback_days: int = 5,
    bonus_max: float = 8.0,
    code: str = "",
    name: str = "",
) -> SupplyInfo:
    """일별 수급 행(최신 → 과거)으로 가산점을 계산한다(순수 함수 — 네트워크 없음).

    rows: [{'date': '20261214', 'foreign': -191833.0, 'organ': 26493.0, 'volume': 984121.0}, ...]
    """
    out = SupplyInfo(code=code, name=name, bonus_max=bonus_max)
    use = [r for r in list(rows or [])[: max(1, int(lookback_days))] if r is not None]
    if not use:
        out.reason = "수급 데이터 없음 — 판단 보류(통과)"
        return out

    foreign = sum(parse_quant(r.get("foreign")) for r in use)
    organ = sum(parse_quant(r.get("organ")) for r in use)
    volume = sum(max(0.0, parse_quant(r.get("volume"))) for r in use)
    ratio = ((foreign + organ) / volume) if volume > 0 else None

    if foreign > 0 and organ > 0:
        verdict = "inflow"
    elif foreign < 0 and organ < 0:
        verdict = "outflow"
    elif foreign > 0 or organ > 0:
        verdict = "mixed"
    else:
        verdict = "flat"

    bonus = 0.0
    if ratio is not None and ratio > 0 and verdict != "outflow":
        bonus = round(bonus_max * clamp(ratio / FULL_BONUS_RATIO, 0.0, 1.0), 1)

    word = {"inflow": "쌍끌이 순매수", "outflow": "쌍끌이 순매도", "mixed": "엇갈림", "flat": "중립"}[verdict]
    bits = [f"외국인 {foreign:+,.0f}주", f"기관 {organ:+,.0f}주", f"{len(use)}일 합계"]
    if ratio is not None:
        bits.append(f"거래량 대비 {ratio * 100:+.2f}%")
    reason = f"{word} · " + " · ".join(bits)
    if bonus:
        reason += f" → 가산 +{bonus:.1f}점"

    out.ok = True
    out.source = "naver"
    out.days = len(use)
    out.foreign_net = foreign
    out.organ_net = organ
    out.volume_sum = volume
    out.net_ratio = ratio
    out.foreign_ratio = (foreign / volume) if volume > 0 else None
    out.organ_ratio = (organ / volume) if volume > 0 else None
    out.verdict = verdict
    out.bonus = bonus
    out.reason = reason
    return out


def parse_naver_rows(payload: Any) -> List[Dict[str, Any]]:
    """네이버 `trend` 응답 → 최신 순 수급 행 목록."""
    rows: List[Dict[str, Any]] = []
    if not isinstance(payload, list):
        return rows
    for r in payload:
        if not isinstance(r, dict):
            continue
        rows.append(
            {
                "date": str(r.get("bizdate") or ""),
                "foreign": parse_quant(r.get("foreignerPureBuyQuant")),
                "organ": parse_quant(r.get("organPureBuyQuant")),
                "volume": max(0.0, parse_quant(r.get("accumulatedTradingVolume"))),
                "close": parse_quant(r.get("closePrice")),
            }
        )
    return rows


def trading_state(basic: Any) -> Tuple[bool, str]:
    """네이버 `basic` 응답 → (거래 가능한가, 표기).

    거래정지·투자경고로 주문이 안 받아지는 종목을 사려고 시도하면 그 사이클을 통째로 잃는다.
    """
    if not isinstance(basic, dict) or not basic:
        return True, ""
    status = str(basic.get("tradableStatus") or "").strip().lower()
    stop = basic.get("tradeStopType") or {}
    note = ""
    if isinstance(stop, dict):
        note = str(stop.get("text") or "")
    ok = status in ("", "tradable")
    if not ok and not note:
        note = status
    return ok, note


# ── 수급 조회기 (캐시 · 타임아웃) ─────────────────────
class SupplySource:
    """네이버 금융에서 수급·거래상태를 읽고 캐시한다.

    fetch: (url) → text. 기본은 requests. 테스트는 가짜 함수를 넣어 네트워크를 쓰지 않는다.
    """

    def __init__(
        self,
        fetch: Optional[Callable[[str], str]] = None,
        *,
        lookback_days: int = 5,
        bonus_max: float = 8.0,
        cache_seconds: float = 900.0,
        timeout: float = DEFAULT_TIMEOUT,
        check_trading_status: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch or (lambda url: _requests_text(url, timeout))
        self.lookback_days = max(1, int(lookback_days))
        self.bonus_max = float(bonus_max)
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.timeout = float(timeout)
        self.check_trading_status = bool(check_trading_status)
        self.clock = clock
        self._cache: Dict[str, Tuple[float, SupplyInfo]] = {}
        self.calls = 0
        self.errors = 0

    # ── 캐시 ──
    def cached(self, code: str, *, force: bool = False) -> Optional[SupplyInfo]:
        hit = self._cache.get(code)
        if hit is None or force:
            return None
        if (self.clock() - hit[0]) >= self.cache_seconds:
            return None
        return hit[1]

    def reset(self) -> None:
        self._cache.clear()

    # ── 조회 ──
    def get(self, code: str, *, name: str = "", force: bool = False) -> SupplyInfo:
        code = str(code or "").strip()
        if not code:
            return SupplyInfo(reason="종목코드 없음 — 판단 보류(통과)")
        cached = self.cached(code, force=force)
        if cached is not None:
            if name and not cached.name:
                cached.name = name
            return cached

        info = SupplyInfo(code=code, name=name, bonus_max=self.bonus_max)
        info.fetched_at = self.clock()
        try:
            self.calls += 1
            payload = json.loads(self._fetch(NAVER_TREND_URL.format(code=code)) or "[]")
            info = evaluate_supply(
                parse_naver_rows(payload),
                lookback_days=self.lookback_days,
                bonus_max=self.bonus_max,
                code=code,
                name=name,
            )
            info.fetched_at = self.clock()
        except Exception as e:  # noqa: BLE001 - 수급 조회 실패로 매매를 세우지 않는다
            self.errors += 1
            log.warning("수급 조회 실패 %s: %s", code, e)
            info.ok = False
            info.error = str(e)
            info.reason = f"수급 조회 실패({type(e).__name__}) — 판단 보류(통과)"
            self._cache[code] = (self.clock(), info)
            return info

        if self.check_trading_status:
            try:
                self.calls += 1
                basic = json.loads(self._fetch(NAVER_BASIC_URL.format(code=code)) or "{}")
                ok, note = trading_state(basic)
                info.trading_ok, info.trading_note = ok, note
                if not ok:
                    info.reason = (info.reason + " · " if info.reason else "") + f"거래상태 {note or '거래 불가'}"
            except Exception as e:  # noqa: BLE001 - 거래상태는 덤이다. 실패하면 모르는 채로 둔다
                log.debug("거래상태 조회 실패 %s: %s", code, e)

        self._cache[code] = (self.clock(), info)
        return info


# ── 공매도 주의 목록 ──────────────────────────────────
def _clean_code(raw: Any) -> str:
    code = "".join(ch for ch in str(raw or "").upper() if ch.isalnum())
    if len(code) == 7 and code.startswith("A"):
        code = code[1:]
    return code if len(code) == 6 else ""


@dataclass
class ShortsInfo:
    code: str = ""
    ratio: Optional[float] = None      # 공매도 비중(%)
    warn: bool = False                 # 경고만
    block: bool = False                # 진입 제외
    source: str = "none"               # manual | file | url | none
    reason: str = ""


class ShortsWatch:
    """공매도 과열·잔고 경고 종목 목록.

    무료 공개 API가 없으므로 세 가지 입력을 받는다.
      1. SHORTS_AVOID=001440:공매도잔고급증,005930  (직접 지정, 언제나 적용)
      2. SHORTS_DATA_FILE=shorts.json|shorts.csv      (KRX 정보데이터시스템에서 내려받은 파일)
      3. SHORTS_DATA_URL=https://...                  (같은 형식의 JSON — 호출 실패는 무시)
    데이터가 없으면 warn/block 모두 False — 막지 않고 '판단 보류'로 남긴다.
    """

    def __init__(
        self,
        manual: Optional[Dict[str, str]] = None,
        ratios: Optional[Dict[str, float]] = None,
        *,
        threshold: float = 10.0,
        avoid: bool = True,
        source: str = "manual",
        error: str = "",
    ) -> None:
        self.manual: Dict[str, str] = dict(manual or {})
        self.ratios: Dict[str, float] = dict(ratios or {})
        self.threshold = float(threshold)
        self.avoid = bool(avoid)
        self.source = source
        self.error = error

    # ── 만들기 ──
    @classmethod
    def parse_manual(cls, text: Any) -> Dict[str, str]:
        """'001440:사유, 005930' → {'001440': '사유', '005930': ''}."""
        out: Dict[str, str] = {}
        for token in str(text or "").replace("\n", ",").replace(";", ",").split(","):
            token = token.strip()
            if not token:
                continue
            code, _, why = token.partition(":")
            code = _clean_code(code)
            if code:
                out[code] = why.strip()[:40]
        return out

    @classmethod
    def parse_data(cls, raw: Any) -> Dict[str, float]:
        """JSON(dict 또는 list[{code,ratio}]) · CSV('code,ratio' 줄) → {code: ratio}."""
        out: Dict[str, float] = {}
        if raw is None:
            return out
        if isinstance(raw, dict):
            for k, v in raw.items():
                code = _clean_code(k)
                if code:
                    out[code] = parse_quant(v if not isinstance(v, dict) else v.get("ratio"))
            return out
        if isinstance(raw, list):
            for row in raw:
                if isinstance(row, dict):
                    code = _clean_code(row.get("code") or row.get("symbol") or row.get("종목코드"))
                    if code:
                        out[code] = parse_quant(row.get("ratio") or row.get("공매도비중") or row.get("value"))
            return out
        text = str(raw)
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("\t", ",").split(",")]
            if len(parts) < 2:
                continue
            code = _clean_code(parts[0])
            if not code:
                continue                      # 머리글('종목코드,공매도비중')은 여기서 걸러진다
            out[code] = parse_quant(parts[1])
        return out

    @classmethod
    def from_settings(cls, settings, fetch: Optional[Callable[[str], str]] = None) -> "ShortsWatch":
        manual = cls.parse_manual(getattr(settings, "shorts_avoid", "") or "")
        ratios: Dict[str, float] = {}
        source = "manual" if manual else "none"
        error = ""
        path = str(getattr(settings, "shorts_data_file", "") or "").strip()
        if path:
            try:
                raw = Path(path).read_text(encoding="utf-8")
                ratios = cls.parse_data(raw if not path.lower().endswith(".json") else json.loads(raw))
                source = "file"
            except Exception as e:  # noqa: BLE001 - 파일이 없거나 깨져도 막지 않는다
                error = f"{Path(path).name}: {e}"
                log.warning("공매도 데이터 파일을 읽지 못했습니다 — %s", error)
        url = str(getattr(settings, "shorts_data_url", "") or "").strip()
        if url and not ratios:
            try:
                raw = (fetch or _requests_text)(url)
                ratios = cls.parse_data(json.loads(raw))
                source = "url"
            except Exception as e:  # noqa: BLE001
                error = f"{url}: {e}"
                log.warning("공매도 데이터 URL 조회 실패 — %s", error)
        return cls(
            manual=manual,
            ratios=ratios,
            threshold=float(getattr(settings, "shorts_max_ratio", 10.0) or 10.0),
            avoid=bool(getattr(settings, "shorts_avoid_enabled", True)),
            source=source,
            error=error,
        )

    # ── 판정 ──
    @property
    def enabled(self) -> bool:
        return bool(self.manual or self.ratios or self.error)

    def check(self, code: str, name: str = "") -> ShortsInfo:
        code = _clean_code(code)
        info = ShortsInfo(code=code)
        if not code:
            return info
        if code in self.manual:
            why = self.manual[code] or "공매도 주의 직접 지정"
            info.warn = True
            info.source = "manual"
            info.reason = why
            if self.avoid:
                info.block = True
                info.reason = f"공매도 주의(직접 지정) — {why}"
            return info
        ratio = self.ratios.get(code)
        if ratio is None:
            return info
        info.ratio = float(ratio)
        info.source = self.source
        if ratio >= self.threshold:
            info.warn = True
            info.block = self.avoid
            info.reason = f"공매도 비중 {ratio:.1f}% ≥ 기준 {self.threshold:.1f}%"
        else:
            info.reason = f"공매도 비중 {ratio:.1f}% < 기준 {self.threshold:.1f}%"
        return info

    def summary(self) -> str:
        if not self.manual and not self.ratios:
            base = "판단 보류 — 공매도 자료 없음(SHORTS_AVOID·SHORTS_DATA_FILE·SHORTS_DATA_URL)"
            if self.error:
                base += f" · 마지막 오류: {self.error}"
            return base
        return (f"{len(self.manual)}종목 직접 지정 · 비중 자료 {len(self.ratios)}종목({self.source}) · "
                f"기준 {self.threshold:.1f}% 이상 {'제외' if self.avoid else '경고만'}")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.manual or self.ratios),
            "manual": len(self.manual),
            "data": len(self.ratios),
            "source": self.source,
            "threshold": self.threshold,
            "avoid": self.avoid,
            "error": self.error,
        }


# ── 데모 (오프라인) ───────────────────────────────────
class DemoSupply:
    """`--demo` 에서 네트워크 없이 같은 표를 그리기 위한 결정적 가짜 수급.

    같은 종목코드는 언제나 같은 값이 나온다. 실제 수급이 아니다(화면·CLI 에 '가상' 표기).
    """

    source = "demo"

    def __init__(self, lookback_days: int = 5, bonus_max: float = 8.0) -> None:
        self.lookback_days = max(1, int(lookback_days))
        self.bonus_max = float(bonus_max)
        self.calls = 0
        self.errors = 0

    def reset(self) -> None:
        pass

    def get(self, code: str, *, name: str = "", force: bool = False) -> SupplyInfo:
        self.calls += 1
        h = 2166136261
        for ch in str(code):
            h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
        rnd = (h % 10_000) / 10_000.0
        volume = 400_000 + (h % 900_000)
        tilt = (rnd - 0.45) * 2.0                     # -0.9 ~ +1.1
        foreign = volume * 0.04 * tilt * self.lookback_days
        organ = volume * 0.02 * ((rnd * 7 % 1) - 0.4) * self.lookback_days
        rows = [
            {"date": f"demo{i}", "foreign": foreign / self.lookback_days,
             "organ": organ / self.lookback_days, "volume": float(volume)}
            for i in range(self.lookback_days)
        ]
        info = evaluate_supply(rows, lookback_days=self.lookback_days, bonus_max=self.bonus_max,
                               code=code, name=name)
        info.source = "demo"
        info.reason = "[가상] " + info.reason
        return info
