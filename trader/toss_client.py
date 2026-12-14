"""토스증권 Open API 클라이언트 (v2).

공식 스펙(2026-08 정식 출시, https://openapi.tossinvest.com)에 맞춘 최소 구현.

  인증   POST /oauth2/token   Authorization: Basic base64(id:secret)
                              Content-Type: application/x-www-form-urlencoded
                              body: grant_type=client_credentials
         → {access_token, token_type:"Bearer", expires_in}
  계좌   GET  /api/v1/accounts        → [{accountSeq, accountNo, accountType}]
         이후 계좌 관련 요청에 헤더 X-Tossinvest-Account: {accountSeq}
  시세   GET  /api/v1/prices?symbols=005930 → [{symbol, lastPrice, currency, timestamp}]
  캔들   GET  /api/v1/candles?symbol=&interval=1d|1m&count=
  보유   GET  /api/v1/holdings        → {items:[...], marketValue, profitLoss}
  수량   GET  /api/v1/buying-power?currency=KRW → {cashBuyingPower}
  주문   POST /api/v1/orders  {symbol, side:BUY|SELL, orderType:LIMIT|MARKET, quantity, price}
         → {orderId}
  취소   POST /api/v1/orders/{orderId}/cancel
  정정   POST /api/v1/orders/{orderId}/modify
  환율   GET  /api/v1/exchange-rate?baseCurrency=USD&quoteCurrency=KRW

안전장치
  - 전역 rate-limit 락: 모든 요청 사이 최소 간격(기본 0.15초 ≈ 6.6 req/s).
    토스는 짧은 시간에 몰아 쏘면 429 를 돌려준다(실측: 동시 30요청 중 약 10만 통과).
  - 429/5xx 는 Retry-After 우선, 없으면 지수 백오프로 최대 4회 재시도. 401 은 토큰 재발급 1회.
  - 주문은 `live_orders` 가 True 일 때만 전송한다. 아니면 본문만 로그로 남기고 끝난다(dry-run).
  - 시장가 대신 '체결 가능한 지정가'(marketable LIMIT)를 기본으로 쓴다.
    토스는 모의투자 서버가 없어 실계좌로 바로 나가고, 시장가 매수는 상한가 버퍼 때문에
    현금이 빠듯하면 insufficient-buying-power 로 거부되기 쉽다.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests

log = logging.getLogger("dog.toss")

_RATE_LOCK = threading.Lock()
_LAST_TS = [0.0]
_RATE_STATE = {"requests": 0, "throttled": 0, "last_429": None, "min_interval": 0.15}


class TossAPIError(RuntimeError):
    """토스 API 오류 — 사람이 읽을 수 있는 안내를 함께 담는다."""

    def __init__(self, message: str, status: Optional[int] = None, body: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.body = body

    def friendly(self) -> str:
        if self.status == 401:
            return "인증 실패(401). client_id / client_secret 값과 앞뒤 공백을 확인하세요."
        if self.status == 403:
            return ("접근 거부(403). 토스 개발자 콘솔의 '허용 IP'에 지금 컴퓨터의 공인 IP가 "
                    "등록돼 있는지 확인하세요(공유기·테더링은 IP가 바뀝니다).")
        if self.status == 429:
            return "호출 한도 초과(429). MIN_REQUEST_INTERVAL 을 늘리거나 잠시 기다리세요."
        if self.status and 500 <= self.status < 600:
            return f"토스 서버 오류({self.status}). 잠시 뒤 다시 시도합니다."
        return str(self)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def throttle(min_interval: Optional[float] = None) -> None:
    """전역 요청 간격 유지 — 여러 인스턴스/스레드가 락을 공유한다."""
    interval = _RATE_STATE["min_interval"] if min_interval is None else float(min_interval)
    with _RATE_LOCK:
        now = time.monotonic()
        wait = interval - (now - _LAST_TS[0])
        if wait > 0:
            _RATE_STATE["throttled"] += 1
            time.sleep(wait)
            now = time.monotonic()
        _LAST_TS[0] = now
        _RATE_STATE["requests"] += 1


def rate_state() -> Dict[str, Any]:
    return dict(_RATE_STATE)


class TossClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        account_seq: str = "",
        base_url: str = "https://openapi.tossinvest.com",
        live_orders: bool = False,
        min_interval: float = 0.15,
        token_cache: Optional[Path] = None,
        session: Optional[requests.Session] = None,
        timeout: float = 12.0,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url.rstrip("/")
        self.live_orders = bool(live_orders)
        self.min_interval = float(min_interval)
        self.timeout = timeout
        self.session = session or requests.Session()
        self._token = ""
        self._token_expires = datetime.min
        self._account_seq = (account_seq or "").strip()
        self._token_cache = token_cache
        _RATE_STATE["min_interval"] = self.min_interval
        self.last_order_body: Optional[dict] = None

    # ── 인증 ─────────────────────────────────────────
    def _load_cached_token(self) -> Optional[str]:
        if not self._token_cache or not self._token_cache.exists():
            return None
        try:
            data = json.loads(self._token_cache.read_text(encoding="utf-8"))
            exp = datetime.strptime(data["expires"], "%Y-%m-%d %H:%M:%S")
            if datetime.now() < exp - timedelta(minutes=5):
                self._token_expires = exp
                return data["token"]
        except Exception:  # 깨진 캐시는 조용히 무시하고 새로 발급
            return None
        return None

    def _store_token(self, token: str, expires: datetime) -> None:
        self._token, self._token_expires = token, expires
        if not self._token_cache:
            return
        try:
            self._token_cache.parent.mkdir(parents=True, exist_ok=True)
            self._token_cache.write_text(
                json.dumps(
                    {"token": token, "expires": expires.strftime("%Y-%m-%d %H:%M:%S")},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            try:
                self._token_cache.chmod(0o600)
            except OSError:
                pass
        except OSError:
            pass

    def token(self, force: bool = False) -> str:
        if not force and self._token and datetime.now() < self._token_expires - timedelta(minutes=5):
            return self._token
        if not force:
            cached = self._load_cached_token()
            if cached:
                self._token = cached
                return cached
        if not (self.client_id and self.client_secret):
            raise TossAPIError("client_id / client_secret 이 비어 있습니다. .env 를 채우세요.")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        throttle(self.min_interval)
        res = self.session.post(
            f"{self.base_url}/oauth2/token",
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
            timeout=self.timeout,
        )
        if res.status_code >= 400:
            raise TossAPIError(f"토큰 발급 실패: HTTP {res.status_code}", res.status_code, res.text[:300])
        data = res.json()
        expires = datetime.now() + timedelta(seconds=int(data.get("expires_in", 3600)))
        self._store_token(data["access_token"], expires)
        return self._token

    def _headers(self, with_account: bool = False) -> Dict[str, str]:
        h = {"Authorization": f"Bearer {self.token()}"}
        if with_account:
            seq = self.account_seq()
            if seq:
                h["X-Tossinvest-Account"] = seq
        return h

    # ── 공통 요청 ────────────────────────────────────
    @staticmethod
    def _retry_after(res: requests.Response, attempt: int) -> float:
        try:
            ra = res.headers.get("Retry-After")
            if ra:
                return min(float(ra), 5.0)
        except Exception:
            pass
        return min(0.3 * (2 ** (attempt - 1)), 3.0)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        with_account: bool = False,
        retries: int = 4,
    ) -> Any:
        url = f"{self.base_url}{path}"
        last: Optional[requests.Response] = None
        for attempt in range(1, retries + 1):
            headers = self._headers(with_account)
            throttle(self.min_interval)
            if method.upper() == "GET":
                res = self.session.get(url, headers=headers, params=params or {}, timeout=self.timeout)
            else:
                headers["Content-Type"] = "application/json"
                res = self.session.post(url, headers=headers, json=body or {}, timeout=self.timeout)
            sc = res.status_code
            if sc == 401 and attempt == 1:
                self.token(force=True)
                last = res
                continue
            if sc == 429:
                _RATE_STATE["last_429"] = datetime.now().strftime("%H:%M:%S")
            if (sc == 429 or 500 <= sc < 600) and attempt < retries:
                time.sleep(self._retry_after(res, attempt))
                last = res
                continue
            if sc >= 400:
                raise TossAPIError(f"{method} {path} → HTTP {sc}", sc, res.text[:500])
            if not res.content:
                return {}
            return res.json()
        if last is not None:
            raise TossAPIError(f"{method} {path} → HTTP {last.status_code}", last.status_code, last.text[:500])
        raise TossAPIError(f"{method} {path} 재시도 소진")

    @staticmethod
    def unwrap(data: Any) -> Any:
        """{"result": ...} 봉투를 벗긴다. 봉투가 아니면 그대로."""
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        return data

    # ── 계좌 ─────────────────────────────────────────
    def accounts(self) -> List[dict]:
        data = self.unwrap(self.request("GET", "/api/v1/accounts"))
        return data if isinstance(data, list) else []

    def account_seq(self) -> str:
        if self._account_seq:
            return self._account_seq
        for acc in self.accounts():
            seq = str(acc.get("accountSeq", "")).strip()
            if seq:
                self._account_seq = seq
                return seq
        return ""

    # ── 시세 ─────────────────────────────────────────
    def prices(self, symbols: Iterable[str]) -> List[dict]:
        syms = ",".join(s.strip() for s in symbols if s and s.strip())
        if not syms:
            return []
        data = self.unwrap(self.request("GET", "/api/v1/prices", params={"symbols": syms}))
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return [data]
        return []

    def price(self, symbol: str) -> float:
        rows = self.prices([symbol])
        if not rows:
            raise TossAPIError(f"{symbol} 시세 응답이 비어 있습니다.")
        return _num(rows[0].get("lastPrice") or rows[0].get("price"))

    def quote(self, symbol: str) -> Dict[str, Any]:
        rows = self.prices([symbol])
        row = rows[0] if rows else {}
        return {
            "symbol": symbol,
            "price": _num(row.get("lastPrice") or row.get("price")),
            "currency": row.get("currency", "KRW"),
            "timestamp": row.get("timestamp"),
        }

    def candles(self, symbol: str, interval: str = "1d", count: int = 2) -> List[Dict[str, Any]]:
        """캔들 목록을 과거 → 최신 순으로 돌려준다 (토스는 최신 → 과거 순)."""
        interval = "1m" if interval in ("1m", "m", "minute") else "1d"
        data = self.unwrap(
            self.request("GET", "/api/v1/candles", params={"symbol": symbol, "interval": interval, "count": count})
        )
        rows = data.get("candles") if isinstance(data, dict) else data
        rows = rows or []
        out = [
            {
                "open": _num(r.get("openPrice")),
                "high": _num(r.get("highPrice")),
                "low": _num(r.get("lowPrice")),
                "close": _num(r.get("closePrice")),
                "volume": _num(r.get("volume")),
                "time": r.get("timestamp") or r.get("time"),
            }
            for r in rows
        ]
        out.reverse()
        return out

    def day_context(self, symbol: str) -> Dict[str, float]:
        """전일 종가·전일 변동폭·당일 시가 — 돌파/눌림목 판단에 쓴다."""
        rows = self.candles(symbol, "1d", 2)
        ctx = {"prev_close": 0.0, "prev_range": 0.0, "today_open": 0.0, "last_close": 0.0}
        if len(rows) >= 2:
            prev = rows[-2]
            ctx["prev_close"] = prev["close"]
            ctx["prev_range"] = max(0.0, prev["high"] - prev["low"])
        if rows:
            ctx["today_open"] = rows[-1]["open"]
            ctx["last_close"] = rows[-1]["close"]
        return ctx

    # ── 잔고 ─────────────────────────────────────────
    def holdings(self) -> Dict[str, Any]:
        data = self.unwrap(self.request("GET", "/api/v1/holdings", with_account=True))
        return data if isinstance(data, dict) else {}

    def buying_power(self, currency: str = "KRW") -> float:
        data = self.unwrap(
            self.request("GET", "/api/v1/buying-power", params={"currency": currency}, with_account=True)
        )
        if isinstance(data, dict):
            return _num(data.get("cashBuyingPower") or data.get("buyingPower") or data.get("cash"))
        return 0.0

    def position(self, symbol: str) -> Dict[str, Any]:
        """보유 수량·평균단가. 없으면 qty=0."""
        data = self.holdings()
        for item in data.get("items") or []:
            if str(item.get("symbol", "")) == symbol:
                qty = int(_num(item.get("quantity")))
                if qty > 0:
                    return {
                        "qty": qty,
                        "avg_price": _num(item.get("averagePurchasePrice")),
                        "last_price": _num(item.get("lastPrice")),
                        "name": item.get("name", symbol),
                    }
        return {"qty": 0, "avg_price": 0.0, "last_price": 0.0, "name": symbol}

    # ── 주문 ─────────────────────────────────────────
    def order(
        self,
        symbol: str,
        side: str,
        qty: int,
        price: Optional[float] = None,
        order_type: str = "LIMIT",
        time_in_force: str = "DAY",
    ) -> Dict[str, Any]:
        """주문 1건. live_orders 가 꺼져 있으면 전송하지 않고 본문만 돌려준다."""
        side = side.upper()
        order_type = order_type.upper()
        body: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "quantity": str(int(qty)),
            "timeInForce": time_in_force,
        }
        if order_type == "LIMIT":
            if price is None or price <= 0:
                raise ValueError("지정가 주문에는 price 가 필요합니다.")
            body["price"] = str(int(price))
        self.last_order_body = body
        if not self.live_orders:
            log.warning("[모의] 주문 미전송 — TOSS_LIVE_ORDERS=true 일 때만 전송합니다: %s", body)
            return {"sent": False, "dry_run": True, "body": body, "orderId": ""}
        data = self.unwrap(self.request("POST", "/api/v1/orders", body=body, with_account=True))
        order_id = ""
        if isinstance(data, dict):
            order_id = str(data.get("orderId") or data.get("id") or "")
        return {"sent": True, "dry_run": False, "body": body, "orderId": order_id, "raw": data}

    def cancel(self, order_id: str) -> Dict[str, Any]:
        if not self.live_orders:
            return {"sent": False, "dry_run": True, "orderId": order_id}
        self.request("POST", f"/api/v1/orders/{order_id}/cancel", body={}, with_account=True)
        return {"sent": True, "orderId": order_id}

    def modify(self, order_id: str, qty: int, price: Optional[float] = None) -> Dict[str, Any]:
        if not self.live_orders:
            return {"sent": False, "dry_run": True, "orderId": order_id}
        body: Dict[str, Any] = {"quantity": str(int(qty))}
        if price:
            body["price"] = str(int(price))
        self.request("POST", f"/api/v1/orders/{order_id}/modify", body=body, with_account=True)
        return {"sent": True, "orderId": order_id}

    def open_orders(self, status: str = "OPEN") -> List[dict]:
        data = self.unwrap(
            self.request("GET", "/api/v1/orders", params={"status": status}, with_account=True)
        )
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("orders") or data.get("items") or []
        return []

    def exchange_rate(self, base: str = "USD", quote: str = "KRW") -> float:
        data = self.unwrap(
            self.request("GET", "/api/v1/exchange-rate", params={"baseCurrency": base, "quoteCurrency": quote})
        )
        if isinstance(data, dict):
            rate = _num(data.get("rate"))
            if rate > 0:
                return rate
        return 0.0
