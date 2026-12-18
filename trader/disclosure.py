"""DART 악재 공시 회피 — 단타의 지뢰(유상증자·CB·불성실공시·관리종목)를 사기 전에 거른다.

왜 필요한가
- 단타에서 크게 잃는 경우는 차트가 아니라 **공시**로 온다. 장 마감 뒤 유상증자·전환사채(CB) 결정이 뜨면
  다음 날 시가가 갭으로 밀리고, 불성실공시·관리종목 지정은 거래 자체가 막힌다. 화면(차트)에는 안 보인다.
- 02 DART 전자공시의 사업보고서·증자·대량보유 공시가 그 정보의 원천이다. 여기서는 **키워드만** 본다.

동작 모드
1. **OpenDART 연동** (`DART_API_KEY` 가 .env 에 있을 때)
   - `https://opendart.fss.or.kr/api/list.json` 으로 최근 `DART_LOOKBACK_DAYS`(기본 7일) 공시 목록을 받아
     보고서 이름에 악재 키워드가 있으면 그 종목의 신규 진입을 막는다.
   - 종목코드(6자리) → DART 고유번호(8자리) 대응은 `corpCode.xml`(ZIP)을 한 번 받아 캐시한다
     (`state/dart_corp.json`, 30일). 받지 못하면 대응표에 있는 종목만 조회한다.
2. **키가 없을 때 (기본)**
   - `DISCLOSURE_BLOCK` 에 적은 종목(직접 지정)만 막는다.
   - 나머지는 **막지 않고 '판단 보류'** 로 두고 status.json 에 "DART 키 없음"을 남긴다.
     키 없이 공시를 추정하지 않는다 — 없는 정보로 종목을 제외하면 기회만 잃는다.

지키는 선
- 모든 조회에 타임아웃. 실패·한도초과(020)·인증오류(010)는 예외를 밖으로 던지지 않고 '판단 보류'.
- 결과는 `cache_seconds`(기본 1800초) 동안 재사용 — 공시는 하루에도 여러 번 뜨지만,
  스캔 주기마다 50종목을 다시 조회하면 OpenDART 일일 한도(10,000회)를 금방 쓴다.
- 판정은 **신규 진입만** 막는다. 이미 보유 중이면 익절·손절·청산은 그대로 돈다.
"""
from __future__ import annotations

import io
import json
import logging
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("dog.disclosure")

LIST_URL = "https://opendart.fss.or.kr/api/list.json"
CORP_CODE_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
UA = "Mozilla/5.0 (compatible; DogTrader/2.0; +https://hakmin0509.github.io/Dog/)"

DEFAULT_TIMEOUT = 5.0
CORP_MAP_TTL_DAYS = 30

# 진입 제외 — 주가를 갭으로 밀거나 거래를 막는 공시
BLOCK_KEYWORDS: Tuple[Tuple[str, str], ...] = (
    ("유상증자", "유상증자(주식 희석)"),
    ("전환사채", "전환사채(CB)"),
    ("신주인수권부사채", "신주인수권부사채(BW)"),
    ("교환사채", "교환사채(EB)"),
    ("상각형 조건부자본", "조건부자본증권"),
    ("감자", "감자"),
    ("불성실공시", "불성실공시 지정"),
    ("관리종목", "관리종목"),
    ("거래정지", "거래정지"),
    ("상장폐지", "상장폐지"),
    ("실질심사", "상장 실질심사"),
    ("횡령", "횡령"),
    ("배임", "배임"),
    ("영업정지", "영업정지"),
    ("회생절차", "회생절차"),
    ("파산", "파산"),
    ("부도", "부도"),
    ("의견거절", "감사의견 거절"),
    ("투자경고", "투자경고"),
    ("단기과열", "단기과열종목"),
    # CB 오버행 — 전환가액을 낮추는 리픽싱은 전환 가능 주식 수를 늘려 물량 부담이 커진다.
    # DART 보고서명은 '전환가액의조정 (제6회차)'처럼 의·공백이 섞여 들어오므로 표기를 여러 개 둔다.
    ("전환가액의조정", "전환가액 조정(CB 리픽싱)"),
    ("전환가액 조정", "전환가액 조정(CB 리픽싱)"),
    ("전환가액조정", "전환가액 조정(CB 리픽싱)"),
    # 지배구조 리스크 — 경영권이 넘어가는 공시(수반 계약 포함). 보고서명은 '최대주주변경'.
    ("최대주주변경", "최대주주 변경(지배구조 리스크)"),
    ("최대주주 변경", "최대주주 변경(지배구조 리스크)"),
)

# 경고만 — 사유를 남기되 막지는 않는다(정보 부족으로 기회를 다 잃지 않게)
WARN_KEYWORDS: Tuple[Tuple[str, str], ...] = (
    ("소송", "소송"),
    ("공급계약 해지", "공급계약 해지"),
    ("채무불이행", "채무불이행"),
    ("주식병합", "주식병합"),
    ("주식분할", "주식분할(액면)"),
    ("유형자산 처분", "유형자산 처분"),
    ("증권신고서", "증권신고서"),
)


def classify(report_name: str) -> str:
    """보고서 이름 → 'block' | 'warn' | 'ok'."""
    name = str(report_name or "")
    for key, _label in BLOCK_KEYWORDS:
        if key in name:
            return "block"
    for key, _label in WARN_KEYWORDS:
        if key in name:
            return "warn"
    return "ok"


def explain(report_name: str) -> str:
    name = str(report_name or "")
    for key, label in BLOCK_KEYWORDS:
        if key in name:
            return label
    for key, label in WARN_KEYWORDS:
        if key in name:
            return label
    return ""


@dataclass
class DisclosureItem:
    report: str = ""
    date: str = ""            # YYYYMMDD
    level: str = "ok"         # block | warn | ok
    label: str = ""

    def as_dict(self) -> Dict[str, str]:
        return {"report": self.report, "date": self.date, "level": self.level, "label": self.label}


@dataclass
class DisclosureInfo:
    """한 종목의 공시 판정."""

    code: str = ""
    name: str = ""
    ok: bool = False                   # 실제로 조회했는가
    block: bool = False                # 신규 진입 차단
    warn: bool = False
    mode: str = "manual"               # opendart | manual
    items: List[DisclosureItem] = field(default_factory=list)
    reason: str = ""
    error: str = ""
    checked_days: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "ok": self.ok,
            "block": self.block,
            "warn": self.warn,
            "mode": self.mode,
            "reason": self.reason,
            "error": self.error,
            "items": [i.as_dict() for i in self.items[:6]],
        }


def parse_block_list(text: Any) -> Dict[str, str]:
    """'005930:사유, 001440' → {'005930': '사유', '001440': ''}."""
    out: Dict[str, str] = {}
    for token in str(text or "").replace("\n", ",").replace(";", ",").split(","):
        token = token.strip()
        if not token:
            continue
        code, _, why = token.partition(":")
        code = "".join(ch for ch in code.upper() if ch.isalnum())
        if len(code) == 7 and code.startswith("A"):
            code = code[1:]
        if len(code) == 6:
            out[code] = why.strip()[:40]
    return out


def summarize_items(items: Sequence[DisclosureItem]) -> Tuple[bool, bool, str]:
    """공시 목록 → (차단, 경고, 사유)."""
    blocks = [i for i in items if i.level == "block"]
    warns = [i for i in items if i.level == "warn"]
    if blocks:
        names = " / ".join(f"{i.label}「{i.report[:38]}」" for i in blocks[:2])
        return True, bool(warns), f"악재 공시 {len(blocks)}건 — {names}"
    if warns:
        names = " / ".join(f"{i.label}「{i.report[:38]}」" for i in warns[:2])
        return False, True, f"주의 공시 {len(warns)}건 — {names}"
    return False, False, ""


def _requests_bytes(url: str, timeout: float = DEFAULT_TIMEOUT) -> bytes:
    import requests

    res = requests.get(url, timeout=timeout, headers={"User-Agent": UA})
    res.raise_for_status()
    return res.content


def _requests_text(url: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    import requests

    res = requests.get(url, timeout=timeout, headers={"User-Agent": UA})
    res.raise_for_status()
    return res.text


def parse_corp_map(xml_text: str) -> Dict[str, str]:
    """corpCode.xml → {종목코드(6): DART 고유번호(8)}. 상장사만 담는다(종목코드가 있는 행)."""
    out: Dict[str, str] = {}
    for m in re.finditer(
        r"<list>\s*<corp_code>(.*?)</corp_code>\s*<corp_name>(.*?)</corp_name>\s*"
        r"<stock_code>(.*?)</stock_code>",
        xml_text or "",
        re.S,
    ):
        corp_code = m.group(1).strip()
        stock_code = m.group(3).strip()
        if len(stock_code) == 6 and stock_code.isdigit() and corp_code:
            out[stock_code] = corp_code
    return out


class DartDisclosure:
    """공시 필터 — 키가 있으면 OpenDART, 없으면 수동 목록.

    fetch/fetch_bytes 를 주입하면 네트워크 없이 시험할 수 있다.
    """

    def __init__(
        self,
        api_key: str = "",
        *,
        fetch: Optional[Callable[[str], str]] = None,
        fetch_bytes: Optional[Callable[[str], bytes]] = None,
        corp_map: Optional[Dict[str, str]] = None,
        corp_map_file: Optional[Path] = None,
        lookback_days: int = 7,
        cache_seconds: float = 1800.0,
        timeout: float = DEFAULT_TIMEOUT,
        block_list: Optional[Dict[str, str]] = None,
        clock: Callable[[], float] = time.monotonic,
        today: Optional[Callable[[], date]] = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self._fetch = fetch or (lambda url: _requests_text(url, timeout))
        self._fetch_bytes = fetch_bytes or (lambda url: _requests_bytes(url, timeout))
        self.lookback_days = max(1, int(lookback_days))
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.timeout = float(timeout)
        self.block_list: Dict[str, str] = dict(block_list or {})
        self.corp_map_file = Path(corp_map_file) if corp_map_file else None
        self._corp_map: Dict[str, str] = dict(corp_map or {})
        self._corp_map_loaded = bool(corp_map)
        self.clock = clock
        self._today = today or date.today
        self._cache: Dict[str, Tuple[float, DisclosureInfo]] = {}
        self.calls = 0
        self.errors = 0
        self.last_error = ""

    # ── 설정 ──
    @property
    def enabled(self) -> bool:
        """키가 있거나 수동 목록이 있으면 켜진 것으로 본다."""
        return bool(self.api_key or self.block_list)

    @property
    def mode(self) -> str:
        return "opendart" if self.api_key else "manual"

    def summary(self) -> str:
        if self.api_key:
            return (f"OpenDART 연동 · 최근 {self.lookback_days}일 공시 · "
                    f"고유번호 {len(self._corp_map)}종목 캐시")
        if self.block_list:
            return f"DART 키 없음 — 수동 차단 {len(self.block_list)}종목만 적용"
        return "DART 키 없음 · 수동 차단 없음 — 공시는 판단하지 않습니다(진입 허용)"

    # ── 종목코드 → 고유번호 ──
    def _load_corp_map(self) -> Dict[str, str]:
        if self._corp_map_loaded:
            return self._corp_map
        self._corp_map_loaded = True
        # 1) 캐시 파일
        if self.corp_map_file and self.corp_map_file.exists():
            try:
                raw = json.loads(self.corp_map_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw:
                    self._corp_map = {str(k): str(v) for k, v in raw.items() if str(k).isdigit()}
                    # 오래된 캐시면 갱신을 시도하되, 실패해도 이 값으로 계속 쓴다
                    if (self.clock() - self.corp_map_file.stat().st_mtime) < CORP_MAP_TTL_DAYS * 86400:
                        return self._corp_map
            except Exception as e:  # noqa: BLE001
                log.debug("DART 고유번호 캐시를 읽지 못했습니다: %s", e)
        # 2) 내려받기 (키가 있을 때만)
        if not self.api_key:
            return self._corp_map
        try:
            data = self._fetch_bytes(f"{CORP_CODE_URL}?crtfc_key={self.api_key}")
            xml = self._unzip_xml(data)
            parsed = parse_corp_map(xml)
            if parsed:
                self._corp_map = parsed
                if self.corp_map_file:
                    try:
                        self.corp_map_file.parent.mkdir(parents=True, exist_ok=True)
                        self.corp_map_file.write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
                    except OSError:
                        pass
        except Exception as e:  # noqa: BLE001 - 대응표를 못 받아도 수동 목록으로 계속
            self.last_error = f"고유번호표 수신 실패({type(e).__name__})"
            self.errors += 1
            log.warning("DART 고유번호표를 받지 못했습니다 — %s", e)
        return self._corp_map

    @staticmethod
    def _unzip_xml(data: bytes) -> str:
        if not data:
            return ""
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for name in zf.namelist():
                    if name.lower().endswith(".xml"):
                        return zf.read(name).decode("utf-8", errors="replace")
            return ""
        return data.decode("utf-8", errors="replace")

    # ── 캐시 ──
    def reset(self) -> None:
        self._cache.clear()

    def cached(self, code: str, force: bool = False) -> Optional[DisclosureInfo]:
        hit = self._cache.get(code)
        if hit is None or force:
            return None
        if (self.clock() - hit[0]) >= self.cache_seconds:
            return None
        return hit[1]

    # ── 판정 ──
    def check(self, code: str, name: str = "", *, force: bool = False) -> DisclosureInfo:
        code = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
        if len(code) == 7 and code.startswith("A"):
            code = code[1:]
        info = DisclosureInfo(code=code, name=name, mode=self.mode)
        if not code:
            info.reason = "종목코드 없음 — 판단 보류(통과)"
            return info

        cached = self.cached(code, force=force)
        if cached is not None:
            return cached

        # ① 수동 차단 목록은 키와 무관하게 언제나 적용
        if code in self.block_list:
            info.block = True
            info.ok = True
            why = self.block_list[code] or "직접 지정"
            info.reason = f"공시 차단 목록 — {why}"
            self._cache[code] = (self.clock(), info)
            return info

        if not self.api_key:
            info.reason = "DART 키 없음 — 공시 판단 보류(통과). DART_API_KEY 를 넣으면 자동으로 봅니다."
            self._cache[code] = (self.clock(), info)
            return info

        # ② OpenDART 조회
        corp = self._load_corp_map().get(code)
        if not corp:
            info.reason = f"DART 고유번호를 찾지 못함({code}) — 판단 보류(통과)"
            self._cache[code] = (self.clock(), info)
            return info

        end = self._today()
        begin = end - timedelta(days=self.lookback_days)
        url = (f"{LIST_URL}?crtfc_key={self.api_key}&corp_code={corp}"
               f"&bgn_de={begin:%Y%m%d}&end_de={end:%Y%m%d}&page_count=100&sort=date&sort_mth=desc")
        try:
            self.calls += 1
            payload = json.loads(self._fetch(url) or "{}")
        except Exception as e:  # noqa: BLE001 - 조회 실패로 매매를 세우지 않는다
            self.errors += 1
            info.error = str(e)
            info.reason = f"공시 조회 실패({type(e).__name__}) — 판단 보류(통과)"
            self._cache[code] = (self.clock(), info)
            return info

        status = str(payload.get("status") or "")
        if status == "013":                    # 조회된 데이터 없음
            info.ok = True
            info.checked_days = self.lookback_days
            info.reason = f"최근 {self.lookback_days}일 공시 없음"
        elif status and status != "000":
            msg = str(payload.get("message") or status)
            info.error = f"{status} {msg}"
            info.reason = f"OpenDART 응답 오류({msg}) — 판단 보류(통과)"
            self.errors += 1
            if status in ("010", "011", "012", "020"):
                self.last_error = f"{status} {msg}"
        else:
            items = []
            for row in payload.get("list") or []:
                report = str(row.get("report_nm") or "").strip()
                level = classify(report)
                if level == "ok":
                    continue
                items.append(DisclosureItem(report=report, date=str(row.get("rcept_dt") or ""),
                                            level=level, label=explain(report)))
            block, warn, reason = summarize_items(items)
            info.ok = True
            info.items = items
            info.block = block
            info.warn = warn
            info.checked_days = self.lookback_days
            info.reason = reason or f"최근 {self.lookback_days}일 악재 공시 없음"

        self._cache[code] = (self.clock(), info)
        return info

    def as_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "lookback_days": self.lookback_days,
            "block_list": len(self.block_list),
            "corp_map": len(self._corp_map),
            "error": self.last_error,
        }


class DemoDisclosure:
    """`--demo` 용 — 수동 목록만 적용하고 조회는 하지 않는다(네트워크 없음)."""

    mode = "manual"

    def __init__(self, block_list: Optional[Dict[str, str]] = None) -> None:
        self.block_list = dict(block_list or {})
        self.calls = 0
        self.errors = 0

    def reset(self) -> None:
        pass

    def check(self, code: str, name: str = "", *, force: bool = False) -> DisclosureInfo:
        info = DisclosureInfo(code=code, name=name, mode="manual")
        if code in self.block_list:
            info.block = True
            info.ok = True
            info.reason = f"공시 차단 목록(데모) — {self.block_list[code] or '직접 지정'}"
        else:
            info.reason = "데모 — 공시 조회 안 함(수동 목록만)"
        return info
