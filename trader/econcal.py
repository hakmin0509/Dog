"""경제캘린더 변동성 주의 — FOMC·미 CPI·고용보고서·한은 금통위 날은 다르게 산다.

왜 필요한가
- 단타 규칙(눌림 매수·익절 +3%·손절 −2%)은 **평소 변동성**을 전제로 만든 값이다. FOMC 발표 다음 날,
  미국 CPI·고용보고서 발표일에는 같은 종목이 하루 5~10%씩 흔들려 손절선이 그냥 스쳐 지나간다.
- 15 인베스팅닷컴 경제캘린더 · 13 한국은행 ECOS · 14 FRED 가 알려 주는 것이 이 일정이다. 여기서는
  **날짜만** 내장해 두고(무료 API·키 없이도 동작), 그날의 행동을 정한다.

내장 일정 (2026-11 ~ 2027-12)
- FOMC: 미국 발표일 다음 날이 한국 거래일이다(미 동부 14:00 = 한국 04:00). 발표 다음 날을 'high'로 둔다.
  출처: federalreserve.gov FOMC meeting calendars (2026·2027 확정 일정, 2026-12-09 최종 갱신 확인)
- 미국 CPI: 미 동부 08:30 = 한국 22:30 → **다음 한국 거래일**이 반응일. 출처: bls.gov CPI release schedule
- 미국 고용보고서(Employment Situation): 같은 규칙. 출처: bls.gov release schedule
- 한국은행 금통위(통화정책방향 결정회의): 결정이 09시~10시에 나므로 **당일**이 반응일.
  출처: bok.or.kr 2026·2027년 금융통화위원회 정기회의 일정
- 한국은행 금융안정회의·선물옵션 동시만기(3·6·9·12월 둘째 목요일): 'mid' — 경고만.

확장
- `ECON_EVENTS=2026-12-16:FOMC:high,2027-01-05:미국 ISM` 처럼 덧붙일 수 있다(날짜:이름[:high|mid]).
- 내장 일정이 끝난 뒤(2028년 이후)에는 `ECON_EVENTS` 로 채우거나 파일을 새로 만들면 된다.
  범위를 벗어나면 status.json 과 `--signal` 이 "일정 범위를 벗어났다"고 알린다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

HIGH = "high"
MID = "mid"
LEVEL_ORDER = {MID: 1, HIGH: 2}


@dataclass(frozen=True)
class EconEvent:
    date: str            # YYYY-MM-DD (한국 거래일 기준)
    label: str
    level: str = HIGH
    source: str = ""

    def as_dict(self) -> Dict[str, str]:
        return {"date": self.date, "label": self.label, "level": self.level,
                "source": self.source}


# ── 내장 일정 ─────────────────────────────────────────
_BASE: Tuple[Tuple[str, str, str, str], ...] = (
    # (한국 거래일, 이름, 수준, 출처)
    # ── FOMC (미국 발표 다음 날) ──
    ("2026-01-29", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2026-03-19", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2026-04-30", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2026-06-18", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2026-07-30", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2026-09-17", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2026-10-29", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2026-12-10", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2027-01-28", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2027-03-18", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2027-04-29", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2027-06-10", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2027-07-29", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2027-09-16", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    ("2027-10-28", "FOMC 금리 결정", HIGH, "federalreserve.gov"),
    ("2027-11-18", "FOMC 금리 결정·전망", HIGH, "federalreserve.gov"),
    # ── 미국 CPI (발표 다음 한국 거래일) ──
    ("2026-11-11", "미국 CPI", HIGH, "bls.gov"),
    ("2026-12-11", "미국 CPI", HIGH, "bls.gov"),
    ("2027-01-14", "미국 CPI", HIGH, "bls.gov"),
    ("2027-02-12", "미국 CPI", HIGH, "bls.gov"),
    ("2027-03-11", "미국 CPI", HIGH, "bls.gov"),
    ("2027-04-14", "미국 CPI", HIGH, "bls.gov"),
    ("2027-05-13", "미국 CPI", HIGH, "bls.gov"),
    ("2027-06-11", "미국 CPI", HIGH, "bls.gov"),
    ("2027-07-15", "미국 CPI", HIGH, "bls.gov"),
    ("2027-08-12", "미국 CPI", HIGH, "bls.gov"),
    ("2027-09-15", "미국 CPI", HIGH, "bls.gov"),
    ("2027-10-15", "미국 CPI", HIGH, "bls.gov"),
    ("2027-11-11", "미국 CPI", HIGH, "bls.gov"),
    ("2027-12-13", "미국 CPI", HIGH, "bls.gov"),
    # ── 미국 고용보고서 (발표 다음 한국 거래일) ──
    ("2026-12-07", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-01-11", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-02-08", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-03-08", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-04-05", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-05-10", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-06-07", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-07-05", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-08-09", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-09-06", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-10-11", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-11-08", "미국 고용보고서", HIGH, "bls.gov"),
    ("2027-12-06", "미국 고용보고서", HIGH, "bls.gov"),
    # ── 한국은행 금융통화위원회 (당일) ──
    ("2026-01-15", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-02-26", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-04-10", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-05-28", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-07-16", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-08-27", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-10-22", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2026-11-26", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-01-14", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-02-25", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-04-09", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-05-27", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-07-15", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-08-26", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-10-15", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    ("2027-11-25", "한은 금통위 기준금리", HIGH, "bok.or.kr"),
    # ── 한은 금융안정회의 (금리 결정 없음) ──
    ("2026-03-26", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2026-06-24", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2026-09-22", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2026-12-23", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2027-03-25", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2027-06-23", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2027-09-23", "한은 금융안정회의", MID, "bok.or.kr"),
    ("2027-12-23", "한은 금융안정회의", MID, "bok.or.kr"),
)


def _parse_date(text: str) -> Optional[date]:
    try:
        return date.fromisoformat(str(text).strip()[:10])
    except (TypeError, ValueError):
        return None


def quarterly_expiry(years: Iterable[int]) -> List[EconEvent]:
    """선물·옵션 동시만기 — 3·6·9·12월의 **둘째 목요일**(한국 거래소 규칙)."""
    out: List[EconEvent] = []
    for year in years:
        for month in (3, 6, 9, 12):
            first = date(year, month, 1)
            offset = (3 - first.weekday()) % 7          # 목요일(3)까지 남은 날
            d = first + timedelta(days=offset + 7)      # 둘째 목요일
            out.append(EconEvent(d.isoformat(), "선물옵션 동시만기", MID, "KRX 규칙"))
    return out


def parse_extra(text: Any, default_level: str = HIGH) -> List[EconEvent]:
    """ECON_EVENTS='2026-12-16:FOMC:high,2027-01-05:미국 ISM' → 일정 목록."""
    out: List[EconEvent] = []
    for token in str(text or "").replace("\n", ",").replace(";", ",").split(","):
        token = token.strip()
        if not token:
            continue
        parts = [p.strip() for p in token.split(":")]
        when = _parse_date(parts[0])
        if when is None:
            continue
        label = parts[1] if len(parts) > 1 and parts[1] else "직접 추가 일정"
        level = parts[2].lower() if len(parts) > 2 and parts[2] else default_level
        if level not in (HIGH, MID):
            level = default_level
        out.append(EconEvent(when.isoformat(), label, level, "ECON_EVENTS"))
    return out


def default_events(extra_text: Any = "", years: Sequence[int] = (2026, 2027)) -> List[EconEvent]:
    """내장 일정 + 동시만기 + 직접 추가분 (날짜순)."""
    events = [EconEvent(d, label, level, src) for d, label, level, src in _BASE]
    events.extend(quarterly_expiry(years))
    events.extend(parse_extra(extra_text))
    events.sort(key=lambda e: (e.date, -LEVEL_ORDER.get(e.level, 1), e.label))
    return events


def coverage(events: Sequence[EconEvent]) -> Tuple[str, str]:
    dates = [e.date for e in events if _parse_date(e.date)]
    if not dates:
        return "", ""
    return min(dates), max(dates)


def next_weekday(d: date) -> date:
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


# ── 판정 ─────────────────────────────────────────────
@dataclass
class EconDecision:
    """오늘이 변동성 주의일인가 — 화면·로그·status.json 에 그대로 싣는다."""

    enabled: bool = False
    caution: bool = False
    level: str = ""                     # high | mid | ""
    action: str = "warn"                # warn | reduce | hold
    size_factor: float = 1.0            # reduce 면 0.5 같은 값, hold 면 0.0
    blocked: bool = False               # 신규 진입 보류
    today: str = ""
    events: List[EconEvent] = field(default_factory=list)        # 오늘 일정
    upcoming: List[EconEvent] = field(default_factory=list)      # 3일 안 일정
    reason: str = ""
    coverage_from: str = ""
    coverage_to: str = ""
    out_of_range: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "caution": self.caution,
            "level": self.level,
            "action": self.action,
            "size_factor": round(self.size_factor, 2),
            "blocked": self.blocked,
            "today": self.today,
            "events": [e.as_dict() for e in self.events],
            "upcoming": [e.as_dict() for e in self.upcoming],
            "reason": self.reason,
            "coverage": [self.coverage_from, self.coverage_to],
            "out_of_range": self.out_of_range,
        }


ACTION_LABEL = {"warn": "경고만", "reduce": "비중 축소", "hold": "신규 진입 보류"}


def evaluate(
    now: Optional[date] = None,
    events: Optional[Sequence[EconEvent]] = None,
    *,
    enabled: bool = True,
    action: str = "warn",
    reduce_pct: float = 50.0,
    prev_day: bool = True,
    lookahead_days: int = 3,
) -> EconDecision:
    """오늘(한국 거래일)의 변동성 주의 상태를 판정한다(순수 함수 — 네트워크 없음)."""
    today = now or date.today()
    evs = list(events if events is not None else default_events())
    action = action if action in ACTION_LABEL else "warn"
    out = EconDecision(enabled=bool(enabled), today=today.isoformat(), action=action)
    out.coverage_from, out.coverage_to = coverage(evs)
    if out.coverage_to and today.isoformat() > out.coverage_to:
        out.out_of_range = True

    if not enabled:
        out.reason = "경제캘린더 필터 꺼짐"
        return out

    iso = today.isoformat()
    today_evs = [e for e in evs if e.date == iso]
    nxt = next_weekday(today)
    soon = []
    cursor = today
    for _ in range(max(0, int(lookahead_days))):
        cursor = next_weekday(cursor)
        soon.extend([e for e in evs if e.date == cursor.isoformat()])
    out.events = today_evs
    out.upcoming = soon

    tomorrow_evs = [e for e in evs if e.date == nxt.isoformat()]
    prev_caution = bool(prev_day and tomorrow_evs)

    if today_evs:
        out.caution = True
        out.level = HIGH if any(e.level == HIGH for e in today_evs) else MID
        names = " · ".join(e.label for e in today_evs[:3])
        if out.level == HIGH:
            out.action = action
            if action == "hold":
                out.blocked = True
                out.size_factor = 0.0
                out.reason = f"변동성 주의일 — {names} · 오늘은 신규 진입 보류"
            elif action == "reduce":
                factor = max(0.1, min(1.0, float(reduce_pct) / 100.0))
                out.size_factor = factor
                out.reason = f"변동성 주의일 — {names} · 1회 매수 {factor * 100:.0f}%로 축소"
            else:
                out.reason = f"변동성 주의일 — {names} · 경고만(진입은 그대로)"
        else:
            out.action = "warn"
            out.reason = f"변동성 주의(중간) — {names} · 경고만"
    elif prev_caution:
        out.caution = True
        out.level = MID
        out.action = "warn"
        names = " · ".join(e.label for e in tomorrow_evs[:3])
        out.reason = f"내일 {names} — 오늘 진입은 경고(지난밤 변동성 대비)"
    else:
        out.reason = "오늘·내일 주요 지표 일정 없음"
    return out


def calendar_lines(decision: EconDecision, limit: int = 4) -> List[str]:
    """CLI 출력용 한 줄 목록."""
    lines: List[str] = []
    if decision.events:
        for e in decision.events[:limit]:
            lines.append(f"오늘 · {e.label} ({e.level})")
    for e in decision.upcoming[:limit]:
        lines.append(f"{e.date} · {e.label} ({e.level})")
    return lines
