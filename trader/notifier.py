"""텔레그램 매매 알림 — 봇이 보내는 알림 문구를 만들고 전송한다.

원칙
1. 매매를 절대 막지 않는다 — 토큰·Chat ID 가 없거나, 네트워크·HTTP 오류가 나도
   예외를 삼키고 로그만 남긴다. 봇은 그대로 돈다.
2. 공개 저장소이므로 토큰과 Chat ID 는 코드·예시·문서에 적지 않고 .env 에서만 읽는다.
3. 메시지 머리에 [모의] / [실전] 을 붙여 어느 계좌의 일인지 먼저 보인다.
   [실전] 은 DRY_RUN=false 이고 TOSS_LIVE_ORDERS=true 인, 실제 주문이 나가는 상태에서만.
4. TELEGRAM_ENABLED=true 여도 TELEGRAM_BOT_TOKEN · TELEGRAM_CHAT_ID 중 하나라도 비어 있으면
   조용히 꺼진다(경고·오류 없음).

전송은 표준 라이브러리 urllib 만 쓴다(추가 의존성 없음). Telegram Bot API
`https://api.telegram.org/bot<TOKEN>/sendMessage` 에 JSON 으로 POST 하고 timeout 은 5초.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any, Callable, List, Optional

log = logging.getLogger("dog.notifier")

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
DEFAULT_TIMEOUT = 5.0


def won(value: Any) -> str:
    """'26,000원' — 알림 문구용 금액."""
    try:
        return f"{int(round(float(value))):,}원"
    except (TypeError, ValueError):
        return "0원"


def mode_tag(settings: Any) -> str:
    """메시지 머리 태그 — 실주문이 나가는 상태(DRY_RUN=false + TOSS_LIVE_ORDERS=true)만 [실전]."""
    live = bool(getattr(settings, "live_orders", False)) or (
        not bool(getattr(settings, "dry_run", True))
        and bool(getattr(settings, "live_orders_flag", False))
    )
    return "[실전]" if live else "[모의]"


def sell_kind_label(code: str = "", reason: str = "", partial_pct: float = 3.0) -> str:
    """엔진의 매도 코드·사유를 텔레그램에 보여 줄 짧은 구분으로 바꾼다."""
    c = (code or "").strip().upper()
    r = reason or ""
    if c == "PARTIAL_TP" or "[PARTIAL_TP]" in r or "절반" in r:
        pct = f"{float(partial_pct):g}"
        return f"+{pct}% 절반익절"
    if c == "TRAIL" or "트레일링" in r:
        return "트레일링 익절"
    if c == "BREAKEVEN" or "본전" in r:
        return "본전 보호"
    if c == "SL" or "손절" in r:
        return "손절"
    if c == "TP" or "익절" in r:
        return "익절"
    if c == "TIME" or "시간 청산" in r:
        return "시간 청산"
    if c == "CLOSE" or "장 마감" in r or "장마감" in r:
        return "장마감 청산"
    if c == "KILL" or "킬스위치" in r:
        return "킬스위치 청산"
    return r or c or "매도"


class TelegramNotifier:
    """텔레그램 sendMessage 클라이언트 — 실패해도 예외를 밖으로 던지지 않는다."""

    def __init__(
        self,
        token: str = "",
        chat_id: str = "",
        *,
        enabled: bool = True,
        live: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        opener: Optional[Callable[..., Any]] = None,
        logger: Optional[logging.Logger] = None,
    ):
        self.token = str(token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.enabled = bool(enabled)
        self.live = bool(live)
        self.timeout = float(timeout)
        self._opener = opener or urllib.request.urlopen
        self.log = logger or log

    # ── 상태 ─────────────────────────────────────────
    @property
    def tag(self) -> str:
        return "[실전]" if self.live else "[모의]"

    @property
    def configured(self) -> bool:
        """토큰과 Chat ID 가 모두 있는가."""
        return bool(self.token and self.chat_id)

    @property
    def active(self) -> bool:
        """실제로 알림을 보내는 상태인가 — 켜짐 스위치 + 토큰 + Chat ID."""
        return bool(self.enabled and self.configured)

    # ── 전송 ─────────────────────────────────────────
    def send(self, text: str) -> bool:
        """메시지 1통. 실패(미설정·네트워크·HTTP)는 삼키고 False 만 돌려준다."""
        if not self.active:
            self.log.debug("텔레그램 알림 꺼짐(토큰·Chat ID 없음 또는 TELEGRAM_ENABLED=false) — 건너뜀")
            return False
        body = json.dumps(
            {"chat_id": self.chat_id, "text": str(text), "disable_web_page_preview": True},
            ensure_ascii=False,
        ).encode("utf-8")
        url = TELEGRAM_API.format(token=self.token)
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            resp = self._opener(req, timeout=self.timeout)
            try:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                try:
                    status = int(status or 0)
                except (TypeError, ValueError):
                    status = 0
                if status >= 400:
                    self.log.warning("텔레그램 알림 HTTP %s — 무시하고 계속", status)
                    return False
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
            return True
        except Exception as e:  # noqa: BLE001 — 알림 실패로 매매를 세우지 않는다
            self.log.warning("텔레그램 알림 실패(무시): %s", e)
            return False

    # ── 메시지 문구 ──────────────────────────────────
    def start_message(
        self,
        mode_label: str,
        *,
        dry_run: bool = True,
        live_orders_flag: bool = False,
        watch_count: int = 0,
        scanner: bool = True,
        per_order_krw: int = 0,
        daily_limit_krw: int = 0,
        strategy_label: str = "",
        symbol_label: str = "",
    ) -> str:
        short = "실전" if self.live else "모의"
        mode_text = mode_label if str(mode_label or "").startswith(short) else f"{short} ({mode_label})"
        if scanner and watch_count:
            watch = f"감시 종목: {watch_count}개 (다종목 스캐너)"
        else:
            watch = f"감시 종목: 1개 ({symbol_label})" if symbol_label else "감시 종목: 1개 (고정 종목)"
        lines: List[str] = [
            f"{self.tag} 🐶 Dog 자동매매 시작",
            f"실행 모드: {mode_text} · DRY_RUN={'true' if dry_run else 'false'} · "
            f"TOSS_LIVE_ORDERS={'true' if live_orders_flag else 'false'}",
            watch,
            f"1회 주문금액: {won(per_order_krw)} · 하루 한도: {won(daily_limit_krw)}",
        ]
        if strategy_label:
            lines.append(f"전략: {strategy_label}")
        return "\n".join(lines)

    def buy_message(
        self,
        *,
        name: str,
        symbol: str,
        qty: int,
        price: float,
        reason: str = "",
        score: str = "",
    ) -> str:
        total = float(price) * int(qty)
        lines: List[str] = [
            f"{self.tag} 🟢 매수 체결",
            f"종목: {name} ({symbol})",
            f"수량: {int(qty)}주 · 매수가: {won(price)} · 총액: {won(total)}",
            f"사유: {reason or '매수'}",
        ]
        if score:
            lines.append(f"스캐너: {score}")
        return "\n".join(lines)

    def sell_message(
        self,
        *,
        kind: str,
        name: str,
        symbol: str,
        qty: int,
        price: float,
        pnl: Optional[float] = None,
        pnl_pct: Optional[float] = None,
        remaining: Optional[int] = None,
    ) -> str:
        lines: List[str] = [
            f"{self.tag} 🔴 매도 체결 · {kind}",
            f"종목: {name} ({symbol})",
            f"수량: {int(qty)}주 · 매도가: {won(price)}",
        ]
        if pnl is not None:
            pnl_txt = f"실현손익: {int(round(float(pnl))):+,}원"
            if pnl_pct is not None:
                pnl_txt += f" ({float(pnl_pct):+.2f}%)"
            lines.append(pnl_txt)
        if remaining is not None:
            lines.append(f"남은 보유: {int(remaining)}주")
        return "\n".join(lines)

    def premarket_message(
        self,
        day: str,
        rows: Optional[List[dict]] = None,
        *,
        passed: int = 0,
        count: int = 0,
        top: int = 5,
    ) -> str:
        """장전 후보 요약 — 08:30~09:00 전일 종가 기준 상위 후보(주문 없음)."""
        rows = list(rows or [])[:max(1, int(top))]
        lines: List[str] = [
            f"{self.tag} 🌅 Dog 장전 관심 후보 — {day}",
            f"관심종목 {int(count)}개 · 필터 통과 {int(passed)}개",
        ]
        for i, r in enumerate(rows, 1):
            rank = r.get("rank") or i
            name = r.get("name") or ""
            code = r.get("code") or ""
            px = r.get("prev_close")
            chg = r.get("prev_change_pct")
            bits = [f"{rank}. {name}({code})"]
            if px is not None:
                bits.append(f"전일 {won(px)}" + (f" {float(chg):+.1f}%" if chg is not None else ""))
            if r.get("factor_score") is not None:
                bits.append(f"팩터 {float(r['factor_score']):.0f}점")
            if r.get("total_score") is not None:
                bits.append(f"순위 {float(r['total_score']):.0f}점")
            bits.append("통과" if r.get("ok") else "조건 미달")
            lines.append(" · ".join(bits))
        lines.append("장전에는 주문하지 않습니다 — 신규 매수는 09:05~11:30 창에서만.")
        return "\n".join(lines)

    def error_message(self, title: str, detail: str = "") -> str:
        lines: List[str] = [f"{self.tag} ⚠️ {title}"]
        if detail:
            lines.append(str(detail))
        return "\n".join(lines)

    def close_summary_message(
        self,
        day: str,
        *,
        buy_count: int = 0,
        sell_count: int = 0,
        realized_pnl: float = 0,
        open_qty: int = 0,
    ) -> str:
        total = int(buy_count) + int(sell_count)
        lines: List[str] = [
            f"{self.tag} 🔔 장 마감 요약 — {day}",
            f"오늘 거래: 매수 {int(buy_count)}건 · 매도 {int(sell_count)}건 (총 {total}건)",
            f"누적 실현손익: {int(round(float(realized_pnl))):+,}원",
        ]
        if open_qty:
            lines.append(f"남은 보유: {int(open_qty)}주 — 다음 장에서 관리됩니다")
        return "\n".join(lines)

    # ── 바로 보내기 (문구 + send) ─────────────────────
    def notify_start(self, mode_label: str, **kw: Any) -> bool:
        return self.send(self.start_message(mode_label, **kw))

    def notify_buy(self, **kw: Any) -> bool:
        return self.send(self.buy_message(**kw))

    def notify_sell(self, **kw: Any) -> bool:
        return self.send(self.sell_message(**kw))

    def notify_error(self, title: str, detail: str = "") -> bool:
        return self.send(self.error_message(title, detail))

    def notify_close_summary(self, day: str, **kw: Any) -> bool:
        return self.send(self.close_summary_message(day, **kw))

    def notify_premarket(self, day: str, rows: Optional[List[dict]] = None, **kw: Any) -> bool:
        return self.send(self.premarket_message(day, rows, **kw))


def notifier_from_settings(
    settings: Any,
    *,
    opener: Optional[Callable[..., Any]] = None,
    logger: Optional[logging.Logger] = None,
) -> TelegramNotifier:
    """Settings(.env) → TelegramNotifier. 토큰·Chat ID 가 비면 active=False 로 조용히 꺼진다."""
    token = str(getattr(settings, "telegram_bot_token", "") or "")
    chat_id = str(getattr(settings, "telegram_chat_id", "") or "")
    enabled = bool(getattr(settings, "telegram_enabled", True))
    live = bool(getattr(settings, "live_orders", False)) or (
        not bool(getattr(settings, "dry_run", True))
        and bool(getattr(settings, "live_orders_flag", False))
    )
    return TelegramNotifier(
        token=token, chat_id=chat_id, enabled=enabled, live=live,
        opener=opener, logger=logger,
    )
