"""안전장치 묶음 — 수급(①) · DART 악재 공시(②) · 경제캘린더(③).

세 가지는 서로 다른 곳에서 오지만 결정은 하나로 모아야 한다.
- 스캐너: 종목마다 `check_symbol()` — 공시·거래정지·공매도로 **제외**할지, 수급 **가산점**을 얼마 줄지.
- 엔진: 진입 순간 `check_entry()` — 지금 사도 되는지(공시 차단), 오늘 비중을 줄일지(경제캘린더).

원칙은 진입 필터 3종과 같다.
- 외부 조회가 실패하면 **막지 않고 통과**시키되, 그 사실을 reason·status.json 에 남긴다.
- 청산은 이 묶음이 막지 않는다. 보유 중이면 익절·손절·트레일링·장마감 청산이 그대로 돈다.
- 모든 조회는 캐시를 거치고 타임아웃이 있다 — API 한 번 끊겼다고 매매 루프를 세우지 않는다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

try:  # 패키지 실행과 단독 실행을 모두 지원
    from .disclosure import DemoDisclosure, DisclosureInfo, DartDisclosure, parse_block_list
    from .econcal import ACTION_LABEL, EconDecision, EconEvent, default_events, evaluate as econ_evaluate
    from .supply import DemoSupply, ShortsInfo, ShortsWatch, SupplyInfo, SupplySource
except ImportError:  # pragma: no cover - 단독 실행 경로
    from disclosure import DemoDisclosure, DisclosureInfo, DartDisclosure, parse_block_list
    from econcal import ACTION_LABEL, EconDecision, EconEvent, default_events, evaluate as econ_evaluate
    from supply import DemoSupply, ShortsInfo, ShortsWatch, SupplyInfo, SupplySource

log = logging.getLogger("dog.guards")


@dataclass
class SymbolGuard:
    """한 종목의 안전장치 판정 — 스캐너 표 한 줄에 그대로 실린다."""

    code: str = ""
    name: str = ""
    ok: bool = True
    code_name: str = "pass"          # pass | disclosure_fail | shorts_fail | trading_halt
    reason: str = ""
    bonus: float = 0.0               # 팩터 점수에 더할 수급 가산점
    supply: Optional[SupplyInfo] = None
    disclosure: Optional[DisclosureInfo] = None
    shorts: Optional[ShortsInfo] = None

    @property
    def label(self) -> str:
        return f"{self.name}({self.code})" if self.name else self.code

    @property
    def supply_label(self) -> str:
        if self.supply is None or not self.supply.ok:
            return "—"
        s = self.supply
        tag = {"inflow": "순매수", "outflow": "순매도", "mixed": "엇갈림", "flat": "중립"}.get(s.verdict, "—")
        return f"{tag} {s.bonus:+.1f}" if s.bonus else tag

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code_name,
            "reason": self.reason,
            "bonus": round(self.bonus, 1),
            "supply": self.supply.as_dict() if self.supply else None,
            "disclosure": self.disclosure.as_dict() if self.disclosure else None,
            "shorts": (self.shorts.reason if self.shorts else ""),
        }


@dataclass
class GuardDecision:
    """진입 순간의 판정 — 엔진의 _entry_gate 가 쓴다."""

    ok: bool = True
    blocked: bool = False
    code: str = "off"                # off | pass | disclosure_block | shorts_block | trading_halt | econ_hold
    reason: str = ""
    size_factor: float = 1.0         # 1.0 그대로, 0.5 절반, 0.0 불가
    econ: Optional[EconDecision] = None
    symbol: Optional[SymbolGuard] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "blocked": self.blocked,
            "code": self.code,
            "reason": self.reason,
            "size_factor": round(self.size_factor, 2),
            "econ": self.econ.as_dict() if self.econ else None,
            "symbol": self.symbol.as_dict() if self.symbol else None,
        }


class GuardSet:
    """수급 · 공시 · 공매도 · 경제캘린더를 한 곳에서 판정한다."""

    def __init__(
        self,
        *,
        supply: Any = None,                 # SupplySource | DemoSupply | None
        disclosure: Any = None,             # DartDisclosure | DemoDisclosure | None
        shorts: Optional[ShortsWatch] = None,
        events: Optional[Sequence[EconEvent]] = None,
        econ_enabled: bool = True,
        econ_action: str = "warn",
        econ_reduce_pct: float = 50.0,
        econ_prev_day: bool = True,
        supply_enabled: bool = True,
        disclosure_enabled: bool = True,
        shorts_enabled: bool = True,
        today: Optional[Callable[[], date]] = None,
    ) -> None:
        self.supply = supply
        self.disclosure = disclosure
        self.shorts = shorts or ShortsWatch()
        self.events = list(events) if events is not None else default_events()
        self.econ_enabled = bool(econ_enabled)
        self.econ_action = econ_action if econ_action in ACTION_LABEL else "warn"
        self.econ_reduce_pct = float(econ_reduce_pct)
        self.econ_prev_day = bool(econ_prev_day)
        self.supply_enabled = bool(supply_enabled)
        self.disclosure_enabled = bool(disclosure_enabled)
        self.shorts_enabled = bool(shorts_enabled)
        self._today = today or date.today
        self._econ: Optional[EconDecision] = None
        self._econ_day: str = ""

    # ── 경제캘린더 (하루 한 번) ──
    def econ(self, now: Optional[date] = None, force: bool = False) -> EconDecision:
        when = now or self._today()
        key = when.isoformat()
        if self._econ is not None and self._econ_day == key and not force:
            return self._econ
        self._econ = econ_evaluate(
            when,
            self.events,
            enabled=self.econ_enabled,
            action=self.econ_action,
            reduce_pct=self.econ_reduce_pct,
            prev_day=self.econ_prev_day,
        )
        self._econ_day = key
        return self._econ

    # ── 한 종목 ──
    def check_symbol(self, code: str, name: str = "", *, force: bool = False) -> SymbolGuard:
        g = SymbolGuard(code=str(code or ""), name=name)
        if self.disclosure is not None and self.disclosure_enabled:
            try:
                info = self.disclosure.check(code, name, force=force)
                g.disclosure = info
                if info.block:
                    g.ok = False
                    g.code_name = "disclosure_fail"
                    g.reason = info.reason
            except Exception as e:  # noqa: BLE001 - 공시 조회 실패로 후보를 버리지 않는다
                log.warning("공시 확인 실패 %s: %s", code, e)
                g.disclosure = DisclosureInfo(code=code, name=name, reason=f"확인 실패({e})")
        if not g.ok:
            return g

        if self.shorts_enabled:
            try:
                sh = self.shorts.check(code, name)
                g.shorts = sh
                if sh.block:
                    g.ok = False
                    g.code_name = "shorts_fail"
                    g.reason = sh.reason
                    return g
                if sh.warn and sh.reason:
                    g.reason = sh.reason
            except Exception as e:  # noqa: BLE001
                log.debug("공매도 확인 실패 %s: %s", code, e)

        if self.supply is not None and self.supply_enabled:
            try:
                info = self.supply.get(code, name=name, force=force)
                g.supply = info
                g.bonus = float(info.bonus or 0.0)
                if not getattr(info, "trading_ok", True):
                    g.ok = False
                    g.code_name = "trading_halt"
                    g.reason = f"거래상태 {info.trading_note or '거래 불가'} — 오늘 주문을 받지 않는 종목"
                    return g
                if info.ok:
                    g.reason = (g.reason + " · " if g.reason else "") + info.reason
            except Exception as e:  # noqa: BLE001
                log.warning("수급 확인 실패 %s: %s", code, e)
        return g

    # ── 진입 순간 ──
    def check_entry(
        self,
        code: str,
        name: str = "",
        now: Optional[date] = None,
        *,
        force: bool = False,
    ) -> GuardDecision:
        d = GuardDecision()
        g = self.check_symbol(code, name, force=force)
        d.symbol = g
        econ = self.econ(now)
        d.econ = econ

        if not g.ok:
            d.ok = False
            d.blocked = True
            d.code = g.code_name
            d.reason = g.reason
            return d

        if econ.blocked:
            d.ok = False
            d.blocked = True
            d.code = "econ_hold"
            d.reason = econ.reason
            return d

        if econ.caution and econ.size_factor < 1.0:
            d.size_factor = econ.size_factor

        bits = []
        if g.reason:
            bits.append(g.reason)
        if econ.caution:
            bits.append(econ.reason)
        if g.bonus:
            bits.append(f"수급 가산 +{g.bonus:.1f}점")
        d.code = "pass" if (bits) else "pass"
        d.reason = " · ".join(bits) if bits else "안전장치 통과"
        return d

    # ── 상태 ──
    def as_dict(self) -> Dict[str, Any]:
        econ = self.econ()
        supply_state: Dict[str, Any] = {"enabled": bool(self.supply is not None and self.supply_enabled)}
        if self.supply is not None:
            supply_state.update({
                "source": getattr(self.supply, "source", "naver"),
                "lookback_days": getattr(self.supply, "lookback_days", None),
                "bonus_max": getattr(self.supply, "bonus_max", None),
                "cached": len(getattr(self.supply, "_cache", {}) or {}),
                "errors": getattr(self.supply, "errors", 0),
            })
        return {
            "supply": supply_state,
            "shorts": self.shorts.as_dict(),
            "disclosure": (self.disclosure.as_dict() if hasattr(self.disclosure, "as_dict")
                           else {"enabled": bool(self.disclosure)}),
            "econ": econ.as_dict(),
        }


# ── 설정에서 만들기 ───────────────────────────────────
def guard_settings(settings) -> Dict[str, Any]:
    """Settings 에서 안전장치 파라미터만 뽑는다(엔진·봇·테스트 공용)."""
    return dict(
        supply_enabled=bool(getattr(settings, "supply_filter_enabled", True)),
        disclosure_enabled=bool(getattr(settings, "dart_filter_enabled", True)),
        shorts_enabled=bool(getattr(settings, "shorts_avoid_enabled", True)),
        econ_enabled=bool(getattr(settings, "econ_filter_enabled", True)),
        econ_action=str(getattr(settings, "econ_caution_action", "warn") or "warn"),
        econ_reduce_pct=float(getattr(settings, "econ_reduce_pct", 50.0) or 50.0),
        econ_prev_day=bool(getattr(settings, "econ_prev_day", True)),
        bonus_max=float(getattr(settings, "supply_bonus_points", 8.0) or 0.0),
        lookback_days=int(getattr(settings, "supply_lookback_days", 5) or 5),
        supply_cache_seconds=float(getattr(settings, "supply_cache_seconds", 900.0) or 0.0),
        guard_timeout=float(getattr(settings, "guard_timeout_seconds", 4.0) or 4.0),
        check_trading_status=bool(getattr(settings, "supply_check_trading_status", True)),
        dart_key=str(getattr(settings, "dart_api_key", "") or ""),
        dart_lookback_days=int(getattr(settings, "dart_lookback_days", 7) or 7),
        dart_cache_seconds=float(getattr(settings, "dart_cache_seconds", 1800.0) or 0.0),
        disclosure_block=str(getattr(settings, "disclosure_block", "") or ""),
        shorts_threshold=float(getattr(settings, "shorts_max_ratio", 10.0) or 10.0),
        shorts_avoid=bool(getattr(settings, "shorts_avoid_enabled", True)),
        econ_events_text=str(getattr(settings, "econ_events", "") or ""),
        state_dir=str(getattr(settings, "state_dir", "state") or "state"),
    )


def build_guards(settings, demo: bool = False, fetch: Optional[Callable[[str], str]] = None) -> GuardSet:
    """Settings 로 안전장치 묶음을 만든다.

    demo 면 네트워크를 쓰지 않는다 — 수급은 결정적 가상값, 공시는 수동 목록, 경제캘린더는 내장 일정.
    """
    p = guard_settings(settings)
    state_dir = Path(p["state_dir"])
    events = default_events(p["econ_events_text"])

    if demo:
        supply: Any = DemoSupply(p["lookback_days"], p["bonus_max"]) if p["supply_enabled"] else None
        disclosure: Any = DemoDisclosure(parse_block_list(p["disclosure_block"])) if p["disclosure_enabled"] else None
        shorts = ShortsWatch(manual=ShortsWatch.parse_manual(getattr(settings, "shorts_avoid", "")),
                             threshold=p["shorts_threshold"], avoid=p["shorts_avoid"])
    else:
        supply = (SupplySource(
            fetch,
            lookback_days=p["lookback_days"],
            bonus_max=p["bonus_max"],
            cache_seconds=p["supply_cache_seconds"],
            timeout=p["guard_timeout"],
            check_trading_status=p["check_trading_status"],
        ) if p["supply_enabled"] else None)
        disclosure = (DartDisclosure(
            p["dart_key"],
            fetch=fetch,
            corp_map_file=state_dir / "dart_corp.json",
            lookback_days=p["dart_lookback_days"],
            cache_seconds=p["dart_cache_seconds"],
            timeout=p["guard_timeout"],
            block_list=parse_block_list(p["disclosure_block"]),
        ) if p["disclosure_enabled"] else None)
        shorts = ShortsWatch.from_settings(settings, fetch=fetch)

    return GuardSet(
        supply=supply,
        disclosure=disclosure,
        shorts=shorts,
        events=events,
        econ_enabled=p["econ_enabled"],
        econ_action=p["econ_action"],
        econ_reduce_pct=p["econ_reduce_pct"],
        econ_prev_day=p["econ_prev_day"],
        supply_enabled=p["supply_enabled"],
        disclosure_enabled=p["disclosure_enabled"],
        shorts_enabled=p["shorts_enabled"],
    )
