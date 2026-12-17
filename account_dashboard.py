"""
키움 모의투자 계좌 100% 조회 전용(Read-Only) 통합 대시보드 엔진.

핵심 안전 원칙:
  1. 100% 조회 전용(Read-Only):
     - 허용 TR은 오직 잔고/예수금/당일체결 조회 3종(kt00001, kt00018, kt00007)뿐이며,
       주문 API 및 주문 엔드포인트는 코드 자체에 존재하지 않는다.
  2. 실전 서버 원천 차단:
     - 오직 키움 모의투자 서버(https://mockapi.kiwoom.com) 단일 호스트만 허용한다.
     - 실전 서버(api.kiwoom.com) 또는 MODE!=MOCK 설정 시 즉시 예외로 차단한다.
  3. 일별 누적 원장 자동 관리:
     - data/daily_equity_history.csv: 일자별 계좌 총자산·손익·누적수익률 (당일 재실행 시 당일 행만 갱신)
     - data/all_executions_history.csv: 누적 체결 원장 (일자+주문번호 기준 중복 제거)
  4. 순백색(#FFFFFF) PC + 모바일 반응형 통합 리포트:
     - reports/latest_account_dashboard.html 생성 및 docs/index.html 동일 복사
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
import csv
from datetime import datetime, timedelta, timezone
import html as html_lib
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
from typing import Any, Callable, Sequence
from urllib.parse import urlparse
import webbrowser

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import requests


# =============================================================================
# 0. 상수 · 경로 · 보안 가드
# =============================================================================
KST = timezone(timedelta(hours=9))

PROJECT_ROOT: Path = Path(__file__).resolve().parent
ENV_FILE_PATH: Path = PROJECT_ROOT / ".env"
DATA_DIR: Path = PROJECT_ROOT / "data"
REPORTS_DIR: Path = PROJECT_ROOT / "reports"
DOCS_DIR: Path = PROJECT_ROOT / "docs"
LOGS_DIR: Path = PROJECT_ROOT / "logs"

DEFAULT_TOKEN_CACHE_PATH: Path = DATA_DIR / "kiwoom_mock_token_cache.json"
DEFAULT_DAILY_EQUITY_CSV: Path = DATA_DIR / "daily_equity_history.csv"
DEFAULT_EXECUTIONS_CSV: Path = DATA_DIR / "all_executions_history.csv"
DEFAULT_REPORT_HTML: Path = REPORTS_DIR / "latest_account_dashboard.html"
DEFAULT_DOCS_HTML: Path = DOCS_DIR / "index.html"
DEFAULT_EQUITY_CHART_PNG: Path = REPORTS_DIR / "equity_curve.png"
DEFAULT_API_LOG_PATH: Path = LOGS_DIR / "kiwoom_readonly_api.log"

DEFAULT_INITIAL_CAPITAL_KRW: int = 50_000_000

# 오직 키움 모의투자 단일 호스트 + 조회 전용 엔드포인트/TR 화이트리스트만 허용
ALLOWED_MOCK_BASE_URL: str = "https://mockapi.kiwoom.com"
ALLOWED_MOCK_HOST: str = "mockapi.kiwoom.com"
FORBIDDEN_LIVE_HOSTS: tuple[str, ...] = ("api.kiwoom.com",)

OAUTH_ENDPOINT: str = "/oauth2/token"
ACCOUNT_ENDPOINT: str = "/api/dostk/acnt"
ALLOWED_ENDPOINTS: frozenset[str] = frozenset({OAUTH_ENDPOINT, ACCOUNT_ENDPOINT})

TR_DEPOSIT: str = "kt00001"
TR_DAILY_ORDERS: str = "kt00007"
TR_BALANCE: str = "kt00018"
ALLOWED_READ_ONLY_TR_IDS: frozenset[str] = frozenset(
    {TR_DEPOSIT, TR_BALANCE, TR_DAILY_ORDERS}
)

DAILY_EQUITY_COLUMNS: list[str] = [
    "date",
    "total_equity_krw",
    "cash_krw",
    "deposit_krw",
    "total_purchase_krw",
    "total_eval_krw",
    "total_unrealized_pnl_krw",
    "total_unrealized_pnl_pct",
    "daily_change_krw",
    "daily_change_pct",
    "initial_capital_krw",
    "cum_return_pct",
    "holdings_count",
    "updated_at_kst",
]

EXECUTIONS_COLUMNS: list[str] = [
    "date",
    "exec_time",
    "ord_no",
    "ticker",
    "name",
    "side",
    "qty",
    "exec_price",
    "exec_amount_krw",
    "status",
]

DEFAULT_RECENT_TRADING_DAYS: int = 10
DIRECT_STRATEGY_KEY: str = "direct"
DIRECT_STRATEGY_LABEL: str = "계좌직접"
DIRECT_STRATEGY_BADGE_CLS: str = "pill-strat-other"
_NON_EXEC_STATUSES: frozenset[str] = frozenset(
    {"BLOCKED", "CANCELLED", "CANCELED", "REJECTED", "FAILED", "ERROR", "취소", "거부"}
)

# 3개 전략 통합 원장 스펙 (100% 읽기 전용)
STRATEGY_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "key": "daily_rebound_3m_scanner",
        "label": "3분봉 단타",
        "badge_cls": "pill-strat-rebound",
        "env_var": "DAILY_REBOUND_DIR",
        "rel_candidates": ("../daily_rebound_3m_scanner",),
        "position_files": ("logs/rebound_3m_positions.json",),
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": None,
        "default_capital_krw": 15_000_000,
    },
    {
        "key": "weekly_box_master",
        "label": "주봉 마스터",
        "badge_cls": "pill-strat-weekly",
        "env_var": "WEEKLY_BOX_MASTER_DIR",
        "rel_candidates": ("../weekly_box_master", "../../weekly_box_master"),
        "position_files": ("logs/weekly_master_positions.json", "data/paper_positions.json"),
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": "logs/paper_ledger_weekly.csv",
        "daily_report_fmt": None,
        "default_capital_krw": 15_000_000,
    },
    {
        "key": "geobukseon_line",
        "label": "거북선 라인",
        "badge_cls": "pill-strat-geobuk",
        "env_var": "GEOBUKSEON_LINE_DIR",
        "rel_candidates": ("../geobukseon_line",),
        "position_files": ("logs/geobukseon_positions.json",),
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": "reports/daily_mock_{ymd}.md",
        "default_capital_krw": 15_000_000,
    },
)

STRATEGY_FILTER_SPECS: tuple[tuple[str, str, str], ...] = tuple(
    (str(s["key"]), str(s["label"]), str(s["badge_cls"])) for s in STRATEGY_REGISTRY
) + ((DIRECT_STRATEGY_KEY, DIRECT_STRATEGY_LABEL, DIRECT_STRATEGY_BADGE_CLS),)

_STRATEGY_KEY_BY_LABEL: dict[str, str] = {
    lbl: key for key, lbl, _ in STRATEGY_FILTER_SPECS
}


class LiveServerBlockedError(RuntimeError):
    """실전 계좌 서버(api.kiwoom.com) 또는 비허용 서버 접근 차단 예외."""


class ReadOnlyViolationError(RuntimeError):
    """조회 전용 화이트리스트 외 엔드포인트/TR 호출 시도 차단 예외."""


class KiwoomReadOnlyApiError(RuntimeError):
    """키움 모의투자 조회 API 호출/인증/파싱 오류."""


def validate_mock_only_url(base_url: str) -> str:
    """
    허용된 키움 모의투자 서버(https://mockapi.kiwoom.com) 외 모든 URL(특히 api.kiwoom.com)을
    즉시 LiveServerBlockedError로 원천 차단한다.
    """
    raw = str(base_url or "").strip()
    if not raw:
        return ALLOWED_MOCK_BASE_URL

    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    scheme = (parsed.scheme or "").strip().lower()
    path = (parsed.path or "").strip("/")

    if host in FORBIDDEN_LIVE_HOSTS or (
        "api.kiwoom.com" in raw.lower() and host != ALLOWED_MOCK_HOST
    ):
        raise LiveServerBlockedError(
            f"실전 계좌 서버({raw})는 원천 차단되어 있습니다. "
            f"오직 모의투자 서버({ALLOWED_MOCK_BASE_URL})만 허용됩니다."
        )

    if scheme != "https" or host != ALLOWED_MOCK_HOST or parsed.port is not None or path:
        raise LiveServerBlockedError(
            f"허용되지 않은 키움 API 서버 주소입니다: {raw!r}. "
            f"오직 모의투자 서버({ALLOWED_MOCK_BASE_URL})만 허용됩니다."
        )

    return ALLOWED_MOCK_BASE_URL


def validate_read_only_tr(endpoint: str, api_id: str) -> None:
    """조회 전용 엔드포인트 및 TR 화이트리스트 검증."""
    ep = str(endpoint or "").strip()
    tr = str(api_id or "").strip().lower()
    if ep != ACCOUNT_ENDPOINT or tr not in ALLOWED_READ_ONLY_TR_IDS:
        raise ReadOnlyViolationError(
            f"100% 조회 전용 정책 위반: endpoint={ep!r}, api_id={tr!r} 호출은 차단됩니다. "
            f"허용 TR: {sorted(ALLOWED_READ_ONLY_TR_IDS)}"
        )


# =============================================================================
# 1. 환경변수(.env) 및 파싱 유틸리티
# =============================================================================
def load_env_file(env_path: Path | str | None = None) -> dict[str, str]:
    """외부 의존성 없이 .env 파일의 KEY=VALUE 항목을 안전하게 파싱한다."""
    values: dict[str, str] = {}
    path = Path(env_path) if env_path is not None else ENV_FILE_PATH
    if not path.exists():
        return values

    try:
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    except Exception:
        return values
    return values


def mask_account_no(account_no: str) -> str:
    """리포트/HTML 노출용 계좌번호 마스킹 (예: 81234567-01 -> 8123****-01)."""
    raw = str(account_no or "").strip()
    if not raw:
        return "모의계좌 (미기재)"
    if "-" in raw:
        head, tail = raw.split("-", 1)
        if len(head) >= 4:
            return f"{head[:4]}{'*' * max(2, len(head) - 4)}-{tail}"
        return f"****-{tail}"
    if len(raw) >= 6:
        return f"{raw[:4]}{'*' * (len(raw) - 6)}{raw[-2:]}"
    return "****"


def _parse_kiwoom_abs_float(raw: Any) -> float | None:
    """키움 부호 접두어('+73100', '-71200', '73,100') 가격/수량을 양수 float으로 파싱."""
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        return abs(float(text))
    except ValueError:
        return None


def _parse_kiwoom_signed_float(raw: Any) -> float | None:
    """손익·수익률 등 부호 유지가 필요한 키움 숫자 문자열 파싱."""
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "").replace("%", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _normalize_ticker(raw: Any) -> str:
    """키움 종목코드('A005930' 또는 '5930')를 6자리 순수 코드('005930')로 정규화."""
    s = str(raw or "").strip().upper()
    if s.startswith("A") and len(s) >= 2:
        s = s[1:]
    return s.zfill(6) if s.isdigit() else s


def _norm_yyyymmdd(raw: Any, default_yyyymmdd: str) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) >= 8:
        return digits[:8]
    return default_yyyymmdd


def _format_iso_date(yyyymmdd: str) -> str:
    digits = "".join(ch for ch in str(yyyymmdd or "") if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return str(yyyymmdd or "")


def get_recent_business_dates(
    as_of_date: str | datetime,
    *,
    trading_days: int = DEFAULT_RECENT_TRADING_DAYS,
) -> list[str]:
    """
    기준일(as_of_date) 포함 최근 N거래일(주말 제외 평일 기준)의 YYYYMMDD 목록을 최신순으로 반환한다.
    기본 10거래일은 최소 12~14 캘린더일 구간을 포괄한다.
    """
    n_days = max(1, int(trading_days))
    if isinstance(as_of_date, datetime):
        cur = as_of_date.date()
    else:
        ymd = _norm_yyyymmdd(as_of_date, datetime.now(KST).strftime("%Y%m%d"))
        cur = datetime.strptime(ymd, "%Y%m%d").date()

    dates: list[str] = []
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y%m%d"))
        cur -= timedelta(days=1)
    return dates


def _format_exec_time(raw: Any) -> str:
    """키움 체결/주문 시각 문자열('091523' / '91523' / '09:15:23')을 HH:MM:SS로 정규화."""
    text = str(raw or "").strip()
    if not text:
        return ""
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 6:
        digits = digits[:6]
        return f"{digits[0:2]}:{digits[2:4]}:{digits[4:6]}"
    if len(digits) == 5:
        digits = "0" + digits
        return f"{digits[0:2]}:{digits[2:4]}:{digits[4:6]}"
    if len(digits) == 4:
        return f"{digits[0:2]}:{digits[2:4]}:00"
    return text


def _norm_order_no_key(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    return s.lstrip("0")


def _parse_kiwoom_order_side(item: dict[str, Any]) -> str:
    for key in ("io_tp_nm", "ord_tp_nm", "trde_tp_nm", "side", "buy_sell_nm"):
        text = str(item.get(key) or "").strip()
        if not text:
            continue
        upper = text.upper()
        if "매수" in text or "BUY" in upper:
            return "BUY"
        if "매도" in text or "SELL" in upper:
            return "SELL"
    sell_tp = str(item.get("sell_tp") or item.get("buy_sell_tp") or "").strip()
    if sell_tp == "2":
        return "BUY"
    if sell_tp == "1":
        return "SELL"
    return ""


def _is_kiwoom_cancel_or_reject_row(item: dict[str, Any]) -> bool:
    for key in ("io_tp_nm", "ord_stt", "ord_stat", "mdfy_cncl_tp", "cncl_tp", "status"):
        text = str(item.get(key) or "").strip()
        if not text:
            continue
        upper = text.upper()
        if any(tok in text for tok in ("취소", "거부")) or any(
            tok in upper for tok in ("CANCEL", "REJECT")
        ):
            return True
    return False


def _parse_token_expires(payload: dict[str, Any], now: datetime) -> datetime:
    raw_dt = payload.get("expires_dt")
    if raw_dt:
        text = str(raw_dt).strip()
        for fmt in ("%Y%m%d%H%M%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                return parsed.replace(tzinfo=now.tzinfo)
            except ValueError:
                continue
    raw_in = payload.get("expires_in")
    if raw_in is not None:
        try:
            return now + timedelta(seconds=int(raw_in))
        except (TypeError, ValueError):
            pass
    return now + timedelta(hours=12)


class RateLimiter:
    """스레드 안전 슬라이딩 윈도우 초당 호출 제한기 (키움 REST 최대 5회/초 준수)."""

    def __init__(
        self,
        max_calls_per_sec: float = 4.0,
        *,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if max_calls_per_sec <= 0:
            raise ValueError("max_calls_per_sec must be > 0")
        capped = min(float(max_calls_per_sec), 5.0)
        self.max_calls = max(1, int(capped))
        self.window_sec = self.max_calls / capped
        self._clock = clock_fn or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = self._clock()
                while self._timestamps and (now - self._timestamps[0]) >= self.window_sec:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_calls:
                    self._timestamps.append(now)
                    return
                wait_sec = self.window_sec - (now - self._timestamps[0])
                if wait_sec > 0:
                    self._sleep(wait_sec)


# =============================================================================
# 2. 키움 모의투자 100% 조회 전용 REST 클라이언트
# =============================================================================
class KiwoomMockReadOnlyClient:
    """
    키움증권 모의투자 서버(https://mockapi.kiwoom.com) 전용 100% 조회 전용 클라이언트.
    - 지원 TR: kt00001(예수금), kt00018(계좌잔고/보유종목), kt00007(당일 주문/체결내역)
    - 매수/매도 주문 기능은 일절 포함하지 않으며, 실전 서버 접근은 원천 차단된다.
    """

    def __init__(
        self,
        *,
        app_key: str,
        app_secret: str,
        account_no: str = "",
        base_url: str = ALLOWED_MOCK_BASE_URL,
        max_requests_per_sec: float = 4.0,
        request_timeout_sec: float = 10.0,
        retry_max_attempts: int = 3,
        retry_backoff_sec: float = 0.5,
        token_refresh_margin_sec: int = 300,
        token_cache_path: Path | str | None = DEFAULT_TOKEN_CACHE_PATH,
        error_log_path: Path | str | None = DEFAULT_API_LOG_PATH,
        session: requests.Session | None = None,
        rate_limiter: RateLimiter | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.base_url: str = validate_mock_only_url(base_url)
        self.app_key: str = str(app_key or "").strip()
        self.app_secret: str = str(app_secret or "").strip()
        self.account_no: str = str(account_no or "").strip()

        self.request_timeout_sec = float(request_timeout_sec)
        self.retry_max_attempts = max(1, int(retry_max_attempts))
        self.retry_backoff_sec = float(retry_backoff_sec)
        self.token_refresh_margin_sec = int(token_refresh_margin_sec)
        self.token_cache_path = Path(token_cache_path) if token_cache_path is not None else None
        self.error_log_path = Path(error_log_path) if error_log_path is not None else DEFAULT_API_LOG_PATH

        self._session = session or requests.Session()
        self._sleep = sleep_fn or time.sleep
        self._now_fn = now_fn or (lambda: datetime.now(KST))
        self._limiter = rate_limiter or RateLimiter(
            max_calls_per_sec=max_requests_per_sec,
            sleep_fn=self._sleep,
        )

        self._access_token: str = ""
        self._token_type: str = "Bearer"
        self._token_expires_at: datetime | None = None
        self.last_recent_query_meta: dict[str, Any] = {}
        self._load_token_cache()

    @classmethod
    def from_env(
        cls,
        *,
        env_path: Path | str | None = ENV_FILE_PATH,
        **kwargs: Any,
    ) -> "KiwoomMockReadOnlyClient":
        file_env = load_env_file(env_path)

        def _get(key: str, default: str = "") -> str:
            val = os.getenv(key)
            if val is not None and str(val).strip() != "":
                return str(val).strip()
            return str(file_env.get(key, default)).strip()

        raw_mode = _get("MODE", "MOCK").upper()
        if raw_mode != "MOCK":
            raise LiveServerBlockedError(
                f".env의 MODE={raw_mode!r} 설정은 차단되었습니다. "
                "오직 MODE=MOCK 만 허용됩니다."
            )

        base_url = _get("KIWOOM_BASE_URL", ALLOWED_MOCK_BASE_URL)
        validate_mock_only_url(base_url)

        app_key = _get("KIWOOM_APP_KEY") or _get("KIWOOM_MOCK_APP_KEY")
        app_secret = (
            _get("KIWOOM_SECRET_KEY")
            or _get("KIWOOM_MOCK_APP_SECRET")
            or _get("KIWOOM_APP_SECRET")
        )
        account_no = _get("KIWOOM_ACCOUNT_NO") or _get("KIWOOM_MOCK_ACCOUNT_NO")

        return cls(
            app_key=app_key,
            app_secret=app_secret,
            account_no=account_no,
            base_url=base_url,
            **kwargs,
        )

    def _log_api(self, level: str, message: str) -> None:
        try:
            self.error_log_path.parent.mkdir(parents=True, exist_ok=True)
            ts = self._now_fn().strftime("%Y-%m-%d %H:%M:%S KST")
            with self.error_log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] [{level}] [READ_ONLY] {message}\n")
        except Exception:
            pass

    def _is_token_valid(self) -> bool:
        if not self._access_token or self._token_expires_at is None:
            return False
        now = self._now_fn()
        exp = self._token_expires_at
        if exp.tzinfo is None and now.tzinfo is not None:
            exp = exp.replace(tzinfo=now.tzinfo)
        elif exp.tzinfo is not None and now.tzinfo is None:
            now = now.replace(tzinfo=exp.tzinfo)
        return (now + timedelta(seconds=self.token_refresh_margin_sec)) < exp

    def _load_token_cache(self) -> None:
        if self.token_cache_path is None or not self.token_cache_path.exists():
            return
        try:
            data = json.loads(self.token_cache_path.read_text(encoding="utf-8"))
            if data.get("base_url") != self.base_url:
                return
            tok = str(data.get("token", "")).strip()
            exp = datetime.fromisoformat(str(data["expires_at"]))
            self._access_token = tok
            self._token_type = str(data.get("token_type", "Bearer"))
            self._token_expires_at = exp
            if not self._is_token_valid():
                self._access_token = ""
                self._token_expires_at = None
        except Exception:
            self._access_token = ""
            self._token_expires_at = None

    def _save_token_cache(self) -> None:
        if self.token_cache_path is None or not self._access_token or self._token_expires_at is None:
            return
        try:
            self.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "base_url": self.base_url,
                "token": self._access_token,
                "token_type": self._token_type,
                "expires_at": self._token_expires_at.isoformat(),
            }
            self.token_cache_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        """키움 모의투자 OAuth2 접근 토큰 발급 및 캐싱."""
        base = validate_mock_only_url(self.base_url)
        if not force_refresh and self._is_token_valid():
            return self._access_token

        if not self.app_key or not self.app_secret:
            raise KiwoomReadOnlyApiError(
                "KIWOOM_APP_KEY / KIWOOM_SECRET_KEY가 설정되지 않았습니다. "
                ".env 파일에 키움 모의투자 앱키와 시크릿키를 확인해 주세요."
            )

        url = f"{base}{OAUTH_ENDPOINT}"
        headers = {"Content-Type": "application/json;charset=UTF-8"}
        body = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "secretkey": self.app_secret,
        }

        last_exc: Exception | None = None
        for attempt in range(self.retry_max_attempts):
            self._limiter.acquire()
            try:
                resp = self._session.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=self.request_timeout_sec,
                )
            except requests.RequestException as exc:
                last_exc = exc
                self._log_api("WARN", f"OAuth 네트워크 오류 (시도 {attempt + 1}): {exc}")
                if attempt + 1 < self.retry_max_attempts:
                    self._sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise KiwoomReadOnlyApiError(f"키움 모의 OAuth 네트워크 오류: {exc}") from exc

            if resp.status_code in (429, 500, 502, 503, 504):
                last_exc = KiwoomReadOnlyApiError(f"HTTP {resp.status_code}: {resp.text}")
                self._log_api("WARN", f"OAuth HTTP {resp.status_code} (시도 {attempt + 1})")
                if attempt + 1 < self.retry_max_attempts:
                    self._sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise KiwoomReadOnlyApiError(f"키움 모의 OAuth 재시도 초과 (HTTP {resp.status_code})")

            if resp.status_code != 200:
                self._log_api("ERROR", f"OAuth 실패 HTTP {resp.status_code}: {resp.text}")
                raise KiwoomReadOnlyApiError(
                    f"키움 모의 OAuth 발급 실패 (HTTP {resp.status_code}): {resp.text}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise KiwoomReadOnlyApiError(f"키움 OAuth 응답 JSON 파싱 실패: {resp.text}") from exc

            token = str(data.get("token") or data.get("access_token") or "").strip()
            if not token:
                msg = data.get("return_msg") or data.get("message") or str(data)
                self._log_api("ERROR", f"OAuth 토큰 누락: {msg}")
                raise KiwoomReadOnlyApiError(f"키움 OAuth 응답에 접근토큰이 없습니다: {msg}")

            now = self._now_fn()
            self._access_token = token
            self._token_type = str(data.get("token_type") or "Bearer")
            self._token_expires_at = _parse_token_expires(data, now)
            self._save_token_cache()
            return self._access_token

        raise KiwoomReadOnlyApiError(f"키움 모의 OAuth 발급 실패: {last_exc}")

    def _post_tr(
        self,
        endpoint: str,
        api_id: str,
        body: dict[str, Any],
        *,
        cont_yn: str = "N",
        next_key: str = "",
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """조회 전용 화이트리스트 TR 호출기 (401 재발급 + 429/5xx 백오프)."""
        base = validate_mock_only_url(self.base_url)
        validate_read_only_tr(endpoint, api_id)
        url = f"{base}{endpoint}"

        token_refreshed = False
        last_err: Exception | None = None
        for attempt in range(self.retry_max_attempts):
            token = self.get_access_token()
            headers = {
                "Content-Type": "application/json;charset=UTF-8",
                "authorization": f"{self._token_type} {token}",
                "api-id": api_id,
                "cont-yn": cont_yn,
                "next-key": next_key,
            }
            self._limiter.acquire()
            try:
                resp = self._session.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=self.request_timeout_sec,
                )
            except requests.RequestException as exc:
                last_err = exc
                self._log_api("WARN", f"TR {api_id} 네트워크 오류 (시도 {attempt + 1}): {exc}")
                if attempt + 1 < self.retry_max_attempts:
                    self._sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise KiwoomReadOnlyApiError(f"키움 TR({api_id}) 네트워크 오류: {exc}") from exc

            if resp.status_code == 401 and not token_refreshed:
                token_refreshed = True
                self._log_api("WARN", f"TR {api_id} HTTP 401 -> OAuth 토큰 강제 재발급")
                self.get_access_token(force_refresh=True)
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = KiwoomReadOnlyApiError(f"HTTP {resp.status_code}: {resp.text}")
                self._log_api("WARN", f"TR {api_id} HTTP {resp.status_code} (시도 {attempt + 1})")
                if attempt + 1 < self.retry_max_attempts:
                    self._sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise KiwoomReadOnlyApiError(f"키움 TR({api_id}) 재시도 초과: HTTP {resp.status_code}")

            if resp.status_code != 200:
                self._log_api("ERROR", f"TR {api_id} HTTP {resp.status_code}: {resp.text}")
                raise KiwoomReadOnlyApiError(
                    f"키움 TR({api_id}) 실패 (HTTP {resp.status_code}): {resp.text}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                self._log_api("ERROR", f"TR {api_id} JSON 파싱 실패: {resp.text}")
                raise KiwoomReadOnlyApiError(f"키움 TR({api_id}) JSON 파싱 실패: {resp.text}") from exc

            ret_code = data.get("return_code")
            if ret_code is not None and str(ret_code).strip() not in ("0", "0000", ""):
                msg = str(data.get("return_msg") or data.get("message") or "")
                self._log_api("ERROR", f"TR {api_id} 오류(code={ret_code}): {msg}")
                raise KiwoomReadOnlyApiError(f"키움 TR({api_id}) 오류(code={ret_code}): {msg}")

            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return data, resp_headers

        raise KiwoomReadOnlyApiError(f"키움 TR({api_id}) 호출 실패: {last_err}")

    # -------------------------------------------------------------------------
    # (1) 예수금 상세 조회 (kt00001)
    # -------------------------------------------------------------------------
    def get_deposit(self) -> dict[str, int]:
        payload, _ = self._post_tr(
            ACCOUNT_ENDPOINT,
            TR_DEPOSIT,
            {"qry_tp": "3"},
        )
        entr_val = _parse_kiwoom_abs_float(payload.get("entr"))
        ord_alow_val = _parse_kiwoom_abs_float(payload.get("ord_alow_amt"))
        d2_val = _parse_kiwoom_abs_float(payload.get("d2_entra"))

        entr = int(round(entr_val)) if entr_val is not None else 0
        ord_alow = int(round(ord_alow_val)) if ord_alow_val is not None else 0
        d2_entr = int(round(d2_val)) if d2_val is not None else entr
        usable_cash = ord_alow if ord_alow > 0 else entr

        return {
            "deposit_krw": entr,
            "orderable_cash_krw": usable_cash,
            "d2_deposit_krw": d2_entr,
        }

    # -------------------------------------------------------------------------
    # (2) 계좌 평가잔고 및 전체 보유 종목 조회 (kt00018 + kt00001 결합)
    # -------------------------------------------------------------------------
    def get_account_summary_and_holdings(self, *, max_pages: int = 20) -> dict[str, Any]:
        deposit_info = self.get_deposit()

        holdings_raw: list[dict[str, Any]] = []
        prsm_asset = 0
        tot_eval = 0
        tot_pur = 0
        tot_pnl: int | None = None
        tot_prft_rt: float | None = None

        cont_yn = "N"
        next_key = ""
        for _ in range(max(1, int(max_pages))):
            payload, resp_headers = self._post_tr(
                ACCOUNT_ENDPOINT,
                TR_BALANCE,
                {"qry_tp": "1", "dmst_stex_tp": "KRX"},
                cont_yn=cont_yn,
                next_key=next_key,
            )
            if cont_yn == "N":
                prsm_val = _parse_kiwoom_abs_float(payload.get("prsm_dpst_aset_amt"))
                eval_val = _parse_kiwoom_abs_float(payload.get("tot_evlt_amt"))
                pur_val = _parse_kiwoom_abs_float(payload.get("tot_pur_amt"))
                pnl_val = _parse_kiwoom_signed_float(payload.get("tot_evlt_pl"))
                rt_val = _parse_kiwoom_signed_float(payload.get("tot_prft_rt"))

                prsm_asset = int(round(prsm_val)) if prsm_val is not None else 0
                tot_eval = int(round(eval_val)) if eval_val is not None else 0
                tot_pur = int(round(pur_val)) if pur_val is not None else 0
                tot_pnl = int(round(pnl_val)) if pnl_val is not None else None
                tot_prft_rt = float(rt_val) if rt_val is not None else None

            rows = (
                payload.get("acnt_evlt_remn_indv_tot")
                or payload.get("output")
                or payload.get("holdings")
                or []
            )
            if isinstance(rows, list):
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    code = _normalize_ticker(item.get("stk_cd"))
                    qty_f = _parse_kiwoom_abs_float(item.get("rmnd_qty"))
                    qty = int(round(qty_f)) if qty_f is not None else 0
                    if not code or qty <= 0:
                        continue

                    tradable_f = _parse_kiwoom_abs_float(item.get("trde_able_qty"))
                    tradable_qty = int(round(tradable_f)) if tradable_f is not None else qty

                    avg_px_f = _parse_kiwoom_abs_float(item.get("pur_pric"))
                    avg_px = float(avg_px_f) if avg_px_f is not None else 0.0

                    cur_px_f = _parse_kiwoom_abs_float(item.get("cur_prc"))
                    cur_px = float(cur_px_f) if cur_px_f is not None else avg_px

                    pur_amt_f = _parse_kiwoom_abs_float(item.get("pur_amt"))
                    pur_amt = (
                        int(round(pur_amt_f))
                        if pur_amt_f is not None
                        else int(round(qty * avg_px))
                    )

                    eval_amt_f = _parse_kiwoom_abs_float(item.get("evlt_amt"))
                    eval_amt = (
                        int(round(eval_amt_f))
                        if eval_amt_f is not None
                        else int(round(qty * cur_px))
                    )

                    pnl_f = _parse_kiwoom_signed_float(item.get("evltv_prft"))
                    pnl_krw = (
                        int(round(pnl_f))
                        if pnl_f is not None
                        else int(round(eval_amt - qty * avg_px))
                    )

                    prft_rt_f = _parse_kiwoom_signed_float(item.get("prft_rt"))
                    if prft_rt_f is not None:
                        pnl_pct = float(prft_rt_f)
                    elif avg_px > 0:
                        pnl_pct = ((cur_px / avg_px) - 1.0) * 100.0
                    else:
                        pnl_pct = 0.0

                    holdings_raw.append(
                        {
                            "ticker": code,
                            "name": str(item.get("stk_nm") or code).strip(),
                            "qty": qty,
                            "tradable_qty": tradable_qty,
                            "avg_price": round(avg_px, 2),
                            "current_price": round(cur_px, 2),
                            "purchase_amount_krw": pur_amt,
                            "eval_amount_krw": eval_amt,
                            "unrealized_pnl_krw": pnl_krw,
                            "unrealized_pnl_pct": round(pnl_pct, 2),
                        }
                    )

            resp_cont = resp_headers.get("cont-yn", "N").strip().upper()
            resp_next = resp_headers.get("next-key", "").strip()
            if resp_cont != "Y" or not resp_next:
                break
            cont_yn = "Y"
            next_key = resp_next

        # 동일 종목코드 중복 방어
        dedup_map = {h["ticker"]: h for h in holdings_raw}
        holdings_clean = list(dedup_map.values())

        if tot_eval <= 0 and holdings_clean:
            tot_eval = sum(int(h["eval_amount_krw"]) for h in holdings_clean)
        if tot_pur <= 0 and holdings_clean:
            tot_pur = sum(int(h["purchase_amount_krw"]) for h in holdings_clean)
        if tot_pnl is None:
            tot_pnl = (
                sum(int(h["unrealized_pnl_krw"]) for h in holdings_clean)
                if holdings_clean
                else 0
            )

        if tot_prft_rt is not None and tot_pur > 0:
            tot_pnl_pct = round(tot_prft_rt, 2)
        elif tot_pur > 0:
            tot_pnl_pct = round((tot_pnl / tot_pur) * 100.0, 2)
        else:
            tot_pnl_pct = 0.0

        cash_krw = int(deposit_info["orderable_cash_krw"])
        total_equity_krw = prsm_asset if prsm_asset > 0 else (cash_krw + tot_eval)

        # 계좌 비중(%) 산출 및 수익률 내림차순 정렬
        for h in holdings_clean:
            h["weight_pct"] = (
                round((h["eval_amount_krw"] / total_equity_krw) * 100.0, 2)
                if total_equity_krw > 0
                else 0.0
            )
        holdings_clean.sort(
            key=lambda x: (-float(x["unrealized_pnl_pct"]), -int(x["eval_amount_krw"]), str(x["ticker"]))
        )

        return {
            "server": "mock",
            "base_url": self.base_url,
            "account_no_masked": mask_account_no(self.account_no),
            "cash_krw": cash_krw,
            "deposit_krw": int(deposit_info["deposit_krw"]),
            "d2_deposit_krw": int(deposit_info["d2_deposit_krw"]),
            "total_purchase_krw": int(tot_pur),
            "total_eval_krw": int(tot_eval),
            "total_unrealized_pnl_krw": int(tot_pnl),
            "total_unrealized_pnl_pct": float(tot_pnl_pct),
            "total_equity_krw": int(total_equity_krw),
            "holdings": holdings_clean,
            "holdings_count": len(holdings_clean),
        }

    # -------------------------------------------------------------------------
    # (3) 당일 체결·주문 내역 전체 조회 (kt00007)
    # -------------------------------------------------------------------------
    def get_daily_executions(
        self,
        trade_date: str | None = None,
        *,
        include_cancelled: bool = False,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        """
        키움 모의투자 당일 주문/체결 상세 내역(kt00007) 조회.
        - 기본적으로 취소/거부 미체결(0주 체결) 행은 제외하고 체결·부분체결·미체결 내역을 반환한다.
        """
        validate_mock_only_url(self.base_url)
        default_ymd = self._now_fn().strftime("%Y%m%d")
        norm_date = _norm_yyyymmdd(trade_date, default_ymd) if trade_date else default_ymd

        raw_rows: list[dict[str, Any]] = []
        cont_yn = "N"
        next_key = ""
        for _ in range(max(1, int(max_pages))):
            payload, resp_headers = self._post_tr(
                ACCOUNT_ENDPOINT,
                TR_DAILY_ORDERS,
                {
                    "ord_dt": norm_date,
                    "qry_tp": "1",
                    "stk_bond_tp": "1",
                    "sell_tp": "0",
                    "stk_cd": "",
                    "fr_ord_no": "",
                    "dmst_stex_tp": "KRX",
                },
                cont_yn=cont_yn,
                next_key=next_key,
            )
            rows = (
                payload.get("acnt_ord_cntr_prps_dtl")
                or payload.get("acnt_ord_cntr_prst_array")
                or payload.get("output")
                or payload.get("orders")
                or []
            )
            if isinstance(rows, list):
                for item in rows:
                    if isinstance(item, dict):
                        raw_rows.append(item)

            resp_cont = resp_headers.get("cont-yn", "N").strip().upper()
            resp_next = resp_headers.get("next-key", "").strip()
            if resp_cont != "Y" or not resp_next:
                break
            cont_yn = "Y"
            next_key = resp_next

        # 원주문번호 연계 취소 수량 집계
        cancelled_qty_by_orig: dict[str, int] = {}
        for item in raw_rows:
            if not _is_kiwoom_cancel_or_reject_row(item):
                continue
            orig_key = _norm_order_no_key(item.get("orig_ord_no"))
            if not orig_key:
                continue
            row_ymd = _norm_yyyymmdd(
                item.get("ord_dt") or item.get("trade_date") or item.get("cntr_dt"),
                norm_date,
            )
            if row_ymd != norm_date:
                continue
            c_qty = int(
                round(
                    _parse_kiwoom_abs_float(item.get("cnfm_qty"))
                    or _parse_kiwoom_abs_float(item.get("cncl_qty"))
                    or _parse_kiwoom_abs_float(item.get("ord_qty"))
                    or 0.0
                )
            )
            if c_qty > 0:
                cancelled_qty_by_orig[orig_key] = cancelled_qty_by_orig.get(orig_key, 0) + c_qty

        parsed_rows: list[dict[str, Any]] = []
        for item in raw_rows:
            row_ymd = _norm_yyyymmdd(
                item.get("ord_dt") or item.get("trade_date") or item.get("cntr_dt"),
                norm_date,
            )
            if row_ymd != norm_date:
                continue

            code = _normalize_ticker(item.get("stk_cd") or item.get("ticker"))
            if not code:
                continue

            side = _parse_kiwoom_order_side(item)
            if side not in ("BUY", "SELL"):
                continue

            ord_no = str(item.get("ord_no") or item.get("order_no") or "").strip()
            ord_key = _norm_order_no_key(ord_no)

            ord_qty_f = (
                _parse_kiwoom_abs_float(item.get("ord_qty"))
                or _parse_kiwoom_abs_float(item.get("qty"))
                or _parse_kiwoom_abs_float(item.get("cntr_qty"))
                or 0.0
            )
            ord_qty = int(round(ord_qty_f))
            cntr_qty = int(round(_parse_kiwoom_abs_float(item.get("cntr_qty")) or 0.0))
            rem_qty = int(
                round(
                    _parse_kiwoom_abs_float(item.get("ord_remnq"))
                    or _parse_kiwoom_abs_float(item.get("oso_qty"))
                    or 0.0
                )
            )
            row_cncl_qty = int(round(_parse_kiwoom_abs_float(item.get("cncl_qty")) or 0.0))
            linked_cncl_qty = cancelled_qty_by_orig.get(ord_key, 0) if ord_key else 0
            total_cncl_qty = max(row_cncl_qty, linked_cncl_qty)

            is_cancel_row = _is_kiwoom_cancel_or_reject_row(item)
            effective_qty = max(0, ord_qty - total_cncl_qty)
            if cntr_qty > 0 and effective_qty < cntr_qty:
                effective_qty = cntr_qty

            is_cancelled = is_cancel_row or (ord_qty > 0 and effective_qty <= 0 and cntr_qty <= 0)
            if is_cancelled and not include_cancelled:
                continue
            if ord_qty <= 0 and cntr_qty <= 0:
                continue

            ord_uv = float(_parse_kiwoom_abs_float(item.get("ord_uv") or item.get("ord_pric")) or 0.0)
            cntr_uv = float(
                _parse_kiwoom_abs_float(
                    item.get("cntr_uv") or item.get("cntr_pric") or item.get("exec_pric")
                )
                or 0.0
            )
            display_qty = cntr_qty if cntr_qty > 0 else ord_qty
            exec_price = cntr_uv if cntr_uv > 0 else ord_uv
            exec_amount_krw = (
                int(round(cntr_qty * exec_price))
                if cntr_qty > 0
                else int(round(ord_qty * ord_uv))
            )

            raw_status = str(
                item.get("ord_stt") or item.get("ord_stat") or item.get("status") or ""
            ).strip()
            if is_cancelled:
                status_label = raw_status or "취소"
            elif cntr_qty > 0 and rem_qty == 0:
                status_label = "체결"
            elif cntr_qty > 0 and rem_qty > 0:
                status_label = "부분체결"
            elif rem_qty > 0:
                status_label = "미체결"
            else:
                status_label = raw_status or "접수"

            exec_time = _format_exec_time(
                item.get("cntr_tm")
                or item.get("ord_tm")
                or item.get("exec_tm")
                or item.get("trde_tm")
                or item.get("tm")
            )

            parsed_rows.append(
                {
                    "date": _format_iso_date(row_ymd),
                    "exec_time": exec_time,
                    "ord_no": ord_no,
                    "ticker": code,
                    "name": str(item.get("stk_nm") or code).strip(),
                    "side": side,
                    "side_kr": "매수" if side == "BUY" else "매도",
                    "ord_qty": ord_qty,
                    "cntr_qty": cntr_qty,
                    "rem_qty": rem_qty,
                    "qty": display_qty,
                    "ord_price": round(ord_uv, 2),
                    "exec_price": round(exec_price, 2),
                    "exec_amount_krw": exec_amount_krw,
                    "status": status_label,
                    "is_filled": cntr_qty > 0,
                    "is_cancelled": is_cancelled,
                }
            )

        # 동일 주문번호 중복 방어 (마지막/최신 상태 유지)
        dedup_orders: dict[str, dict[str, Any]] = {}
        for row in parsed_rows:
            okey = _norm_order_no_key(row["ord_no"])
            if okey:
                dedup_orders[f"{row['date']}::{okey}"] = row
            else:
                fallback = (
                    f"{row['date']}::{row['exec_time']}::{row['ticker']}::"
                    f"{row['side']}::{row['qty']}::{row['exec_price']}"
                )
                dedup_orders[fallback] = row

        result = list(dedup_orders.values())
        result.sort(
            key=lambda r: (str(r["exec_time"]), str(r["ord_no"]), str(r["ticker"])),
            reverse=True,
        )
        return result

    # -------------------------------------------------------------------------
    # (4) 최근 N거래일(기본 10거래일) 체결·주문 내역 통합 조회 (kt00007 일자별 반복)
    # -------------------------------------------------------------------------
    def get_recent_executions(
        self,
        *,
        as_of_date: str | datetime | None = None,
        trading_days: int = DEFAULT_RECENT_TRADING_DAYS,
        include_cancelled: bool = False,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        """
        키움 모의투자 체결 조회 TR(kt00007)을 최근 N거래일 날짜별로 호출해 합산한다.
        - 일자+주문번호 기준으로 중복 제거한다.
        - 특정 과거 일자 조회가 API에서 미지원/실패해도 예외로 중단하지 않고
          경고 로그 기록 후 성공한 일자 결과만 반환해 로컬/캐시 원장과 안전하게 결합한다.
        """
        validate_mock_only_url(self.base_url)
        ref_dt = as_of_date if as_of_date is not None else self._now_fn()
        target_dates = get_recent_business_dates(ref_dt, trading_days=trading_days)

        dedup: dict[str, dict[str, Any]] = {}
        succeeded_dates: list[str] = []
        failed_dates: list[str] = []

        for ymd in target_dates:
            iso_dt = _format_iso_date(ymd)
            try:
                day_rows = self.get_daily_executions(
                    trade_date=ymd,
                    include_cancelled=include_cancelled,
                    max_pages=max_pages,
                )
            except KiwoomReadOnlyApiError as exc:
                self._log_api(
                    "WARN",
                    f"kt00007 일자({ymd}) 조회 실패 -> 로컬/캐시 원장 폴백 유지: {exc}",
                )
                failed_dates.append(iso_dt)
                continue

            succeeded_dates.append(iso_dt)
            for row in day_rows:
                dedup[_execution_dedup_key(row)] = row

        result = list(dedup.values())
        result.sort(
            key=lambda r: (
                str(r.get("date") or ""),
                str(r.get("exec_time") or ""),
                str(r.get("ord_no") or ""),
                str(r.get("ticker") or ""),
            ),
            reverse=True,
        )
        self.last_recent_query_meta = {
            "trading_days": len(target_dates),
            "window_start": _format_iso_date(target_dates[-1]),
            "window_end": _format_iso_date(target_dates[0]),
            "queried_days": len(target_dates),
            "succeeded_days": len(succeeded_dates),
            "failed_dates": failed_dates,
        }
        return result


# =============================================================================
# 3. 일별 누적 원장 관리 (중복 방지 업서트)
# =============================================================================
def load_daily_equity_history(csv_path: Path | str = DEFAULT_DAILY_EQUITY_CSV) -> list[dict[str, Any]]:
    path = Path(csv_path)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            dt = str(raw.get("date") or "").strip()
            if not dt:
                continue
            rows.append(
                {
                    "date": dt,
                    "total_equity_krw": int(round(float(raw.get("total_equity_krw") or 0))),
                    "cash_krw": int(round(float(raw.get("cash_krw") or 0))),
                    "deposit_krw": int(round(float(raw.get("deposit_krw") or 0))),
                    "total_purchase_krw": int(round(float(raw.get("total_purchase_krw") or 0))),
                    "total_eval_krw": int(round(float(raw.get("total_eval_krw") or 0))),
                    "total_unrealized_pnl_krw": int(
                        round(float(raw.get("total_unrealized_pnl_krw") or 0))
                    ),
                    "total_unrealized_pnl_pct": round(
                        float(raw.get("total_unrealized_pnl_pct") or 0.0), 2
                    ),
                    "daily_change_krw": int(round(float(raw.get("daily_change_krw") or 0))),
                    "daily_change_pct": round(float(raw.get("daily_change_pct") or 0.0), 2),
                    "initial_capital_krw": int(round(float(raw.get("initial_capital_krw") or 0))),
                    "cum_return_pct": round(float(raw.get("cum_return_pct") or 0.0), 2),
                    "holdings_count": int(round(float(raw.get("holdings_count") or 0))),
                    "updated_at_kst": str(raw.get("updated_at_kst") or "").strip(),
                }
            )
    rows.sort(key=lambda r: r["date"])
    return rows


def update_daily_equity_history(
    account_summary: dict[str, Any],
    *,
    as_of_date: str,
    updated_at_kst: str,
    initial_capital_krw: int = DEFAULT_INITIAL_CAPITAL_KRW,
    csv_path: Path | str = DEFAULT_DAILY_EQUITY_CSV,
) -> list[dict[str, Any]]:
    """
    data/daily_equity_history.csv 일별 자산 기록 업서트.
    - 같은 날짜(as_of_date)에 재실행하면 당일 행만 최신값으로 교체해 중복을 원천 방지한다.
    - 전체 날짜 정렬 후 전일 대비 증감(원/%)과 초기 원금 대비 누적 수익률(%)을 재계산한다.
    """
    path = Path(csv_path)
    existing = load_daily_equity_history(path)
    by_date: dict[str, dict[str, Any]] = {r["date"]: r for r in existing}

    by_date[as_of_date] = {
        "date": as_of_date,
        "total_equity_krw": int(account_summary["total_equity_krw"]),
        "cash_krw": int(account_summary["cash_krw"]),
        "deposit_krw": int(account_summary.get("deposit_krw", account_summary["cash_krw"])),
        "total_purchase_krw": int(account_summary["total_purchase_krw"]),
        "total_eval_krw": int(account_summary["total_eval_krw"]),
        "total_unrealized_pnl_krw": int(account_summary["total_unrealized_pnl_krw"]),
        "total_unrealized_pnl_pct": round(
            float(account_summary.get("total_unrealized_pnl_pct", 0.0)), 2
        ),
        "daily_change_krw": 0,
        "daily_change_pct": 0.0,
        "initial_capital_krw": int(initial_capital_krw),
        "cum_return_pct": 0.0,
        "holdings_count": int(account_summary.get("holdings_count", 0)),
        "updated_at_kst": updated_at_kst,
    }

    ordered = [by_date[d] for d in sorted(by_date.keys())]
    # 초기 원금: 설정값(기본 50,000,000원) 우선, 0 이하이면 첫 기록 기준 자동 적용
    base_capital = (
        int(initial_capital_krw)
        if int(initial_capital_krw) > 0
        else (int(ordered[0]["total_equity_krw"]) if ordered else DEFAULT_INITIAL_CAPITAL_KRW)
    )

    prev_equity: int | None = None
    for row in ordered:
        eq = int(row["total_equity_krw"])
        if prev_equity is None or prev_equity <= 0:
            row["daily_change_krw"] = 0
            row["daily_change_pct"] = 0.0
        else:
            delta = eq - prev_equity
            row["daily_change_krw"] = int(delta)
            row["daily_change_pct"] = round((delta / prev_equity) * 100.0, 2)

        row["initial_capital_krw"] = base_capital
        row["cum_return_pct"] = (
            round(((eq - base_capital) / base_capital) * 100.0, 2)
            if base_capital > 0
            else 0.0
        )
        prev_equity = eq

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=DAILY_EQUITY_COLUMNS)
        writer.writeheader()
        for row in ordered:
            writer.writerow({k: row.get(k, "") for k in DAILY_EQUITY_COLUMNS})

    return ordered


def _execution_dedup_key(row: dict[str, Any]) -> str:
    dt = str(row.get("date") or "").strip()
    ord_key = _norm_order_no_key(row.get("ord_no"))
    if ord_key:
        return f"{dt}::ORD::{ord_key}"
    return (
        f"{dt}::FALLBACK::{row.get('exec_time', '')}::{_normalize_ticker(row.get('ticker'))}::"
        f"{row.get('side', '')}::{row.get('qty', 0)}::{row.get('exec_price', 0)}"
    )


def load_executions_history(csv_path: Path | str = DEFAULT_EXECUTIONS_CSV) -> list[dict[str, Any]]:
    path = Path(csv_path)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            dt = str(raw.get("date") or "").strip()
            if not dt:
                continue
            side = str(raw.get("side") or "").strip().upper()
            rows.append(
                {
                    "date": dt,
                    "exec_time": str(raw.get("exec_time") or "").strip(),
                    "ord_no": str(raw.get("ord_no") or "").strip(),
                    "ticker": _normalize_ticker(raw.get("ticker")),
                    "name": str(raw.get("name") or "").strip(),
                    "side": side,
                    "side_kr": "매수" if side == "BUY" else "매도" if side == "SELL" else side,
                    "qty": int(round(float(raw.get("qty") or 0))),
                    "exec_price": round(float(raw.get("exec_price") or 0.0), 2),
                    "exec_amount_krw": int(round(float(raw.get("exec_amount_krw") or 0))),
                    "status": str(raw.get("status") or "").strip(),
                }
            )
    rows.sort(key=lambda r: (r["date"], r["exec_time"], r["ord_no"]))
    return rows


def update_executions_history(
    today_executions: Sequence[dict[str, Any]],
    *,
    csv_path: Path | str = DEFAULT_EXECUTIONS_CSV,
) -> list[dict[str, Any]]:
    """
    data/all_executions_history.csv 누적 체결 원장 갱신.
    - 실제 체결이 발생한 행(cntr_qty > 0 또는 is_filled=True)만 원장에 기록한다.
    - (일자, 주문번호) 기준으로 중복을 제거하며, 같은 주문번호 재조회 시 최신 체결 수량/단가로 갱신한다.
    """
    path = Path(csv_path)
    existing = load_executions_history(path)
    by_key: dict[str, dict[str, Any]] = {_execution_dedup_key(r): r for r in existing}

    for item in today_executions:
        cntr_qty = int(item.get("cntr_qty", item.get("qty", 0)) or 0)
        is_filled = bool(item.get("is_filled", cntr_qty > 0))
        if not is_filled or cntr_qty <= 0:
            continue

        exec_price = round(float(item.get("exec_price") or 0.0), 2)
        exec_amt = int(item.get("exec_amount_krw") or round(cntr_qty * exec_price))
        side = str(item.get("side") or "").strip().upper()

        record = {
            "date": str(item.get("date") or "").strip(),
            "exec_time": str(item.get("exec_time") or "").strip(),
            "ord_no": str(item.get("ord_no") or "").strip(),
            "ticker": _normalize_ticker(item.get("ticker")),
            "name": str(item.get("name") or "").strip(),
            "side": side,
            "side_kr": "매수" if side == "BUY" else "매도" if side == "SELL" else side,
            "qty": cntr_qty,
            "exec_price": exec_price,
            "exec_amount_krw": exec_amt,
            "status": str(item.get("status") or "체결").strip(),
        }
        by_key[_execution_dedup_key(record)] = record

    ordered = sorted(
        by_key.values(),
        key=lambda r: (r["date"], r["exec_time"], r["ord_no"]),
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=EXECUTIONS_COLUMNS)
        writer.writeheader()
        for row in ordered:
            writer.writerow({k: row.get(k, "") for k in EXECUTIONS_COLUMNS})

    return ordered


# =============================================================================
# 3-B. 3개 전략 통합 매매기록·보유원장 수집기 (100% Read-Only)
#      - daily_rebound_3m_scanner (3분봉 단타)
#      - weekly_box_master (주봉 마스터)
#      - geobukseon_line (거북선 라인)
# =============================================================================
def _resolve_strategy_base_dir(
    spec: dict[str, Any],
    override_dirs: dict[str, Path | str] | None = None,
) -> Path | None:
    key = str(spec["key"])
    if override_dirs and key in override_dirs and override_dirs[key] is not None:
        p = Path(override_dirs[key])
        return p if p.exists() else None

    env_var = str(spec.get("env_var") or "")
    if env_var:
        env_val = os.getenv(env_var, "").strip()
        if env_val:
            p = Path(env_val)
            if p.exists():
                return p

    for rel in spec.get("rel_candidates") or ():
        cand = (PROJECT_ROOT / rel).resolve()
        if cand.exists() and cand.is_dir():
            return cand
    return None


def _parse_positions_json(path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Parse strategy position ledger JSON (supports both dict and list `positions` schemas)."""
    if not path.exists():
        return {}, {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}

    pos_raw = raw.get("positions")
    open_map: dict[str, dict[str, Any]] = {}
    if isinstance(pos_raw, dict):
        for tk_key, item in pos_raw.items():
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "OPEN").upper()
            qty = int(round(float(item.get("remaining_qty", item.get("qty", 0)) or 0)))
            if status in ("CLOSED", "EXITED") or qty <= 0:
                continue
            tk = _normalize_ticker(item.get("ticker") or item.get("code") or tk_key)
            if tk:
                open_map[tk] = {
                    "ticker": tk,
                    "name": str(item.get("name") or tk).strip(),
                    "qty": qty,
                    "entry_price": float(item.get("entry_price", item.get("avg_price", 0.0)) or 0.0),
                    "track": str(item.get("track") or item.get("strategy") or "").strip(),
                }
    elif isinstance(pos_raw, list):
        for item in pos_raw:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "OPEN").upper()
            qty = int(round(float(item.get("remaining_qty", item.get("qty", 0)) or 0)))
            if status in ("CLOSED", "EXITED") or qty <= 0:
                continue
            tk = _normalize_ticker(item.get("ticker") or item.get("code") or "")
            if tk:
                open_map[tk] = {
                    "ticker": tk,
                    "name": str(item.get("name") or tk).strip(),
                    "qty": qty,
                    "entry_price": float(item.get("entry_price", item.get("avg_price", 0.0)) or 0.0),
                    "track": str(item.get("track") or item.get("strategy") or "").strip(),
                }

    return open_map, raw


def _parse_strategy_order_csv(
    csv_path: Path,
    *,
    strategy_key: str,
    strategy_label: str,
    badge_cls: str,
) -> list[dict[str, Any]]:
    """Parse `logs/mock_orders_YYYYMMDD.csv` across daily_rebound / weekly / geobukseon schemas."""
    if not csv_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for raw in csv.DictReader(fh):
                ts = str(raw.get("timestamp") or "").strip()
                td = str(raw.get("trade_date") or "").strip()
                if not td and len(ts) >= 10:
                    td = ts[:10]
                if not td:
                    digits = "".join(ch for ch in csv_path.stem if ch.isdigit())
                    if len(digits) >= 8:
                        td = _format_iso_date(digits[-8:])
                exec_tm = ts[11:19] if len(ts) >= 19 else ""
                side = str(raw.get("side") or "").strip().upper()
                if side not in ("BUY", "SELL"):
                    ev_t = str(raw.get("event_type") or "").upper()
                    if "BUY" in ev_t:
                        side = "BUY"
                    elif "SELL" in ev_t or "EXIT" in ev_t:
                        side = "SELL"
                tk = _normalize_ticker(raw.get("ticker") or raw.get("code") or "")
                qty = int(round(float(raw.get("qty") or 0)))
                price = float(raw.get("price") or 0.0)
                amt = int(round(float(raw.get("order_amount_krw") or (qty * price))))
                pnl_krw_raw = str(raw.get("realized_pnl_krw") or "").strip()
                pnl_pct_raw = str(raw.get("realized_pnl_pct") or "").strip()
                pnl_krw = float(pnl_krw_raw) if pnl_krw_raw else None
                pnl_pct = float(pnl_pct_raw) if pnl_pct_raw else None
                status = str(raw.get("status") or "").strip()
                out.append(
                    {
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                        "badge_cls": badge_cls,
                        "date": td,
                        "exec_time": exec_tm,
                        "ord_no": str(raw.get("order_no") or raw.get("ord_no") or "").strip(),
                        "ticker": tk,
                        "name": str(raw.get("name") or tk).strip(),
                        "side": side,
                        "qty": qty,
                        "price": round(price, 2),
                        "amount_krw": amt,
                        "status": status,
                        "is_blocked": status.upper() == "BLOCKED",
                        "track": str(raw.get("track") or raw.get("event_type") or "").strip(),
                        "reason": str(raw.get("reason") or raw.get("event_type") or "").strip(),
                        "realized_pnl_krw": pnl_krw,
                        "realized_pnl_pct": pnl_pct,
                    }
                )
    except Exception:
        return []
    return out


def _parse_weekly_paper_ledger_csv(
    csv_path: Path,
    *,
    strategy_key: str,
    strategy_label: str,
    badge_cls: str,
) -> list[dict[str, Any]]:
    """Parse `weekly_box_master/logs/paper_ledger_weekly.csv` Korean-header closed trades."""
    if not csv_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for raw in csv.DictReader(fh):
                exit_dt = str(raw.get("청산일") or "").strip()
                if not exit_dt:
                    continue
                tk = _normalize_ticker(raw.get("종목코드") or "")
                qty = int(round(float(raw.get("청산수량") or 0)))
                px = float(raw.get("청산가") or 0.0)
                pnl_krw = _parse_kiwoom_signed_float(raw.get("원화순손익(원)"))
                pnl_pct = _parse_kiwoom_signed_float(raw.get("순수익률(%)"))
                out.append(
                    {
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                        "badge_cls": badge_cls,
                        "date": exit_dt[:10],
                        "exec_time": "",
                        "ord_no": "",
                        "ticker": tk,
                        "name": str(raw.get("종목명") or tk).strip(),
                        "side": "SELL",
                        "qty": qty,
                        "price": round(px, 2),
                        "amount_krw": int(round(qty * px)),
                        "status": "청산",
                        "is_blocked": False,
                        "track": str(raw.get("섹션") or "").strip(),
                        "reason": str(raw.get("청산사유") or "").strip(),
                        "realized_pnl_krw": pnl_krw,
                        "realized_pnl_pct": pnl_pct,
                    }
                )
    except Exception:
        return []
    return out


def collect_strategy_ledgers(
    *,
    as_of_date: str,
    account_holdings: Sequence[dict[str, Any]] = (),
    strategy_dirs: dict[str, Path | str] | None = None,
    max_recent_trades: int = 30,
) -> dict[str, Any]:
    """Read-only aggregation across daily_rebound_3m_scanner, weekly_box_master, and geobukseon_line."""
    ymd = as_of_date.replace("-", "")
    holding_px_map: dict[str, float] = {
        _normalize_ticker(h.get("ticker")): float(h.get("current_price") or 0.0)
        for h in account_holdings
        if h.get("ticker")
    }

    strategies: list[dict[str, Any]] = []
    ticker_to_strategies: dict[str, list[tuple[str, str]]] = {}
    order_to_strategy: dict[str, tuple[str, str]] = {}
    fallback_exec_to_strategy: dict[str, tuple[str, str]] = {}
    all_trades: list[dict[str, Any]] = []

    for spec in STRATEGY_REGISTRY:
        key = str(spec["key"])
        label = str(spec["label"])
        badge_cls = str(spec["badge_cls"])
        base_dir = _resolve_strategy_base_dir(spec, override_dirs=strategy_dirs)

        open_map: dict[str, dict[str, Any]] = {}
        ledger_meta: dict[str, Any] = {}
        if base_dir is not None:
            for rel_pos in spec.get("position_files") or ():
                cand = base_dir / rel_pos
                if cand.exists():
                    open_map, ledger_meta = _parse_positions_json(cand)
                    break

        # Map open holdings to strategy attribution
        unrealized_krw = 0.0
        for tk, pinfo in open_map.items():
            ticker_to_strategies.setdefault(tk, []).append((label, badge_cls))
            cur_px = holding_px_map.get(tk)
            if cur_px and cur_px > 0 and pinfo["entry_price"] > 0:
                unrealized_krw += (cur_px - pinfo["entry_price"]) * pinfo["qty"]

        # Read recent mock_orders_*.csv (last 20 files) + optional weekly paper ledger
        strat_rows: list[dict[str, Any]] = []
        if base_dir is not None:
            glob_pat = str(spec.get("order_log_glob") or "")
            if glob_pat:
                csv_files = sorted(base_dir.glob(glob_pat))[-20:]
                for cf in csv_files:
                    strat_rows.extend(
                        _parse_strategy_order_csv(
                            cf, strategy_key=key, strategy_label=label, badge_cls=badge_cls
                        )
                    )
            extra_rel = spec.get("extra_ledger_csv")
            if extra_rel:
                extra_p = base_dir / str(extra_rel)
                if extra_p.exists():
                    strat_rows.extend(
                        _parse_weekly_paper_ledger_csv(
                            extra_p, strategy_key=key, strategy_label=label, badge_cls=badge_cls
                        )
                    )

        today_rows = [r for r in strat_rows if r["date"] == as_of_date]
        today_buys = sum(1 for r in today_rows if r["side"] == "BUY" and not r["is_blocked"])
        today_sells = sum(1 for r in today_rows if r["side"] == "SELL" and not r["is_blocked"])
        today_blocked = sum(1 for r in today_rows if r["is_blocked"])

        # Realized PnL today: prefer explicit daily_realized_pnl_krw in ledger, else sum today CSV sells
        daily_map = ledger_meta.get("daily_realized_pnl_krw")
        if isinstance(daily_map, dict) and as_of_date in daily_map:
            today_realized_krw = float(daily_map[as_of_date] or 0.0)
        else:
            today_realized_krw = sum(
                float(r["realized_pnl_krw"])
                for r in today_rows
                if not r["is_blocked"] and r["realized_pnl_krw"] is not None
            )

        for r in strat_rows:
            if r["is_blocked"]:
                continue
            all_trades.append(r)
            okey = _norm_order_no_key(r["ord_no"])
            if okey:
                order_to_strategy[f"{r['date']}::{okey}"] = (label, badge_cls)
            if r["ticker"] and r["side"]:
                fallback_exec_to_strategy[f"{r['date']}::{r['ticker']}::{r['side']}"] = (
                    label,
                    badge_cls,
                )

        # Resolve allocated capital from ledger metadata or default
        budget_policy = ledger_meta.get("budget_policy") if isinstance(ledger_meta, dict) else None
        alloc_cap = int(
            round(
                float(
                    ledger_meta.get("allocated_capital_krw")
                    or (budget_policy.get("strategy_budget_krw") if isinstance(budget_policy, dict) else 0)
                    or spec["default_capital_krw"]
                )
            )
        )
        updated_at = str(
            ledger_meta.get("updated_at_kst")
            or ledger_meta.get("updated_at")
            or ""
        ).strip()

        report_name = ""
        rep_fmt = spec.get("daily_report_fmt")
        if base_dir is not None and rep_fmt:
            rp = base_dir / str(rep_fmt).format(ymd=ymd)
            if rp.exists():
                report_name = rp.name

        strategies.append(
            {
                "key": key,
                "label": label,
                "badge_cls": badge_cls,
                "connected": base_dir is not None,
                "base_dir": str(base_dir) if base_dir is not None else "",
                "allocated_capital_krw": alloc_cap,
                "open_positions_count": len(open_map),
                "open_names": [f"{p['name']}({p['qty']}주)" for p in open_map.values()],
                "today_buys": today_buys,
                "today_sells": today_sells,
                "today_blocked": today_blocked,
                "today_realized_pnl_krw": int(round(today_realized_krw)),
                "unrealized_pnl_krw": int(round(unrealized_krw)),
                "total_pnl_krw": int(round(today_realized_krw + unrealized_krw)),
                "updated_at": updated_at,
                "daily_report_name": report_name,
            }
        )

    all_trades.sort(
        key=lambda r: (str(r["date"]), str(r["exec_time"]), str(r["ord_no"]), str(r["ticker"])),
        reverse=True,
    )

    return {
        "strategies": strategies,
        "ticker_to_strategies": ticker_to_strategies,
        "order_to_strategy": order_to_strategy,
        "fallback_exec_to_strategy": fallback_exec_to_strategy,
        "recent_strategy_trades": all_trades[:max_recent_trades],
        "all_strategy_trades": all_trades,
    }


def _strategy_key_from_label(label: str) -> str:
    return _STRATEGY_KEY_BY_LABEL.get(str(label or "").strip(), DIRECT_STRATEGY_KEY)


def build_recent_10d_trades(
    *,
    as_of_date: str,
    api_executions: Sequence[dict[str, Any]] = (),
    cached_executions: Sequence[dict[str, Any]] = (),
    strategy_overview: dict[str, Any] | None = None,
    trading_days: int = DEFAULT_RECENT_TRADING_DAYS,
    api_query_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    최근 N거래일(기본 10거래일, 최소 12~14 캘린더일)의 전체 매수·매도 체결 내역을 통합 집계한다.

    결합 우선순위 및 중복 제거 규칙:
      1. 누적 원장(cached_executions) + 키움 API 10거래일 조회(api_executions)를
         (일자, 정규화 주문번호) 기준으로 병합(최신 API 응답 우선).
      2. 3개 전략 로컬 원장(mock_orders_*.csv, paper_ledger_weekly.csv)에서
         전략 배지·실현손익(원/%)·사유를 주문번호 또는 (일자, 종목코드, 구분)으로 매칭 보강.
      3. 키움 API 과거 일자 조회가 미지원/실패해 누락된 로컬 전략 체결 건도
         중복 없이 결합해 최근 10일 매매 기록 누락을 원천 차단.
      4. 실현손익이 비어 있는 매도 건은 과거~당일 체결 이력의 이동평균 매입단가로 자동 추정.
    """
    target_dates_ymd = get_recent_business_dates(as_of_date, trading_days=trading_days)
    window_start = _format_iso_date(target_dates_ymd[-1])
    norm_as_of = _format_iso_date(_norm_yyyymmdd(as_of_date, target_dates_ymd[0]))
    window_end = max(norm_as_of, _format_iso_date(target_dates_ymd[0]))

    def _in_window(dt: str) -> bool:
        return bool(dt) and window_start <= dt <= window_end

    strat_ov = strategy_overview or {}
    ord_strat_map: dict[str, tuple[str, str]] = dict(strat_ov.get("order_to_strategy") or {})
    fb_strat_map: dict[str, tuple[str, str]] = dict(
        strat_ov.get("fallback_exec_to_strategy") or {}
    )
    raw_strat_trades: list[dict[str, Any]] = list(
        strat_ov.get("all_strategy_trades")
        if strat_ov.get("all_strategy_trades") is not None
        else (strat_ov.get("recent_strategy_trades") or [])
    )

    # 1) 전략 CSV 유효 체결 건 필터링 및 인덱스 구성
    strat_trades_in_window: list[dict[str, Any]] = []
    strat_by_ord: dict[str, int] = {}
    strat_by_dt_tk_side: dict[str, list[int]] = {}
    for st in raw_strat_trades:
        dt = str(st.get("date") or "").strip()[:10]
        if not _in_window(dt):
            continue
        if st.get("is_blocked"):
            continue
        status_up = str(st.get("status") or "").strip().upper()
        if status_up in _NON_EXEC_STATUSES:
            continue
        side = str(st.get("side") or "").strip().upper()
        qty = int(round(float(st.get("qty") or 0)))
        if side not in ("BUY", "SELL") or qty <= 0:
            continue
        tk = _normalize_ticker(st.get("ticker"))
        if not tk:
            continue
        idx = len(strat_trades_in_window)
        strat_trades_in_window.append(st)
        okey = _norm_order_no_key(st.get("ord_no"))
        if okey:
            strat_by_ord[f"{dt}::{okey}"] = idx
        strat_by_dt_tk_side.setdefault(f"{dt}::{tk}::{side}", []).append(idx)

    # 2) 캐시 원장 + 키움 API 10거래일 체결 병합 (일자+주문번호 중복 제거)
    merged_by_key: dict[str, dict[str, Any]] = {}

    def _ingest_kiwoom_like(rows: Sequence[dict[str, Any]], source_tag: str) -> None:
        for item in rows:
            dt = str(item.get("date") or "").strip()[:10]
            if not _in_window(dt):
                continue
            if item.get("is_cancelled"):
                continue
            status_raw = str(item.get("status") or "체결").strip()
            if status_raw.upper() in _NON_EXEC_STATUSES:
                continue
            cntr_qty = int(round(float(item.get("cntr_qty", item.get("qty", 0)) or 0)))
            is_filled = bool(item.get("is_filled", cntr_qty > 0))
            if not is_filled or cntr_qty <= 0:
                continue
            side = str(item.get("side") or "").strip().upper()
            if side not in ("BUY", "SELL"):
                continue
            tk = _normalize_ticker(item.get("ticker"))
            if not tk:
                continue
            px = round(float(item.get("exec_price") or item.get("price") or 0.0), 2)
            amt = int(round(float(item.get("exec_amount_krw") or (cntr_qty * px))))
            ord_no = str(item.get("ord_no") or "").strip()
            rec = {
                "date": dt,
                "exec_time": str(item.get("exec_time") or "").strip(),
                "ord_no": ord_no,
                "ticker": tk,
                "name": str(item.get("name") or tk).strip(),
                "side": side,
                "side_kr": "매수" if side == "BUY" else "매도",
                "qty": cntr_qty,
                "exec_price": px,
                "exec_amount_krw": amt,
                "status": status_raw or "체결",
                "strategy_key": DIRECT_STRATEGY_KEY,
                "strategy_label": DIRECT_STRATEGY_LABEL,
                "badge_cls": DIRECT_STRATEGY_BADGE_CLS,
                "realized_pnl_krw": (
                    float(item["realized_pnl_krw"])
                    if item.get("realized_pnl_krw") is not None
                    else None
                ),
                "realized_pnl_pct": (
                    float(item["realized_pnl_pct"])
                    if item.get("realized_pnl_pct") is not None
                    else None
                ),
                "pnl_estimated": False,
                "reason": str(item.get("reason") or "").strip(),
                "source": source_tag,
            }
            merged_by_key[_execution_dedup_key(rec)] = rec

    _ingest_kiwoom_like(cached_executions, "history_csv")
    _ingest_kiwoom_like(api_executions, "kiwoom_api")

    # 3) 키움/캐시 체결에 전략 배지 · 실현손익 매칭 보강
    matched_strat_indices: set[int] = set()
    for rec in merged_by_key.values():
        dt = rec["date"]
        okey = _norm_order_no_key(rec["ord_no"])
        hit_idx: int | None = None
        if okey and f"{dt}::{okey}" in strat_by_ord:
            hit_idx = strat_by_ord[f"{dt}::{okey}"]
        else:
            cand_list = strat_by_dt_tk_side.get(f"{dt}::{rec['ticker']}::{rec['side']}") or []
            unmatched = [i for i in cand_list if i not in matched_strat_indices]
            if unmatched:
                exact_qty = [
                    i
                    for i in unmatched
                    if int(round(float(strat_trades_in_window[i].get("qty") or 0))) == rec["qty"]
                ]
                hit_idx = exact_qty[0] if exact_qty else unmatched[0]

        if hit_idx is not None:
            matched_strat_indices.add(hit_idx)
            st = strat_trades_in_window[hit_idx]
            rec["strategy_key"] = str(st.get("strategy_key") or DIRECT_STRATEGY_KEY)
            rec["strategy_label"] = str(st.get("strategy_label") or DIRECT_STRATEGY_LABEL)
            rec["badge_cls"] = str(st.get("badge_cls") or DIRECT_STRATEGY_BADGE_CLS)
            if rec["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                rec["realized_pnl_krw"] = float(st["realized_pnl_krw"])
            if rec["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                rec["realized_pnl_pct"] = float(st["realized_pnl_pct"])
            if not rec["reason"]:
                rec["reason"] = str(st.get("reason") or st.get("track") or "").strip()
            continue

        # all_strategy_trades가 비어 있고 lookup map만 전달된 경우 방어
        map_hit = ord_strat_map.get(f"{dt}::{okey}") if okey else None
        if map_hit is None:
            map_hit = fb_strat_map.get(f"{dt}::{rec['ticker']}::{rec['side']}")
        if map_hit is not None:
            rec["strategy_label"] = str(map_hit[0])
            rec["badge_cls"] = str(map_hit[1])
            rec["strategy_key"] = _strategy_key_from_label(map_hit[0])

    # 4) 키움 API에 누락된 로컬 전략 CSV 매매 건 결합 (중복 방지)
    for idx, st in enumerate(strat_trades_in_window):
        if idx in matched_strat_indices:
            continue
        dt = str(st.get("date") or "").strip()[:10]
        tk = _normalize_ticker(st.get("ticker"))
        side = str(st.get("side") or "").strip().upper()
        qty = int(round(float(st.get("qty") or 0)))
        px = round(float(st.get("price") or 0.0), 2)
        amt = int(round(float(st.get("amount_krw") or (qty * px))))
        ord_no = str(st.get("ord_no") or "").strip()
        okey = _norm_order_no_key(ord_no)

        # 동일 주문번호가 이미 병합 테이블에 있으면 누락된 손익/전략만 보강
        if okey and f"{dt}::ORD::{okey}" in merged_by_key:
            ex = merged_by_key[f"{dt}::ORD::{okey}"]
            if ex["strategy_key"] == DIRECT_STRATEGY_KEY:
                ex["strategy_key"] = str(st.get("strategy_key") or DIRECT_STRATEGY_KEY)
                ex["strategy_label"] = str(st.get("strategy_label") or DIRECT_STRATEGY_LABEL)
                ex["badge_cls"] = str(st.get("badge_cls") or DIRECT_STRATEGY_BADGE_CLS)
            if ex["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                ex["realized_pnl_krw"] = float(st["realized_pnl_krw"])
            if ex["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                ex["realized_pnl_pct"] = float(st["realized_pnl_pct"])
            continue

        # 주문번호가 없는 CSV(paper_ledger_weekly.csv 등)는 (일자, 종목, 구분, 수량) 동일 행과 병합
        if not okey:
            dup_target: dict[str, Any] | None = None
            for ex in merged_by_key.values():
                if (
                    ex["date"] == dt
                    and ex["ticker"] == tk
                    and ex["side"] == side
                    and ex["qty"] == qty
                ):
                    dup_target = ex
                    break
            if dup_target is not None:
                if dup_target["strategy_key"] == DIRECT_STRATEGY_KEY:
                    dup_target["strategy_key"] = str(st.get("strategy_key") or DIRECT_STRATEGY_KEY)
                    dup_target["strategy_label"] = str(
                        st.get("strategy_label") or DIRECT_STRATEGY_LABEL
                    )
                    dup_target["badge_cls"] = str(
                        st.get("badge_cls") or DIRECT_STRATEGY_BADGE_CLS
                    )
                if dup_target["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                    dup_target["realized_pnl_krw"] = float(st["realized_pnl_krw"])
                if dup_target["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                    dup_target["realized_pnl_pct"] = float(st["realized_pnl_pct"])
                if not dup_target["reason"]:
                    dup_target["reason"] = str(st.get("reason") or st.get("track") or "").strip()
                continue

        rec = {
            "date": dt,
            "exec_time": str(st.get("exec_time") or "").strip(),
            "ord_no": ord_no,
            "ticker": tk,
            "name": str(st.get("name") or tk).strip(),
            "side": side,
            "side_kr": "매수" if side == "BUY" else "매도",
            "qty": qty,
            "exec_price": px,
            "exec_amount_krw": amt,
            "status": str(st.get("status") or "체결").strip(),
            "strategy_key": str(st.get("strategy_key") or DIRECT_STRATEGY_KEY),
            "strategy_label": str(st.get("strategy_label") or DIRECT_STRATEGY_LABEL),
            "badge_cls": str(st.get("badge_cls") or DIRECT_STRATEGY_BADGE_CLS),
            "realized_pnl_krw": (
                float(st["realized_pnl_krw"]) if st.get("realized_pnl_krw") is not None else None
            ),
            "realized_pnl_pct": (
                float(st["realized_pnl_pct"]) if st.get("realized_pnl_pct") is not None else None
            ),
            "pnl_estimated": False,
            "reason": str(st.get("reason") or st.get("track") or "").strip(),
            "source": "strategy_csv",
        }
        merged_by_key[_execution_dedup_key(rec)] = rec

    # 5) 실현손익 미기재 매도 건에 대해 누적 체결 이력 이동평균 매입가 기준 자동 추정
    history_events: dict[str, dict[str, Any]] = {}
    for item in cached_executions:
        dt = str(item.get("date") or "").strip()[:10]
        side = str(item.get("side") or "").strip().upper()
        qty = int(round(float(item.get("cntr_qty", item.get("qty", 0)) or 0)))
        if not dt or side not in ("BUY", "SELL") or qty <= 0:
            continue
        tk = _normalize_ticker(item.get("ticker"))
        if not tk:
            continue
        ev = {
            "date": dt,
            "exec_time": str(item.get("exec_time") or "").strip(),
            "ord_no": str(item.get("ord_no") or "").strip(),
            "ticker": tk,
            "side": side,
            "qty": qty,
            "exec_price": round(float(item.get("exec_price") or 0.0), 2),
            "ref": None,
        }
        history_events[_execution_dedup_key(ev)] = ev

    for k, rec in merged_by_key.items():
        history_events[k] = {
            "date": rec["date"],
            "exec_time": rec["exec_time"],
            "ord_no": rec["ord_no"],
            "ticker": rec["ticker"],
            "side": rec["side"],
            "qty": rec["qty"],
            "exec_price": rec["exec_price"],
            "ref": rec,
        }

    chrono_events = sorted(
        history_events.values(),
        key=lambda e: (
            e["date"],
            e["exec_time"],
            0 if e["side"] == "BUY" else 1,
            e["ord_no"],
        ),
    )
    pos_state: dict[str, tuple[int, float]] = {}
    for ev in chrono_events:
        tk = ev["ticker"]
        cur_qty, avg_cost = pos_state.get(tk, (0, 0.0))
        q = int(ev["qty"])
        px = float(ev["exec_price"])
        if ev["side"] == "BUY" and q > 0 and px > 0:
            new_qty = cur_qty + q
            new_avg = ((cur_qty * avg_cost) + (q * px)) / new_qty if new_qty > 0 else 0.0
            pos_state[tk] = (new_qty, new_avg)
        elif ev["side"] == "SELL" and q > 0:
            ref = ev.get("ref")
            if (
                ref is not None
                and ref.get("realized_pnl_krw") is None
                and cur_qty > 0
                and avg_cost > 1e-12
                and px > 0
            ):
                ref["realized_pnl_krw"] = float(round((px - avg_cost) * q))
                ref["realized_pnl_pct"] = round(((px / avg_cost) - 1.0) * 100.0, 2)
                ref["pnl_estimated"] = True
            rem_qty = max(0, cur_qty - q)
            pos_state[tk] = (rem_qty, avg_cost if rem_qty > 0 else 0.0)

    # 6) 최신순 정렬 및 요약 통계 산출
    trades = list(merged_by_key.values())
    trades.sort(
        key=lambda r: (
            str(r["date"]),
            str(r["exec_time"]),
            str(r["ord_no"]),
            str(r["ticker"]),
        ),
        reverse=True,
    )

    strategy_counts: dict[str, int] = {"ALL": len(trades)}
    for skey, _, _ in STRATEGY_FILTER_SPECS:
        strategy_counts[skey] = 0
    buy_count = 0
    sell_count = 0
    buy_amount_krw = 0
    sell_amount_krw = 0
    realized_pnl_sum = 0.0
    realized_pnl_count = 0

    for t in trades:
        sk = str(t.get("strategy_key") or DIRECT_STRATEGY_KEY)
        strategy_counts[sk] = strategy_counts.get(sk, 0) + 1
        if t["side"] == "BUY":
            buy_count += 1
            buy_amount_krw += int(t["exec_amount_krw"])
        elif t["side"] == "SELL":
            sell_count += 1
            sell_amount_krw += int(t["exec_amount_krw"])
        if t.get("realized_pnl_krw") is not None:
            realized_pnl_sum += float(t["realized_pnl_krw"])
            realized_pnl_count += 1

    meta = dict(api_query_meta or {})
    return {
        "trading_days": int(trading_days),
        "window_start": window_start,
        "window_end": window_end,
        "total_count": len(trades),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "buy_amount_krw": buy_amount_krw,
        "sell_amount_krw": sell_amount_krw,
        "realized_pnl_krw": int(round(realized_pnl_sum)),
        "has_realized_pnl": realized_pnl_count > 0,
        "strategy_counts": strategy_counts,
        "api_queried_days": int(meta.get("queried_days", 0)),
        "api_succeeded_days": int(meta.get("succeeded_days", 0)),
        "api_failed_dates": list(meta.get("failed_dates") or []),
        "trades": trades,
    }


# =============================================================================
# 4. 순백색(#FFFFFF) 일자별 총자산 추이 차트 생성
# =============================================================================
def _configure_korean_font() -> None:
    from matplotlib import font_manager

    installed = {f.name for f in font_manager.fontManager.ttflist}
    for candidate in ("Malgun Gothic", "NanumGothic", "AppleGothic", "DejaVu Sans"):
        if candidate in installed:
            plt.rcParams["font.family"] = candidate
            break
    plt.rcParams["axes.unicode_minus"] = False


def render_equity_chart(
    equity_history: Sequence[dict[str, Any]],
    *,
    initial_capital_krw: int = DEFAULT_INITIAL_CAPITAL_KRW,
    output_png_path: Path | str | None = DEFAULT_EQUITY_CHART_PNG,
) -> str:
    """
    순백색(#FFFFFF) 배경의 일자별 총자산 추이 차트를 생성하고
    PNG 파일 저장 + HTML 내장용 base64 data URI 문자열을 반환한다.
    """
    _configure_korean_font()

    fig, ax = plt.subplots(figsize=(10.5, 3.8), dpi=150)
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#FFFFFF")

    recent = list(equity_history)[-60:]
    if not recent:
        ax.text(
            0.5,
            0.5,
            "누적 자산 이력이 없습니다.",
            ha="center",
            va="center",
            fontsize=11,
            color="#475569",
            transform=ax.transAxes,
        )
        ax.axis("off")
    else:
        dates = [str(r["date"]) for r in recent]
        equities = [int(r["total_equity_krw"]) for r in recent]
        base_cap = int(recent[-1].get("initial_capital_krw") or initial_capital_krw)
        x_idx = list(range(len(dates)))

        latest_eq = equities[-1]
        latest_ret = float(recent[-1].get("cum_return_pct", 0.0))
        line_color = "#DC2626" if latest_eq > base_cap else "#2563EB" if latest_eq < base_cap else "#1D4ED8"
        fill_color = "#FEE2E2" if latest_eq > base_cap else "#DBEAFE"

        # 초기 원금 기준선 (수평 점선)
        if base_cap > 0:
            ax.axhline(
                y=base_cap,
                color="#64748B",
                linestyle="--",
                linewidth=1.1,
                alpha=0.85,
                label=f"초기 원금 ({base_cap:,}원)",
                zorder=2,
            )

        if len(x_idx) == 1:
            ax.scatter(
                x_idx,
                equities,
                color=line_color,
                s=75,
                zorder=4,
                label="총 평가자산",
            )
            ax.set_xlim(-0.6, 0.6)
        else:
            ax.plot(
                x_idx,
                equities,
                color=line_color,
                linewidth=2.3,
                marker="o",
                markersize=4.5 if len(x_idx) <= 30 else 2.8,
                zorder=4,
                label="총 평가자산",
            )
            ymin_fill = min(min(equities), base_cap) if base_cap > 0 else min(equities)
            ax.fill_between(x_idx, equities, ymin_fill, color=fill_color, alpha=0.22, zorder=1)

        # Y축 범위 여유 확보
        y_vals = equities + ([base_cap] if base_cap > 0 else [])
        y_min, y_max = min(y_vals), max(y_vals)
        pad = max((y_max - y_min) * 0.25, max(base_cap, latest_eq, 1_000_000) * 0.015)
        ax.set_ylim(y_min - pad, y_max + pad)

        # 최신 포인트 값 라벨
        sign_str = "+" if latest_ret > 0 else ""
        ax.annotate(
            f"{latest_eq:,}원 ({sign_str}{latest_ret:.2f}%)",
            xy=(x_idx[-1], latest_eq),
            xytext=(0, 12),
            textcoords="offset points",
            ha="center" if len(x_idx) == 1 else "right",
            va="bottom",
            fontsize=9.2,
            fontweight="bold",
            color="#111827",
            bbox={
                "boxstyle": "round,pad=0.3",
                "facecolor": "#FFFFFF",
                "edgecolor": "#CBD5E1",
                "linewidth": 0.9,
            },
            zorder=5,
        )

        # X축 눈금 (과밀 방지)
        if len(dates) <= 10:
            tick_positions = x_idx
        else:
            step = max(1, len(dates) // 8)
            tick_positions = list(range(0, len(dates), step))
            if (len(dates) - 1) not in tick_positions:
                tick_positions.append(len(dates) - 1)
        ax.set_xticks(tick_positions)
        ax.set_xticklabels(
            [dates[i][5:] if len(dates[i]) >= 10 else dates[i] for i in tick_positions],
            fontsize=8.5,
            color="#334155",
        )

        # Y축 포맷 (만원 단위 가독성)
        ax.yaxis.set_major_formatter(
            mticker.FuncFormatter(lambda v, _: f"{v / 10_000:,.0f}만")
        )
        ax.tick_params(axis="y", labelsize=8.5, colors="#334155")

        ax.grid(True, axis="y", color="#E2E8F0", linestyle="-", linewidth=0.8, zorder=0)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#CBD5E1")
        ax.spines["bottom"].set_color("#CBD5E1")
        ax.set_title(
            "일자별 계좌 총 평가자산 추이 (원 / 만원 단위)",
            fontsize=10.5,
            fontweight="bold",
            color="#111827",
            loc="left",
            pad=10,
        )
        ax.legend(
            loc="upper left",
            frameon=True,
            facecolor="#FFFFFF",
            edgecolor="#E2E8F0",
            fontsize=8.5,
        )

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#FFFFFF", edgecolor="none")
    plt.close(fig)
    png_bytes = buf.getvalue()

    if output_png_path is not None:
        out_p = Path(output_png_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(png_bytes)

    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"


# =============================================================================
# 5. 순백색(#FFFFFF) PC + 모바일 반응형 HTML 대시보드 생성
# =============================================================================
def _pnl_cls(val: float) -> str:
    if val > 1e-12:
        return "up"
    if val < -1e-12:
        return "down"
    return ""


def _fmt_signed_krw(val: int | float) -> str:
    iv = int(round(val))
    if iv > 0:
        return f"+{iv:,}원"
    if iv < 0:
        return f"{iv:,}원"
    return "0원"


def _fmt_signed_pct(val: float) -> str:
    fv = float(val)
    if fv > 1e-12:
        return f"+{fv:.2f}%"
    if fv < -1e-12:
        return f"{fv:.2f}%"
    return "0.00%"


def _fmt_price(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}원"
    return f"{val:,.1f}원"


def render_dashboard_html(
    *,
    account_summary: dict[str, Any],
    today_executions: Sequence[dict[str, Any]],
    equity_history: Sequence[dict[str, Any]],
    all_executions_history: Sequence[dict[str, Any]],
    chart_data_uri: str,
    as_of_date: str,
    generated_at_kst: str,
    initial_capital_krw: int = DEFAULT_INITIAL_CAPITAL_KRW,
    strategy_overview: dict[str, Any] | None = None,
    recent_10d_summary: dict[str, Any] | None = None,
) -> str:
    esc = html_lib.escape
    strat_ov = strategy_overview or {}
    strat_list: list[dict[str, Any]] = list(strat_ov.get("strategies") or [])
    ticker_strat_map: dict[str, list[tuple[str, str]]] = dict(strat_ov.get("ticker_to_strategies") or {})

    if recent_10d_summary is None:
        recent_10d = build_recent_10d_trades(
            as_of_date=as_of_date,
            api_executions=today_executions,
            cached_executions=all_executions_history,
            strategy_overview=strat_ov,
            trading_days=DEFAULT_RECENT_TRADING_DAYS,
        )
    else:
        recent_10d = recent_10d_summary

    recent_trades: list[dict[str, Any]] = list(recent_10d.get("trades") or [])
    recent_window_start = str(recent_10d.get("window_start") or as_of_date)
    recent_window_end = str(recent_10d.get("window_end") or as_of_date)
    recent_trading_days = int(recent_10d.get("trading_days") or DEFAULT_RECENT_TRADING_DAYS)
    recent_total_cnt = int(recent_10d.get("total_count", len(recent_trades)))
    recent_buy_cnt = int(recent_10d.get("buy_count", 0))
    recent_sell_cnt = int(recent_10d.get("sell_count", 0))
    recent_buy_amt = int(recent_10d.get("buy_amount_krw", 0))
    recent_sell_amt = int(recent_10d.get("sell_amount_krw", 0))
    recent_real_pnl = int(recent_10d.get("realized_pnl_krw", 0))
    recent_has_real_pnl = bool(recent_10d.get("has_realized_pnl", False))
    strat_counts: dict[str, int] = dict(recent_10d.get("strategy_counts") or {})
    api_queried_days = int(recent_10d.get("api_queried_days", 0))
    api_succeeded_days = int(recent_10d.get("api_succeeded_days", 0))
    api_failed_dates: list[str] = list(recent_10d.get("api_failed_dates") or [])

    def _render_strat_pills_for_ticker(tk: str) -> str:
        items = ticker_strat_map.get(_normalize_ticker(tk)) or []
        if not items:
            return "<span class='pill-strat-other'>계좌직접</span>"
        return " ".join(
            f"<span class='pill-strat {esc(cls)}'>{esc(lbl)}</span>"
            for lbl, cls in items
        )

    total_equity = int(account_summary["total_equity_krw"])
    cash_krw = int(account_summary["cash_krw"])
    deposit_krw = int(account_summary.get("deposit_krw", cash_krw))
    d2_deposit_krw = int(account_summary.get("d2_deposit_krw", deposit_krw))
    total_purchase = int(account_summary["total_purchase_krw"])
    total_eval = int(account_summary["total_eval_krw"])
    total_pnl = int(account_summary["total_unrealized_pnl_krw"])
    total_pnl_pct = float(account_summary.get("total_unrealized_pnl_pct", 0.0))
    holdings: list[dict[str, Any]] = list(account_summary.get("holdings") or [])
    holdings_count = len(holdings)
    account_masked = str(account_summary.get("account_no_masked") or "모의계좌")

    latest_hist = equity_history[-1] if equity_history else None
    base_capital = (
        int(latest_hist["initial_capital_krw"])
        if latest_hist and int(latest_hist.get("initial_capital_krw") or 0) > 0
        else int(initial_capital_krw)
    )
    cum_pnl_krw = total_equity - base_capital
    cum_return_pct = (
        round((cum_pnl_krw / base_capital) * 100.0, 2) if base_capital > 0 else 0.0
    )
    daily_chg_krw = int(latest_hist.get("daily_change_krw", 0)) if latest_hist else 0
    daily_chg_pct = float(latest_hist.get("daily_change_pct", 0.0)) if latest_hist else 0.0

    # 1) 현재 보유 종목 전체 (최상단 핵심 섹션: PC 테이블 + 모바일 세로 카드)
    if holdings:
        holding_rows_html: list[str] = []
        holding_cards_html: list[str] = []
        for idx, h in enumerate(holdings, start=1):
            p_cls = _pnl_cls(float(h["unrealized_pnl_pct"]))
            k_cls = _pnl_cls(float(h["unrealized_pnl_krw"]))
            strat_pills_html = _render_strat_pills_for_ticker(str(h["ticker"]))
            name_esc = esc(str(h["name"]))
            ticker_esc = esc(str(h["ticker"]))
            qty_i = int(h["qty"])
            tradable_i = int(h["tradable_qty"])
            avg_px_str = _fmt_price(float(h["avg_price"]))
            cur_px_str = _fmt_price(float(h["current_price"]))
            eval_amt_i = int(h["eval_amount_krw"])
            pnl_krw_str = _fmt_signed_krw(int(h["unrealized_pnl_krw"]))
            pnl_pct_str = _fmt_signed_pct(float(h["unrealized_pnl_pct"]))
            weight_str = f"{float(h['weight_pct']):.2f}%"

            holding_rows_html.append(
                "<tr>"
                f"<td class='ctr muted'>{idx}</td>"
                f"<td class='ctr'>{strat_pills_html}</td>"
                f"<td class='bold'>{name_esc}<div class='sub'>{ticker_esc}</div></td>"
                f"<td class='num'>{qty_i:,}주<div class='sub'>가능 {tradable_i:,}주</div></td>"
                f"<td class='num'>{avg_px_str}</td>"
                f"<td class='num bold'>{cur_px_str}</td>"
                f"<td class='num'>{eval_amt_i:,}원</td>"
                f"<td class='num bold {k_cls}'>{pnl_krw_str}</td>"
                f"<td class='num bold {p_cls}'>{pnl_pct_str}</td>"
                f"<td class='num'>{weight_str}</td>"
                "</tr>"
            )
            holding_cards_html.append(
                "<article class='m-card holding-card'>"
                "<div class='m-card-head'>"
                "<div class='m-card-title-wrap'>"
                f"<div class='m-badges'>{strat_pills_html}</div>"
                f"<div class='m-stock-name'>{name_esc} <span class='m-ticker'>{ticker_esc}</span></div>"
                "</div>"
                "<div class='m-card-pnl'>"
                f"<div class='m-pnl-pct {p_cls}'>{pnl_pct_str}</div>"
                f"<div class='m-pnl-krw {k_cls}'>{pnl_krw_str}</div>"
                "</div>"
                "</div>"
                "<div class='m-grid'>"
                f"<div class='m-kv'><span class='m-k'>보유수량</span><span class='m-v'>{qty_i:,}주 (가능 {tradable_i:,})</span></div>"
                f"<div class='m-kv'><span class='m-k'>평가금액</span><span class='m-v bold'>{eval_amt_i:,}원</span></div>"
                f"<div class='m-kv'><span class='m-k'>매입가</span><span class='m-v'>{avg_px_str}</span></div>"
                f"<div class='m-kv'><span class='m-k'>현재가</span><span class='m-v bold'>{cur_px_str}</span></div>"
                f"<div class='m-kv'><span class='m-k'>평가손익</span><span class='m-v bold {k_cls}'>{pnl_krw_str}</span></div>"
                f"<div class='m-kv'><span class='m-k'>계좌 비중</span><span class='m-v'>{weight_str}</span></div>"
                "</div>"
                "</article>"
            )

        tot_weight = round((total_eval / total_equity) * 100.0, 2) if total_equity > 0 else 0.0
        holding_cards_html.append(
            "<article class='m-card m-card-sum'>"
            "<div class='m-card-head'>"
            f"<div class='m-stock-name'>보유 합계 ({holdings_count}종목)</div>"
            "<div class='m-card-pnl'>"
            f"<div class='m-pnl-pct {_pnl_cls(total_pnl_pct)}'>{_fmt_signed_pct(total_pnl_pct)}</div>"
            f"<div class='m-pnl-krw {_pnl_cls(total_pnl)}'>{_fmt_signed_krw(total_pnl)}</div>"
            "</div>"
            "</div>"
            "<div class='m-grid'>"
            f"<div class='m-kv'><span class='m-k'>총 매입금액</span><span class='m-v'>{total_purchase:,}원</span></div>"
            f"<div class='m-kv'><span class='m-k'>총 평가금액</span><span class='m-v bold'>{total_eval:,}원</span></div>"
            f"<div class='m-kv'><span class='m-k'>주식 비중</span><span class='m-v bold'>{tot_weight:.2f}%</span></div>"
            f"<div class='m-kv'><span class='m-k'>가용 예수금</span><span class='m-v'>{cash_krw:,}원</span></div>"
            "</div>"
            "</article>"
        )
        holdings_section_body = (
            "<div class='table-wrap desktop-only'><table>"
            "<thead><tr>"
            "<th>#</th><th>전략</th><th>종목명 (코드)</th><th>보유수량</th><th>매입가</th>"
            "<th>현재가</th><th>평가금액</th><th>평가손익</th><th>수익률(%)</th><th>계좌 비중</th>"
            "</tr></thead>"
            f"<tbody>{''.join(holding_rows_html)}</tbody>"
            "<tfoot><tr class='sum-row'>"
            "<td colspan='3' class='bold'>보유 종목 합계</td>"
            f"<td class='num bold'>{holdings_count}종목</td>"
            f"<td class='num muted'>매입 {total_purchase:,}원</td>"
            "<td></td>"
            f"<td class='num bold'>{total_eval:,}원</td>"
            f"<td class='num bold {_pnl_cls(total_pnl)}'>{_fmt_signed_krw(total_pnl)}</td>"
            f"<td class='num bold {_pnl_cls(total_pnl_pct)}'>{_fmt_signed_pct(total_pnl_pct)}</td>"
            f"<td class='num bold'>{tot_weight:.2f}%</td>"
            "</tr></tfoot>"
            "</table></div>"
            f"<div class='mobile-cards mobile-only'>{''.join(holding_cards_html)}</div>"
        )
    else:
        holdings_section_body = (
            "<div class='empty-box'>현재 보유 중인 종목이 없습니다. (전액 현금 보유 상태)</div>"
        )

    # 2) 최근 10일간 매매 종목 전체 (전략별/구분별 필터 + PC 테이블 + 모바일 세로 카드)
    today_status_text = (
        f"오늘({esc(as_of_date)}) 체결·주문 {len(today_executions)}건"
        if today_executions
        else f"오늘 체결 내역 없음 ({esc(as_of_date)})"
    )
    api_cov_note = ""
    if api_queried_days > 0:
        if api_failed_dates:
            api_cov_note = (
                f" · 키움 API {api_succeeded_days}/{api_queried_days}거래일 "
                "(일부 일자 로컬/캐시 원장 보완)"
            )
        else:
            api_cov_note = f" · 키움 API {api_succeeded_days}거래일 + 원장 통합"

    # 전략별/구분별 필터 버튼 생성
    strat_filter_btns: list[str] = [
        f"<button type='button' class='filter-btn active' data-filter-strategy='ALL'>"
        f"전체 <span class='f-cnt'>{recent_total_cnt}</span></button>"
    ]
    for skey, slbl, _ in STRATEGY_FILTER_SPECS:
        scnt = int(strat_counts.get(skey, 0))
        strat_filter_btns.append(
            f"<button type='button' class='filter-btn' data-filter-strategy='{esc(skey)}'>"
            f"{esc(slbl)} <span class='f-cnt'>{scnt}</span></button>"
        )
    side_filter_btns_html = (
        f"<button type='button' class='filter-btn active' data-filter-side='ALL'>전체 <span class='f-cnt'>{recent_total_cnt}</span></button>"
        f"<button type='button' class='filter-btn' data-filter-side='BUY'>매수 <span class='f-cnt'>{recent_buy_cnt}</span></button>"
        f"<button type='button' class='filter-btn' data-filter-side='SELL'>매도 <span class='f-cnt'>{recent_sell_cnt}</span></button>"
    )

    real_pnl_summary_html = (
        f"<span class='bold {_pnl_cls(recent_real_pnl)}'>{_fmt_signed_krw(recent_real_pnl)}</span>"
        if recent_has_real_pnl
        else "<span class='muted'>-</span>"
    )
    recent_summary_strip = (
        "<div class='trade-summary-strip'>"
        f"<div class='ts-chip'><span class='ts-lbl'>조회 구간</span><span class='ts-val'>{esc(recent_window_start)} ~ {esc(recent_window_end)} ({recent_trading_days}거래일)</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>당일 상태</span><span class='ts-val'>{today_status_text}</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>매수 / 매도</span><span class='ts-val'><span class='up bold'>매수 {recent_buy_cnt}건</span> ({recent_buy_amt:,}원) · <span class='down bold'>매도 {recent_sell_cnt}건</span> ({recent_sell_amt:,}원)</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>집계 실현손익</span><span class='ts-val'>{real_pnl_summary_html}</span></div>"
        "</div>"
    )

    filter_toolbar_html = (
        "<div class='filter-bar' id='trades-10d-filters'>"
        "<div class='filter-row'>"
        "<span class='filter-label'>전략</span>"
        f"<div class='filter-group' role='group' aria-label='전략 필터'>{''.join(strat_filter_btns)}</div>"
        "</div>"
        "<div class='filter-row'>"
        "<span class='filter-label'>구분</span>"
        f"<div class='filter-group' role='group' aria-label='매수/매도 필터'>{side_filter_btns_html}</div>"
        f"<span class='filter-count' id='trade-filter-count'>표시 중: {recent_total_cnt}건 / 전체 {recent_total_cnt}건</span>"
        "</div>"
        "</div>"
    )

    if recent_trades:
        t10_rows_html: list[str] = []
        t10_cards_html: list[str] = []
        for tr in recent_trades:
            skey = esc(str(tr.get("strategy_key") or DIRECT_STRATEGY_KEY))
            slbl = esc(str(tr.get("strategy_label") or DIRECT_STRATEGY_LABEL))
            bcls = esc(str(tr.get("badge_cls") or DIRECT_STRATEGY_BADGE_CLS))
            strat_badge_html = (
                f"<span class='pill-strat-other'>{slbl}</span>"
                if bcls == DIRECT_STRATEGY_BADGE_CLS
                else f"<span class='pill-strat {bcls}'>{slbl}</span>"
            )
            side = str(tr.get("side") or "").upper()
            side_pill = (
                "<span class='pill-buy'>매수</span>"
                if side == "BUY"
                else "<span class='pill-sell'>매도</span>"
            )
            dt_str = esc(str(tr.get("date") or ""))
            tm_str = esc(str(tr.get("exec_time") or "-"))
            name_esc = esc(str(tr.get("name") or ""))
            ticker_esc = esc(str(tr.get("ticker") or ""))
            qty_i = int(tr.get("qty") or 0)
            px_str = _fmt_price(float(tr.get("exec_price") or 0.0))
            amt_i = int(tr.get("exec_amount_krw") or 0)
            ord_no_str = str(tr.get("ord_no") or "").strip()
            reason_str = str(tr.get("reason") or "").strip()
            sub_meta_parts = [p for p in (ticker_esc, esc(reason_str) if reason_str else "") if p]
            sub_meta_html = " · ".join(sub_meta_parts)

            if tr.get("realized_pnl_krw") is not None:
                pk = float(tr["realized_pnl_krw"])
                pp = float(tr.get("realized_pnl_pct") or 0.0)
                est_tag = (
                    " <span class='sub' title='체결 원장 이동평균 단가 기준 추정'>(추정)</span>"
                    if tr.get("pnl_estimated")
                    else ""
                )
                pnl_cell = (
                    f"<span class='bold {_pnl_cls(pk)}'>"
                    f"{_fmt_signed_krw(pk)} ({_fmt_signed_pct(pp)})</span>{est_tag}"
                )
            else:
                pnl_cell = "<span class='muted'>-</span>"

            t10_rows_html.append(
                f"<tr class='trade-item trade-row' data-strategy='{skey}' data-side='{esc(side)}'>"
                f"<td class='ctr'>{dt_str}<div class='sub'>{tm_str}</div></td>"
                f"<td class='ctr'>{strat_badge_html}</td>"
                f"<td class='bold'>{name_esc}<div class='sub'>{sub_meta_html}</div></td>"
                f"<td class='ctr'>{side_pill}</td>"
                f"<td class='num'>{qty_i:,}주</td>"
                f"<td class='num'>{px_str}</td>"
                f"<td class='num bold'>{amt_i:,}원"
                + (f"<div class='sub'>#{esc(ord_no_str)}</div>" if ord_no_str else "")
                + "</td>"
                f"<td class='num'>{pnl_cell}</td>"
                "</tr>"
            )
            t10_cards_html.append(
                f"<article class='m-card trade-card trade-item' data-strategy='{skey}' data-side='{esc(side)}'>"
                "<div class='m-card-head'>"
                f"<div class='m-badges'>{strat_badge_html} {side_pill}</div>"
                f"<div class='m-date'>{dt_str} {tm_str}</div>"
                "</div>"
                "<div class='m-trade-title-row'>"
                f"<div class='m-stock-name'>{name_esc} <span class='m-ticker'>{ticker_esc}</span></div>"
                f"<div class='m-trade-pnl'>{pnl_cell}</div>"
                "</div>"
                "<div class='m-grid m-grid-3'>"
                f"<div class='m-kv'><span class='m-k'>수량</span><span class='m-v'>{qty_i:,}주</span></div>"
                f"<div class='m-kv'><span class='m-k'>체결가</span><span class='m-v'>{px_str}</span></div>"
                f"<div class='m-kv'><span class='m-k'>체결금액</span><span class='m-v bold'>{amt_i:,}원</span></div>"
                "</div>"
                + (
                    f"<div class='m-foot-note'>{esc(reason_str)}"
                    + (f" · 주문 #{esc(ord_no_str)}" if ord_no_str else "")
                    + "</div>"
                    if (reason_str or ord_no_str)
                    else ""
                )
                + "</article>"
            )

        recent_10d_body = (
            f"{recent_summary_strip}"
            f"{filter_toolbar_html}"
            "<div class='table-wrap desktop-only' id='trades-10d-table-wrap'><table id='trades-10d-table'>"
            "<thead><tr>"
            "<th>일자 · 시간</th><th>전략</th><th>종목명 (코드)</th><th>구분</th>"
            "<th>수량</th><th>체결가</th><th>체결금액</th><th>실현손익 (수익률%)</th>"
            "</tr></thead>"
            f"<tbody>{''.join(t10_rows_html)}</tbody>"
            "</table></div>"
            f"<div class='mobile-cards mobile-only' id='trades-10d-cards'>{''.join(t10_cards_html)}</div>"
            "<div id='trades-10d-empty-filter' class='empty-box' style='display:none;'>"
            "선택한 전략·구분 조건에 해당하는 매매 내역이 없습니다.</div>"
        )
    else:
        recent_10d_body = (
            f"{recent_summary_strip}"
            f"{filter_toolbar_html}"
            "<div class='empty-box'>"
            f"최근 {recent_trading_days}거래일({esc(recent_window_start)} ~ {esc(recent_window_end)}) "
            "매수·매도 체결 내역이 없습니다."
            "</div>"
        )

    # 3) 3개 전략 일일 매매·손익 통합 현황 섹션 (3분봉 단타 · 주봉 마스터 · 거북선 라인)
    if strat_list:
        s_rows_html: list[str] = []
        tot_alloc = 0
        tot_open = 0
        tot_buys = 0
        tot_sells = 0
        tot_blk = 0
        tot_real = 0
        tot_unreal = 0
        for st_item in strat_list:
            tot_alloc += int(st_item["allocated_capital_krw"])
            tot_open += int(st_item["open_positions_count"])
            tot_buys += int(st_item["today_buys"])
            tot_sells += int(st_item["today_sells"])
            tot_blk += int(st_item["today_blocked"])
            tot_real += int(st_item["today_realized_pnl_krw"])
            tot_unreal += int(st_item["unrealized_pnl_krw"])

            conn_pill = (
                "<span class='pill-ok'>연결됨</span>"
                if st_item.get("connected")
                else "<span class='pill-wait'>로컬미연결</span>"
            )
            open_sub = ", ".join(st_item.get("open_names") or []) or "-"
            upd = str(st_item.get("updated_at") or "-")
            rep_sub = (
                f"<div class='sub'>리포트: {esc(str(st_item['daily_report_name']))}</div>"
                if st_item.get("daily_report_name")
                else ""
            )
            r_pnl = int(st_item["today_realized_pnl_krw"])
            u_pnl = int(st_item["unrealized_pnl_krw"])
            t_pnl = int(st_item["total_pnl_krw"])
            s_rows_html.append(
                "<tr>"
                f"<td><span class='pill-strat {esc(str(st_item['badge_cls']))}'>{esc(str(st_item['label']))}</span>"
                f"<div class='sub'>{esc(str(st_item['key']))}</div></td>"
                f"<td class='ctr'>{conn_pill}</td>"
                f"<td class='num'>{int(st_item['allocated_capital_krw']):,}원</td>"
                f"<td class='ctr bold'>{int(st_item['open_positions_count'])}종목<div class='sub'>{esc(open_sub)}</div></td>"
                f"<td class='ctr'>매수 {int(st_item['today_buys'])} / 매도 {int(st_item['today_sells'])}"
                f"<div class='sub'>차단 {int(st_item['today_blocked'])}건</div></td>"
                f"<td class='num bold {_pnl_cls(r_pnl)}'>{_fmt_signed_krw(r_pnl)}</td>"
                f"<td class='num bold {_pnl_cls(u_pnl)}'>{_fmt_signed_krw(u_pnl)}</td>"
                f"<td class='num bold {_pnl_cls(t_pnl)}'>{_fmt_signed_krw(t_pnl)}</td>"
                f"<td class='ctr muted'>{esc(upd)}{rep_sub}</td>"
                "</tr>"
            )
        tot_sum_pnl = tot_real + tot_unreal
        strat_table_html = (
            "<div class='table-wrap'><table>"
            "<thead><tr>"
            "<th>전략명</th><th>상태</th><th>배정 자본금</th><th>보유 포지션</th>"
            "<th>당일 체결 (매수/매도)</th><th>당일 실현손익</th><th>보유 평가손익</th>"
            "<th>전략 합산손익</th><th>원장 갱신 / 리포트</th>"
            "</tr></thead>"
            f"<tbody>{''.join(s_rows_html)}</tbody>"
            "<tfoot><tr class='sum-row'>"
            "<td colspan='2' class='bold'>3개 전략 합계</td>"
            f"<td class='num bold'>{tot_alloc:,}원</td>"
            f"<td class='ctr bold'>{tot_open}종목</td>"
            f"<td class='ctr bold'>매수 {tot_buys} / 매도 {tot_sells} (차단 {tot_blk})</td>"
            f"<td class='num bold {_pnl_cls(tot_real)}'>{_fmt_signed_krw(tot_real)}</td>"
            f"<td class='num bold {_pnl_cls(tot_unreal)}'>{_fmt_signed_krw(tot_unreal)}</td>"
            f"<td class='num bold {_pnl_cls(tot_sum_pnl)}'>{_fmt_signed_krw(tot_sum_pnl)}</td>"
            "<td></td>"
            "</tr></tfoot>"
            "</table></div>"
        )
        strategy_section_html = f"""
  <section class="panel">
    <div class="sec-head">
      <h2>3. 전략별 일일 매매·손익 통합 현황 (3분봉 단타 · 주봉 마스터 · 거북선 라인)</h2>
      <span class="sec-sub">각 전략 원장(JSON/CSV) 읽기 전용 자동 집계 · 좌우 스크롤 지원</span>
    </div>
    {strat_table_html}
  </section>"""
    else:
        strategy_section_html = ""

    # 4) 최근 30영업일 일별 결산 요약 테이블 (최신일 상단)
    recent_30_equity = list(reversed(equity_history[-30:]))
    if recent_30_equity:
        eq_rows_html = []
        for r in recent_30_equity:
            pnl_v = int(r["total_unrealized_pnl_krw"])
            d_chg = int(r["daily_change_krw"])
            d_pct = float(r["daily_change_pct"])
            c_pct = float(r["cum_return_pct"])
            eq_rows_html.append(
                "<tr>"
                f"<td class='ctr bold'>{esc(str(r['date']))}</td>"
                f"<td class='num bold'>{int(r['total_equity_krw']):,}원</td>"
                f"<td class='num'>{int(r['cash_krw']):,}원</td>"
                f"<td class='num'>{int(r['total_purchase_krw']):,}원</td>"
                f"<td class='num bold {_pnl_cls(pnl_v)}'>{_fmt_signed_krw(pnl_v)}</td>"
                f"<td class='num {_pnl_cls(d_chg)}'>{_fmt_signed_krw(d_chg)} ({_fmt_signed_pct(d_pct)})</td>"
                f"<td class='num bold {_pnl_cls(c_pct)}'>{_fmt_signed_pct(c_pct)}</td>"
                f"<td class='ctr'>{int(r.get('holdings_count', 0))}종목</td>"
                "</tr>"
            )
        equity_table_body = (
            "<div class='table-wrap'><table>"
            "<thead><tr>"
            "<th>일자</th><th>총 평가자산</th><th>가용 예수금</th><th>총 매입금액</th>"
            "<th>총 평가손익</th><th>전일 대비 (원/%)</th><th>누적 수익률</th><th>보유</th>"
            "</tr></thead>"
            f"<tbody>{''.join(eq_rows_html)}</tbody>"
            "</table></div>"
        )
    else:
        equity_table_body = "<div class='empty-box'>일별 자산 결산 이력이 없습니다.</div>"

    # 5) 누적 체결 원장 최근 50건 (최신순)
    recent_50_ledger = list(reversed(all_executions_history[-50:]))
    if recent_50_ledger:
        led_rows_html = []
        for ex in recent_50_ledger:
            side_pill = (
                "<span class='pill-buy'>매수</span>"
                if ex.get("side") == "BUY"
                else "<span class='pill-sell'>매도</span>"
            )
            led_rows_html.append(
                "<tr>"
                f"<td class='ctr'>{esc(str(ex.get('date') or ''))}</td>"
                f"<td class='ctr'>{esc(str(ex.get('exec_time') or '-'))}</td>"
                f"<td class='bold'>{esc(str(ex.get('name') or ''))}<div class='sub'>{esc(str(ex.get('ticker') or ''))}</div></td>"
                f"<td class='ctr'>{side_pill}</td>"
                f"<td class='num'>{int(ex.get('qty') or 0):,}주</td>"
                f"<td class='num'>{_fmt_price(float(ex.get('exec_price') or 0.0))}</td>"
                f"<td class='num bold'>{int(ex.get('exec_amount_krw') or 0):,}원</td>"
                f"<td class='ctr'><span class='pill-ok'>{esc(str(ex.get('status') or '체결'))}</span></td>"
                f"<td class='ctr muted'>{esc(str(ex.get('ord_no') or '-'))}</td>"
                "</tr>"
            )
        ledger_body = (
            "<div class='table-wrap'><table>"
            "<thead><tr>"
            "<th>체결일</th><th>시간</th><th>종목명 (코드)</th><th>구분</th>"
            "<th>수량</th><th>체결가</th><th>체결금액</th><th>상태</th><th>주문번호</th>"
            "</tr></thead>"
            f"<tbody>{''.join(led_rows_html)}</tbody>"
            "</table></div>"
        )
    else:
        ledger_body = (
            "<div class='empty-box'>누적 체결 원장(data/all_executions_history.csv) 내역이 아직 없습니다.</div>"
        )

    chart_img_html = (
        f"<div class='chart-box'><img src='{chart_data_uri}' alt='일자별 총자산 추이 차트'></div>"
        if chart_data_uri
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>키움 모의투자 통합 계좌 대시보드 ({esc(as_of_date)})</title>
<style>
  :root {{
    --bg: #FFFFFF;
    --surface: #FFFFFF;
    --soft: #F8FAFC;
    --border: #E2E8F0;
    --text: #111827;
    --muted: #475569;
    --up: #DC2626;
    --down: #2563EB;
    --accent: #1D4ED8;
    --ok: #059669;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: #FFFFFF;
    color: var(--text);
    font-family: "Malgun Gothic", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    line-height: 1.5;
    -webkit-text-size-adjust: 100%;
  }}
  body {{ padding: 20px; }}
  .wrap {{ max-width: 1380px; margin: 0 auto; background: #FFFFFF; }}
  header {{
    border-bottom: 2px solid #111827;
    padding-bottom: 12px;
    margin-bottom: 12px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-end;
    gap: 10px;
  }}
  h1 {{ margin: 0; font-size: 1.48rem; color: #111827; letter-spacing: -0.3px; }}
  h2 {{ margin: 0; font-size: 1.06rem; color: #111827; }}
  .meta {{ font-size: 0.83rem; color: var(--muted); margin-top: 4px; word-break: keep-all; }}
  .mode-pill {{
    font-size: 0.77rem;
    font-weight: 700;
    padding: 5px 11px;
    border-radius: 999px;
    background: #ECFDF5;
    color: #047857;
    border: 1px solid #A7F3D0;
    white-space: nowrap;
  }}

  .refresh-bar {{
    background: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-left: 4px solid var(--accent);
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 16px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    font-size: 0.82rem;
  }}
  .refresh-info {{
    display: flex;
    flex-direction: column;
    gap: 2px;
    color: #1E293B;
  }}
  .refresh-time {{ font-weight: 700; color: #111827; }}
  .refresh-guide {{ color: var(--muted); font-size: 0.78rem; }}
  .refresh-btn {{
    appearance: none;
    background: #FFFFFF;
    color: var(--accent);
    border: 1px solid #93C5FD;
    border-radius: 7px;
    padding: 6px 13px;
    font-size: 0.80rem;
    font-weight: 700;
    cursor: pointer;
    white-space: nowrap;
  }}
  .refresh-btn:hover {{ background: #EFF6FF; }}

  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(205px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }}
  .kpi {{
    background: #FFFFFF;
    border: 1px solid var(--border);
    border-top: 3px solid var(--accent);
    border-radius: 8px;
    padding: 13px 14px;
  }}
  .kpi-lbl {{ font-size: 0.78rem; color: var(--muted); font-weight: 600; }}
  .kpi-val {{
    font-size: 1.24rem;
    font-weight: 800;
    margin-top: 4px;
    font-variant-numeric: tabular-nums;
    word-break: keep-all;
  }}
  .kpi-sub {{ font-size: 0.76rem; color: var(--muted); margin-top: 4px; word-break: keep-all; }}

  .panel {{
    background: #FFFFFF;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    margin-bottom: 16px;
  }}
  .sec-head {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    padding-bottom: 9px;
    margin-bottom: 12px;
    border-bottom: 1px solid var(--border);
  }}
  .sec-sub {{ font-size: 0.80rem; color: var(--muted); font-weight: 600; }}

  .trade-summary-strip {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 12px;
  }}
  .ts-chip {{
    background: var(--soft);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 6px 10px;
    font-size: 0.78rem;
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  .ts-lbl {{ color: var(--muted); font-weight: 700; }}
  .ts-val {{ color: #111827; font-variant-numeric: tabular-nums; }}

  .filter-bar {{
    background: var(--soft);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    margin-bottom: 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .filter-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }}
  .filter-label {{
    font-size: 0.77rem;
    font-weight: 700;
    color: var(--muted);
    min-width: 34px;
  }}
  .filter-group {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .filter-btn {{
    appearance: none;
    background: #FFFFFF;
    color: #334155;
    border: 1px solid #CBD5E1;
    border-radius: 999px;
    padding: 5px 11px;
    font-size: 0.77rem;
    font-weight: 700;
    cursor: pointer;
    line-height: 1.2;
    transition: background 0.12s ease, color 0.12s ease, border-color 0.12s ease;
  }}
  .filter-btn:hover {{ background: #F1F5F9; border-color: #94A3B8; }}
  .filter-btn.active {{
    background: #1D4ED8;
    color: #FFFFFF;
    border-color: #1D4ED8;
  }}
  .filter-btn .f-cnt {{
    font-weight: 600;
    opacity: 0.85;
    margin-left: 2px;
  }}
  .filter-count {{
    margin-left: auto;
    font-size: 0.77rem;
    color: var(--muted);
    font-weight: 600;
  }}

  .chart-box {{
    background: #FFFFFF;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px;
    margin-bottom: 14px;
    text-align: center;
  }}
  .chart-box img {{
    max-width: 100%;
    height: auto;
    display: block;
    margin: 0 auto;
    background: #FFFFFF;
  }}

  .table-wrap {{
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    background: #FFFFFF;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.84rem;
    min-width: 680px;
    background: #FFFFFF;
  }}
  th, td {{
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }}
  th {{
    background: var(--soft);
    color: #334155;
    font-weight: 700;
    text-align: center;
    border-top: 1px solid #CBD5E1;
  }}
  tbody tr:hover td {{ background: #F8FAFC; }}
  tfoot tr.sum-row td {{
    background: #F8FAFC;
    border-top: 2px solid #CBD5E1;
    border-bottom: 1px solid #CBD5E1;
  }}

  /* 모바일 세로 화면 전용 카드 레이아웃 (PC에서는 숨김) */
  .mobile-only {{ display: none; }}
  .mobile-cards {{
    display: none;
    flex-direction: column;
    gap: 10px;
  }}
  .m-card {{
    background: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 9px;
    padding: 11px 12px;
  }}
  .m-card-sum {{
    background: #F8FAFC;
    border: 1.5px solid #94A3B8;
  }}
  .m-card-head {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
    margin-bottom: 8px;
  }}
  .m-card-title-wrap {{ display: flex; flex-direction: column; gap: 4px; min-width: 0; }}
  .m-badges {{ display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }}
  .m-stock-name {{ font-size: 0.94rem; font-weight: 800; color: #111827; word-break: keep-all; }}
  .m-ticker {{ font-size: 0.74rem; font-weight: 500; color: var(--muted); }}
  .m-card-pnl {{ text-align: right; flex-shrink: 0; font-variant-numeric: tabular-nums; }}
  .m-pnl-pct {{ font-size: 0.96rem; font-weight: 800; line-height: 1.2; }}
  .m-pnl-krw {{ font-size: 0.78rem; font-weight: 700; margin-top: 2px; }}
  .m-date {{ font-size: 0.74rem; color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .m-trade-title-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 8px;
    flex-wrap: wrap;
  }}
  .m-trade-pnl {{ font-size: 0.80rem; font-variant-numeric: tabular-nums; }}
  .m-grid {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px 10px;
    padding-top: 8px;
    border-top: 1px solid #E2E8F0;
  }}
  .m-grid-3 {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
  .m-kv {{ display: flex; flex-direction: column; gap: 1px; min-width: 0; }}
  .m-k {{ font-size: 0.70rem; color: var(--muted); font-weight: 600; }}
  .m-v {{ font-size: 0.81rem; color: #111827; font-variant-numeric: tabular-nums; word-break: keep-all; }}
  .m-foot-note {{
    margin-top: 7px;
    padding-top: 6px;
    border-top: 1px dashed #E2E8F0;
    font-size: 0.72rem;
    color: var(--muted);
  }}

  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .ctr {{ text-align: center; }}
  .bold {{ font-weight: 700; }}
  .muted {{ color: var(--muted); }}
  .sub {{ font-size: 0.73rem; color: var(--muted); font-weight: 400; margin-top: 2px; }}
  .up {{ color: var(--up); }}
  .down {{ color: var(--down); }}

  .pill-buy {{
    background: #FEE2E2;
    color: #B91C1C;
    border: 1px solid #FECACA;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 700;
  }}
  .pill-sell {{
    background: #DBEAFE;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 700;
  }}
  .pill-ok {{
    background: #ECFDF5;
    color: #047857;
    border: 1px solid #A7F3D0;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.73rem;
    font-weight: 700;
  }}
  .pill-wait {{
    background: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.73rem;
    font-weight: 700;
  }}
  .pill-strat {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.73rem;
    font-weight: 700;
    white-space: nowrap;
  }}
  .pill-strat-rebound {{
    background: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
  }}
  .pill-strat-weekly {{
    background: #F5F3FF;
    color: #6D28D9;
    border: 1px solid #DDD6FE;
  }}
  .pill-strat-geobuk {{
    background: #FFFBEB;
    color: #B45309;
    border: 1px solid #FDE68A;
  }}
  .pill-strat-other {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 600;
    background: #F1F5F9;
    color: #475569;
    border: 1px solid #CBD5E1;
    white-space: nowrap;
  }}
  .empty-box {{
    padding: 20px 14px;
    text-align: center;
    color: var(--muted);
    background: var(--soft);
    border: 1px dashed #CBD5E1;
    border-radius: 8px;
    font-size: 0.85rem;
    font-weight: 600;
  }}
  footer {{
    text-align: center;
    font-size: 0.77rem;
    color: var(--muted);
    margin-top: 20px;
    padding-top: 12px;
    border-top: 1px solid var(--border);
  }}

  @media (max-width: 768px) {{
    body {{ padding: 10px; }}
    h1 {{ font-size: 1.20rem; }}
    h2 {{ font-size: 0.98rem; }}
    .mode-pill {{ white-space: normal; font-size: 0.72rem; }}
    .refresh-bar {{ padding: 9px 11px; }}
    .refresh-btn {{ width: 100%; text-align: center; padding: 8px 12px; }}
    .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
    .kpi {{ padding: 10px 10px; }}
    .kpi-val {{ font-size: 1.02rem; }}
    .panel {{ padding: 12px 11px; }}
    .desktop-only {{ display: none; }}
    .mobile-only {{ display: block; }}
    .mobile-cards.mobile-only {{ display: flex; }}
    .filter-btn {{ padding: 6px 10px; font-size: 0.76rem; min-height: 32px; }}
    .filter-count {{ margin-left: 0; width: 100%; }}
    .ts-chip {{ width: 100%; }}
    table {{ font-size: 0.79rem; min-width: 600px; }}
    th, td {{ padding: 7px 7px; }}
  }}
  @media (max-width: 400px) {{
    .m-grid-3 {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>키움 모의투자 통합 계좌 대시보드</h1>
      <div class="meta">
        계좌: {esc(account_masked)} · 기준일: {esc(as_of_date)} · 갱신 시각: {esc(generated_at_kst)} ·
        기준 원금: {base_capital:,}원
      </div>
    </div>
    <span class="mode-pill">100% 조회 전용 (Read-Only) · https://mockapi.kiwoom.com</span>
  </header>

  <div class="refresh-bar">
    <div class="refresh-info">
      <div class="refresh-time">최근 갱신 시각: {esc(generated_at_kst)}</div>
      <div class="refresh-guide">
        장중 수동 새로고침 안내: PC 로컬은 <strong>run_account_dashboard_silent.vbs</strong>(또는 <code>python account_dashboard.py</code>) 재실행 후 새로고침 ·
        모바일(GitHub Pages)은 GitHub Actions <strong>Run workflow</strong> 실행(평일 15:35 KST 자동 갱신) 후 아래 버튼을 눌러 주세요.
      </div>
    </div>
    <button type="button" class="refresh-btn" onclick="window.location.reload()">화면 새로고침</button>
  </div>

  <div class="kpi-grid">
    <div class="kpi">
      <div class="kpi-lbl">총 평가자산 (원)</div>
      <div class="kpi-val">{total_equity:,}원</div>
      <div class="kpi-sub">전일 대비 <span class="{_pnl_cls(daily_chg_krw)} bold">{_fmt_signed_krw(daily_chg_krw)} ({_fmt_signed_pct(daily_chg_pct)})</span></div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">누적 수익률 (%)</div>
      <div class="kpi-val {_pnl_cls(cum_return_pct)}">{_fmt_signed_pct(cum_return_pct)}</div>
      <div class="kpi-sub">초기 원금 대비 <span class="{_pnl_cls(cum_pnl_krw)} bold">{_fmt_signed_krw(cum_pnl_krw)}</span></div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">총 평가손익 (원 / %)</div>
      <div class="kpi-val {_pnl_cls(total_pnl)}">{_fmt_signed_krw(total_pnl)}</div>
      <div class="kpi-sub">보유 수익률 <span class="{_pnl_cls(total_pnl_pct)} bold">{_fmt_signed_pct(total_pnl_pct)}</span></div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">가용 예수금 (원)</div>
      <div class="kpi-val">{cash_krw:,}원</div>
      <div class="kpi-sub">예수금 {deposit_krw:,}원 · D+2 {d2_deposit_krw:,}원</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">현재 보유 종목</div>
      <div class="kpi-val">{holdings_count}종목</div>
      <div class="kpi-sub">매입 {total_purchase:,}원 · 평가 {total_eval:,}원</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">최근 {recent_trading_days}거래일 매매</div>
      <div class="kpi-val">{recent_total_cnt}건</div>
      <div class="kpi-sub">매수 {recent_buy_cnt} / 매도 {recent_sell_cnt} · 오늘 {len(today_executions)}건</div>
    </div>
  </div>

  <section class="panel" id="section-holdings">
    <div class="sec-head">
      <h2>1. 현재 보유 종목 전체 ({holdings_count}종목)</h2>
      <span class="sec-sub">수익률 높은 순 정렬 · 수익 빨강 / 손실 파랑</span>
    </div>
    {holdings_section_body}
  </section>

  <section class="panel" id="section-recent-10d">
    <div class="sec-head">
      <h2>2. 최근 10일간 매매 종목 전체 ({recent_total_cnt}건)</h2>
      <span class="sec-sub">{esc(recent_window_start)} ~ {esc(recent_window_end)}{esc(api_cov_note)}</span>
    </div>
    {recent_10d_body}
  </section>
{strategy_section_html}
  <section class="panel">
    <div class="sec-head">
      <h2>4. 일자별 총자산 추이 및 최근 30영업일 결산 요약</h2>
      <span class="sec-sub">누적 원장: data/daily_equity_history.csv ({len(equity_history)}일 기록)</span>
    </div>
    {chart_img_html}
    {equity_table_body}
  </section>

  <section class="panel">
    <div class="sec-head">
      <h2>5. 누적 체결 원장 (최근 50건)</h2>
      <span class="sec-sub">누적 원장: data/all_executions_history.csv (총 {len(all_executions_history)}건)</span>
    </div>
    {ledger_body}
  </section>

  <footer>
    KRX Quant · 키움 모의투자 통합 계좌 대시보드 (100% Read-Only · 주문 API 미포함 · 실전 서버 원천 차단)
  </footer>
</div>
<script>
(function() {{
  var filterBar = document.getElementById('trades-10d-filters');
  if (!filterBar) return;
  var curStrat = 'ALL';
  var curSide = 'ALL';
  var stratBtns = filterBar.querySelectorAll('[data-filter-strategy]');
  var sideBtns = filterBar.querySelectorAll('[data-filter-side]');
  var rows = document.querySelectorAll('#trades-10d-table tbody .trade-item');
  var cards = document.querySelectorAll('#trades-10d-cards .trade-item');
  var countEl = document.getElementById('trade-filter-count');
  var emptyEl = document.getElementById('trades-10d-empty-filter');
  var totalCount = rows.length;

  function applyFilters() {{
    var shown = 0;
    for (var i = 0; i < rows.length; i++) {{
      var r = rows[i];
      var ok = (curStrat === 'ALL' || r.getAttribute('data-strategy') === curStrat)
            && (curSide === 'ALL' || r.getAttribute('data-side') === curSide);
      r.style.display = ok ? '' : 'none';
      if (ok) shown++;
    }}
    for (var j = 0; j < cards.length; j++) {{
      var c = cards[j];
      var okc = (curStrat === 'ALL' || c.getAttribute('data-strategy') === curStrat)
             && (curSide === 'ALL' || c.getAttribute('data-side') === curSide);
      c.style.display = okc ? '' : 'none';
    }}
    if (countEl) {{
      countEl.textContent = '표시 중: ' + shown + '건 / 전체 ' + totalCount + '건';
    }}
    if (emptyEl && totalCount > 0) {{
      emptyEl.style.display = shown === 0 ? '' : 'none';
    }}
  }}

  for (var a = 0; a < stratBtns.length; a++) {{
    stratBtns[a].addEventListener('click', function() {{
      curStrat = this.getAttribute('data-filter-strategy') || 'ALL';
      for (var k = 0; k < stratBtns.length; k++) stratBtns[k].classList.remove('active');
      this.classList.add('active');
      applyFilters();
    }});
  }}
  for (var b = 0; b < sideBtns.length; b++) {{
    sideBtns[b].addEventListener('click', function() {{
      curSide = this.getAttribute('data-filter-side') || 'ALL';
      for (var k = 0; k < sideBtns.length; k++) sideBtns[k].classList.remove('active');
      this.classList.add('active');
      applyFilters();
    }});
  }}
}})();
</script>
</body>
</html>
"""


def write_dashboard_reports(
    html_content: str,
    *,
    report_path: Path | str = DEFAULT_REPORT_HTML,
    docs_path: Path | str = DEFAULT_DOCS_HTML,
) -> tuple[Path, Path]:
    """reports/latest_account_dashboard.html 생성 및 docs/index.html 동일 복사."""
    rep = Path(report_path)
    doc = Path(docs_path)
    rep.parent.mkdir(parents=True, exist_ok=True)
    doc.parent.mkdir(parents=True, exist_ok=True)

    rep.write_text(html_content, encoding="utf-8")
    doc.write_text(html_content, encoding="utf-8")
    return rep, doc


# =============================================================================
# 6. 통합 파이프라인 실행 및 CLI
# =============================================================================
def _configure_windowless_streams() -> None:
    """pythonw.exe 무콘솔 실행 시 stdout/stderr가 None이어도 안전하게 로그에 기록."""
    if sys.stdout is None or sys.stderr is None:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(LOGS_DIR / "last_run.log", "w", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh


def _write_error_log(exc: BaseException) -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    err_path = LOGS_DIR / "dashboard_error.log"
    ts = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    with err_path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n[{ts}] {type(exc).__name__}: {exc}\n{traceback.format_exc()}\n{'=' * 72}\n")
    return err_path


def resolve_initial_capital_krw(
    cli_value: int | None = None,
    *,
    env_path: Path | str = ENV_FILE_PATH,
) -> int:
    if cli_value is not None:
        return int(cli_value)
    raw = os.getenv("INITIAL_CAPITAL_KRW")
    if raw is None or not str(raw).strip():
        raw = load_env_file(env_path).get("INITIAL_CAPITAL_KRW", "")
    text = str(raw or "").strip().replace(",", "")
    if text:
        try:
            return int(round(float(text)))
        except ValueError:
            pass
    return DEFAULT_INITIAL_CAPITAL_KRW


def run_account_dashboard(
    *,
    client: KiwoomMockReadOnlyClient | None = None,
    env_path: Path | str = ENV_FILE_PATH,
    initial_capital_krw: int | None = None,
    daily_equity_csv: Path | str = DEFAULT_DAILY_EQUITY_CSV,
    executions_csv: Path | str = DEFAULT_EXECUTIONS_CSV,
    report_path: Path | str = DEFAULT_REPORT_HTML,
    docs_path: Path | str = DEFAULT_DOCS_HTML,
    chart_png_path: Path | str | None = DEFAULT_EQUITY_CHART_PNG,
    now_kst: datetime | None = None,
    open_browser: bool = False,
    strategy_dirs: dict[str, Path | str] | None = None,
    recent_trading_days: int = DEFAULT_RECENT_TRADING_DAYS,
) -> dict[str, Any]:
    now = now_kst or datetime.now(KST)
    as_of_date = now.strftime("%Y-%m-%d")
    generated_at_kst = now.strftime("%Y-%m-%d %H:%M:%S KST")

    cap_krw = resolve_initial_capital_krw(initial_capital_krw, env_path=env_path)
    api = client or KiwoomMockReadOnlyClient.from_env(env_path=env_path)

    # 1) 키움 모의계좌 실시간 3종 조회 (kt00001 + kt00018 + 최근 10거래일 kt00007)
    account_summary = api.get_account_summary_and_holdings()
    api_recent_executions = api.get_recent_executions(
        as_of_date=now,
        trading_days=recent_trading_days,
    )
    today_executions = [
        r for r in api_recent_executions if str(r.get("date") or "") == as_of_date
    ]

    # 1-B) 3개 전략(3분봉 단타 · 주봉 마스터 · 거북선 라인) 로컬 원장 읽기 전용 집계
    strategy_overview = collect_strategy_ledgers(
        as_of_date=as_of_date,
        account_holdings=account_summary.get("holdings") or (),
        strategy_dirs=strategy_dirs,
    )

    # 2) 일별 자산 및 누적 체결 원장 갱신 (최근 10거래일 키움 API 체결 일괄 업서트 · 중복 방지)
    equity_history = update_daily_equity_history(
        account_summary,
        as_of_date=as_of_date,
        updated_at_kst=generated_at_kst,
        initial_capital_krw=cap_krw,
        csv_path=daily_equity_csv,
    )
    all_executions = update_executions_history(
        api_recent_executions,
        csv_path=executions_csv,
    )

    # 2-B) 최근 10거래일 통합 매매 기록 집계 (키움 API + 누적 원장 + 로컬 전략 CSV 결합)
    recent_10d_summary = build_recent_10d_trades(
        as_of_date=as_of_date,
        api_executions=api_recent_executions,
        cached_executions=all_executions,
        strategy_overview=strategy_overview,
        trading_days=recent_trading_days,
        api_query_meta=api.last_recent_query_meta,
    )

    # 3) 순백색(#FFFFFF) 자산 추이 차트 및 PC+모바일 HTML 대시보드 생성 (reports + docs 동일 복사)
    chart_data_uri = render_equity_chart(
        equity_history,
        initial_capital_krw=cap_krw,
        output_png_path=chart_png_path,
    )
    html_doc = render_dashboard_html(
        account_summary=account_summary,
        today_executions=today_executions,
        equity_history=equity_history,
        all_executions_history=all_executions,
        chart_data_uri=chart_data_uri,
        as_of_date=as_of_date,
        generated_at_kst=generated_at_kst,
        initial_capital_krw=cap_krw,
        strategy_overview=strategy_overview,
        recent_10d_summary=recent_10d_summary,
    )
    rep_file, doc_file = write_dashboard_reports(
        html_doc,
        report_path=report_path,
        docs_path=docs_path,
    )

    if open_browser:
        webbrowser.open(rep_file.resolve().as_uri())

    return {
        "as_of_date": as_of_date,
        "generated_at_kst": generated_at_kst,
        "account_summary": account_summary,
        "today_executions": today_executions,
        "api_recent_executions": api_recent_executions,
        "recent_10d_summary": recent_10d_summary,
        "recent_10d_trades": recent_10d_summary["trades"],
        "api_recent_query_meta": dict(api.last_recent_query_meta),
        "strategy_overview": strategy_overview,
        "equity_history_count": len(equity_history),
        "executions_history_count": len(all_executions),
        "report_path": str(rep_file),
        "docs_path": str(doc_file),
    }


def main(argv: Sequence[str] | None = None) -> int:
    _configure_windowless_streams()

    parser = argparse.ArgumentParser(
        description="키움 모의투자 계좌 통합 대시보드 (100% 조회 전용)"
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="리포트 생성 후 기본 브라우저로 바로 열기",
    )
    parser.add_argument(
        "--initial-capital",
        type=int,
        default=None,
        help="누적 수익률 기준 초기 원금(원). 미지정 시 .env 또는 기본 50,000,000원 사용",
    )
    parser.add_argument(
        "--recent-days",
        type=int,
        default=DEFAULT_RECENT_TRADING_DAYS,
        help="최근 매매 기록 조회 거래일 수 (기본 10거래일)",
    )
    args = parser.parse_args(argv)

    try:
        res = run_account_dashboard(
            initial_capital_krw=args.initial_capital,
            open_browser=bool(args.open_browser),
            recent_trading_days=max(1, int(args.recent_days)),
        )
        s = res["account_summary"]
        r10 = res["recent_10d_summary"]
        print(
            f"[{res['generated_at_kst']}] 조회 완료 | "
            f"총 평가자산: {s['total_equity_krw']:,}원 | "
            f"가용 예수금: {s['cash_krw']:,}원 | "
            f"평가손익: {_fmt_signed_krw(s['total_unrealized_pnl_krw'])} "
            f"({_fmt_signed_pct(s['total_unrealized_pnl_pct'])}) | "
            f"보유 {s['holdings_count']}종목 | "
            f"최근 {r10['trading_days']}거래일 매매 {r10['total_count']}건 "
            f"(매수 {r10['buy_count']} / 매도 {r10['sell_count']} · 당일 {len(res['today_executions'])}건)"
        )
        print(f"리포트 생성: {res['report_path']}")
        print(f"모바일 배포용 복사: {res['docs_path']}")
        return 0
    except Exception as exc:
        err_log = _write_error_log(exc)
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"[ERROR] 상세 로그: {err_log}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
