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
from copy import deepcopy
import csv
from datetime import datetime, timedelta, timezone
import html as html_lib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import traceback
from typing import Any, Callable, Sequence
from urllib.parse import urlparse
import webbrowser

try:
    from zoneinfo import ZoneInfo

    KST: Any = ZoneInfo("Asia/Seoul")
except Exception:
    KST = timezone(timedelta(hours=9))

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker as mticker
except ImportError:
    matplotlib = None  # type: ignore[assignment]
    plt = None  # type: ignore[assignment]
    mticker = None  # type: ignore[assignment]
import requests


# =============================================================================
# 0. 상수 · 경로 · 보안 가드 · 공통 한도 설정 로더
# =============================================================================
PROJECT_ROOT: Path = Path(__file__).resolve().parent
ENV_FILE_PATH: Path = PROJECT_ROOT / ".env"
DATA_DIR: Path = PROJECT_ROOT / "data"
LEDGERS_DIR: Path = PROJECT_ROOT / "ledgers"
REPORTS_DIR: Path = PROJECT_ROOT / "reports"
DOCS_DIR: Path = PROJECT_ROOT / "docs"
LOGS_DIR: Path = PROJECT_ROOT / "logs"

DEFAULT_STRATEGY_LIMITS: dict[str, Any] = {
    "schema_version": "1.0",
    "total_capital_krw": 50_000_000,
    "active_strategies_budget_krw": 50_000_000,
    "reserve_slot_budget_krw": 0,
    "fee_buffer_ratio": 0.995,
    "timezone": "Asia/Seoul",
    "strategies": {
        "daily_rebound_3m_scanner": {
            "strategy_id": "daily_rebound_3m_scanner",
            "strategy_name": "3분봉 단타",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 3_300_000,
            "intraday_only": True,
            "buy_cutoff_time": "14:50",
            "force_sell_time": "15:15",
            "final_verify_time": "15:18",
            "fee_buffer_ratio": 0.995,
        },
        "weekly_box_master": {
            "strategy_id": "weekly_box_master",
            "strategy_name": "주봉 마스터",
            "strategy_budget": 10_000_000,
            "max_positions": 2,
            "per_stock_limit": 5_000_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "geobukseon_line": {
            "strategy_id": "geobukseon_line",
            "strategy_name": "거북선 라인",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 3_300_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "hidden_stock_rotation_v2_c085": {
            "strategy_id": "hidden_stock_rotation_v2_c085",
            "strategy_name": "히든종목 순환매",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 3_300_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "daily_7signal_b2": {
            "strategy_id": "daily_7signal_b2",
            "strategy_name": "7시그널 B2",
            "strategy_budget": 10_000_000,
            "max_positions": 5,
            "per_stock_limit": 2_000_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "largecap_7signal_ensemble_v1": {
            "strategy_id": "largecap_7signal_ensemble_v1",
            "strategy_name": "대형주 7시그널",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 3_300_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "box_accumulation_c3p3": {
            "strategy_id": "box_accumulation_c3p3",
            "strategy_name": "박스 매집돌파 C3-P3",
            "strategy_budget": 24_000_000,
            "max_positions": 6,
            "per_stock_limit": 4_000_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
        "geobukseon_scalping": {
            "strategy_id": "geobukseon_scalping",
            "strategy_name": "거북선 단타",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 2_000_000,
            "intraday_only": True,
            "buy_cutoff_time": "14:50",
            "force_sell_time": "15:15",
            "final_verify_time": "15:18",
            "fee_buffer_ratio": 0.995,
        },
        "default_new_strategy": {
            "strategy_id": "default_new_strategy",
            "strategy_name": "신규 전략",
            "strategy_budget": 10_000_000,
            "max_positions": 3,
            "per_stock_limit": 3_300_000,
            "intraday_only": False,
            "fee_buffer_ratio": 0.995,
        },
    },
}


def load_dashboard_strategy_limits(
    *,
    limits_path: Path | str | None = None,
) -> tuple[dict[str, Any], str]:
    """Load shared `strategy_limits.json` with standalone local backup & built-in fallback."""
    candidates: list[tuple[Path, str]] = []
    if limits_path is not None:
        p = Path(limits_path)
        candidates.append((p, f"explicit:{p}"))
    candidates.append(
        (PROJECT_ROOT.parent / "_shared" / "strategy_limits.json", "shared:_shared/strategy_limits.json")
    )
    candidates.append(
        (PROJECT_ROOT / "strategy_limits.json", "local_backup:strategy_limits.json")
    )
    for path, label in candidates:
        if path.exists() and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("strategies"), dict):
                    merged = deepcopy(DEFAULT_STRATEGY_LIMITS)
                    for top_k, top_v in loaded.items():
                        if top_k != "strategies":
                            merged[top_k] = top_v
                    for sk, sv in loaded["strategies"].items():
                        if isinstance(sv, dict):
                            base_sv = deepcopy(
                                merged["strategies"].get(sk)
                                or merged["strategies"]["default_new_strategy"]
                            )
                            base_sv.update(sv)
                            merged["strategies"][sk] = base_sv
                    return merged, label
            except Exception:
                continue
    return deepcopy(DEFAULT_STRATEGY_LIMITS), "builtin_default"


_LOADED_LIMITS, _LOADED_LIMITS_SOURCE = load_dashboard_strategy_limits()
DEFAULT_RESERVE_SLOT_CAPITAL_KRW: int = int(
    _LOADED_LIMITS.get("reserve_slot_budget_krw", 20_000_000)
)

DEFAULT_TOKEN_CACHE_PATH: Path = DATA_DIR / "kiwoom_mock_token_cache.json"
DEFAULT_DAILY_EQUITY_CSV: Path = DATA_DIR / "daily_equity_history.csv"
DEFAULT_EXECUTIONS_CSV: Path = DATA_DIR / "all_executions_history.csv"
DEFAULT_REPORT_HTML: Path = REPORTS_DIR / "latest_account_dashboard.html"
DEFAULT_DOCS_HTML: Path = DOCS_DIR / "index.html"
DEFAULT_DOCS_DATA_JSON: Path = DOCS_DIR / "dashboard_data.json"
DEFAULT_REPORT_DATA_JSON: Path = REPORTS_DIR / "dashboard_data.json"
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
GITHUB_RAW_LEDGERS_BASE_URL: str = (
    "https://raw.githubusercontent.com/ryustock-des1ign/mock-account-dashboard/main/ledgers/"
)
GITHUB_SYNC_LEDGER_FILES: tuple[str, ...] = (
    "geobukseon_line.csv",
    "daily_rebound_3m_scanner.csv",
    "weekly_box_master.csv",
    "hidden_stock_rotation_v2_c085.csv",
    "daily_7signal_b2.csv",
    "largecap_7signal_ensemble_v1.csv",
    "box_accumulation_c3p3.csv",
    "geobukseon_scalping.csv",
)
GITHUB_SYNC_TIMEOUT_SEC: float = 5.0
UNAUTHORIZED_STRATEGY_KEY: str = "unauthorized"
UNAUTHORIZED_STRATEGY_LABEL: str = "[경고] 비인가 수동매매 감지"
UNAUTHORIZED_STRATEGY_SHORT_LABEL: str = "비인가 수동매매"
UNAUTHORIZED_STRATEGY_BADGE_CLS: str = "pill-strat-unauthorized"

# Backward-compatible aliases pointing to unauthorized manual trade classification
DIRECT_STRATEGY_KEY: str = UNAUTHORIZED_STRATEGY_KEY
DIRECT_STRATEGY_LABEL: str = UNAUTHORIZED_STRATEGY_LABEL
DIRECT_STRATEGY_BADGE_CLS: str = UNAUTHORIZED_STRATEGY_BADGE_CLS

SECONDARY_MATCH_WINDOW_SEC: int = 60

_NON_EXEC_STATUSES: frozenset[str] = frozenset(
    {"BLOCKED", "CANCELLED", "CANCELED", "REJECTED", "FAILED", "ERROR", "취소", "거부"}
)

def _strat_budget(key: str, default_val: int = 10_000_000) -> int:
    strat_map = _LOADED_LIMITS.get("strategies") or {}
    entry = strat_map.get(key) or {}
    return int(entry.get("strategy_budget", default_val))


# 4개 전략 통합 원장 스펙 (100% 읽기 전용)
STRATEGY_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "key": "daily_rebound_3m_scanner",
        "label": "3분봉 단타",
        "default_condition": "3분봉 단타 조건식",
        "badge_cls": "pill-strat-rebound",
        "env_var": "DAILY_REBOUND_DIR",
        "rel_candidates": ("../daily_rebound_3m_scanner",),
        "position_files": ("logs/rebound_3m_positions.json",),
        "standard_ledger_file": "logs/daily_rebound_3m_scanner_ledger.csv",
        "synced_ledger_file": "daily_rebound_3m_scanner.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": None,
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("daily_rebound_3m_scanner", 10_000_000),
    },
    {
        "key": "weekly_box_master",
        "label": "주봉 마스터",
        "default_condition": "주간 박스 돌파 조건식",
        "badge_cls": "pill-strat-weekly",
        "env_var": "WEEKLY_BOX_MASTER_DIR",
        "rel_candidates": ("../weekly_box_master", "../../weekly_box_master"),
        "position_files": ("logs/weekly_master_positions.json", "data/paper_positions.json"),
        "standard_ledger_file": "logs/weekly_box_master_ledger.csv",
        "synced_ledger_file": "weekly_box_master.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": "logs/paper_ledger_weekly.csv",
        "daily_report_fmt": None,
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("weekly_box_master", 10_000_000),
    },
    {
        "key": "geobukseon_line",
        "label": "거북선 라인",
        "default_condition": "거북선 라인 조건식",
        "badge_cls": "pill-strat-geobuk",
        "env_var": "GEOBUKSEON_LINE_DIR",
        "rel_candidates": ("../geobukseon_line",),
        "position_files": ("logs/geobukseon_positions.json",),
        "standard_ledger_file": "logs/geobukseon_line_ledger.csv",
        "synced_ledger_file": "geobukseon_line.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": "reports/daily_mock_{ymd}.md",
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("geobukseon_line", 10_000_000),
    },
    {
        "key": "hidden_stock_rotation_v2_c085",
        "label": "히든종목 순환매",
        "default_condition": "히든종목 V2-C085 조건식",
        "badge_cls": "pill-strat-hidden",
        "env_var": "HIDDEN_STOCK_ROTATION_DIR",
        "rel_candidates": ("../hidden_stock_rotation",),
        "position_files": ("logs/hidden_stock_positions.json", "outputs/dashboard_feed_hidden_stock.json"),
        "standard_ledger_file": "logs/hidden_stock_rotation_v2_c085_ledger.csv",
        "synced_ledger_file": "hidden_stock_rotation_v2_c085.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": "outputs/daily_{ymd}.md",
        "dashboard_feed_file": "outputs/dashboard_feed_hidden_stock.json",
        "default_capital_krw": _strat_budget("hidden_stock_rotation_v2_c085", 10_000_000),
    },
    {
        "key": "daily_7signal_b2",
        "label": "7시그널 B2",
        "default_condition": "Preset B2 (5중첩+ · UP -12%~+3% · 10억+ · Trend-D -15%: 종가-7%/비상-12%, +30% 50%→본절·고점-15%, +20일 +5%미만)",
        "badge_cls": "pill-strat-7signal",
        "env_var": "DAILY_7SIGNAL_DIR",
        "rel_candidates": ("../daily_7signal_ensemble",),
        "position_files": (
            "state/positions_state.json",
            "cloud_trader/state/positions_state.json",
            "logs/daily_7signal_b2_positions.json",
        ),
        "standard_ledger_file": "logs/daily_7signal_b2_ledger.csv",
        "synced_ledger_file": "daily_7signal_b2.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": "reports/daily_7signal_trader_{ymd}.md",
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("daily_7signal_b2", 10_000_000),
    },
    {
        "key": "largecap_7signal_ensemble_v1",
        "label": "대형주 7시그널",
        "default_condition": "대형주 W5d 3중첩+ (시총≥2조·종가≤50만·KOSPI>60MA·갭≤+3% · SL-12%/TP1+25% 50%/잔여60MA)",
        "badge_cls": "pill-strat-largecap7",
        "env_var": "LARGECAP_7SIGNAL_DIR",
        "rel_candidates": ("../largecap_7signal_ensemble",),
        "position_files": (
            "logs/largecap_7signal_positions.json",
            "outputs/dashboard_feed_largecap_7signal.json",
        ),
        "standard_ledger_file": "logs/largecap_7signal_ensemble_v1_ledger.csv",
        "synced_ledger_file": "largecap_7signal_ensemble_v1.csv",
        "order_log_glob": "logs/mock_orders_*.csv",
        "extra_ledger_csv": "ledgers/largecap_7signal_ensemble_v1.csv",
        "daily_report_fmt": "outputs/daily_{ymd}.md",
        "dashboard_feed_file": "outputs/dashboard_feed_largecap_7signal.json",
        "default_capital_krw": _strat_budget("largecap_7signal_ensemble_v1", 10_000_000),
    },
    {
        "key": "box_accumulation_c3p3",
        "label": "박스 매집돌파 C3-P3",
        "default_condition": "박스 매집돌파 C3-P3 (400만/200만 · L_box 손절 · +20% 50%→본절/MA20 · 60일)",
        "badge_cls": "pill-strat-boxc3p3",
        "env_var": "BOX_ACCUMULATION_DIR",
        "rel_candidates": ("../box_accumulation_breakout",),
        "position_files": ("pilot/state/c3p3_ledger.json",),
        "standard_ledger_file": "pilot/logs/box_accumulation_c3p3_ledger.csv",
        "synced_ledger_file": "box_accumulation_c3p3.csv",
        "order_log_glob": "pilot/state/trades.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": None,
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("box_accumulation_c3p3", 24_000_000),
    },
    {
        "key": "geobukseon_scalping",
        "label": "거북선 단타",
        "default_condition": "거북선 단타 (v3_turtle 안착·시가양봉·100억+ · 09:03~10:30/13:30~14:50 · TP1+3.5% 50%/TP2+6.5%/TR-1.5%/SL-3.0%/TC45m/15:15)",
        "badge_cls": "pill-strat-geobukscalp",
        "env_var": "GEOBUKSEON_SCALPING_DIR",
        "rel_candidates": ("../geobukseon_scalping",),
        "position_files": (),
        "standard_ledger_file": "data/logs/geobukseon_scalping_ledger.csv",
        "synced_ledger_file": "geobukseon_scalping.csv",
        "order_log_glob": "data/logs/trades_*.csv",
        "extra_ledger_csv": None,
        "daily_report_fmt": None,
        "dashboard_feed_file": None,
        "default_capital_krw": _strat_budget("geobukseon_scalping", 10_000_000),
    },
)

DEFAULT_CONDITION_BY_STRATEGY_KEY: dict[str, str] = {
    str(s["key"]): str(s["default_condition"]) for s in STRATEGY_REGISTRY
}
DEFAULT_CONDITION_BY_STRATEGY_LABEL: dict[str, str] = {
    str(s["label"]): str(s["default_condition"]) for s in STRATEGY_REGISTRY
}
_GENERIC_REASON_TOKENS: frozenset[str] = frozenset(
    {"", "BUY", "SELL", "EXIT", "FILLED", "MOCK_FILLED", "DRY_RUN", "OPEN", "CLOSED", "체결", "매수", "매도"}
)
_TARGET_PRICE_KEYS: tuple[str, ...] = (
    "tp_price",
    "tp1_price",
    "target_price",
    "take_profit_price",
    "profit_price",
    "profit_target_price",
)
_STOP_PRICE_KEYS: tuple[str, ...] = (
    "active_stop_price",
    "sl_price",
    "close_sl_price",
    "hard_stop_price",
    "stop_price",
    "stop_loss_price",
    "m_l2_price",
    "cut_price",
)
_BUY_REASON_KEYS: tuple[str, ...] = (
    "condition_name",
    "buy_condition",
    "entry_reason",
    "signal_reason",
    "buy_reason",
    "reason",
    "track",
    "section",
    "strategy",
)

AUTHORIZED_STRATEGY_KEYS: frozenset[str] = frozenset(
    str(s["key"]) for s in STRATEGY_REGISTRY
)

STRATEGY_FILTER_SPECS: tuple[tuple[str, str, str], ...] = tuple(
    (str(s["key"]), str(s["label"]), str(s["badge_cls"])) for s in STRATEGY_REGISTRY
) + ((UNAUTHORIZED_STRATEGY_KEY, UNAUTHORIZED_STRATEGY_SHORT_LABEL, UNAUTHORIZED_STRATEGY_BADGE_CLS),)

_STRATEGY_KEY_BY_LABEL: dict[str, str] = {
    lbl: key for key, lbl, _ in STRATEGY_FILTER_SPECS
}
_STRATEGY_KEY_BY_LABEL[UNAUTHORIZED_STRATEGY_LABEL] = UNAUTHORIZED_STRATEGY_KEY

_DYNAMIC_BADGE_CLASSES: tuple[str, ...] = (
    "pill-strat-dyn-0",
    "pill-strat-dyn-1",
    "pill-strat-dyn-2",
    "pill-strat-dyn-3",
    "pill-strat-dyn-4",
    "pill-strat-dyn-5",
)
_ARCHIVED_EXCLUDED_STRATEGY_KEYS: frozenset[str] = frozenset({"n_wave_5m_scalping"})


def _pick_dynamic_badge_cls(strategy_key: str) -> str:
    """Deterministically assign a high-contrast badge class for dynamically discovered strategies."""
    known = {str(s["key"]): str(s["badge_cls"]) for s in STRATEGY_REGISTRY}
    if strategy_key in known:
        return known[strategy_key]
    idx = sum((i + 1) * ord(ch) for i, ch in enumerate(str(strategy_key or ""))) % len(_DYNAMIC_BADGE_CLASSES)
    return _DYNAMIC_BADGE_CLASSES[idx]


def _load_workspace_strategy_manifests(workspace_root: Path | None) -> dict[str, dict[str, Any]]:
    """Load enabled `*/strategy.json` manifests via `common.strategy_config` when available."""
    if workspace_root is None or not workspace_root.exists():
        return {}
    try:
        ws_str = str(workspace_root)
        if ws_str not in sys.path:
            sys.path.insert(0, ws_str)
        from common.strategy_config import discover_strategies

        configs = discover_strategies(workspace_root, enabled_only=True)
        return {cfg.strategy_id: cfg.to_manifest_dict() for cfg in configs}
    except Exception:
        return {}


def _build_spec_from_manifest(
    key: str,
    manifest: dict[str, Any] | None,
    builtin_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Construct a complete strategy registry spec from unified JSON / strategy.json manifest."""
    m = dict(manifest or {})
    base = deepcopy(builtin_by_key.get(key) or {})
    label = str(m.get("display_name") or base.get("label") or key).strip()
    badge_cls = str(m.get("badge_cls") or base.get("badge_cls") or _pick_dynamic_badge_cls(key)).strip()
    default_cond = str(m.get("default_condition") or base.get("default_condition") or f"{label} 조건식").strip()
    folder_name = str(m.get("folder_name") or key).strip()

    rel_cands = list(base.get("rel_candidates") or ())
    if folder_name and f"../{folder_name}" not in rel_cands:
        rel_cands.insert(0, f"../{folder_name}")

    pos_files = list(base.get("position_files") or ())
    if m.get("positions_file"):
        pf = str(m["positions_file"]).strip()
        if pf and pf not in pos_files:
            pos_files.insert(0, pf)

    wind_down = bool(m.get("wind_down_only", False))
    if "allocated_capital_krw" in m and m["allocated_capital_krw"] is not None:
        alloc_cap = int(m["allocated_capital_krw"])
    elif "default_capital_krw" in base:
        alloc_cap = int(base["default_capital_krw"])
    else:
        alloc_cap = 0 if wind_down else _strat_budget(key, 10_000_000)

    is_active_flag = m.get("is_active")
    if is_active_flag is None:
        is_active_flag = (not wind_down) and alloc_cap > 0

    return {
        "key": key,
        "label": label,
        "default_condition": default_cond,
        "badge_cls": badge_cls,
        "env_var": str(base.get("env_var") or f"{key.upper()}_DIR"),
        "rel_candidates": tuple(rel_cands),
        "position_files": tuple(pos_files),
        "standard_ledger_file": str(
            m.get("ledger_file") or base.get("standard_ledger_file") or f"logs/{key}_ledger.csv"
        ),
        "synced_ledger_file": str(
            m.get("ledger_csv") or base.get("synced_ledger_file") or f"{key}.csv"
        ),
        "order_log_glob": str(
            m.get("order_log_glob") or base.get("order_log_glob") or "logs/mock_orders_*.csv"
        ),
        "extra_ledger_csv": m.get("extra_dashboard_csv") or base.get("extra_ledger_csv"),
        "daily_report_fmt": m.get("daily_report_fmt") or base.get("daily_report_fmt"),
        "dashboard_feed_file": m.get("dashboard_feed_file") or base.get("dashboard_feed_file"),
        "default_capital_krw": alloc_cap,
        "timeframe": str(m.get("timeframe") or base.get("timeframe") or "daily"),
        "order_amount_krw": m.get("order_amount_krw"),
        "is_active_override": bool(is_active_flag),
        "wind_down_only": wind_down,
    }


def resolve_dynamic_strategy_registry(
    synced_ledgers_dir: Path | str | None = None,
    *,
    strategy_dirs: dict[str, Path | str] | None = None,
    workspace_root: Path | str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Dynamically resolve strategy specs from `unified_open_positions.json` & `*/strategy.json`.

    - Never hardcodes new strategies: any strategy key present in `unified_open_positions.json`
      (`strategies` manifest or `positions_by_owner`) or an enabled `*/strategy.json` is
      automatically picked up for cards, filters, and holdings tables.
    - Explicitly excludes archived/disabled strategies (e.g. `n_wave_5m_scalping`).
    - Falls back cleanly to `STRATEGY_REGISTRY` when neither `unified_open_positions.json`
      nor workspace `strategy.json` manifests exist (e.g., isolated unit tests).
    """
    synced_dir = Path(synced_ledgers_dir) if synced_ledgers_dir is not None else LEDGERS_DIR
    builtin_by_key: dict[str, dict[str, Any]] = {str(s["key"]): s for s in STRATEGY_REGISTRY}

    # 1) Read unified_open_positions.json if present
    unified_manifests: dict[str, dict[str, Any]] = {}
    unified_order: list[str] = []
    unified_path = synced_dir / "unified_open_positions.json"
    if unified_path.exists() and unified_path.is_file():
        try:
            u_raw = json.loads(unified_path.read_text(encoding="utf-8"))
            if isinstance(u_raw, dict):
                raw_strats = u_raw.get("strategies")
                if isinstance(raw_strats, dict):
                    for sk, sv in raw_strats.items():
                        sid = str(sk or "").strip()
                        if not sid or sid in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                            continue
                        if isinstance(sv, dict) and (sv.get("enabled") is False or sv.get("archived") is True):
                            continue
                        unified_manifests[sid] = dict(sv) if isinstance(sv, dict) else {}
                        if sid not in unified_order:
                            unified_order.append(sid)
                raw_owners = u_raw.get("positions_by_owner")
                if isinstance(raw_owners, dict):
                    for sk in raw_owners.keys():
                        sid = str(sk or "").strip()
                        if not sid or sid in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                            continue
                        if sid not in unified_order:
                            unified_order.append(sid)
                raw_by_tk = u_raw.get("positions_by_ticker")
                if isinstance(raw_by_tk, dict):
                    for pv in raw_by_tk.values():
                        if isinstance(pv, dict):
                            sid = str(pv.get("exit_owner") or pv.get("strategy_id") or "").strip()
                            if sid and sid not in _ARCHIVED_EXCLUDED_STRATEGY_KEYS and sid not in unified_order:
                                unified_order.append(sid)
        except Exception:
            unified_manifests = {}
            unified_order = []

    # 2) Also check workspace */strategy.json manifests when not running with explicit isolated dirs
    ws_manifests: dict[str, dict[str, Any]] = {}
    if strategy_dirs is None:
        ws_root = Path(workspace_root).resolve() if workspace_root is not None else PROJECT_ROOT.parent
        ws_manifests = _load_workspace_strategy_manifests(ws_root)

    # 3) If unified JSON has explicit strategy keys, build registry dynamically from it (+ ws manifests)
    if unified_order:
        specs: list[dict[str, Any]] = []
        seen: set[str] = set()
        # Preserve canonical ordering for known strategies first, then append newly added strategies
        known_order = [str(s["key"]) for s in STRATEGY_REGISTRY]
        ordered_keys = [k for k in known_order if k in unified_order] + [
            k for k in unified_order if k not in known_order
        ]
        if strategy_dirs is None:
            for wk in ws_manifests:
                if wk not in ordered_keys and wk not in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                    ordered_keys.append(wk)
        if strategy_dirs:
            for dk in strategy_dirs:
                if dk not in ordered_keys and dk not in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                    ordered_keys.append(dk)
        for sid in ordered_keys:
            if sid in seen or sid in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                continue
            seen.add(sid)
            merged_m = dict(ws_manifests.get(sid) or {})
            merged_m.update(unified_manifests.get(sid) or {})
            specs.append(_build_spec_from_manifest(sid, merged_m, builtin_by_key))
        return tuple(specs)

    # 4) No unified JSON: if workspace */strategy.json exists (and not isolated test dirs), use it
    if ws_manifests:
        known_order = [str(s["key"]) for s in STRATEGY_REGISTRY]
        ordered_keys = [k for k in known_order if k in ws_manifests] + [
            k for k in ws_manifests if k not in known_order
        ]
        return tuple(
            _build_spec_from_manifest(sid, ws_manifests.get(sid), builtin_by_key)
            for sid in ordered_keys
            if sid not in _ARCHIVED_EXCLUDED_STRATEGY_KEYS
        )

    # 5) Pure fallback (isolated unit tests with empty_ledgers & custom strategy_dirs)
    specs_fb: list[dict[str, Any]] = [deepcopy(s) for s in STRATEGY_REGISTRY]
    known_set = {str(s["key"]) for s in specs_fb}
    if strategy_dirs:
        for dk in strategy_dirs:
            sid = str(dk).strip()
            if sid and sid not in known_set and sid not in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                specs_fb.append(_build_spec_from_manifest(sid, None, builtin_by_key))
                known_set.add(sid)
    return tuple(specs_fb)


def _extract_registry_context(
    strategy_overview: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], frozenset[str], tuple[tuple[str, str, str], ...], dict[str, str]]:
    """Extract dynamic `(spec_by_key, authorized_keys, filter_specs, label_to_key)` from `strategy_overview`."""
    ov = strategy_overview or {}
    raw_reg = ov.get("active_registry")
    if isinstance(raw_reg, (list, tuple)) and raw_reg:
        spec_by_key = {str(s["key"]): dict(s) for s in raw_reg if isinstance(s, dict) and s.get("key")}
        auth_keys = frozenset(spec_by_key.keys())
        f_specs = tuple(
            (str(s["key"]), str(s["label"]), str(s["badge_cls"]))
            for s in raw_reg
            if isinstance(s, dict) and s.get("key")
        ) + ((UNAUTHORIZED_STRATEGY_KEY, UNAUTHORIZED_STRATEGY_SHORT_LABEL, UNAUTHORIZED_STRATEGY_BADGE_CLS),)
        lbl_map = {lbl: key for key, lbl, _ in f_specs}
        lbl_map[UNAUTHORIZED_STRATEGY_LABEL] = UNAUTHORIZED_STRATEGY_KEY
        return spec_by_key, auth_keys, f_specs, lbl_map

    # Also merge any dynamic strategy dicts present directly in `strategy_overview["strategies"]`
    spec_by_key = {str(s["key"]): dict(s) for s in STRATEGY_REGISTRY}
    extra_specs: list[tuple[str, str, str]] = []
    for st in (ov.get("strategies") or ()):
        if isinstance(st, dict) and st.get("key"):
            sk = str(st["key"])
            if sk not in spec_by_key and sk != UNAUTHORIZED_STRATEGY_KEY:
                spec_by_key[sk] = {
                    "key": sk,
                    "label": str(st.get("label") or sk),
                    "badge_cls": str(st.get("badge_cls") or _pick_dynamic_badge_cls(sk)),
                    "default_condition": str(st.get("default_condition") or f"{st.get('label') or sk} 조건식"),
                    "default_capital_krw": int(st.get("allocated_capital_krw") or 0),
                }
                extra_specs.append((sk, str(spec_by_key[sk]["label"]), str(spec_by_key[sk]["badge_cls"])))

    auth_keys = frozenset(spec_by_key.keys())
    f_specs = tuple(
        (str(s["key"]), str(s["label"]), str(s["badge_cls"])) for s in STRATEGY_REGISTRY
    ) + tuple(extra_specs) + (
        (UNAUTHORIZED_STRATEGY_KEY, UNAUTHORIZED_STRATEGY_SHORT_LABEL, UNAUTHORIZED_STRATEGY_BADGE_CLS),
    )
    lbl_map = {lbl: key for key, lbl, _ in f_specs}
    lbl_map[UNAUTHORIZED_STRATEGY_LABEL] = UNAUTHORIZED_STRATEGY_KEY
    return spec_by_key, auth_keys, f_specs, lbl_map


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
        attempt = 0
        while attempt < self.retry_max_attempts:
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
                    attempt += 1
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
                    attempt += 1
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
                if not token_refreshed and ("8005" in msg or "Token이 유효하지" in msg):
                    token_refreshed = True
                    self._log_api("WARN", f"TR {api_id} 토큰 무효(8005) -> OAuth 토큰 강제 재발급 후 재시도")
                    self.get_access_token(force_refresh=True)
                    continue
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
    if override_dirs is not None:
        if key in override_dirs and override_dirs[key] is not None:
            p = Path(override_dirs[key])
            return p if p.exists() else None
        return None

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


def _extract_positive_price(item: dict[str, Any], keys: Sequence[str]) -> float | None:
    for k in keys:
        val = _parse_kiwoom_abs_float(item.get(k))
        if val is not None and val > 0:
            return round(float(val), 2)
    return None


def _extract_meaningful_reason(item: dict[str, Any], keys: Sequence[str] = _BUY_REASON_KEYS) -> str:
    for k in keys:
        txt = str(item.get(k) or "").strip()
        if txt and txt.upper() not in _GENERIC_REASON_TOKENS:
            return txt
    return ""


def _parse_positions_json(path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Parse strategy position ledger JSON (supports `open_positions`, `positions`, and `closed_positions`)."""
    if not path.exists():
        return {}, {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}

    pos_raw = raw.get("open_positions") if raw.get("open_positions") is not None else raw.get("positions")
    open_map: dict[str, dict[str, Any]] = {}
    price_meta: dict[str, dict[str, Any]] = {}
    promoted_or_absorbed: set[str] = set()

    def _collect_item(item: dict[str, Any], tk_fallback: str = "", *, force_closed: bool = False) -> None:
        tk = _normalize_ticker(item.get("ticker") or item.get("code") or tk_fallback)
        if not tk:
            return
        status = str(item.get("status") or "OPEN").upper()
        closed_rsn = str(item.get("closed_reason") or item.get("exit_reason") or "").upper()
        if status in ("PROMOTED", "ABSORBED") or closed_rsn.startswith(("PROMOTED_TO_", "ABSORBED_BY_")):
            promoted_or_absorbed.add(tk)
        tp_px = _extract_positive_price(item, _TARGET_PRICE_KEYS)
        sl_px = _extract_positive_price(item, _STOP_PRICE_KEYS)
        reason_txt = _extract_meaningful_reason(item)
        if tp_px is not None or sl_px is not None or reason_txt:
            prev_m = price_meta.get(tk) or {}
            if tp_px is not None:
                prev_m["target_price"] = tp_px
            if sl_px is not None:
                prev_m["stop_price"] = sl_px
            if reason_txt:
                prev_m["entry_reason"] = reason_txt
            price_meta[tk] = prev_m

        if force_closed:
            return
        qty = int(round(float(item.get("remaining_qty", item.get("qty", 0)) or 0)))
        if status in ("CLOSED", "EXITED", "PROMOTED", "ABSORBED") or closed_rsn.startswith(("PROMOTED_TO_", "ABSORBED_BY_")) or qty <= 0:
            return
        open_map[tk] = {
            "ticker": tk,
            "name": str(item.get("name") or tk).strip(),
            "qty": qty,
            "entry_price": float(
                item.get("avg_entry_price", item.get("entry_price", item.get("buy_price", item.get("avg_price", 0.0)))) or 0.0
            ),
            "entry_date": str(item.get("entry_date") or "").strip(),
            "entry_time": str(item.get("entry_time") or "").strip(),
            "track": str(item.get("track") or item.get("strategy") or "").strip(),
            "entry_reason": reason_txt,
            "target_price": tp_px,
            "stop_price": sl_px,
            "tp1_price": _extract_positive_price(item, ("tp1_price",)),
            "tp1_qty": int(round(float(item.get("tp1_qty") or 0))) if item.get("tp1_qty") is not None else None,
            "tp1_filled": bool(item.get("tp1_filled", item.get("tp1_done", item.get("tp1_executed", False)))),
            "tp2_price": _extract_positive_price(item, ("tp2_price",)),
            "tp2_qty": int(round(float(item.get("tp2_qty") or 0))) if item.get("tp2_qty") is not None else None,
            "tp2_filled": bool(item.get("tp2_filled", False)),
            "breakeven_price": _extract_positive_price(item, ("breakeven_price",)),
            "breakeven_locked": bool(item.get("breakeven_locked", False)),
            "active_stop_price": _extract_positive_price(item, ("active_stop_price", "stop_price", "hard_stop_price", "sl_price")),
            "peak_trail_active": bool(item.get("peak_trail_active", False)),
            "peak_trailing_stop_price": _extract_positive_price(item, ("peak_trailing_stop_price",)),
            "holding_days": int(item.get("holding_days") or 0) if item.get("holding_days") is not None else None,
            "tags": list(item.get("tags") or []) if isinstance(item.get("tags"), list) else [],
        }

    if isinstance(pos_raw, dict):
        for tk_key, item in pos_raw.items():
            if isinstance(item, dict):
                _collect_item(item, tk_fallback=str(tk_key))
    elif isinstance(pos_raw, list):
        for item in pos_raw:
            if isinstance(item, dict):
                _collect_item(item)

    for closed_key in ("closed_positions", "promoted_positions", "closed_trades"):
        closed_raw = raw.get(closed_key)
        if isinstance(closed_raw, list):
            for item in closed_raw:
                if isinstance(item, dict):
                    _collect_item(item, force_closed=True)
        elif isinstance(closed_raw, dict):
            for tk_key, item in closed_raw.items():
                if isinstance(item, dict):
                    _collect_item(item, tk_fallback=str(tk_key), force_closed=True)

    meta_out = dict(raw)
    meta_out["_parsed_price_meta"] = price_meta
    meta_out["_promoted_or_absorbed_tickers"] = sorted(promoted_or_absorbed)
    return open_map, meta_out


def _parse_time_to_seconds(raw: Any) -> int | None:
    """Convert 'HH:MM:SS' / 'HH:MM' / 'HHMMSS' into seconds since midnight, or None."""
    formatted = _format_exec_time(raw)
    if not formatted:
        return None
    parts = formatted.split(":")
    if len(parts) < 2:
        return None
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        ss = int(parts[2]) if len(parts) >= 3 else 0
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return hh * 3600 + mm * 60 + ss
    except ValueError:
        return None
    return None


STANDARD_LEDGER_COLUMNS: tuple[str, ...] = (
    "date",
    "time",
    "strategy_id",
    "strategy_name",
    "ord_no",
    "code",
    "name",
    "side",
    "qty",
    "price",
)


def _is_valid_standard_ledger_csv(csv_path: Path) -> bool:
    """Validate that a canonical 10-column standard ledger CSV exists and is intact.

    Returns True even when the file has only the 10-column header (0 trade rows).
    Returns False if the file is missing, empty, unreadable, HTML, or missing required columns.
    """
    try:
        if not csv_path.exists() or not csv_path.is_file():
            return False
        if csv_path.stat().st_size <= 0:
            return False
        raw_bytes = csv_path.read_bytes()
        if b"\x00" in raw_bytes or not raw_bytes.strip():
            return False
        decoded = raw_bytes.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False

    head_lower = decoded.lstrip()[:32].lower()
    if head_lower.startswith("<!doctype") or head_lower.startswith("<html"):
        return False

    try:
        reader = csv.reader(io.StringIO(decoded))
        header_row = next(reader, None)
        if not header_row:
            return False
        normalized_cols = {str(col or "").strip() for col in header_row}
        if not set(STANDARD_LEDGER_COLUMNS).issubset(normalized_cols):
            return False
        for row in reader:
            if not row or not any(str(cell or "").strip() for cell in row):
                continue
            if len(row) < len(STANDARD_LEDGER_COLUMNS):
                return False
    except csv.Error:
        return False
    return True


def _parse_standard_ledger_csv(
    csv_path: Path,
    *,
    strategy_key: str,
    strategy_label: str,
    badge_cls: str,
) -> list[dict[str, Any]]:
    """Parse canonical 10-column standard execution ledger CSV:
    `date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price`
    """
    if not csv_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for raw in csv.DictReader(fh):
                td = str(raw.get("date") or "").strip()[:10]
                if not td:
                    continue
                side = str(raw.get("side") or "").strip().upper()
                if side not in ("BUY", "SELL"):
                    continue
                tk = _normalize_ticker(raw.get("code") or raw.get("ticker") or "")
                qty = int(round(float(raw.get("qty") or 0)))
                if not tk or qty <= 0:
                    continue
                price = float(raw.get("price") or 0.0)
                exec_tm = _format_exec_time(raw.get("time") or raw.get("exec_time") or "")
                ord_no = str(raw.get("ord_no") or raw.get("order_no") or "").strip()
                out.append(
                    {
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                        "badge_cls": badge_cls,
                        "date": td,
                        "exec_time": exec_tm,
                        "ord_no": ord_no,
                        "ticker": tk,
                        "name": str(raw.get("name") or tk).strip(),
                        "side": side,
                        "qty": qty,
                        "price": round(price, 2),
                        "amount_krw": int(round(qty * price)),
                        "status": "체결",
                        "is_blocked": False,
                        "track": "",
                        "reason": "",
                        "realized_pnl_krw": None,
                        "realized_pnl_pct": None,
                        "ledger_format": "standard",
                    }
                )
    except Exception:
        return []
    return out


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
                ord_no_val = str(raw.get("order_no") or raw.get("ord_no") or "").strip()
                if status.upper() == "PAPER_FILLED" or ord_no_val.upper().startswith(("PB-", "PS-", "DRY-")):
                    continue
                tp_px = _extract_positive_price(raw, _TARGET_PRICE_KEYS)
                sl_px = _extract_positive_price(raw, _STOP_PRICE_KEYS)
                out.append(
                    {
                        "strategy_key": strategy_key,
                        "strategy_label": strategy_label,
                        "badge_cls": badge_cls,
                        "date": td,
                        "exec_time": exec_tm,
                        "ord_no": ord_no_val,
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
                        "target_price": tp_px,
                        "stop_price": sl_px,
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
                entry_dt = str(raw.get("진입일") or "").strip()[:10]
                entry_px = float(_parse_kiwoom_abs_float(raw.get("진입가")) or 0.0)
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
                        "entry_date": entry_dt,
                        "entry_price": round(entry_px, 2),
                    }
                )
    except Exception:
        return []
    return out


def _derive_open_positions_from_trades(
    trades: Sequence[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Derive net open positions (BUY - SELL > 0) from standard ledger rows when positions.json is absent."""
    ordered = sorted(
        [t for t in trades if not t.get("is_blocked") and t.get("side") in ("BUY", "SELL")],
        key=lambda r: (
            str(r.get("date") or ""),
            str(r.get("exec_time") or ""),
            0 if r.get("side") == "BUY" else 1,
            str(r.get("ord_no") or ""),
        ),
    )
    state: dict[str, dict[str, Any]] = {}
    for t in ordered:
        tk = _normalize_ticker(t.get("ticker"))
        qty = int(round(float(t.get("qty") or 0)))
        px = float(t.get("price") or 0.0)
        if not tk or qty <= 0:
            continue
        cur = state.get(tk)
        if t["side"] == "BUY":
            if cur is None or cur["qty"] <= 0:
                state[tk] = {
                    "ticker": tk,
                    "name": str(t.get("name") or tk).strip(),
                    "qty": qty,
                    "entry_price": px,
                    "entry_date": str(t.get("date") or ""),
                    "entry_time": str(t.get("exec_time") or ""),
                    "track": str(t.get("track") or ""),
                }
            else:
                new_qty = cur["qty"] + qty
                new_avg = (
                    (cur["qty"] * cur["entry_price"] + qty * px) / new_qty
                    if new_qty > 0 and px > 0
                    else cur["entry_price"]
                )
                cur["qty"] = new_qty
                cur["entry_price"] = round(new_avg, 2)
        elif t["side"] == "SELL" and cur is not None:
            rem = max(0, cur["qty"] - qty)
            if rem == 0:
                state.pop(tk, None)
            else:
                cur["qty"] = rem
    return {k: v for k, v in state.items() if int(v.get("qty", 0)) > 0}


def _dedup_strategy_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate rows within one strategy (standard ledger + mock_orders CSV) while preserving richest metadata."""
    by_key: dict[str, dict[str, Any]] = {}
    blocked_rows: list[dict[str, Any]] = []
    for r in rows:
        if r.get("is_blocked"):
            blocked_rows.append(r)
            continue
        okey = _norm_order_no_key(r.get("ord_no"))
        if okey:
            key = f"{r['date']}::ORD::{okey}"
        else:
            key = (
                f"{r['date']}::FB::{r.get('exec_time', '')}::{r['ticker']}::"
                f"{r['side']}::{r['qty']}::{r.get('price', 0)}"
            )
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = dict(r)
        else:
            merged = dict(prev)
            if not merged.get("exec_time") and r.get("exec_time"):
                merged["exec_time"] = r["exec_time"]
            if merged.get("realized_pnl_krw") is None and r.get("realized_pnl_krw") is not None:
                merged["realized_pnl_krw"] = r["realized_pnl_krw"]
            if merged.get("realized_pnl_pct") is None and r.get("realized_pnl_pct") is not None:
                merged["realized_pnl_pct"] = r["realized_pnl_pct"]
            if not merged.get("reason") and r.get("reason"):
                merged["reason"] = r["reason"]
            if not merged.get("track") and r.get("track"):
                merged["track"] = r["track"]
            if merged.get("target_price") is None and r.get("target_price") is not None:
                merged["target_price"] = r["target_price"]
            if merged.get("stop_price") is None and r.get("stop_price") is not None:
                merged["stop_price"] = r["stop_price"]
            if (not merged.get("name") or merged["name"] == merged["ticker"]) and r.get("name"):
                merged["name"] = r["name"]
            by_key[key] = merged
    return list(by_key.values()) + blocked_rows


def _should_skip_github_ledger_sync() -> bool:
    """GitHub Actions 환경 또는 pytest 실행 시 외부 GitHub 원장 다운로드를 건너뛴다."""
    if os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    if os.getenv("PYTEST_CURRENT_TEST") is not None or "pytest" in sys.modules:
        return True
    return False


def sync_github_ledgers(
    *,
    ledgers_dir: Path | str | None = None,
    base_url: str = GITHUB_RAW_LEDGERS_BASE_URL,
    filenames: Sequence[str] | None = None,
    timeout_sec: float = GITHUB_SYNC_TIMEOUT_SEC,
    session: Any | None = None,
    force: bool = False,
    sync_unified: bool = False,
) -> dict[str, Any]:
    """
    로컬 PC 실행 시 OCI 서버가 GitHub에 푸시한 최신 통합 원장(`unified_open_positions.json`)과
    전략 원장(`ledgers/*.csv`)을 자동 동기화한다.
    - `filenames`가 미지정이면 `unified_open_positions.json`을 먼저 받아 전략 CSV 목록을 동적 발견한다.
    - GitHub Actions(GITHUB_ACTIONS=true) 및 pytest 실행 시에는 외부 다운로드를 건너뛴다.
    - 캐시 방지를 위해 URL 뒤에 타임스탬프 쿼리(?t=...)를 붙이고 타임아웃 5초를 적용한다.
    - 임시 파일에 저장 후 os.replace로 원자적 교체하여 파일 손상을 방지한다.
    - 네트워크 오류·404·비정상 응답 발생 시 예외를 전파하지 않고 기존 로컬 파일로 안전하게 fallback한다.
    """
    target_dir = Path(ledgers_dir) if ledgers_dir is not None else LEDGERS_DIR
    if not force and _should_skip_github_ledger_sync():
        return {
            "skipped": True,
            "reason": "github_actions_or_pytest",
            "ledgers_dir": str(target_dir),
            "files": {},
        }

    base = str(base_url or GITHUB_RAW_LEDGERS_BASE_URL).rstrip("/") + "/"
    results: dict[str, str] = {}
    http = session if session is not None else requests

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "skipped": False,
            "error": str(exc),
            "ledgers_dir": str(target_dir),
            "files": results,
        }

    def _download_one(clean_name: str) -> tuple[bool, bytes]:
        dest_path = target_dir / clean_name
        ts = int(time.time() * 1000)
        url = f"{base}{clean_name}?t={ts}"
        tmp_path: Path | None = None
        try:
            resp = http.get(
                url,
                timeout=float(timeout_sec),
                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            )
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code != 200:
                results[clean_name] = f"fallback_http_{status_code}"
                return False, b""

            raw_bytes = bytes(getattr(resp, "content", b"") or b"")
            if not raw_bytes.strip():
                results[clean_name] = "fallback_empty"
                return False, b""

            try:
                decoded = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                results[clean_name] = "fallback_decode_error"
                return False, b""

            head_lower = decoded.lstrip()[:32].lower()
            if head_lower.startswith("<!doctype") or head_lower.startswith("<html"):
                results[clean_name] = "fallback_invalid_html"
                return False, b""

            tmp_path = target_dir / f".{clean_name}.{os.getpid()}.{time.time_ns()}.tmp"
            tmp_path.write_bytes(raw_bytes)
            os.replace(tmp_path, dest_path)
            tmp_path = None
            results[clean_name] = "synced"
            return True, raw_bytes
        except Exception as exc:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            results[clean_name] = f"fallback_error:{type(exc).__name__}"
            return False, b""

    if filenames is None:
        dynamic_files: list[str] = list(GITHUB_SYNC_LEDGER_FILES)
        u_raw_obj: dict[str, Any] = {}
        if sync_unified:
            ok_u, u_bytes = _download_one("unified_open_positions.json")
            if ok_u and u_bytes:
                try:
                    loaded_u = json.loads(u_bytes.decode("utf-8-sig"))
                    if isinstance(loaded_u, dict):
                        u_raw_obj = loaded_u
                except Exception:
                    u_raw_obj = {}
        if not u_raw_obj and (target_dir / "unified_open_positions.json").exists():
            try:
                loaded_u = json.loads((target_dir / "unified_open_positions.json").read_text(encoding="utf-8"))
                if isinstance(loaded_u, dict):
                    u_raw_obj = loaded_u
            except Exception:
                u_raw_obj = {}

        if isinstance(u_raw_obj.get("strategies"), dict):
            for sk, sv in u_raw_obj["strategies"].items():
                if sk in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                    continue
                if isinstance(sv, dict) and (sv.get("enabled") is False or sv.get("archived") is True):
                    continue
                csv_name = str((sv or {}).get("ledger_csv") or f"{sk}.csv").strip()
                if csv_name and csv_name not in dynamic_files:
                    dynamic_files.append(csv_name)
        if isinstance(u_raw_obj.get("positions_by_owner"), dict):
            for sk in u_raw_obj["positions_by_owner"].keys():
                if sk in _ARCHIVED_EXCLUDED_STRATEGY_KEYS:
                    continue
                csv_name = f"{sk}.csv"
                if csv_name not in dynamic_files:
                    dynamic_files.append(csv_name)
        target_filenames: Sequence[str] = dynamic_files
    else:
        target_filenames = filenames

    for fname in target_filenames:
        clean_name = Path(str(fname)).name
        _download_one(clean_name)

    return {
        "skipped": False,
        "ledgers_dir": str(target_dir),
        "files": results,
    }


def _format_position_exit_status(pinfo: dict[str, Any]) -> str:
    """보유 포지션의 TP1/TP2/본절/손절/트레일링 상태를 한 줄 요약 문자열로 반환한다."""
    parts: list[str] = []
    tp1_px = pinfo.get("tp1_price")
    tp2_px = pinfo.get("tp2_price")
    be_locked = bool(pinfo.get("breakeven_locked", False))
    be_px = pinfo.get("breakeven_price")
    sl_px = pinfo.get("active_stop_price") or pinfo.get("stop_price")
    pk_active = bool(pinfo.get("peak_trail_active", False))
    pk_sl = pinfo.get("peak_trailing_stop_price")

    if tp1_px is not None:
        if pinfo.get("tp1_filled"):
            parts.append("TP1 완료")
        else:
            q1 = pinfo.get("tp1_qty")
            q1_s = f"/{q1}주" if q1 else ""
            parts.append(f"TP1 {int(round(float(tp1_px))):,}{q1_s}")
    if tp2_px is not None:
        if pinfo.get("tp2_filled"):
            parts.append("TP2 완료")
        else:
            q2 = pinfo.get("tp2_qty")
            q2_s = f"/{q2}주" if q2 else ""
            parts.append(f"TP2 {int(round(float(tp2_px))):,}{q2_s}")
    if be_locked:
        be_s = f" {int(round(float(be_px))):,}" if be_px is not None else ""
        parts.append(f"본절잠금{be_s}")
    if pk_active and pk_sl is not None:
        parts.append(f"피크트레일 {int(round(float(pk_sl))):,}")
    if sl_px is not None:
        sl_lbl = "본절손절" if be_locked else "손절"
        parts.append(f"{sl_lbl} {int(round(float(sl_px))):,}")
    return " · ".join(parts)


def _compute_strategy_kpis_from_rows(
    strat_rows: Sequence[dict[str, Any]],
    alloc_cap: int,
) -> dict[str, Any]:
    """전략 거래 행의 realized_pnl_krw로 승률·PF·MDD를 산출한다(피드 미제공 시 보조)."""
    sell_pnls = [
        float(r["realized_pnl_krw"])
        for r in strat_rows
        if not r.get("is_blocked") and r.get("side") == "SELL" and r.get("realized_pnl_krw") is not None
    ]
    if not sell_pnls:
        return {"win_rate_pct": None, "profit_factor": None, "mdd_pct": None, "closed_trades": 0}
    wins = [p for p in sell_pnls if p > 0]
    losses = [p for p in sell_pnls if p < 0]
    win_rate = round((len(wins) / len(sell_pnls)) * 100.0, 1)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (round(gross_win / max(1.0, alloc_cap * 0.01), 2) if gross_win > 0 else 0.0)
    eq = float(alloc_cap) if alloc_cap > 0 else 10_000_000.0
    peak = eq
    max_dd = 0.0
    for pnl in sell_pnls:
        eq += pnl
        if eq > peak:
            peak = eq
        dd = ((eq / peak) - 1.0) * 100.0 if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
    return {
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "mdd_pct": round(max_dd, 2),
        "closed_trades": len(sell_pnls),
    }


def collect_strategy_ledgers(
    *,
    as_of_date: str,
    account_holdings: Sequence[dict[str, Any]] = (),
    strategy_dirs: dict[str, Path | str] | None = None,
    synced_ledgers_dir: Path | str | None = None,
    max_recent_trades: int = 30,
    sync_remote: bool = True,
) -> dict[str, Any]:
    """Read-only aggregation across all registered strategies (daily_rebound, weekly_box, geobukseon, hidden_stock_rotation).

    Reads synced standard ledgers (`ledgers/<strategy>.csv`), local standard ledgers
    (`logs/<strategy>_ledger.csv`), legacy `logs/mock_orders_*.csv`, `paper_ledger_weekly.csv`,
    strategy `positions.json`, and optional `dashboard_feed_*.json` files.
    """
    ymd = as_of_date.replace("-", "")
    holding_px_map: dict[str, float] = {
        _normalize_ticker(h.get("ticker")): float(h.get("current_price") or 0.0)
        for h in account_holdings
        if h.get("ticker")
    }
    synced_dir = Path(synced_ledgers_dir) if synced_ledgers_dir is not None else LEDGERS_DIR
    if sync_remote:
        sync_github_ledgers(ledgers_dir=synced_dir, sync_unified=True)

    active_registry = resolve_dynamic_strategy_registry(
        synced_dir,
        strategy_dirs=strategy_dirs,
    )
    authorized_keys = frozenset(str(s["key"]) for s in active_registry)
    filter_specs = tuple(
        (str(s["key"]), str(s["label"]), str(s["badge_cls"])) for s in active_registry
    ) + ((UNAUTHORIZED_STRATEGY_KEY, UNAUTHORIZED_STRATEGY_SHORT_LABEL, UNAUTHORIZED_STRATEGY_BADGE_CLS),)
    default_cond_by_label = {
        str(s["label"]): str(s.get("default_condition") or f"{s['label']} 조건식")
        for s in active_registry
    }

    strategies: list[dict[str, Any]] = []
    ticker_to_strategies: dict[str, list[tuple[str, str]]] = {}
    ticker_to_strategy_keys: dict[str, list[str]] = {}
    ticker_to_buy_criteria: dict[str, list[str]] = {}
    ticker_to_exit_status: dict[str, list[str]] = {}
    price_targets_by_key: dict[tuple[str, str], dict[str, float]] = {}
    strategy_open_positions: dict[str, dict[str, dict[str, Any]]] = {}
    order_to_strategy: dict[str, tuple[str, str]] = {}
    all_trades: list[dict[str, Any]] = []

    for spec in active_registry:
        key = str(spec["key"])
        label = str(spec["label"])
        default_cond = str(spec.get("default_condition") or f"{label} 조건식")
        badge_cls = str(spec["badge_cls"])
        base_dir = _resolve_strategy_base_dir(spec, override_dirs=strategy_dirs)

        open_map: dict[str, dict[str, Any]] = {}
        ledger_meta: dict[str, Any] = {}
        has_positions_json = False
        if base_dir is not None:
            for rel_pos in spec.get("position_files") or ():
                cand = base_dir / rel_pos
                if cand.exists():
                    open_map, ledger_meta = _parse_positions_json(cand)
                    if ledger_meta:
                        has_positions_json = True
                        break

        feed_data: dict[str, Any] = {}
        has_dashboard_feed = False
        feed_rel = spec.get("dashboard_feed_file")
        feed_candidates: list[Path] = []
        if base_dir is not None and feed_rel:
            feed_candidates.append(base_dir / str(feed_rel))
        feed_candidates.append(synced_dir / f"{key}_feed.json")
        for feed_path in feed_candidates:
            if feed_path.exists() and feed_path.is_file():
                try:
                    loaded_feed = json.loads(feed_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_feed, dict):
                        feed_data = loaded_feed
                        has_dashboard_feed = True
                        if not has_positions_json:
                            f_open, f_meta = _parse_positions_json(feed_path)
                            if f_meta:
                                open_map = f_open
                                ledger_meta = f_meta
                                has_positions_json = True
                        break
                except Exception:
                    feed_data = {}

        raw_strat_rows: list[dict[str, Any]] = []
        synced_strat_rows: list[dict[str, Any]] = []
        has_synced_ledger = False
        has_local_ledger = False

        # 1) Synced standard ledger inside mock_account_dashboard/ledgers/<key>.csv
        synced_fname = str(spec.get("synced_ledger_file") or f"{key}.csv")
        synced_path = synced_dir / synced_fname
        if _is_valid_standard_ledger_csv(synced_path):
            has_synced_ledger = True
            synced_strat_rows = _parse_standard_ledger_csv(
                synced_path, strategy_key=key, strategy_label=label, badge_cls=badge_cls
            )
            raw_strat_rows.extend(synced_strat_rows)

        # 2) Local strategy directory files (standard ledger + mock_orders + optional weekly paper ledger)
        if base_dir is not None:
            std_rel = str(spec.get("standard_ledger_file") or f"logs/{key}_ledger.csv")
            std_local = base_dir / std_rel
            if _is_valid_standard_ledger_csv(std_local):
                has_local_ledger = True
                raw_strat_rows.extend(
                    _parse_standard_ledger_csv(
                        std_local, strategy_key=key, strategy_label=label, badge_cls=badge_cls
                    )
                )
            glob_pat = str(spec.get("order_log_glob") or "")
            if glob_pat:
                csv_files = sorted(base_dir.glob(glob_pat))[-20:]
                for cf in csv_files:
                    parsed_orders = _parse_strategy_order_csv(
                        cf, strategy_key=key, strategy_label=label, badge_cls=badge_cls
                    )
                    if parsed_orders or (cf.exists() and cf.stat().st_size > 0):
                        has_local_ledger = True
                    raw_strat_rows.extend(parsed_orders)
            extra_rel = spec.get("extra_ledger_csv")
            if extra_rel:
                extra_p = base_dir / str(extra_rel)
                if extra_p.exists() and extra_p.stat().st_size > 0:
                    has_local_ledger = True
                    raw_strat_rows.extend(
                        _parse_weekly_paper_ledger_csv(
                            extra_p, strategy_key=key, strategy_label=label, badge_cls=badge_cls
                        )
                    )

        strat_rows = _dedup_strategy_rows(raw_strat_rows)

        # If positions.json is unavailable (e.g. GitHub Actions with synced ledger), derive open positions from ledger.
        # When both a stale local positions.json and a populated GitHub synced ledger exist, reconcile open positions
        # from the synced ledger so GCP VM trades are always reflected locally.
        # Exclude tickers that were PROMOTED or ABSORBED so CSV replay never resurrects ghost shares
        promoted_tickers_set = {
            _normalize_ticker(t) for t in (ledger_meta.get("_promoted_or_absorbed_tickers") or []) if t
        }
        unified_path = synced_dir / "unified_open_positions.json"
        unified_by_ticker: dict[str, dict[str, Any]] = {}
        if unified_path.exists():
            try:
                u_raw = json.loads(unified_path.read_text(encoding="utf-8"))
                if isinstance(u_raw, dict) and isinstance(u_raw.get("positions_by_ticker"), dict):
                    unified_by_ticker = u_raw["positions_by_ticker"]
            except Exception:
                unified_by_ticker = {}

        if not has_positions_json and strat_rows:
            open_map = _derive_open_positions_from_trades(strat_rows)
        elif has_synced_ledger and synced_strat_rows:
            derived_open = _derive_open_positions_from_trades(strat_rows)
            synced_buy_tickers = {
                _normalize_ticker(r.get("ticker"))
                for r in synced_strat_rows
                if not r.get("is_blocked") and r.get("side") == "BUY" and r.get("ticker")
            }
            for tk_d, pos_d in derived_open.items():
                if tk_d in promoted_tickers_set:
                    continue
                if tk_d in unified_by_ticker and unified_by_ticker[tk_d].get("exit_owner") != key:
                    continue
                if tk_d not in open_map:
                    open_map[tk_d] = pos_d
                elif tk_d in synced_buy_tickers and tk_d not in unified_by_ticker:
                    merged_pos = dict(open_map[tk_d])
                    merged_pos["qty"] = pos_d["qty"]
                    if pos_d.get("entry_price"):
                        merged_pos["entry_price"] = pos_d["entry_price"]
                    open_map[tk_d] = merged_pos
            for tk_o in list(open_map.keys()):
                if tk_o in synced_buy_tickers and tk_o not in derived_open:
                    open_map.pop(tk_o, None)

        # Final anti-double-counting filter: enforce unified ownership & strip promoted/absorbed
        for tk_p in list(open_map.keys()):
            if tk_p in promoted_tickers_set:
                open_map.pop(tk_p, None)
            elif tk_p in unified_by_ticker:
                u_pos = unified_by_ticker[tk_p]
                if u_pos.get("exit_owner") != key:
                    open_map.pop(tk_p, None)
                else:
                    merged_pos = dict(open_map[tk_p])
                    merged_pos["qty"] = int(u_pos.get("qty", merged_pos["qty"]))
                    if u_pos.get("avg_entry_price"):
                        merged_pos["entry_price"] = float(u_pos["avg_entry_price"])
                    open_map[tk_p] = merged_pos

        strategy_open_positions[key] = dict(open_map)

        # Record target_price / stop_price from positions JSON (open + closed) and strategy order CSVs
        pos_price_meta: dict[str, dict[str, Any]] = dict(ledger_meta.get("_parsed_price_meta") or {})
        for tk_m, pm in pos_price_meta.items():
            entry_pt = price_targets_by_key.setdefault((key, tk_m), {})
            if pm.get("target_price") is not None:
                entry_pt["target_price"] = float(pm["target_price"])
            if pm.get("stop_price") is not None:
                entry_pt["stop_price"] = float(pm["stop_price"])

        buy_reason_by_tk: dict[str, str] = {}
        for r in sorted(
            strat_rows,
            key=lambda x: (str(x.get("date") or ""), str(x.get("exec_time") or "")),
        ):
            if r.get("is_blocked"):
                continue
            tk_r = _normalize_ticker(r.get("ticker"))
            if not tk_r:
                continue
            if r.get("target_price") is not None or r.get("stop_price") is not None:
                entry_pt = price_targets_by_key.setdefault((key, tk_r), {})
                if r.get("target_price") is not None:
                    entry_pt["target_price"] = float(r["target_price"])
                if r.get("stop_price") is not None:
                    entry_pt["stop_price"] = float(r["stop_price"])
            if r.get("side") == "BUY":
                br = _extract_meaningful_reason(r, ("reason", "track"))
                if br:
                    buy_reason_by_tk[tk_r] = br

        # Map open holdings to strategy attribution, buy criteria & TP1/TP2/BE/SL exit status
        unrealized_krw = 0.0
        open_status_summaries: list[str] = []
        for tk, pinfo in open_map.items():
            ticker_to_strategies.setdefault(tk, []).append((label, badge_cls))
            ticker_to_strategy_keys.setdefault(tk, []).append(key)
            crit = (
                _extract_meaningful_reason(pinfo, ("entry_reason", "track"))
                or buy_reason_by_tk.get(tk)
                or default_cond
            )
            crit_list = ticker_to_buy_criteria.setdefault(tk, [])
            if crit not in crit_list:
                crit_list.append(crit)
            exit_st = _format_position_exit_status(pinfo)
            if exit_st:
                st_list = ticker_to_exit_status.setdefault(tk, [])
                if exit_st not in st_list:
                    st_list.append(exit_st)
                open_status_summaries.append(f"{pinfo['name']}({pinfo['qty']}주 · {exit_st})")
            else:
                open_status_summaries.append(f"{pinfo['name']}({pinfo['qty']}주)")
            cur_px = holding_px_map.get(tk)
            if cur_px and cur_px > 0 and pinfo["entry_price"] > 0:
                unrealized_krw += (cur_px - pinfo["entry_price"]) * pinfo["qty"]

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

        # Authoritative strategy budget from `_shared/strategy_limits.json` (10,000,000 KRW per strategy)
        alloc_cap = int(spec["default_capital_krw"])
        feed_kpi = feed_data.get("kpi") if isinstance(feed_data.get("kpi"), dict) else {}
        if has_dashboard_feed and feed_kpi:
            if unrealized_krw == 0.0 and feed_kpi.get("unrealized_pnl_krw") is not None:
                unrealized_krw = float(feed_kpi.get("unrealized_pnl_krw") or 0.0)
            if today_realized_krw == 0.0 and feed_kpi.get("realized_pnl_krw") is not None:
                today_realized_krw = float(feed_kpi.get("realized_pnl_krw") or 0.0)

        derived_kpi = _compute_strategy_kpis_from_rows(strat_rows, alloc_cap)
        win_rate_pct = (
            float(feed_kpi["win_rate_pct"])
            if (has_dashboard_feed and feed_kpi.get("win_rate_pct") is not None and int(feed_kpi.get("closed_trades") or 0) > 0)
            else derived_kpi["win_rate_pct"]
        )
        profit_factor = (
            float(feed_kpi["profit_factor"])
            if (has_dashboard_feed and feed_kpi.get("profit_factor") is not None and int(feed_kpi.get("closed_trades") or 0) > 0)
            else derived_kpi["profit_factor"]
        )
        mdd_pct = (
            float(feed_kpi["mdd_pct"])
            if (has_dashboard_feed and feed_kpi.get("mdd_pct") is not None)
            else derived_kpi["mdd_pct"]
        )
        closed_trades_cnt = (
            int(feed_kpi["closed_trades"])
            if (has_dashboard_feed and feed_kpi.get("closed_trades") is not None)
            else int(derived_kpi["closed_trades"])
        )
        market_regime = str(feed_kpi.get("market_regime") or ledger_meta.get("market_regime") or "").strip()

        updated_at = str(
            ledger_meta.get("updated_at_kst")
            or ledger_meta.get("updated_at")
            or feed_data.get("updated_at_kst")
            or feed_data.get("updated_at")
            or ("원장동기화" if has_synced_ledger else "")
        ).strip()
        if has_synced_ledger and synced_strat_rows:
            latest_synced_dt = max(
                f"{r['date']} {r.get('exec_time') or ''}".strip()
                for r in synced_strat_rows
            )
            if not updated_at or (
                len(updated_at) >= 10 and latest_synced_dt[:10] > updated_at[:10]
            ):
                updated_at = f"원장동기화 ({latest_synced_dt})"

        report_name = ""
        rep_fmt = spec.get("daily_report_fmt")
        if base_dir is not None and rep_fmt:
            rp = base_dir / str(rep_fmt).format(ymd=ymd)
            if rp.exists():
                report_name = rp.name

        total_pnl_i = int(round(today_realized_krw + unrealized_krw))
        return_pct = round((total_pnl_i / alloc_cap) * 100.0, 2) if alloc_cap > 0 else 0.0

        is_connected = has_synced_ledger or has_positions_json or has_local_ledger or has_dashboard_feed

        _lim_entry = (_LOADED_LIMITS.get("strategies") or {}).get(key)
        _spec_active_override = spec.get("is_active_override")
        _is_strat_active = (
            alloc_cap > 0
            and not bool(spec.get("wind_down_only", False))
            and (_spec_active_override is not False)
            and not (isinstance(_lim_entry, dict) and _lim_entry.get("enabled") is False)
            and not (isinstance(_lim_entry, dict) and "max_positions" in _lim_entry and int(_lim_entry.get("max_positions") or 0) <= 0)
        )
        strategies.append(
            {
                "key": key,
                "label": label,
                "badge_cls": badge_cls,
                "default_condition": default_cond,
                "timeframe": str(spec.get("timeframe") or "daily"),
                "order_amount_krw": spec.get("order_amount_krw"),
                "connected": is_connected,
                "is_active": _is_strat_active,
                "base_dir": str(base_dir) if (base_dir is not None and (has_positions_json or has_local_ledger or has_dashboard_feed)) else (str(synced_path) if has_synced_ledger else ""),
                "allocated_capital_krw": alloc_cap,
                "open_positions_count": len(open_map),
                "open_names": [f"{p['name']}({p['qty']}주)" for p in open_map.values()],
                "open_status_summaries": open_status_summaries,
                "today_buys": today_buys,
                "today_sells": today_sells,
                "today_blocked": today_blocked,
                "today_realized_pnl_krw": int(round(today_realized_krw)),
                "unrealized_pnl_krw": int(round(unrealized_krw)),
                "total_pnl_krw": total_pnl_i,
                "return_pct": return_pct,
                "win_rate_pct": win_rate_pct,
                "profit_factor": profit_factor,
                "mdd_pct": mdd_pct,
                "closed_trades": closed_trades_cnt,
                "market_regime": market_regime,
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
        "active_registry": list(active_registry),
        "authorized_keys": sorted(authorized_keys),
        "filter_specs": list(filter_specs),
        "default_condition_by_label": default_cond_by_label,
        "ticker_to_strategies": ticker_to_strategies,
        "ticker_to_strategy_keys": ticker_to_strategy_keys,
        "ticker_to_buy_criteria": ticker_to_buy_criteria,
        "ticker_to_exit_status": ticker_to_exit_status,
        "price_targets_by_key": price_targets_by_key,
        "strategy_open_positions": strategy_open_positions,
        "order_to_strategy": order_to_strategy,
        "fallback_exec_to_strategy": {},
        "recent_strategy_trades": all_trades[:max_recent_trades],
        "all_strategy_trades": all_trades,
    }


def _strategy_key_from_label(label: str) -> str:
    return _STRATEGY_KEY_BY_LABEL.get(str(label or "").strip(), UNAUTHORIZED_STRATEGY_KEY)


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

    2단계 원장 매칭 및 비인가 수동매매 감지 규칙:
      1. 1차 매칭: 키움 체결 내역 `ord_no`와 전략 원장 `ord_no` 일치 (앞자리 0 패딩 제거 등 정규화)
      2. 2차 보조 매칭: 1차 실패 시 `일자 + 종목코드 + 매수/매도 구분 + 수량 + 체결시각(±60초 이내)`
         조합이 모두 일치하는 미매칭 전략 원장 행과 자동 매칭 (시각 차 최소 우선).
      3. 1·2차 매칭 모두 실패 시 `[경고] 비인가 수동매매 감지`로 분류하고 3개 전략 합산 손익에서 분리.
    """
    target_dates_ymd = get_recent_business_dates(as_of_date, trading_days=trading_days)
    window_start = _format_iso_date(target_dates_ymd[-1])
    norm_as_of = _format_iso_date(_norm_yyyymmdd(as_of_date, target_dates_ymd[0]))
    window_end = max(norm_as_of, _format_iso_date(target_dates_ymd[0]))

    def _in_window(dt: str) -> bool:
        return bool(dt) and window_start <= dt <= window_end

    strat_ov = strategy_overview or {}
    _, dyn_auth_keys, dyn_filter_specs, dyn_lbl_map = _extract_registry_context(strat_ov)
    ord_strat_map: dict[str, tuple[str, str]] = dict(strat_ov.get("order_to_strategy") or {})
    raw_strat_trades: list[dict[str, Any]] = list(
        strat_ov.get("all_strategy_trades")
        if strat_ov.get("all_strategy_trades") is not None
        else (strat_ov.get("recent_strategy_trades") or [])
    )

    # 1) 전략 CSV 유효 체결 건 필터링 및 인덱스 구성
    strat_trades_in_window: list[dict[str, Any]] = []
    strat_by_ord: dict[str, int] = {}
    strat_by_dt_tk_side_qty: dict[str, list[int]] = {}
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
        strat_by_dt_tk_side_qty.setdefault(f"{dt}::{tk}::{side}::{qty}", []).append(idx)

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
                "strategy_key": UNAUTHORIZED_STRATEGY_KEY,
                "strategy_label": UNAUTHORIZED_STRATEGY_LABEL,
                "badge_cls": UNAUTHORIZED_STRATEGY_BADGE_CLS,
                "is_unauthorized": True,
                "match_tier": "unmatched",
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

    # 3) 2단계 원장 매칭 (1차: 정규화 ord_no / 2차: 일자+종목코드+구분+수량+시각 ±60초)
    matched_strat_indices: set[int] = set()
    for rec in merged_by_key.values():
        dt = rec["date"]
        okey = _norm_order_no_key(rec["ord_no"])
        hit_idx: int | None = None
        match_tier = "unmatched"

        # Tier 1: Normalized ord_no match
        if okey and f"{dt}::{okey}" in strat_by_ord:
            hit_idx = strat_by_ord[f"{dt}::{okey}"]
            match_tier = "tier1_ord_no"
        else:
            # Tier 2: Date + Ticker + Side + Qty + Time within ±60 seconds
            cand_key = f"{dt}::{rec['ticker']}::{rec['side']}::{rec['qty']}"
            cand_list = strat_by_dt_tk_side_qty.get(cand_key) or []
            unmatched = [i for i in cand_list if i not in matched_strat_indices]
            rec_sec = _parse_time_to_seconds(rec.get("exec_time"))
            if unmatched and rec_sec is not None:
                best_idx: int | None = None
                best_diff: int = SECONDARY_MATCH_WINDOW_SEC + 1
                for idx_c in unmatched:
                    st_sec = _parse_time_to_seconds(strat_trades_in_window[idx_c].get("exec_time"))
                    if st_sec is None:
                        continue
                    diff = abs(rec_sec - st_sec)
                    if diff <= SECONDARY_MATCH_WINDOW_SEC and diff < best_diff:
                        best_diff = diff
                        best_idx = idx_c
                if best_idx is not None:
                    hit_idx = best_idx
                    match_tier = "tier2_composite_60s"

        if hit_idx is not None:
            matched_strat_indices.add(hit_idx)
            st = strat_trades_in_window[hit_idx]
            skey = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
            rec["strategy_key"] = skey
            rec["strategy_label"] = str(st.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL)
            rec["badge_cls"] = str(st.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS)
            rec["is_unauthorized"] = skey not in dyn_auth_keys
            rec["match_tier"] = match_tier
            if rec["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                rec["realized_pnl_krw"] = float(st["realized_pnl_krw"])
            if rec["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                rec["realized_pnl_pct"] = float(st["realized_pnl_pct"])
            if not rec["reason"]:
                rec["reason"] = str(st.get("reason") or st.get("track") or "").strip()
            continue

        # all_strategy_trades가 비어 있고 ord_no 매핑만 전달된 경우(1차 매칭만 허용)
        map_hit = ord_strat_map.get(f"{dt}::{okey}") if okey else None
        if map_hit is not None:
            skey = dyn_lbl_map.get(str(map_hit[0] or "").strip(), _strategy_key_from_label(map_hit[0]))
            rec["strategy_label"] = str(map_hit[0])
            rec["badge_cls"] = str(map_hit[1])
            rec["strategy_key"] = skey
            rec["is_unauthorized"] = skey not in dyn_auth_keys
            rec["match_tier"] = "tier1_ord_no"

    # 4) 키움 API에 누락된 로컬/동기화 전략 CSV 매매 건 결합 (중복 방지)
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
            if ex["strategy_key"] == UNAUTHORIZED_STRATEGY_KEY:
                skey = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
                ex["strategy_key"] = skey
                ex["strategy_label"] = str(st.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL)
                ex["badge_cls"] = str(st.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS)
                ex["is_unauthorized"] = skey not in dyn_auth_keys
                ex["match_tier"] = "tier1_ord_no"
            if ex["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                ex["realized_pnl_krw"] = float(st["realized_pnl_krw"])
            if ex["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                ex["realized_pnl_pct"] = float(st["realized_pnl_pct"])
            continue

        # 주문번호가 없는 전략 보조 원장(paper_ledger_weekly.csv 등)은 같은 전략의 동일 (일자, 종목, 구분, 수량) 행과 병합
        if not okey:
            st_key = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
            dup_target: dict[str, Any] | None = None
            for ex in merged_by_key.values():
                if (
                    ex["date"] == dt
                    and ex["ticker"] == tk
                    and ex["side"] == side
                    and ex["qty"] == qty
                    and ex["strategy_key"] == st_key
                ):
                    dup_target = ex
                    break
            if dup_target is not None:
                if dup_target["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                    dup_target["realized_pnl_krw"] = float(st["realized_pnl_krw"])
                if dup_target["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                    dup_target["realized_pnl_pct"] = float(st["realized_pnl_pct"])
                if not dup_target.get("entry_date") and st.get("entry_date"):
                    dup_target["entry_date"] = str(st["entry_date"])
                if not dup_target.get("entry_price") and st.get("entry_price"):
                    dup_target["entry_price"] = float(st["entry_price"])
                if not dup_target["reason"]:
                    dup_target["reason"] = str(st.get("reason") or st.get("track") or "").strip()
                continue

        skey = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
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
            "strategy_key": skey,
            "strategy_label": str(st.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL),
            "badge_cls": str(st.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS),
            "is_unauthorized": skey not in dyn_auth_keys,
            "match_tier": "strategy_ledger_only",
            "realized_pnl_krw": (
                float(st["realized_pnl_krw"]) if st.get("realized_pnl_krw") is not None else None
            ),
            "realized_pnl_pct": (
                float(st["realized_pnl_pct"]) if st.get("realized_pnl_pct") is not None else None
            ),
            "entry_date": str(st.get("entry_date") or "").strip(),
            "entry_price": float(st.get("entry_price") or 0.0),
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

    # 6) 최신순 정렬 및 요약 통계 산출 (3개 인가 전략 손익 vs 비인가 수동매매 손익 분리)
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
    for skey, _, _ in dyn_filter_specs:
        strategy_counts[skey] = 0
    buy_count = 0
    sell_count = 0
    buy_amount_krw = 0
    sell_amount_krw = 0
    authorized_realized_pnl_sum = 0.0
    authorized_realized_pnl_count = 0
    unauthorized_realized_pnl_sum = 0.0
    unauthorized_realized_pnl_count = 0
    unauthorized_trade_count = 0

    for t in trades:
        sk = str(t.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
        is_unauth = sk not in dyn_auth_keys
        t["is_unauthorized"] = is_unauth
        strategy_counts[sk] = strategy_counts.get(sk, 0) + 1
        if is_unauth:
            unauthorized_trade_count += 1
        if t["side"] == "BUY":
            buy_count += 1
            buy_amount_krw += int(t["exec_amount_krw"])
        elif t["side"] == "SELL":
            sell_count += 1
            sell_amount_krw += int(t["exec_amount_krw"])
        if t.get("realized_pnl_krw") is not None:
            if is_unauth:
                unauthorized_realized_pnl_sum += float(t["realized_pnl_krw"])
                unauthorized_realized_pnl_count += 1
            else:
                authorized_realized_pnl_sum += float(t["realized_pnl_krw"])
                authorized_realized_pnl_count += 1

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
        # 3개 인가 전략 실현손익 (비인가 수동매매 제외)
        "realized_pnl_krw": int(round(authorized_realized_pnl_sum)),
        "has_realized_pnl": authorized_realized_pnl_count > 0,
        # 비인가 수동매매 분리 집계
        "unauthorized_trade_count": unauthorized_trade_count,
        "unauthorized_realized_pnl_krw": int(round(unauthorized_realized_pnl_sum)),
        "has_unauthorized_realized_pnl": unauthorized_realized_pnl_count > 0,
        "strategy_counts": strategy_counts,
        "api_queried_days": int(meta.get("queried_days", 0)),
        "api_succeeded_days": int(meta.get("succeeded_days", 0)),
        "api_failed_dates": list(meta.get("failed_dates") or []),
        "trades": trades,
    }


def build_unified_trade_summary(
    *,
    account_holdings: Sequence[dict[str, Any]],
    recent_trades: Sequence[dict[str, Any]],
    all_executions_history: Sequence[dict[str, Any]] = (),
    strategy_overview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build unified per-(strategy, ticker) trade summary rows combining buys, sells, holdings, and PnL.

    Also detects unauthorized holdings (present in account balance but absent from all strategy ledgers)
    and computes separated unauthorized PnL metrics.
    """
    strat_ov = strategy_overview or {}
    strat_open_map: dict[str, dict[str, dict[str, Any]]] = dict(
        strat_ov.get("strategy_open_positions") or {}
    )
    ticker_strat_keys: dict[str, list[str]] = dict(
        strat_ov.get("ticker_to_strategy_keys") or {}
    )
    spec_by_key, dyn_auth_keys, _, _ = _extract_registry_context(strat_ov)

    holdings_by_ticker: dict[str, dict[str, Any]] = {
        _normalize_ticker(h.get("ticker")): h
        for h in account_holdings
        if h.get("ticker") and int(h.get("qty") or 0) > 0
    }

    # Backfill earliest buy date/time from all_executions_history for older open holdings
    earliest_buy_by_ticker: dict[str, tuple[str, str]] = {}
    for ex in sorted(
        all_executions_history,
        key=lambda r: (str(r.get("date") or ""), str(r.get("exec_time") or "")),
    ):
        if str(ex.get("side") or "").upper() != "BUY":
            continue
        tk = _normalize_ticker(ex.get("ticker"))
        if tk and tk not in earliest_buy_by_ticker:
            earliest_buy_by_ticker[tk] = (
                str(ex.get("date") or "").strip(),
                str(ex.get("exec_time") or "").strip(),
            )

    # Group recent trades by (strategy_key, ticker)
    groups: dict[tuple[str, str], dict[str, Any]] = {}

    def _ensure_group(skey: str, tk: str, name: str) -> dict[str, Any]:
        gkey = (skey, tk)
        if gkey not in groups:
            if skey in spec_by_key:
                slbl = str(spec_by_key[skey]["label"])
                bcls = str(spec_by_key[skey]["badge_cls"])
                is_unauth = False
            else:
                slbl = UNAUTHORIZED_STRATEGY_LABEL
                bcls = UNAUTHORIZED_STRATEGY_BADGE_CLS
                is_unauth = True
            groups[gkey] = {
                "strategy_key": skey,
                "strategy_label": slbl,
                "badge_cls": bcls,
                "is_unauthorized": is_unauth,
                "ticker": tk,
                "name": name or tk,
                "buys": [],
                "sells": [],
                "realized_pnl_krw": 0.0,
                "has_realized_pnl": False,
                "latest_activity_dt": "",
            }
        elif name and groups[gkey]["name"] == tk:
            groups[gkey]["name"] = name
        return groups[gkey]

    for tr in recent_trades:
        skey = str(tr.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
        tk = _normalize_ticker(tr.get("ticker"))
        if not tk:
            continue
        grp = _ensure_group(skey, tk, str(tr.get("name") or tk))
        dt_full = f"{tr.get('date', '')} {tr.get('exec_time', '')}".strip()
        if dt_full > grp["latest_activity_dt"]:
            grp["latest_activity_dt"] = dt_full
        if tr.get("side") == "BUY":
            grp["buys"].append(tr)
        elif tr.get("side") == "SELL":
            grp["sells"].append(tr)
            if tr.get("realized_pnl_krw") is not None:
                grp["realized_pnl_krw"] += float(tr["realized_pnl_krw"])
                grp["has_realized_pnl"] = True

    # Ensure every current holding appears in its owning strategy (or unauthorized if not in any strategy ledger)
    unauthorized_holdings: list[dict[str, Any]] = []
    unauthorized_unrealized_pnl_krw = 0.0

    for tk, h in holdings_by_ticker.items():
        owners = list(ticker_strat_keys.get(tk) or [])
        if not owners:
            # Also check if an authorized strategy has net positive BUY-SELL in recent trades
            for skey in dyn_auth_keys:
                if (skey, tk) in groups:
                    b_q = sum(int(x.get("qty") or 0) for x in groups[(skey, tk)]["buys"])
                    s_q = sum(int(x.get("qty") or 0) for x in groups[(skey, tk)]["sells"])
                    if b_q > s_q:
                        owners.append(skey)
        if not owners:
            unauthorized_holdings.append(h)
            unauthorized_unrealized_pnl_krw += float(h.get("unrealized_pnl_krw") or 0.0)
            _ensure_group(UNAUTHORIZED_STRATEGY_KEY, tk, str(h.get("name") or tk))
        else:
            for skey in owners:
                _ensure_group(skey, tk, str(h.get("name") or tk))

    # Build final summary rows
    rows: list[dict[str, Any]] = []
    for (skey, tk), grp in groups.items():
        buys = sorted(
            grp["buys"],
            key=lambda r: (str(r.get("date") or ""), str(r.get("exec_time") or "")),
        )
        sells = sorted(
            grp["sells"],
            key=lambda r: (str(r.get("date") or ""), str(r.get("exec_time") or "")),
        )

        buy_qty = sum(int(b.get("qty") or 0) for b in buys)
        buy_amt = sum(float(b.get("qty") or 0) * float(b.get("exec_price") or 0.0) for b in buys)
        buy_avg_px = (buy_amt / buy_qty) if buy_qty > 0 else 0.0
        buy_count = len(buys)
        if buys:
            b0 = buys[0]
            buy_date = str(b0.get("date") or "")
            buy_time = str(b0.get("exec_time") or "")
        else:
            buy_date, buy_time = earliest_buy_by_ticker.get(tk, ("", ""))

        sell_qty = sum(int(s.get("qty") or 0) for s in sells)
        sell_amt = sum(float(s.get("qty") or 0) * float(s.get("exec_price") or 0.0) for s in sells)
        sell_avg_px = (sell_amt / sell_qty) if sell_qty > 0 else 0.0
        sell_count = len(sells)
        if sells:
            s_last = sells[-1]
            sell_date = str(s_last.get("date") or "")
            sell_time = str(s_last.get("exec_time") or "")
        else:
            sell_date, sell_time = "", ""

        # Remaining quantity & live valuation
        acct_h = holdings_by_ticker.get(tk)
        strat_pos = (strat_open_map.get(skey) or {}).get(tk) if skey in dyn_auth_keys else None

        remaining_qty = 0
        current_price = 0.0
        eval_amount_krw = 0
        unrealized_pnl_krw = 0.0

        if acct_h is not None:
            current_price = float(acct_h.get("current_price") or 0.0)
            owners = ticker_strat_keys.get(tk) or []
            if skey in dyn_auth_keys and strat_pos is not None:
                remaining_qty = min(int(strat_pos.get("qty") or 0), int(acct_h.get("qty") or 0))
                if buy_qty == 0:
                    buy_qty = remaining_qty
                    buy_avg_px = float(strat_pos.get("entry_price") or acct_h.get("avg_price") or 0.0)
                    buy_amt = buy_qty * buy_avg_px
                    if not buy_date and strat_pos.get("entry_date"):
                        buy_date = str(strat_pos["entry_date"])
                        buy_time = str(strat_pos.get("entry_time") or "")
            elif skey == UNAUTHORIZED_STRATEGY_KEY and not owners:
                remaining_qty = int(acct_h.get("qty") or 0)
                if buy_qty == 0:
                    buy_qty = remaining_qty
                    buy_avg_px = float(acct_h.get("avg_price") or 0.0)
                    buy_amt = float(acct_h.get("purchase_amount_krw") or (buy_qty * buy_avg_px))
            elif skey in dyn_auth_keys and buy_qty > sell_qty:
                remaining_qty = min(buy_qty - sell_qty, int(acct_h.get("qty") or 0))

            if remaining_qty > 0:
                if remaining_qty == int(acct_h.get("qty") or 0):
                    eval_amount_krw = int(acct_h.get("eval_amount_krw") or round(remaining_qty * current_price))
                    unrealized_pnl_krw = float(acct_h.get("unrealized_pnl_krw") or 0.0)
                else:
                    eval_amount_krw = int(round(remaining_qty * current_price))
                    cost_px = buy_avg_px if buy_avg_px > 0 else float(acct_h.get("avg_price") or 0.0)
                    unrealized_pnl_krw = (current_price - cost_px) * remaining_qty

        realized_pnl_krw = float(grp["realized_pnl_krw"])
        if sell_qty > 0 and not grp["has_realized_pnl"] and buy_avg_px > 0 and sell_avg_px > 0:
            realized_pnl_krw = (sell_avg_px - buy_avg_px) * sell_qty

        total_pnl_krw = realized_pnl_krw + unrealized_pnl_krw
        cost_basis = buy_amt if buy_amt > 0 else (
            float(acct_h.get("purchase_amount_krw") or 0.0) if acct_h and remaining_qty > 0 else 0.0
        )
        return_pct = round((total_pnl_krw / cost_basis) * 100.0, 2) if cost_basis > 1e-9 else 0.0

        rows.append(
            {
                "strategy_key": skey,
                "strategy_label": grp["strategy_label"],
                "badge_cls": grp["badge_cls"],
                "is_unauthorized": grp["is_unauthorized"],
                "ticker": tk,
                "name": grp["name"],
                "buy_date": buy_date,
                "buy_time": buy_time,
                "buy_count": buy_count,
                "buy_avg_price": round(buy_avg_px, 2),
                "buy_qty": buy_qty,
                "buy_amount_krw": int(round(buy_amt)),
                "sell_date": sell_date,
                "sell_time": sell_time,
                "sell_count": sell_count,
                "sell_avg_price": round(sell_avg_px, 2),
                "sell_qty": sell_qty,
                "sell_amount_krw": int(round(sell_amt)),
                "remaining_qty": remaining_qty,
                "current_price": round(current_price, 2),
                "eval_amount_krw": eval_amount_krw,
                "realized_pnl_krw": int(round(realized_pnl_krw)),
                "unrealized_pnl_krw": int(round(unrealized_pnl_krw)),
                "total_pnl_krw": int(round(total_pnl_krw)),
                "return_pct": return_pct,
                "latest_activity_dt": grp["latest_activity_dt"],
            }
        )

    # Sort: open holdings first (by latest activity desc), then closed trades (by latest activity desc)
    rows.sort(
        key=lambda r: (
            0 if r["remaining_qty"] > 0 else 1,
            r["latest_activity_dt"],
            r["ticker"],
        ),
        reverse=False,
    )
    # Within open/closed buckets, sort newest activity first
    open_rows = sorted(
        [r for r in rows if r["remaining_qty"] > 0],
        key=lambda r: (r["latest_activity_dt"], r["eval_amount_krw"], r["ticker"]),
        reverse=True,
    )
    closed_rows = sorted(
        [r for r in rows if r["remaining_qty"] <= 0],
        key=lambda r: (r["latest_activity_dt"], r["sell_amount_krw"], r["ticker"]),
        reverse=True,
    )
    ordered_rows = open_rows + closed_rows

    return {
        "rows": ordered_rows,
        "total_rows": len(ordered_rows),
        "open_rows_count": len(open_rows),
        "closed_rows_count": len(closed_rows),
        "unauthorized_holdings": unauthorized_holdings,
        "unauthorized_holdings_count": len(unauthorized_holdings),
        "unauthorized_unrealized_pnl_krw": int(round(unauthorized_unrealized_pnl_krw)),
    }


def _build_pre_window_open_lots(
    rows: Sequence[dict[str, Any]],
    *,
    window_start: str,
    key_fn: Callable[[dict[str, Any]], Any],
) -> dict[Any, dict[str, Any]]:
    """Reconstruct open BUY lots carried into `window_start` from prior executions."""
    if not window_start:
        return {}
    pre_rows: list[dict[str, Any]] = []
    for item in rows:
        dt = str(item.get("date") or "").strip()[:10]
        if not dt or dt >= window_start:
            continue
        if item.get("is_blocked") or item.get("is_cancelled"):
            continue
        side = str(item.get("side") or "").strip().upper()
        qty = int(round(float(item.get("cntr_qty", item.get("qty", 0)) or 0)))
        if side not in ("BUY", "SELL") or qty <= 0:
            continue
        tk = _normalize_ticker(item.get("ticker"))
        if not tk:
            continue
        pre_rows.append(
            {
                "key": key_fn(item),
                "date": dt,
                "exec_time": str(item.get("exec_time") or "").strip(),
                "ord_no": str(item.get("ord_no") or "").strip(),
                "side": side,
                "qty": qty,
                "price": float(item.get("exec_price") or item.get("price") or 0.0),
            }
        )
    pre_rows.sort(
        key=lambda r: (
            r["date"],
            r["exec_time"],
            0 if r["side"] == "BUY" else 1,
            r["ord_no"],
        )
    )
    lots: dict[Any, dict[str, Any]] = {}
    for r in pre_rows:
        k = r["key"]
        cur = lots.get(k)
        if r["side"] == "BUY":
            if cur is None or cur["qty"] <= 0:
                lots[k] = {
                    "qty": r["qty"],
                    "avg_price": r["price"],
                    "date": r["date"],
                    "exec_time": r["exec_time"],
                    "count": 1,
                }
            else:
                new_qty = cur["qty"] + r["qty"]
                new_avg = (
                    (cur["qty"] * cur["avg_price"] + r["qty"] * r["price"]) / new_qty
                    if new_qty > 0
                    else cur["avg_price"]
                )
                cur["qty"] = new_qty
                cur["avg_price"] = new_avg
                cur["count"] = int(cur.get("count", 1)) + 1
        elif r["side"] == "SELL" and cur is not None:
            rem = max(0, cur["qty"] - r["qty"])
            if rem == 0:
                lots.pop(k, None)
            else:
                cur["qty"] = rem
    return {k: v for k, v in lots.items() if int(v.get("qty", 0)) > 0}


def build_completed_10d_trades(
    *,
    account_holdings: Sequence[dict[str, Any]],
    recent_trades: Sequence[dict[str, Any]],
    all_executions_history: Sequence[dict[str, Any]] = (),
    strategy_overview: dict[str, Any] | None = None,
    window_start: str = "",
    window_end: str = "",
) -> dict[str, Any]:
    """
    최근 10거래일 내 매수·매도가 모두 끝나 현재 보유 수량이 0주(전량 청산)인 종목만
    종목·전략·청산 사이클 단위로 1줄씩 요약한다.

    규칙:
      - 현재 계좌 보유 종목(`account_holdings` 중 `qty >= 1`)은 1번 표와 중복을 막기 위해
        2번 표에서 완전히 제외한다.
      - 매수만 있고 매도가 없는 종목(미청산)은 제외한다.
      - 분할매수·분할매도는 청산 사이클 단위로 가중평균가 및 총수량으로 합산해 1줄로 표시한다.
      - 비인가 수동매매 손익은 3개 인가 전략 실현손익 합계에서 제외(분리)한다.
    """
    active_holding_tickers: set[str] = {
        _normalize_ticker(h.get("ticker"))
        for h in account_holdings
        if h.get("ticker") and int(round(float(h.get("qty") or 0))) > 0
    }
    strat_ov = strategy_overview or {}
    spec_by_key, _, dyn_filter_specs, _ = _extract_registry_context(strat_ov)
    raw_strat_trades: list[dict[str, Any]] = list(
        strat_ov.get("all_strategy_trades") or ()
    )

    pre_lots_by_strat = _build_pre_window_open_lots(
        raw_strat_trades,
        window_start=window_start,
        key_fn=lambda r: (
            str(r.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY),
            _normalize_ticker(r.get("ticker")),
        ),
    )
    pre_lots_by_ticker = _build_pre_window_open_lots(
        all_executions_history,
        window_start=window_start,
        key_fn=lambda r: _normalize_ticker(r.get("ticker")),
    )

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for tr in recent_trades:
        tk = _normalize_ticker(tr.get("ticker"))
        if not tk or tk in active_holding_tickers:
            continue
        side = str(tr.get("side") or "").strip().upper()
        qty = int(round(float(tr.get("qty") or 0)))
        if side not in ("BUY", "SELL") or qty <= 0:
            continue
        skey = str(tr.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
        grouped.setdefault((skey, tk), []).append(tr)

    completed_rows: list[dict[str, Any]] = []

    def _emit_cycle(
        skey: str,
        tk: str,
        name: str,
        buys: list[dict[str, Any]],
        sells: list[dict[str, Any]],
    ) -> None:
        if not sells:
            return
        sells_sorted = sorted(
            sells,
            key=lambda r: (str(r.get("date") or ""), str(r.get("exec_time") or ""), str(r.get("ord_no") or "")),
        )
        last_sell = sells_sorted[-1]
        sell_date = str(last_sell.get("date") or "").strip()
        sell_time = str(last_sell.get("exec_time") or "").strip()
        if window_start and sell_date and sell_date < window_start:
            return
        if window_end and sell_date and sell_date > window_end:
            return

        sell_count = len(sells_sorted)
        sell_qty = sum(int(round(float(s.get("qty") or 0))) for s in sells_sorted)
        sell_amt = sum(
            int(round(float(s.get("qty") or 0))) * float(s.get("exec_price") or s.get("price") or 0.0)
            for s in sells_sorted
        )
        sell_avg_px = (sell_amt / sell_qty) if sell_qty > 0 else 0.0

        buys_sorted = sorted(
            buys,
            key=lambda r: (str(r.get("date") or ""), str(r.get("exec_time") or ""), str(r.get("ord_no") or "")),
        )
        buy_count = sum(int(b.get("count", 1)) for b in buys_sorted)
        buy_qty = sum(int(round(float(b.get("qty") or 0))) for b in buys_sorted)
        buy_amt = sum(
            int(round(float(b.get("qty") or 0))) * float(b.get("exec_price") or b.get("price") or 0.0)
            for b in buys_sorted
        )
        buy_avg_px = (buy_amt / buy_qty) if buy_qty > 0 else 0.0
        buy_date = str(buys_sorted[0].get("date") or "").strip() if buys_sorted else ""
        buy_time = str(buys_sorted[0].get("exec_time") or "").strip() if buys_sorted else ""

        # Fallback to explicit entry_date/entry_price carried by strategy ledger (e.g. paper_ledger_weekly.csv)
        if buy_qty <= 0:
            for s in sells_sorted:
                e_px = float(s.get("entry_price") or 0.0)
                e_dt = str(s.get("entry_date") or "").strip()
                if e_px > 0 or e_dt:
                    buy_date = e_dt
                    buy_time = ""
                    if e_px > 0:
                        buy_avg_px = e_px
                        buy_qty = sell_qty
                        buy_amt = buy_avg_px * buy_qty
                        buy_count = 1
                    break

        explicit_pnls = [
            float(s["realized_pnl_krw"])
            for s in sells_sorted
            if s.get("realized_pnl_krw") is not None
        ]
        realized_pnl_krw: float | None = None
        realized_pnl_pct: float | None = None
        pnl_estimated = False

        if explicit_pnls and len(explicit_pnls) == len(sells_sorted):
            realized_pnl_krw = sum(explicit_pnls)
            pnl_estimated = any(bool(s.get("pnl_estimated")) for s in sells_sorted)
        elif buy_avg_px > 0 and sell_avg_px > 0 and sell_qty > 0:
            realized_pnl_krw = (sell_avg_px - buy_avg_px) * sell_qty
            pnl_estimated = True
        elif explicit_pnls:
            realized_pnl_krw = sum(explicit_pnls)
            pnl_estimated = any(bool(s.get("pnl_estimated")) for s in sells_sorted)

        if realized_pnl_krw is not None:
            if (
                len(sells_sorted) == 1
                and sells_sorted[0].get("realized_pnl_pct") is not None
                and not bool(sells_sorted[0].get("pnl_estimated"))
            ):
                realized_pnl_pct = round(float(sells_sorted[0]["realized_pnl_pct"]), 2)
            else:
                cost_basis = (
                    (buy_avg_px * sell_qty)
                    if (buy_avg_px > 0 and sell_qty > 0)
                    else (sell_amt - realized_pnl_krw)
                )
                realized_pnl_pct = (
                    round((realized_pnl_krw / cost_basis) * 100.0, 2)
                    if cost_basis > 1e-9
                    else 0.0
                )

        if skey in spec_by_key:
            slbl = str(spec_by_key[skey]["label"])
            bcls = str(spec_by_key[skey]["badge_cls"])
            is_unauth = False
        else:
            slbl = UNAUTHORIZED_STRATEGY_LABEL
            bcls = UNAUTHORIZED_STRATEGY_BADGE_CLS
            is_unauth = True

        completed_rows.append(
            {
                "strategy_key": skey,
                "strategy_label": slbl,
                "badge_cls": bcls,
                "is_unauthorized": is_unauth,
                "ticker": tk,
                "name": name or tk,
                "buy_date": buy_date,
                "buy_time": buy_time,
                "buy_count": buy_count,
                "buy_avg_price": round(buy_avg_px, 2),
                "buy_qty": buy_qty,
                "buy_amount_krw": int(round(buy_amt)),
                "sell_date": sell_date,
                "sell_time": sell_time,
                "sell_count": sell_count,
                "sell_avg_price": round(sell_avg_px, 2),
                "sell_qty": sell_qty,
                "sell_amount_krw": int(round(sell_amt)),
                "realized_pnl_krw": int(round(realized_pnl_krw)) if realized_pnl_krw is not None else None,
                "realized_pnl_pct": realized_pnl_pct,
                "pnl_estimated": pnl_estimated,
                "status": "매매완료",
            }
        )

    for (skey, tk), grp_trades in grouped.items():
        ordered = sorted(
            grp_trades,
            key=lambda r: (
                str(r.get("date") or ""),
                str(r.get("exec_time") or ""),
                0 if str(r.get("side") or "").upper() == "BUY" else 1,
                str(r.get("ord_no") or ""),
            ),
        )
        stock_name = tk
        for r in ordered:
            nm = str(r.get("name") or "").strip()
            if nm and nm != tk:
                stock_name = nm
                break

        cur_buys: list[dict[str, Any]] = []
        cur_sells: list[dict[str, Any]] = []
        running_qty = 0

        # Seed open lot carried in from before window_start if first trade in window is a SELL
        if ordered and str(ordered[0].get("side") or "").upper() == "SELL":
            pre_lot = pre_lots_by_strat.get((skey, tk)) or pre_lots_by_ticker.get(tk)
            if pre_lot and int(pre_lot.get("qty", 0)) > 0:
                cur_buys.append(
                    {
                        "date": pre_lot["date"],
                        "exec_time": pre_lot["exec_time"],
                        "qty": int(pre_lot["qty"]),
                        "exec_price": float(pre_lot["avg_price"]),
                        "count": int(pre_lot.get("count", 1)),
                    }
                )
                running_qty = int(pre_lot["qty"])

        for tr in ordered:
            side = str(tr.get("side") or "").upper()
            q = int(round(float(tr.get("qty") or 0)))
            if side == "BUY":
                if cur_sells and running_qty == 0:
                    _emit_cycle(skey, tk, stock_name, cur_buys, cur_sells)
                    cur_buys = []
                    cur_sells = []
                cur_buys.append(tr)
                running_qty += q
            elif side == "SELL":
                cur_sells.append(tr)
                if running_qty > 0:
                    running_qty = max(0, running_qty - q)
                    if running_qty == 0:
                        _emit_cycle(skey, tk, stock_name, cur_buys, cur_sells)
                        cur_buys = []
                        cur_sells = []

        if cur_sells:
            _emit_cycle(skey, tk, stock_name, cur_buys, cur_sells)

    completed_rows.sort(
        key=lambda r: (str(r["sell_date"]), str(r["sell_time"]), str(r["ticker"])),
        reverse=True,
    )

    strategy_counts: dict[str, int] = {"ALL": len(completed_rows)}
    for skey, _, _ in dyn_filter_specs:
        strategy_counts[skey] = 0

    auth_real_sum = 0
    auth_real_cnt = 0
    unauth_cnt = 0
    unauth_real_sum = 0
    unauth_real_cnt = 0
    tot_buy_amt = 0
    tot_sell_amt = 0

    for r in completed_rows:
        sk = str(r["strategy_key"])
        strategy_counts[sk] = strategy_counts.get(sk, 0) + 1
        tot_buy_amt += int(r["buy_amount_krw"])
        tot_sell_amt += int(r["sell_amount_krw"])
        is_unauth = bool(r["is_unauthorized"])
        if is_unauth:
            unauth_cnt += 1
        if r["realized_pnl_krw"] is not None:
            if is_unauth:
                unauth_real_sum += int(r["realized_pnl_krw"])
                unauth_real_cnt += 1
            else:
                auth_real_sum += int(r["realized_pnl_krw"])
                auth_real_cnt += 1

    return {
        "rows": completed_rows,
        "total_count": len(completed_rows),
        "strategy_counts": strategy_counts,
        "total_buy_amount_krw": tot_buy_amt,
        "total_sell_amount_krw": tot_sell_amt,
        "realized_pnl_krw": auth_real_sum,
        "has_realized_pnl": auth_real_cnt > 0,
        "unauthorized_count": unauth_cnt,
        "unauthorized_realized_pnl_krw": unauth_real_sum,
        "has_unauthorized_realized_pnl": unauth_real_cnt > 0,
    }


def build_completed_cumulative_ledger(
    *,
    account_holdings: Sequence[dict[str, Any]],
    all_executions_history: Sequence[dict[str, Any]] = (),
    today_executions: Sequence[dict[str, Any]] = (),
    strategy_overview: dict[str, Any] | None = None,
    max_rows: int = 50,
) -> list[dict[str, Any]]:
    """
    5번 누적 체결 원장용 전량 청산 완결 거래 집계.
    - 현재 1번 표에 남아 있는 보유 중 종목(`qty >= 1`)은 완전히 제외한다.
    - 전체 누적 체결(`all_executions_history` + `today_executions` + 전략 원장)을 2단계 매칭으로 병합해
      종목·전략·청산 사이클당 1줄로 요약하고 목표 익절가(`target_price`)·손절 기준가(`stop_price`)를 보강한다.
    """
    strat_ov = strategy_overview or {}
    _, dyn_auth_keys, _, _ = _extract_registry_context(strat_ov)
    price_targets_by_key: dict[tuple[str, str], dict[str, float]] = dict(
        strat_ov.get("price_targets_by_key") or {}
    )
    raw_strat_trades: list[dict[str, Any]] = [
        st
        for st in (strat_ov.get("all_strategy_trades") or ())
        if not st.get("is_blocked")
        and str(st.get("status") or "").strip().upper() not in _NON_EXEC_STATUSES
        and str(st.get("side") or "").strip().upper() in ("BUY", "SELL")
        and int(round(float(st.get("qty") or 0))) > 0
        and _normalize_ticker(st.get("ticker"))
    ]

    strat_by_ord: dict[str, int] = {}
    strat_by_dt_tk_side_qty: dict[str, list[int]] = {}
    for idx, st in enumerate(raw_strat_trades):
        dt = str(st.get("date") or "").strip()[:10]
        tk = _normalize_ticker(st.get("ticker"))
        side = str(st.get("side") or "").strip().upper()
        qty = int(round(float(st.get("qty") or 0)))
        okey = _norm_order_no_key(st.get("ord_no"))
        if okey:
            strat_by_ord[f"{dt}::{okey}"] = idx
        strat_by_dt_tk_side_qty.setdefault(f"{dt}::{tk}::{side}::{qty}", []).append(idx)

    merged_by_key: dict[str, dict[str, Any]] = {}

    def _ingest_execs(rows: Sequence[dict[str, Any]]) -> None:
        for item in rows:
            dt = str(item.get("date") or "").strip()[:10]
            if not dt or item.get("is_cancelled"):
                continue
            status_raw = str(item.get("status") or "체결").strip()
            if status_raw.upper() in _NON_EXEC_STATUSES:
                continue
            qty = int(round(float(item.get("cntr_qty", item.get("qty", 0)) or 0)))
            is_filled = bool(item.get("is_filled", qty > 0))
            if not is_filled or qty <= 0:
                continue
            side = str(item.get("side") or "").strip().upper()
            if side not in ("BUY", "SELL"):
                continue
            tk = _normalize_ticker(item.get("ticker"))
            if not tk:
                continue
            px = round(float(item.get("exec_price") or item.get("price") or 0.0), 2)
            rec = {
                "date": dt,
                "exec_time": str(item.get("exec_time") or "").strip(),
                "ord_no": str(item.get("ord_no") or "").strip(),
                "ticker": tk,
                "name": str(item.get("name") or tk).strip(),
                "side": side,
                "qty": qty,
                "exec_price": px,
                "exec_amount_krw": int(round(float(item.get("exec_amount_krw") or (qty * px)))),
                "strategy_key": UNAUTHORIZED_STRATEGY_KEY,
                "strategy_label": UNAUTHORIZED_STRATEGY_LABEL,
                "badge_cls": UNAUTHORIZED_STRATEGY_BADGE_CLS,
                "is_unauthorized": True,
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
                "entry_date": str(item.get("entry_date") or "").strip(),
                "entry_price": float(item.get("entry_price") or 0.0),
                "target_price": _extract_positive_price(item, _TARGET_PRICE_KEYS),
                "stop_price": _extract_positive_price(item, _STOP_PRICE_KEYS),
            }
            merged_by_key[_execution_dedup_key(rec)] = rec

    _ingest_execs(all_executions_history)
    _ingest_execs(today_executions)

    matched_strat_indices: set[int] = set()
    for rec in merged_by_key.values():
        dt = rec["date"]
        okey = _norm_order_no_key(rec["ord_no"])
        hit_idx: int | None = None
        if okey and f"{dt}::{okey}" in strat_by_ord:
            hit_idx = strat_by_ord[f"{dt}::{okey}"]
        else:
            ck = f"{dt}::{rec['ticker']}::{rec['side']}::{rec['qty']}"
            cands = [i for i in (strat_by_dt_tk_side_qty.get(ck) or []) if i not in matched_strat_indices]
            rec_sec = _parse_time_to_seconds(rec.get("exec_time"))
            if cands and rec_sec is not None:
                best_diff = SECONDARY_MATCH_WINDOW_SEC + 1
                for ic in cands:
                    st_sec = _parse_time_to_seconds(raw_strat_trades[ic].get("exec_time"))
                    if st_sec is not None:
                        diff = abs(rec_sec - st_sec)
                        if diff <= SECONDARY_MATCH_WINDOW_SEC and diff < best_diff:
                            best_diff = diff
                            hit_idx = ic
        if hit_idx is not None:
            matched_strat_indices.add(hit_idx)
            st = raw_strat_trades[hit_idx]
            skey = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
            rec["strategy_key"] = skey
            rec["strategy_label"] = str(st.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL)
            rec["badge_cls"] = str(st.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS)
            rec["is_unauthorized"] = skey not in dyn_auth_keys
            if rec["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                rec["realized_pnl_krw"] = float(st["realized_pnl_krw"])
            if rec["realized_pnl_pct"] is None and st.get("realized_pnl_pct") is not None:
                rec["realized_pnl_pct"] = float(st["realized_pnl_pct"])
            if rec["target_price"] is None and st.get("target_price") is not None:
                rec["target_price"] = float(st["target_price"])
            if rec["stop_price"] is None and st.get("stop_price") is not None:
                rec["stop_price"] = float(st["stop_price"])
            if not rec["entry_date"] and st.get("entry_date"):
                rec["entry_date"] = str(st["entry_date"])
            if not rec["entry_price"] and st.get("entry_price"):
                rec["entry_price"] = float(st["entry_price"])

    for idx, st in enumerate(raw_strat_trades):
        if idx in matched_strat_indices:
            continue
        dt = str(st.get("date") or "").strip()[:10]
        tk = _normalize_ticker(st.get("ticker"))
        side = str(st.get("side") or "").strip().upper()
        qty = int(round(float(st.get("qty") or 0)))
        px = round(float(st.get("price") or 0.0), 2)
        ord_no = str(st.get("ord_no") or "").strip()
        okey = _norm_order_no_key(ord_no)
        skey = str(st.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY)
        if not okey:
            dup_ex = None
            for ex in merged_by_key.values():
                if (
                    ex["date"] == dt
                    and ex["ticker"] == tk
                    and ex["side"] == side
                    and ex["qty"] == qty
                    and ex["strategy_key"] == skey
                ):
                    dup_ex = ex
                    break
            if dup_ex is not None:
                if dup_ex["realized_pnl_krw"] is None and st.get("realized_pnl_krw") is not None:
                    dup_ex["realized_pnl_krw"] = float(st["realized_pnl_krw"])
                if dup_ex["target_price"] is None and st.get("target_price") is not None:
                    dup_ex["target_price"] = float(st["target_price"])
                if dup_ex["stop_price"] is None and st.get("stop_price") is not None:
                    dup_ex["stop_price"] = float(st["stop_price"])
                if not dup_ex["entry_date"] and st.get("entry_date"):
                    dup_ex["entry_date"] = str(st["entry_date"])
                if not dup_ex["entry_price"] and st.get("entry_price"):
                    dup_ex["entry_price"] = float(st["entry_price"])
                continue
        rec = {
            "date": dt,
            "exec_time": str(st.get("exec_time") or "").strip(),
            "ord_no": ord_no,
            "ticker": tk,
            "name": str(st.get("name") or tk).strip(),
            "side": side,
            "qty": qty,
            "exec_price": px,
            "exec_amount_krw": int(round(float(st.get("amount_krw") or (qty * px)))),
            "strategy_key": skey,
            "strategy_label": str(st.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL),
            "badge_cls": str(st.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS),
            "is_unauthorized": skey not in dyn_auth_keys,
            "realized_pnl_krw": (
                float(st["realized_pnl_krw"]) if st.get("realized_pnl_krw") is not None else None
            ),
            "realized_pnl_pct": (
                float(st["realized_pnl_pct"]) if st.get("realized_pnl_pct") is not None else None
            ),
            "entry_date": str(st.get("entry_date") or "").strip(),
            "entry_price": float(st.get("entry_price") or 0.0),
            "target_price": st.get("target_price"),
            "stop_price": st.get("stop_price"),
        }
        merged_by_key[_execution_dedup_key(rec)] = rec

    all_merged = list(merged_by_key.values())
    # Collect per-(strategy, ticker) target/stop prices from merged executions + strategy positions metadata
    cycle_price_targets: dict[tuple[str, str], dict[str, float]] = {
        k: dict(v) for k, v in price_targets_by_key.items()
    }
    for rec in sorted(all_merged, key=lambda r: (r["date"], r["exec_time"])):
        pt_k = (str(rec["strategy_key"]), str(rec["ticker"]))
        if rec.get("target_price") is not None or rec.get("stop_price") is not None:
            dst = cycle_price_targets.setdefault(pt_k, {})
            if rec.get("target_price") is not None:
                dst["target_price"] = float(rec["target_price"])
            if rec.get("stop_price") is not None:
                dst["stop_price"] = float(rec["stop_price"])

    comp = build_completed_10d_trades(
        account_holdings=account_holdings,
        recent_trades=all_merged,
        all_executions_history=(),
        strategy_overview=strat_ov,
        window_start="",
        window_end="",
    )
    rows_out: list[dict[str, Any]] = []
    for row in comp["rows"][:max(1, int(max_rows))]:
        enriched = dict(row)
        pt = cycle_price_targets.get((str(row["strategy_key"]), str(row["ticker"]))) or {}
        enriched["target_price"] = pt.get("target_price")
        enriched["stop_price"] = pt.get("stop_price")
        rows_out.append(enriched)
    return rows_out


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


_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_KST_MINUTE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})")


def _format_kst_minute(ts: str) -> str:
    """타임스탬프 문자열을 모바일/상단 배지용 'YYYY-MM-DD HH:MM KST' 형식으로 정규화한다."""
    text = str(ts or "").strip()
    if not text:
        return datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    m = _KST_MINUTE_RE.search(text)
    if m:
        return f"{m.group(1)} {m.group(2)} KST"
    return text if text.endswith("KST") else f"{text} KST"


def _resolve_latest_ledger_date(
    *,
    as_of_date: str,
    strategy_overview: dict[str, Any] | None = None,
    today_executions: Sequence[dict[str, Any]] = (),
    recent_trades: Sequence[dict[str, Any]] = (),
    all_executions_history: Sequence[dict[str, Any]] = (),
    equity_history: Sequence[dict[str, Any]] = (),
) -> str:
    """전략 원장 및 체결 원장에서 가장 최신 기준일(YYYY-MM-DD)을 추출한다."""
    strat_ov = strategy_overview or {}
    ledger_dates: list[str] = []

    def _collect_date(raw: Any) -> None:
        m = _ISO_DATE_RE.search(str(raw or ""))
        if m:
            ledger_dates.append(m.group(1))

    for row in (strat_ov.get("all_strategy_trades") or ()):
        _collect_date(row.get("date"))
    for st_item in (strat_ov.get("strategies") or ()):
        _collect_date(st_item.get("updated_at"))
    for src in (today_executions, recent_trades, all_executions_history):
        for row in src:
            _collect_date(row.get("date"))

    if ledger_dates:
        return max(ledger_dates)

    eq_dates: list[str] = []
    for row in equity_history:
        m = _ISO_DATE_RE.search(str(row.get("date") or ""))
        if m:
            eq_dates.append(m.group(1))
    if eq_dates:
        return max(eq_dates)

    m_asof = _ISO_DATE_RE.search(str(as_of_date or ""))
    return m_asof.group(1) if m_asof else str(as_of_date or "-")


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
    unified_summary: dict[str, Any] | None = None,
    completed_10d_summary: dict[str, Any] | None = None,
) -> str:
    esc = html_lib.escape
    strat_ov = strategy_overview or {}
    dyn_spec_by_key, dyn_auth_keys, dyn_filter_specs, _ = _extract_registry_context(strat_ov)
    dyn_cond_by_label: dict[str, str] = dict(DEFAULT_CONDITION_BY_STRATEGY_LABEL)
    dyn_cond_by_label.update(strat_ov.get("default_condition_by_label") or {})
    strat_list: list[dict[str, Any]] = list(strat_ov.get("strategies") or [])
    ticker_strat_map: dict[str, list[tuple[str, str]]] = dict(strat_ov.get("ticker_to_strategies") or {})
    ticker_buy_criteria_map: dict[str, list[str]] = dict(strat_ov.get("ticker_to_buy_criteria") or {})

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
    unauth_trade_cnt = int(recent_10d.get("unauthorized_trade_count", 0))
    unauth_real_pnl = int(recent_10d.get("unauthorized_realized_pnl_krw", 0))
    unauth_has_real_pnl = bool(recent_10d.get("has_unauthorized_realized_pnl", False))
    api_queried_days = int(recent_10d.get("api_queried_days", 0))
    api_succeeded_days = int(recent_10d.get("api_succeeded_days", 0))
    api_failed_dates: list[str] = list(recent_10d.get("api_failed_dates") or [])

    # 1번 표 대상: 현재 남은 수량이 1주 이상인 종목만 유지
    holdings: list[dict[str, Any]] = [
        h for h in (account_summary.get("holdings") or []) if int(round(float(h.get("qty") or 0))) > 0
    ]

    if unified_summary is None:
        unified_data = build_unified_trade_summary(
            account_holdings=holdings,
            recent_trades=recent_trades,
            all_executions_history=all_executions_history,
            strategy_overview=strat_ov,
        )
    else:
        unified_data = unified_summary

    if completed_10d_summary is None:
        completed_10d = build_completed_10d_trades(
            account_holdings=holdings,
            recent_trades=recent_trades,
            all_executions_history=all_executions_history,
            strategy_overview=strat_ov,
            window_start=recent_window_start,
            window_end=recent_window_end,
        )
    else:
        completed_10d = completed_10d_summary

    completed_rows: list[dict[str, Any]] = list(completed_10d.get("rows") or [])
    completed_total_cnt = int(completed_10d.get("total_count", len(completed_rows)))
    completed_strat_counts: dict[str, int] = dict(completed_10d.get("strategy_counts") or {})
    completed_buy_amt_sum = int(completed_10d.get("total_buy_amount_krw", 0))
    completed_sell_amt_sum = int(completed_10d.get("total_sell_amount_krw", 0))
    completed_real_pnl = int(completed_10d.get("realized_pnl_krw", 0))
    completed_has_real_pnl = bool(completed_10d.get("has_realized_pnl", False))

    unauth_holding_cnt = int(unified_data.get("unauthorized_holdings_count", 0))
    unauth_unreal_pnl = int(unified_data.get("unauthorized_unrealized_pnl_krw", 0))
    unauth_total_pnl = unauth_real_pnl + unauth_unreal_pnl
    has_unauthorized = (unauth_trade_cnt > 0) or (unauth_holding_cnt > 0)

    def _render_strat_badge(label: str, cls: str, is_unauthorized: bool = False) -> str:
        if is_unauthorized or cls == UNAUTHORIZED_STRATEGY_BADGE_CLS:
            return f"<span class='pill-strat {UNAUTHORIZED_STRATEGY_BADGE_CLS}'>{esc(UNAUTHORIZED_STRATEGY_LABEL)}</span>"
        return f"<span class='pill-strat {esc(cls)}'>{esc(label)}</span>"

    def _render_strat_pills_for_ticker(tk: str) -> str:
        items = ticker_strat_map.get(_normalize_ticker(tk)) or []
        if not items:
            return f"<span class='pill-strat {UNAUTHORIZED_STRATEGY_BADGE_CLS}'>{esc(UNAUTHORIZED_STRATEGY_LABEL)}</span>"
        return " ".join(
            f"<span class='pill-strat {esc(cls)}'>{esc(lbl)}</span>"
            for lbl, cls in items
        )

    def _render_buy_criteria_for_ticker(tk: str) -> tuple[str, str]:
        norm_tk = _normalize_ticker(tk)
        crits = list(ticker_buy_criteria_map.get(norm_tk) or [])
        if not crits:
            strat_items = ticker_strat_map.get(norm_tk) or []
            for lbl, _ in strat_items:
                d_cond = dyn_cond_by_label.get(lbl)
                if d_cond and d_cond not in crits:
                    crits.append(d_cond)
        if not crits:
            return "<span class='muted'>미확인 (비인가 수동매매)</span>", "미확인 (비인가 수동매매)"
        plain = " / ".join(crits)
        badges = " ".join(
            f"<span class='pill-cond'>{esc(c)}</span>" for c in crits
        )
        return badges, plain

    total_equity = int(account_summary["total_equity_krw"])
    cash_krw = int(account_summary["cash_krw"])
    deposit_krw = int(account_summary.get("deposit_krw", cash_krw))
    d2_deposit_krw = int(account_summary.get("d2_deposit_krw", deposit_krw))
    total_purchase = int(account_summary["total_purchase_krw"])
    total_eval = int(account_summary["total_eval_krw"])
    total_pnl = int(account_summary["total_unrealized_pnl_krw"])
    total_pnl_pct = float(account_summary.get("total_unrealized_pnl_pct", 0.0))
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
    generated_at_min_kst = _format_kst_minute(generated_at_kst)
    latest_ledger_date = _resolve_latest_ledger_date(
        as_of_date=as_of_date,
        strategy_overview=strat_ov,
        today_executions=today_executions,
        recent_trades=recent_trades,
        all_executions_history=all_executions_history,
        equity_history=equity_history,
    )

    _raw_strat_list = list(strat_list or [])
    strat_list = [
        _st for _st in _raw_strat_list
        if bool(_st.get("is_active", int(_st.get("allocated_capital_krw", 0)) > 0))
        and int(_st.get("allocated_capital_krw", 0)) > 0
    ]
    _active_strat_keys = (
        {str(_st["key"]) for _st in strat_list}
        if _raw_strat_list
        else {str(_s["key"]) for _s in dyn_spec_by_key.values() if int(_s.get("default_capital_krw", 0)) > 0}
    )
    strat_cnt_label = f"{len(strat_list) if strat_list else len(_active_strat_keys)}개 전략"
    # 0) 비인가 수동매매 감지 상단 경고 배너
    if has_unauthorized:
        unauth_banner_html = (
            '<div class="alert-banner-danger" id="unauthorized-warning-banner" role="alert">'
            "<div class='alert-banner-title'>[경고] 비인가 수동매매 감지</div>"
            "<div class='alert-banner-body'>"
            f"{strat_cnt_label} 원장(1차 주문번호 · 2차 일자/종목/구분/수량/±60초 매칭)에 없는 "
            f"<strong>체결 {unauth_trade_cnt}건 / 보유 {unauth_holding_cnt}종목</strong>이 감지되었습니다. "
            f"비인가 수동매매 손익(실현 {_fmt_signed_krw(unauth_real_pnl)} · 평가 {_fmt_signed_krw(unauth_unreal_pnl)} · "
            f"합계 <strong>{_fmt_signed_krw(unauth_total_pnl)}</strong>)은 "
            f"<strong>{strat_cnt_label} 합산 손익 및 전략별 수익률 집계에서 제외(분리)</strong>됩니다."
            "</div>"
            "</div>"
        )
    else:
        unauth_banner_html = ""

    ticker_exit_status_map: dict[str, list[str]] = dict(strat_ov.get("ticker_to_exit_status") or {})
    # 1) 현재 보유 종목 전체 (최상단 핵심 섹션: 잔여 수량 1주 이상 종목 · PC 테이블 + 모바일 세로 카드)
    if holdings:
        holding_rows_html: list[str] = []
        holding_cards_html: list[str] = []
        for idx, h in enumerate(holdings, start=1):
            p_cls = _pnl_cls(float(h["unrealized_pnl_pct"]))
            k_cls = _pnl_cls(float(h["unrealized_pnl_krw"]))
            tk_norm = _normalize_ticker(h["ticker"])
            is_unauth_h = not bool(ticker_strat_map.get(tk_norm))
            strat_pills_html = _render_strat_pills_for_ticker(str(h["ticker"]))
            buy_criteria_html, buy_criteria_plain = _render_buy_criteria_for_ticker(str(h["ticker"]))
            exit_st_list = ticker_exit_status_map.get(tk_norm) or []
            exit_st_html = (
                f"<div class='sub'>{esc(' | '.join(exit_st_list))}</div>"
                if exit_st_list
                else ""
            )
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

            h_row_cls = " class='row-unauthorized'" if is_unauth_h else ""
            h_card_extra = " m-card-danger" if is_unauth_h else ""
            holding_rows_html.append(
                f"<tr{h_row_cls}>"
                f"<td class='ctr muted'>{idx}</td>"
                f"<td class='ctr'>{strat_pills_html}</td>"
                f"<td class='ctr'>{buy_criteria_html}{exit_st_html}</td>"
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
                f"<article class='m-card holding-card{h_card_extra}'>"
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
                f"<div class='m-kv'><span class='m-k'>매수 기준 (조건식)</span><span class='m-v bold'>{esc(buy_criteria_plain)}</span></div>"
                + (
                    f"<div class='m-kv'><span class='m-k'>청산/보호 상태</span><span class='m-v'>{esc(' | '.join(exit_st_list))}</span></div>"
                    if exit_st_list
                    else ""
                )
                + f"<div class='m-kv'><span class='m-k'>보유수량</span><span class='m-v'>{qty_i:,}주 (가능 {tradable_i:,})</span></div>"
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
            "<div class='mobile-only scroll-hint'>← 표를 좌우로 스크롤하여 전체 항목을 확인하세요 →</div>"
            "<div class='table-wrap' id='holdings-table-wrap'><table id='holdings-table'>"
            "<thead><tr>"
            "<th>#</th><th>전략</th><th>매수 기준 (조건식)</th><th>종목명 (코드)</th><th>보유수량</th><th>매입가</th>"
            "<th>현재가</th><th>평가금액</th><th>평가손익</th><th>수익률(%)</th><th>계좌 비중</th>"
            "</tr></thead>"
            f"<tbody>{''.join(holding_rows_html)}</tbody>"
            "<tfoot><tr class='sum-row'>"
            "<td colspan='4' class='bold'>보유 종목 합계</td>"
            f"<td class='num bold'>{holdings_count}종목</td>"
            f"<td class='num muted'>매입 {total_purchase:,}원</td>"
            "<td></td>"
            f"<td class='num bold'>{total_eval:,}원</td>"
            f"<td class='num bold {_pnl_cls(total_pnl)}'>{_fmt_signed_krw(total_pnl)}</td>"
            f"<td class='num bold {_pnl_cls(total_pnl_pct)}'>{_fmt_signed_pct(total_pnl_pct)}</td>"
            f"<td class='num bold'>{tot_weight:.2f}%</td>"
            "</tr></tfoot>"
            "</table></div>"
            "<details class='mobile-only mobile-cards-details'>"
            f"<summary class='mobile-cards-summary'>모바일 카드형 요약 보기 ({holdings_count}종목)</summary>"
            f"<div class='mobile-cards mobile-only'>{''.join(holding_cards_html)}</div>"
            "</details>"
        )
    else:
        holdings_section_body = (
            "<div class='empty-box'>현재 보유 중인 종목이 없습니다. (전액 현금 보유 상태)</div>"
        )

    # 2) 최근 10일간 매매완료 종목 (전량 청산·보유 0주 종목만 종목·전략·청산 사이클당 1줄, 1번 표와 동일 프레임)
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

    strat_filter_btns: list[str] = [
        f"<button type='button' class='filter-btn active' data-filter-strategy='ALL'>"
        f"전체 <span class='f-cnt'>{completed_total_cnt}</span></button>"
    ]
    for skey, slbl, _ in dyn_filter_specs:
        if skey != UNAUTHORIZED_STRATEGY_KEY and skey not in _active_strat_keys:
            continue
        scnt = int(completed_strat_counts.get(skey, 0))
        strat_filter_btns.append(
            f"<button type='button' class='filter-btn' data-filter-strategy='{esc(skey)}'>"
            f"{esc(slbl)} <span class='f-cnt'>{scnt}</span></button>"
        )

    comp_real_pnl_html = (
        f"<span class='bold {_pnl_cls(completed_real_pnl)}'>{_fmt_signed_krw(completed_real_pnl)}</span>"
        if completed_has_real_pnl
        else "<span class='muted'>-</span>"
    )
    unauth_chip_html = (
        f"<div class='ts-chip ts-chip-danger'><span class='ts-lbl'>비인가 수동매매 (집계 제외)</span>"
        f"<span class='ts-val bold'>{unauth_trade_cnt}건"
        + (f" · 실현 {_fmt_signed_krw(unauth_real_pnl)}" if unauth_has_real_pnl else "")
        + "</span></div>"
        if unauth_trade_cnt > 0
        else ""
    )
    recent_summary_strip = (
        "<div class='trade-summary-strip'>"
        f"<div class='ts-chip'><span class='ts-lbl'>조회 구간</span><span class='ts-val'>{esc(recent_window_start)} ~ {esc(recent_window_end)} ({recent_trading_days}거래일)</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>당일 상태</span><span class='ts-val'>{today_status_text}</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>매매완료</span><span class='ts-val bold'>{completed_total_cnt}종목</span></div>"
        f"<div class='ts-chip'><span class='ts-lbl'>{strat_cnt_label} 실현손익</span><span class='ts-val'>{comp_real_pnl_html}</span></div>"
        f"{unauth_chip_html}"
        "</div>"
    )

    filter_toolbar_html = (
        "<div class='filter-bar' id='trades-10d-filters'>"
        "<div class='filter-row'>"
        "<span class='filter-label'>전략</span>"
        f"<div class='filter-group' role='group' aria-label='전략 필터'>{''.join(strat_filter_btns)}</div>"
        f"<span class='filter-count' id='trade-filter-count'>표시 중: {completed_total_cnt}종목 / 전체 {completed_total_cnt}종목</span>"
        "</div>"
        "</div>"
    )

    if completed_rows:
        c10_rows_html: list[str] = []
        c10_cards_html: list[str] = []
        for idx, cr in enumerate(completed_rows, start=1):
            skey = esc(str(cr.get("strategy_key") or UNAUTHORIZED_STRATEGY_KEY))
            slbl = str(cr.get("strategy_label") or UNAUTHORIZED_STRATEGY_LABEL)
            bcls = str(cr.get("badge_cls") or UNAUTHORIZED_STRATEGY_BADGE_CLS)
            is_unauth_row = bool(cr.get("is_unauthorized", skey not in dyn_auth_keys))
            strat_badge_html = _render_strat_badge(slbl, bcls, is_unauthorized=is_unauth_row)
            done_badge_html = "<span class='pill-done'>매매완료</span>"
            name_esc = esc(str(cr.get("name") or ""))
            ticker_esc = esc(str(cr.get("ticker") or ""))

            # 매수 일자 · 시간 & 매수 가격 / 수량
            b_dt = esc(str(cr.get("buy_date") or ""))
            b_tm = esc(str(cr.get("buy_time") or ""))
            b_cnt = int(cr.get("buy_count") or 0)
            b_qty = int(cr.get("buy_qty") or 0)
            b_px = float(cr.get("buy_avg_price") or 0.0)
            if b_dt:
                buy_dt_html = f"{b_dt}" + (f"<div class='sub'>{b_tm}</div>" if b_tm else "")
                buy_dt_plain = f"{b_dt} {b_tm}".strip()
            else:
                buy_dt_html = "<span class='muted'>-</span>"
                buy_dt_plain = "-"

            if b_qty > 0 and b_px > 0:
                split_buy_sub = f"<div class='sub'>{b_cnt}회 분할 평균</div>" if b_cnt > 1 else ""
                buy_px_qty_html = f"<span class='bold'>{_fmt_price(b_px)}</span> / {b_qty:,}주{split_buy_sub}"
                buy_px_qty_plain = f"{_fmt_price(b_px)} / {b_qty:,}주" + (f" ({b_cnt}회 분할)" if b_cnt > 1 else "")
            else:
                buy_px_qty_html = "<span class='muted'>-</span>"
                buy_px_qty_plain = "-"

            # 매도 일자 · 시간 & 매도 가격 / 수량
            s_dt = esc(str(cr.get("sell_date") or ""))
            s_tm = esc(str(cr.get("sell_time") or ""))
            s_cnt = int(cr.get("sell_count") or 0)
            s_qty = int(cr.get("sell_qty") or 0)
            s_px = float(cr.get("sell_avg_price") or 0.0)
            if s_dt:
                sell_dt_html = f"{s_dt}" + (f"<div class='sub'>{s_tm}</div>" if s_tm else "")
                sell_dt_plain = f"{s_dt} {s_tm}".strip()
            else:
                sell_dt_html = "<span class='muted'>-</span>"
                sell_dt_plain = "-"

            if s_qty > 0:
                split_sell_sub = f"<div class='sub'>{s_cnt}회 분할 평균</div>" if s_cnt > 1 else ""
                sell_px_qty_html = f"<span class='bold'>{_fmt_price(s_px)}</span> / {s_qty:,}주{split_sell_sub}"
                sell_px_qty_plain = f"{_fmt_price(s_px)} / {s_qty:,}주" + (f" ({s_cnt}회 분할)" if s_cnt > 1 else "")
            else:
                sell_px_qty_html = "<span class='muted'>-</span>"
                sell_px_qty_plain = "-"

            # 실현손익 (수익률%)
            if cr.get("realized_pnl_krw") is not None:
                pk = int(cr["realized_pnl_krw"])
                pp = float(cr.get("realized_pnl_pct") or 0.0)
                pk_cls = _pnl_cls(pk)
                pp_cls = _pnl_cls(pp)
                est_tag = (
                    "<div class='sub' title='체결 원장 이동평균 단가 기준 추정'>(추정)</div>"
                    if cr.get("pnl_estimated")
                    else ""
                )
                pnl_cell = (
                    f"<span class='bold {pk_cls}'>{_fmt_signed_krw(pk)} ({_fmt_signed_pct(pp)})</span>"
                    f"{est_tag}"
                )
                card_pnl_pct_html = f"<div class='m-pnl-pct {pp_cls}'>{_fmt_signed_pct(pp)}</div>"
                card_pnl_krw_html = f"<div class='m-pnl-krw {pk_cls}'>{_fmt_signed_krw(pk)}</div>"
            else:
                pnl_cell = "<span class='muted'>-</span>"
                card_pnl_pct_html = "<div class='m-pnl-pct muted'>-</div>"
                card_pnl_krw_html = ""

            row_cls_extra = " row-unauthorized" if is_unauth_row else ""
            c10_rows_html.append(
                f"<tr class='trade-item trade-row{row_cls_extra}' data-strategy='{skey}'>"
                f"<td class='ctr muted'>{idx}</td>"
                f"<td class='ctr'>{strat_badge_html}</td>"
                f"<td class='bold'>{name_esc}<div class='sub'>{ticker_esc}</div></td>"
                f"<td class='ctr'>{buy_dt_html}</td>"
                f"<td class='num'>{buy_px_qty_html}</td>"
                f"<td class='ctr'>{sell_dt_html}</td>"
                f"<td class='num'>{sell_px_qty_html}</td>"
                f"<td class='num'>{pnl_cell}</td>"
                f"<td class='ctr'>{done_badge_html}</td>"
                "</tr>"
            )
            card_extra = " m-card-danger" if is_unauth_row else ""
            c10_cards_html.append(
                f"<article class='m-card trade-card trade-item{card_extra}' data-strategy='{skey}'>"
                "<div class='m-card-head'>"
                "<div class='m-card-title-wrap'>"
                f"<div class='m-badges'>{strat_badge_html} {done_badge_html}</div>"
                f"<div class='m-stock-name'>{name_esc} <span class='m-ticker'>{ticker_esc}</span></div>"
                "</div>"
                "<div class='m-card-pnl'>"
                f"{card_pnl_pct_html}"
                f"{card_pnl_krw_html}"
                "</div>"
                "</div>"
                "<div class='m-grid'>"
                f"<div class='m-kv'><span class='m-k'>매수 일자 · 시간</span><span class='m-v'>{buy_dt_plain}</span></div>"
                f"<div class='m-kv'><span class='m-k'>매수 가격 / 수량</span><span class='m-v'>{buy_px_qty_plain}</span></div>"
                f"<div class='m-kv'><span class='m-k'>매도 일자 · 시간</span><span class='m-v'>{sell_dt_plain}</span></div>"
                f"<div class='m-kv'><span class='m-k'>매도 가격 / 수량</span><span class='m-v bold'>{sell_px_qty_plain}</span></div>"
                "</div>"
                "</article>"
            )

        tfoot_pnl_html = (
            f"<span class='bold {_pnl_cls(completed_real_pnl)}'>{_fmt_signed_krw(completed_real_pnl)}</span>"
            if completed_has_real_pnl
            else "<span class='muted'>-</span>"
        )
        recent_10d_body = (
            f"{recent_summary_strip}"
            f"{filter_toolbar_html}"
            "<div class='mobile-only scroll-hint'>← 표를 좌우로 스크롤하여 전체 매매기록을 확인하세요 →</div>"
            "<div class='table-wrap' id='trades-10d-table-wrap'><table id='trades-10d-table'>"
            "<thead><tr>"
            "<th>#</th><th>전략</th><th>종목명 (코드)</th><th>매수 일자 · 시간</th>"
            "<th>매수 가격 / 수량</th><th>매도 일자 · 시간</th><th>매도 가격 / 수량</th>"
            "<th>실현손익 (수익률%)</th><th>상태</th>"
            "</tr></thead>"
            f"<tbody>{''.join(c10_rows_html)}</tbody>"
            "<tfoot><tr class='sum-row'>"
            "<td colspan='3' class='bold'>매매완료 합계<div class='sub'>비인가 수동매매 제외</div></td>"
            "<td class='ctr muted'>매수 합계</td>"
            f"<td class='num muted'>{completed_buy_amt_sum:,}원</td>"
            "<td class='ctr muted'>매도 합계</td>"
            f"<td class='num bold'>{completed_sell_amt_sum:,}원</td>"
            f"<td class='num'>{tfoot_pnl_html}</td>"
            f"<td class='ctr bold'>{completed_total_cnt}종목</td>"
            "</tr></tfoot>"
            "</table></div>"
            "<details class='mobile-only mobile-cards-details'>"
            f"<summary class='mobile-cards-summary'>모바일 카드형 요약 보기 ({completed_total_cnt}종목)</summary>"
            f"<div class='mobile-cards mobile-only' id='trades-10d-cards'>{''.join(c10_cards_html)}</div>"
            "</details>"
            "<div id='trades-10d-empty-filter' class='empty-box' style='display:none;'>"
            "선택한 전략 조건에 해당하는 매매완료 종목이 없습니다.</div>"
        )
    else:
        recent_10d_body = (
            f"{recent_summary_strip}"
            "<div class='empty-box'>최근 10일간 매매완료된 종목이 없습니다.</div>"
        )

    # 3) 등록 전략 일일 매매·손익 통합 현황 섹션 (3분봉 단타 · 주봉 마스터 · 거북선 라인 · 히든종목 순환매)
    if strat_list:
        s_rows_html: list[str] = []
        tot_alloc = 0
        tot_open = 0
        tot_buys = 0
        tot_sells = 0
        tot_blk = 0
        tot_real = 0
        tot_unreal = 0
        strat_names_joined = " · ".join(str(st_item["label"]) for st_item in strat_list)
        n_active_strats = len(strat_list)
        for st_item in strat_list:
            alloc_i = int(st_item["allocated_capital_krw"])
            tot_alloc += alloc_i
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
            status_summaries = st_item.get("open_status_summaries") or st_item.get("open_names") or []
            open_sub = ", ".join(status_summaries) or "-"
            upd = str(st_item.get("updated_at") or "-")
            rep_sub = (
                f"<div class='sub'>리포트: {esc(str(st_item['daily_report_name']))}</div>"
                if st_item.get("daily_report_name")
                else ""
            )
            r_pnl = int(st_item["today_realized_pnl_krw"])
            u_pnl = int(st_item["unrealized_pnl_krw"])
            t_pnl = int(st_item["total_pnl_krw"])
            s_ret = round((t_pnl / alloc_i) * 100.0, 2) if alloc_i > 0 else 0.0
            wr_v = st_item.get("win_rate_pct")
            pf_v = st_item.get("profit_factor")
            mdd_v = st_item.get("mdd_pct")
            wr_str = f"{float(wr_v):.1f}%" if wr_v is not None else "-"
            pf_str = f"{float(pf_v):.2f}" if pf_v is not None else "-"
            mdd_str = f"{float(mdd_v):.2f}%" if mdd_v is not None else "-"
            kpi_cell = f"<div class='bold'>승률 {wr_str} · PF {pf_str}</div><div class='sub'>MDD {mdd_str}</div>"
            s_rows_html.append(
                "<tr>"
                f"<td><span class='pill-strat {esc(str(st_item['badge_cls']))}'>{esc(str(st_item['label']))}</span>"
                f"<div class='sub'>{esc(str(st_item['key']))}</div></td>"
                f"<td class='ctr'>{conn_pill}</td>"
                f"<td class='num'>{alloc_i:,}원</td>"
                f"<td class='ctr bold'>{int(st_item['open_positions_count'])}종목<div class='sub'>{esc(open_sub)}</div></td>"
                f"<td class='ctr'>매수 {int(st_item['today_buys'])} / 매도 {int(st_item['today_sells'])}"
                f"<div class='sub'>차단 {int(st_item['today_blocked'])}건</div></td>"
                f"<td class='num bold {_pnl_cls(r_pnl)}'>{_fmt_signed_krw(r_pnl)}</td>"
                f"<td class='num bold {_pnl_cls(u_pnl)}'>{_fmt_signed_krw(u_pnl)}</td>"
                f"<td class='num bold {_pnl_cls(t_pnl)}'>{_fmt_signed_krw(t_pnl)}"
                f"<div class='sub {_pnl_cls(s_ret)}'>{_fmt_signed_pct(s_ret)}</div></td>"
                f"<td class='ctr'>{kpi_cell}</td>"
                f"<td class='ctr muted'>{esc(upd)}{rep_sub}</td>"
                "</tr>"
            )
        tot_sum_pnl = tot_real + tot_unreal
        tot_ret_pct = round((tot_sum_pnl / tot_alloc) * 100.0, 2) if tot_alloc > 0 else 0.0
        reserve_slot_krw = max(0, base_capital - tot_alloc) if base_capital >= tot_alloc else DEFAULT_RESERVE_SLOT_CAPITAL_KRW

        unauth_sep_row = ""
        if has_unauthorized:
            unauth_sep_row = (
                "<div class='unauth-separate-box'>"
                f"<span class='pill-strat {UNAUTHORIZED_STRATEGY_BADGE_CLS}'>{esc(UNAUTHORIZED_STRATEGY_LABEL)}</span> "
                f"<span class='bold'>{n_active_strats}개 전략 합계·수익률 집계 제외 항목</span> · "
                f"미인가 체결 {unauth_trade_cnt}건 / 미인가 보유 {unauth_holding_cnt}종목 · "
                f"실현손익 <span class='bold {_pnl_cls(unauth_real_pnl)}'>{_fmt_signed_krw(unauth_real_pnl)}</span> · "
                f"평가손익 <span class='bold {_pnl_cls(unauth_unreal_pnl)}'>{_fmt_signed_krw(unauth_unreal_pnl)}</span> · "
                f"합계 <span class='bold {_pnl_cls(unauth_total_pnl)}'>{_fmt_signed_krw(unauth_total_pnl)}</span>"
                "</div>"
            )

        strat_table_html = (
            "<div class='table-wrap'><table>"
            "<thead><tr>"
            "<th>전략명</th><th>상태</th><th>배정 자본금</th><th>보유 포지션 (TP1/TP2/본절/손절)</th>"
            "<th>당일 체결 (매수/매도)</th><th>당일 실현손익</th><th>보유 평가손익</th>"
            "<th>전략 합산손익 (수익률)</th><th>승률 / PF / MDD</th><th>원장 갱신 / 리포트</th>"
            "</tr></thead>"
            f"<tbody>{''.join(s_rows_html)}</tbody>"
            "<tfoot>"
            "<tr class='sum-row'>"
            f"<td colspan='2' class='bold'>{n_active_strats}개 전략 합계<div class='sub'>비인가 수동매매 제외</div></td>"
            f"<td class='num bold'>{tot_alloc:,}원</td>"
            f"<td class='ctr bold'>{tot_open}종목</td>"
            f"<td class='ctr bold'>매수 {tot_buys} / 매도 {tot_sells} (차단 {tot_blk})</td>"
            f"<td class='num bold {_pnl_cls(tot_real)}'>{_fmt_signed_krw(tot_real)}</td>"
            f"<td class='num bold {_pnl_cls(tot_unreal)}'>{_fmt_signed_krw(tot_unreal)}</td>"
            f"<td class='num bold {_pnl_cls(tot_sum_pnl)}'>{_fmt_signed_krw(tot_sum_pnl)}"
            f"<div class='sub {_pnl_cls(tot_ret_pct)}'>{_fmt_signed_pct(tot_ret_pct)}</div></td>"
            "<td class='ctr muted'>-</td>"
            "<td></td>"
            "</tr>"
            "<tr class='reserve-row'>"
            "<td colspan='2' class='muted bold'>신규 전략 예비 슬롯</td>"
            f"<td class='num muted bold'>{reserve_slot_krw:,}원</td>"
            f"<td colspan='7' class='muted'>총 원금 {base_capital:,}원 = 운영 {n_active_strats}개 전략 합계 {tot_alloc:,}원 + 신규 전략 예비 슬롯 {reserve_slot_krw:,}원</td>"
            "</tr>"
            "</tfoot>"
            "</table></div>"
            f"{unauth_sep_row}"
        )
        strategy_section_html = f"""
  <section class="panel" id="section-strategies">
    <div class="sec-head">
      <h2>3. 전략별 일일 매매·손익 통합 현황 ({esc(strat_names_joined)})</h2>
      <span class="sec-sub">전략당 10,000,000원 (운영 {n_active_strats}개 {tot_alloc:,}원 + 예비 슬롯 {reserve_slot_krw:,}원) · 비인가 수동매매 집계 제외</span>
    </div>
    {strat_table_html}
  </section>"""
    else:
        strategy_section_html = ""

    # 4) 최근 30영업일 일별 결산 요약 테이블 (그래프 제거 + 실제 매매 발생일만 표시, 무매매 일자 생략)
    traded_dates: set[str] = set()
    for src_rows in (
        all_executions_history,
        today_executions,
        recent_trades,
        strat_ov.get("all_strategy_trades") or (),
    ):
        for item in src_rows:
            if item.get("is_blocked") or item.get("is_cancelled"):
                continue
            status_up = str(item.get("status") or "").strip().upper()
            if status_up in _NON_EXEC_STATUSES:
                continue
            side = str(item.get("side") or "").strip().upper()
            qty = int(round(float(item.get("cntr_qty", item.get("qty", 0)) or 0)))
            is_filled = bool(item.get("is_filled", qty > 0))
            dt_s = str(item.get("date") or "").strip()[:10]
            if dt_s and side in ("BUY", "SELL") and is_filled and qty > 0:
                traded_dates.add(dt_s)

    recent_30_equity = [
        r
        for r in reversed(equity_history[-30:])
        if str(r.get("date") or "").strip()[:10] in traded_dates
    ]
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
            "<div class='table-wrap'><table id='daily-equity-table'>"
            "<thead><tr>"
            "<th>일자</th><th>총 평가자산</th><th>가용 예수금</th><th>총 매입금액</th>"
            "<th>총 평가손익</th><th>전일 대비 (원/%)</th><th>누적 수익률</th><th>보유</th>"
            "</tr></thead>"
            f"<tbody>{''.join(eq_rows_html)}</tbody>"
            "</table></div>"
        )
    else:
        equity_table_body = "<div class='empty-box'>최근 30영업일 내 매매 발생 일자가 없습니다.</div>"

    # 5) 누적 체결 원장 (보유 중 종목 제외, 전량 청산 완결 거래만 핵심 5개 컬럼으로 표시)
    cum_completed_rows = build_completed_cumulative_ledger(
        account_holdings=holdings,
        all_executions_history=all_executions_history,
        today_executions=today_executions,
        strategy_overview=strat_ov,
        max_rows=50,
    )
    if cum_completed_rows:
        led_rows_html = []
        for ex in cum_completed_rows:
            name_esc = esc(str(ex.get("name") or ""))
            ticker_esc = esc(str(ex.get("ticker") or ""))
            b_qty = int(ex.get("buy_qty") or 0)
            b_px = float(ex.get("buy_avg_price") or 0.0)
            b_cnt = int(ex.get("buy_count") or 0)
            if b_qty > 0 and b_px > 0:
                b_sub = f"<div class='sub'>{b_cnt}회 분할 평균</div>" if b_cnt > 1 else ""
                buy_cell = f"<span class='bold'>{_fmt_price(b_px)}</span> / {b_qty:,}주{b_sub}"
            else:
                buy_cell = "<span class='muted'>-</span>"

            s_qty = int(ex.get("sell_qty") or 0)
            s_px = float(ex.get("sell_avg_price") or 0.0)
            s_cnt = int(ex.get("sell_count") or 0)
            if s_qty > 0:
                s_sub = f"<div class='sub'>{s_cnt}회 분할 평균</div>" if s_cnt > 1 else ""
                sell_cell = f"<span class='bold'>{_fmt_price(s_px)}</span> / {s_qty:,}주{s_sub}"
            else:
                sell_cell = "<span class='muted'>-</span>"

            # 이익가: 전략 원장 목표 익절가 우선, 미기록 시 실현 이익금액(>0) 또는 '-'
            tp_px = ex.get("target_price")
            r_pnl = ex.get("realized_pnl_krw")
            if tp_px is not None and float(tp_px) > 0:
                profit_cell = f"<span class='bold up'>{_fmt_price(float(tp_px))}</span><div class='sub'>목표 익절가</div>"
            elif r_pnl is not None and int(r_pnl) > 0:
                profit_cell = f"<span class='bold up'>{_fmt_signed_krw(int(r_pnl))}</span><div class='sub'>실현 이익</div>"
            else:
                profit_cell = "<span class='muted'>-</span>"

            # 손절가: 전략 원장 손절 기준가 우선, 미기록 시 '-'
            sl_px = ex.get("stop_price")
            if sl_px is not None and float(sl_px) > 0:
                stop_cell = f"<span class='bold down'>{_fmt_price(float(sl_px))}</span><div class='sub'>손절 기준가</div>"
            else:
                stop_cell = "<span class='muted'>-</span>"

            led_rows_html.append(
                "<tr>"
                f"<td class='bold'>{name_esc}<div class='sub'>{ticker_esc}</div></td>"
                f"<td class='num'>{buy_cell}</td>"
                f"<td class='num'>{sell_cell}</td>"
                f"<td class='num'>{profit_cell}</td>"
                f"<td class='num'>{stop_cell}</td>"
                "</tr>"
            )
        ledger_body = (
            "<div class='table-wrap'><table id='cumulative-ledger-table'>"
            "<thead><tr>"
            "<th>종목명 (코드)</th><th>매수 가격 / 수량</th><th>매도 가격 / 수량</th>"
            "<th>이익가</th><th>손절가</th>"
            "</tr></thead>"
            f"<tbody>{''.join(led_rows_html)}</tbody>"
            "</table></div>"
        )
    else:
        ledger_body = (
            "<div class='empty-box'>완결된 누적 체결 내역이 없습니다.</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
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
  .wrap {{ max-width: 1380px; width: 100%; margin: 0 auto; background: #FFFFFF; }}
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
  .status-badges {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-top: 8px;
  }}
  .status-badge {{
    display: inline-flex;
    align-items: center;
    font-size: 0.78rem;
    font-weight: 700;
    padding: 4px 10px;
    border-radius: 999px;
    line-height: 1.3;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }}
  .status-badge-time {{
    background: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #93C5FD;
  }}
  .status-badge-ledger {{
    background: #ECFDF5;
    color: #047857;
    border: 1px solid #6EE7B7;
  }}
  .meta {{ font-size: 0.83rem; color: var(--muted); margin-top: 6px; word-break: keep-all; }}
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
    min-width: 0;
    max-width: 100%;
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

  .table-wrap {{
    display: block;
    width: 100%;
    max-width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    background: #FFFFFF;
  }}
  .scroll-hint {{
    font-size: 0.72rem;
    color: var(--muted);
    text-align: right;
    margin-bottom: 5px;
    font-weight: 600;
  }}
  .mobile-cards-details {{
    margin-top: 10px;
  }}
  .mobile-cards-summary {{
    cursor: pointer;
    font-size: 0.78rem;
    font-weight: 700;
    color: var(--accent);
    background: var(--soft);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 7px 10px;
    list-style: none;
  }}
  .mobile-cards-details[open] .mobile-cards-summary {{
    margin-bottom: 8px;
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
  .pill-done {{
    display: inline-block;
    background: #ECFDF5;
    color: #047857;
    border: 1px solid #A7F3D0;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 700;
    white-space: nowrap;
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
  .pill-strat-hidden {{
    background: #ECFDF5;
    color: #047857;
    border: 1px solid #A7F3D0;
  }}
  .pill-strat-7signal {{
    background: #ECFEFF;
    color: #0E7490;
    border: 1px solid #A5F3FC;
  }}
  .pill-strat-largecap7 {{
    background: #EEF2FF;
    color: #3730A3;
    border: 1px solid #C7D2FE;
  }}
  .pill-strat-boxc3p3 {{
    background: #F0FDF4;
    color: #166534;
    border: 1px solid #BBF7D0;
  }}
  .pill-strat-geobukscalp {{
    background: #FFF7ED;
    color: #C2410C;
    border: 1px solid #FED7AA;
  }}
  .pill-strat-dyn-0 {{
    background: #FDF2F8;
    color: #9D174D;
    border: 1px solid #FBCFE8;
  }}
  .pill-strat-dyn-1 {{
    background: #F0F9FF;
    color: #0369A1;
    border: 1px solid #BAE6FD;
  }}
  .pill-strat-dyn-2 {{
    background: #FAF5FF;
    color: #7E22CE;
    border: 1px solid #E9D5FF;
  }}
  .pill-strat-dyn-3 {{
    background: #F7FEE7;
    color: #3F6212;
    border: 1px solid #D9F99D;
  }}
  .pill-strat-dyn-4 {{
    background: #FEFCE8;
    color: #A16207;
    border: 1px solid #FEF08A;
  }}
  .pill-strat-dyn-5 {{
    background: #F0FDFA;
    color: #0F766E;
    border: 1px solid #99F6E4;
  }}
  .pill-strat-unauthorized {{
    background: #FEF2F2;
    color: #B91C1C;
    border: 1px solid #FCA5A5;
    font-weight: 800;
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
  .pill-cond {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 6px;
    font-size: 0.74rem;
    font-weight: 600;
    background: #F8FAFC;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    white-space: nowrap;
  }}
  .alert-banner-danger {{
    background: #FEF2F2;
    border: 1.5px solid #FCA5A5;
    border-left: 5px solid #DC2626;
    border-radius: 9px;
    padding: 12px 15px;
    margin-bottom: 16px;
    color: #991B1B;
  }}
  .alert-banner-title {{
    font-size: 0.94rem;
    font-weight: 800;
    margin-bottom: 4px;
    color: #B91C1C;
  }}
  .alert-banner-body {{
    font-size: 0.82rem;
    line-height: 1.5;
    word-break: keep-all;
  }}
  .ts-chip-danger {{
    background: #FEF2F2;
    border-color: #FCA5A5;
    color: #991B1B;
  }}
  .ts-chip-danger .ts-lbl, .ts-chip-danger .ts-val {{ color: #B91C1C; }}
  tr.row-unauthorized td {{ background: #FFF5F5; }}
  tr.reserve-row td {{ background: #F8FAFC; font-size: 0.80rem; }}
  .m-card-danger {{ border-color: #FCA5A5; background: #FFFBFB; }}
  .unauth-separate-box {{
    margin-top: 10px;
    padding: 9px 12px;
    border-radius: 8px;
    background: #FEF2F2;
    border: 1px solid #FCA5A5;
    font-size: 0.81rem;
    color: #991B1B;
    line-height: 1.5;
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
    .status-badges {{ gap: 5px; }}
    .status-badge {{ font-size: 0.74rem; padding: 4px 9px; white-space: normal; }}
    .mode-pill {{ white-space: normal; font-size: 0.72rem; }}
    .refresh-bar {{ padding: 9px 11px; }}
    .refresh-btn {{ width: 100%; text-align: center; padding: 8px 12px; }}
    .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
    .kpi {{ padding: 10px 10px; }}
    .kpi-val {{ font-size: 1.02rem; }}
    .panel {{ padding: 12px 11px; }}
    .table-wrap {{
      display: block;
      width: 100%;
      max-width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }}
    .mobile-only {{ display: block; }}
    .mobile-cards-details[open] .mobile-cards.mobile-only {{ display: flex; }}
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
      <div class="status-badges" id="dashboard-freshness-badges">
        <span class="status-badge status-badge-time" id="badge-generated-at">최종 생성 시각: {esc(generated_at_min_kst)}</span>
        <span class="status-badge status-badge-ledger" id="badge-latest-ledger-date">최신 원장 기준일: {esc(latest_ledger_date)}</span>
      </div>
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
        모바일(GitHub Pages)은 원장 푸시 시 즉시 자동 재빌드 및 평일 15:35 / 15:45 KST 자동 갱신(또는 GitHub Actions <strong>Run workflow</strong> 실행) 후 아래 버튼을 눌러 주세요.
      </div>
    </div>
    <button type="button" class="refresh-btn" onclick="(function(){{if(window.location.protocol.indexOf('http')===0){{try{{var u=new URL(window.location.href);u.searchParams.set('_ts',String(Date.now()));window.location.replace(u.toString());return;}}catch(e){{}}}}window.location.reload();}})()">화면 새로고침</button>
  </div>
{unauth_banner_html}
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
      <div class="kpi-lbl">최근 {recent_trading_days}거래일 매매완료</div>
      <div class="kpi-val">{completed_total_cnt}종목</div>
      <div class="kpi-sub">체결 {recent_total_cnt}건 (매수 {recent_buy_cnt} / 매도 {recent_sell_cnt}) · 오늘 {len(today_executions)}건</div>
    </div>
  </div>

  <section class="panel" id="section-holdings">
    <div class="sec-head">
      <h2>1. 현재 보유 종목 전체 ({holdings_count}종목)</h2>
      <span class="sec-sub">잔여 수량 1주 이상 보유 종목 · 수익률 높은 순 정렬 · 수익 빨강 / 손실 파랑</span>
    </div>
    {holdings_section_body}
  </section>

  <section class="panel" id="section-recent-10d">
    <div class="sec-head">
      <h2>2. 최근 10일간 매매완료 종목 ({completed_total_cnt}종목)</h2>
      <span class="sec-sub">{esc(recent_window_start)} ~ {esc(recent_window_end)}{esc(api_cov_note)} · 전량 청산(보유 0주) 종목만 표시</span>
    </div>
    {recent_10d_body}
  </section>
{strategy_section_html}
  <section class="panel" id="section-daily-equity">
    <div class="sec-head">
      <h2>4. 최근 30영업일 일자별 결산 요약 (매매 발생일 {len(recent_30_equity)}일)</h2>
      <span class="sec-sub">누적 원장: data/daily_equity_history.csv · 매매(체결) 0건 일자 생략</span>
    </div>
    {equity_table_body}
  </section>

  <section class="panel" id="section-cumulative-ledger">
    <div class="sec-head">
      <h2>5. 누적 체결 원장 (완결 거래 {len(cum_completed_rows)}건)</h2>
      <span class="sec-sub">보유 중 종목 제외 · 전량 청산 완결 거래만 종목·사이클별 1줄 표시</span>
    </div>
    {ledger_body}
  </section>

  <footer>
    KRX Quant · 키움 모의투자 통합 계좌 대시보드 (100% Read-Only · 주문 API 미포함 · 실전 서버 원천 차단)
  </footer>
</div>
<script>
(function() {{
  var currentGeneratedAt = {json.dumps(generated_at_kst, ensure_ascii=False)};
  var curStrat = 'ALL';
  var isRefreshing = false;

  function escHtml(v) {{
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }}

  function fmtInt(v) {{
    var n = Math.round(Number(v || 0));
    return n.toLocaleString('ko-KR');
  }}

  function fmtSignedKrw(v) {{
    var n = Math.round(Number(v || 0));
    if (n > 0) return '+' + n.toLocaleString('ko-KR') + '원';
    if (n < 0) return n.toLocaleString('ko-KR') + '원';
    return '0원';
  }}

  function fmtSignedPct(v) {{
    var f = Number(v || 0);
    if (f > 1e-12) return '+' + f.toFixed(2) + '%';
    if (f < -1e-12) return f.toFixed(2) + '%';
    return '0.00%';
  }}

  function fmtPrice(v) {{
    var f = Number(v || 0);
    if (Math.abs(f - Math.round(f)) < 1e-6) return Math.round(f).toLocaleString('ko-KR') + '원';
    return f.toLocaleString('ko-KR', {{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}) + '원';
  }}

  function pnlCls(v) {{
    var f = Number(v || 0);
    if (f > 1e-12) return 'up';
    if (f < -1e-12) return 'down';
    return '';
  }}

  function bindTradeFilters() {{
    var filterBar = document.getElementById('trades-10d-filters');
    if (!filterBar) return;
    var stratBtns = filterBar.querySelectorAll('[data-filter-strategy]');
    var rows = document.querySelectorAll('#trades-10d-table tbody .trade-item');
    var cards = document.querySelectorAll('#trades-10d-cards .trade-item');
    var countEl = document.getElementById('trade-filter-count');
    var emptyEl = document.getElementById('trades-10d-empty-filter');
    var totalCount = rows.length;

    function applyFilters() {{
      var shown = 0;
      for (var i = 0; i < rows.length; i++) {{
        var r = rows[i];
        var ok = (curStrat === 'ALL' || r.getAttribute('data-strategy') === curStrat);
        r.style.display = ok ? '' : 'none';
        if (ok) shown++;
      }}
      for (var j = 0; j < cards.length; j++) {{
        var c = cards[j];
        var okc = (curStrat === 'ALL' || c.getAttribute('data-strategy') === curStrat);
        c.style.display = okc ? '' : 'none';
      }}
      if (countEl) {{
        countEl.textContent = '표시 중: ' + shown + '종목 / 전체 ' + totalCount + '종목';
      }}
      if (emptyEl && totalCount > 0) {{
        emptyEl.style.display = shown === 0 ? '' : 'none';
      }}
    }}

    for (var a = 0; a < stratBtns.length; a++) {{
      stratBtns[a].onclick = function() {{
        curStrat = this.getAttribute('data-filter-strategy') || 'ALL';
        for (var k = 0; k < stratBtns.length; k++) stratBtns[k].classList.remove('active');
        this.classList.add('active');
        applyFilters();
      }};
    }}
    applyFilters();
  }}

  function renderDynamicFromData(data) {{
    if (!data || typeof data !== 'object') return;
    if (data.generated_at_min_kst) {{
      var bGen = document.getElementById('badge-generated-at');
      if (bGen) bGen.textContent = '최종 생성 시각: ' + data.generated_at_min_kst;
    }}
    if (data.latest_ledger_date) {{
      var bLed = document.getElementById('badge-latest-ledger-date');
      if (bLed) bLed.textContent = '최신 원장 기준일: ' + data.latest_ledger_date;
    }}
    if (data.generated_at_kst) {{
      var rt = document.querySelector('.refresh-time');
      if (rt) rt.textContent = '최근 갱신 시각: ' + data.generated_at_kst;
      currentGeneratedAt = data.generated_at_kst;
    }}

    // 1) Dynamic holdings table + mobile cards
    var secHold = document.getElementById('section-holdings');
    if (secHold && Array.isArray(data.holdings)) {{
      var hHead = secHold.querySelector('h2');
      if (hHead) hHead.textContent = '1. 현재 보유 종목 전체 (' + data.holdings.length + '종목)';
      var hTbody = document.querySelector('#holdings-table tbody');
      if (hTbody && data.holdings.length > 0) {{
        var hRows = '';
        for (var i = 0; i < data.holdings.length; i++) {{
          var h = data.holdings[i];
          var pills = (h.strategies || []).map(function(sp) {{
            return "<span class='pill-strat " + escHtml(sp.badge_cls || 'pill-strat-other') + "'>" + escHtml(sp.label || sp.key || '') + '</span>';
          }}).join(' ');
          if (!pills) {{
            pills = "<span class='pill-strat pill-strat-unauthorized'>[경고] 비인가 수동매매 감지</span>";
          }}
          var crits = (h.buy_criteria || []).map(function(c) {{
            return "<span class='pill-cond'>" + escHtml(c) + '</span>';
          }}).join(' ') || "<span class='muted'>미확인 (비인가 수동매매)</span>";
          var exitSub = (h.exit_status && h.exit_status.length)
            ? "<div class='sub'>" + escHtml(h.exit_status.join(' | ')) + '</div>'
            : '';
          hRows += "<tr" + (h.is_unauthorized ? " class='row-unauthorized'" : '') + '>'
            + "<td class='ctr muted'>" + (i + 1) + '</td>'
            + "<td class='ctr'>" + pills + '</td>'
            + "<td class='ctr'>" + crits + exitSub + '</td>'
            + "<td class='bold'>" + escHtml(h.name) + "<div class='sub'>" + escHtml(h.ticker) + '</div></td>'
            + "<td class='num'>" + fmtInt(h.qty) + "주<div class='sub'>가능 " + fmtInt(h.tradable_qty) + '주</div></td>'
            + "<td class='num'>" + fmtPrice(h.avg_price) + '</td>'
            + "<td class='num bold'>" + fmtPrice(h.current_price) + '</td>'
            + "<td class='num'>" + fmtInt(h.eval_amount_krw) + '원</td>'
            + "<td class='num bold " + pnlCls(h.unrealized_pnl_krw) + "'>" + fmtSignedKrw(h.unrealized_pnl_krw) + '</td>'
            + "<td class='num bold " + pnlCls(h.unrealized_pnl_pct) + "'>" + fmtSignedPct(h.unrealized_pnl_pct) + '</td>'
            + "<td class='num'>" + Number(h.weight_pct || 0).toFixed(2) + '%</td>'
            + '</tr>';
        }}
        hTbody.innerHTML = hRows;
      }}
    }}

    // 2) Dynamic filter buttons from strategy_filter_specs
    var filterBar = document.getElementById('trades-10d-filters');
    if (filterBar && Array.isArray(data.strategy_filter_specs)) {{
      var fg = filterBar.querySelector('.filter-group');
      var cntMap = (data.completed_10d && data.completed_10d.strategy_counts) || {{}};
      var totComp = (data.completed_10d && data.completed_10d.total_count) || 0;
      if (fg) {{
        var btnsHtml = "<button type='button' class='filter-btn" + (curStrat === 'ALL' ? ' active' : '') + "' data-filter-strategy='ALL'>전체 <span class='f-cnt'>" + fmtInt(totComp) + '</span></button>';
        for (var f = 0; f < data.strategy_filter_specs.length; f++) {{
          var fs = data.strategy_filter_specs[f];
          var sk = fs.key || fs[0];
          var sl = fs.label || fs[1];
          var sc = Number(cntMap[sk] || 0);
          btnsHtml += "<button type='button' class='filter-btn" + (curStrat === sk ? ' active' : '') + "' data-filter-strategy='" + escHtml(sk) + "'>" + escHtml(sl) + " <span class='f-cnt'>" + fmtInt(sc) + '</span></button>';
        }}
        fg.innerHTML = btnsHtml;
        bindTradeFilters();
      }}
    }}

    // 3) Dynamic strategy summary table (new strategy folders appear immediately without hardcoding)
    var secStrat = document.getElementById('section-strategies');
    if (secStrat && Array.isArray(data.strategies) && data.strategies.length > 0) {{
      var labels = data.strategies.map(function(s) {{ return s.label || s.key; }});
      var sHead = secStrat.querySelector('h2');
      if (sHead) sHead.textContent = '3. 전략별 일일 매매·손익 통합 현황 (' + labels.join(' · ') + ')';
      var sTbody = secStrat.querySelector('tbody');
      if (sTbody) {{
        var sRows = '';
        for (var k = 0; k < data.strategies.length; k++) {{
          var st = data.strategies[k];
          var conn = st.connected ? "<span class='pill-ok'>연결됨</span>" : "<span class='pill-wait'>로컬미연결</span>";
          var openSub = (st.open_status_summaries && st.open_status_summaries.length ? st.open_status_summaries : (st.open_names || [])).join(', ') || '-';
          var wr = st.win_rate_pct != null ? Number(st.win_rate_pct).toFixed(1) + '%' : '-';
          var pf = st.profit_factor != null ? Number(st.profit_factor).toFixed(2) : '-';
          var mdd = st.mdd_pct != null ? Number(st.mdd_pct).toFixed(2) + '%' : '-';
          var repSub = st.daily_report_name ? "<div class='sub'>리포트: " + escHtml(st.daily_report_name) + '</div>' : '';
          sRows += '<tr>'
            + "<td><span class='pill-strat " + escHtml(st.badge_cls || 'pill-strat-other') + "'>" + escHtml(st.label) + "</span><div class='sub'>" + escHtml(st.key) + '</div></td>'
            + "<td class='ctr'>" + conn + '</td>'
            + "<td class='num'>" + fmtInt(st.allocated_capital_krw) + '원</td>'
            + "<td class='ctr bold'>" + fmtInt(st.open_positions_count) + "종목<div class='sub'>" + escHtml(openSub) + '</div></td>'
            + "<td class='ctr'>매수 " + fmtInt(st.today_buys) + ' / 매도 ' + fmtInt(st.today_sells) + "<div class='sub'>차단 " + fmtInt(st.today_blocked) + '건</div></td>'
            + "<td class='num bold " + pnlCls(st.today_realized_pnl_krw) + "'>" + fmtSignedKrw(st.today_realized_pnl_krw) + '</td>'
            + "<td class='num bold " + pnlCls(st.unrealized_pnl_krw) + "'>" + fmtSignedKrw(st.unrealized_pnl_krw) + '</td>'
            + "<td class='num bold " + pnlCls(st.total_pnl_krw) + "'>" + fmtSignedKrw(st.total_pnl_krw) + "<div class='sub " + pnlCls(st.return_pct) + "'>" + fmtSignedPct(st.return_pct) + '</div></td>'
            + "<td class='ctr'><div class='bold'>승률 " + wr + ' · PF ' + pf + "</div><div class='sub'>MDD " + mdd + '</div></td>'
            + "<td class='ctr muted'>" + escHtml(st.updated_at || '-') + repSub + '</td>'
            + '</tr>';
        }}
        sTbody.innerHTML = sRows;
      }}
    }}
  }}

  function refreshDashboardData(trigger) {{
    if (isRefreshing) return;
    if (window.location.protocol !== 'http:' && window.location.protocol !== 'https:') return;
    isRefreshing = true;
    var dataUrl = `./dashboard_data.json?t=${{Date.now()}}`;
    fetch(dataUrl, {{ cache: 'no-store', headers: {{ 'Cache-Control': 'no-cache' }} }})
      .then(function(resp) {{
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
      }})
      .then(function(data) {{
        if (data && data.generated_at_kst && data.generated_at_kst !== currentGeneratedAt) {{
          renderDynamicFromData(data);
        }} else if (trigger === 'manual' && data) {{
          renderDynamicFromData(data);
        }}
      }})
      .catch(function() {{
        if (trigger === 'visibilitychange') {{
          var htmlUrl = `${{window.location.pathname}}?t=${{Date.now()}}`;
          fetch(htmlUrl, {{ cache: 'no-store' }}).catch(function() {{}});
        }}
      }})
      .finally(function() {{
        isRefreshing = false;
      }});
  }}

  bindTradeFilters();

  // 모바일 홈 화면(웹앱/브라우저) 복귀 시 캐시 무효화 자동 재조회
  document.addEventListener('visibilitychange', function() {{
    if (document.visibilityState === 'visible') {{
      refreshDashboardData('visibilitychange');
    }}
  }});
  window.addEventListener('pageshow', function(ev) {{
    if (ev && ev.persisted) {{
      refreshDashboardData('pageshow');
    }}
  }});
  window.addEventListener('DOMContentLoaded', function() {{
    refreshDashboardData('init');
  }});
}})();
</script>
</body>
</html>
"""


def build_dashboard_json_payload(
    *,
    account_summary: dict[str, Any],
    today_executions: Sequence[dict[str, Any]],
    equity_history: Sequence[dict[str, Any]],
    all_executions_history: Sequence[dict[str, Any]],
    as_of_date: str,
    generated_at_kst: str,
    initial_capital_krw: int = DEFAULT_INITIAL_CAPITAL_KRW,
    strategy_overview: dict[str, Any] | None = None,
    recent_10d_summary: dict[str, Any] | None = None,
    unified_summary: dict[str, Any] | None = None,
    completed_10d_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build dynamic frontend JSON snapshot (`dashboard_data.json`) for mobile live refresh."""
    strat_ov = strategy_overview or {}
    dyn_spec_by_key, _, dyn_filter_specs, _ = _extract_registry_context(strat_ov)
    dyn_cond_by_label: dict[str, str] = dict(DEFAULT_CONDITION_BY_STRATEGY_LABEL)
    dyn_cond_by_label.update(strat_ov.get("default_condition_by_label") or {})

    ticker_strat_map: dict[str, list[tuple[str, str]]] = dict(strat_ov.get("ticker_to_strategies") or {})
    ticker_buy_criteria_map: dict[str, list[str]] = dict(strat_ov.get("ticker_to_buy_criteria") or {})
    ticker_exit_status_map: dict[str, list[str]] = dict(strat_ov.get("ticker_to_exit_status") or {})

    raw_strat_list = list(strat_ov.get("strategies") or [])
    active_strats = [
        st for st in raw_strat_list
        if bool(st.get("is_active", int(st.get("allocated_capital_krw", 0)) > 0))
        and int(st.get("allocated_capital_krw", 0)) > 0
    ]
    active_keys = (
        {str(st["key"]) for st in active_strats}
        if raw_strat_list
        else {str(s["key"]) for s in dyn_spec_by_key.values() if int(s.get("default_capital_krw", 0)) > 0}
    )

    holdings_out: list[dict[str, Any]] = []
    for h in (account_summary.get("holdings") or []):
        if int(round(float(h.get("qty") or 0))) <= 0:
            continue
        tk_norm = _normalize_ticker(h.get("ticker"))
        s_items = ticker_strat_map.get(tk_norm) or []
        crits = list(ticker_buy_criteria_map.get(tk_norm) or [])
        if not crits:
            for lbl, _ in s_items:
                d_cond = dyn_cond_by_label.get(lbl)
                if d_cond and d_cond not in crits:
                    crits.append(d_cond)
        holdings_out.append(
            {
                "ticker": str(h.get("ticker") or tk_norm),
                "name": str(h.get("name") or tk_norm),
                "qty": int(h.get("qty") or 0),
                "tradable_qty": int(h.get("tradable_qty") or 0),
                "avg_price": float(h.get("avg_price") or 0.0),
                "current_price": float(h.get("current_price") or 0.0),
                "eval_amount_krw": int(h.get("eval_amount_krw") or 0),
                "unrealized_pnl_krw": int(h.get("unrealized_pnl_krw") or 0),
                "unrealized_pnl_pct": float(h.get("unrealized_pnl_pct") or 0.0),
                "weight_pct": float(h.get("weight_pct") or 0.0),
                "is_unauthorized": not bool(s_items),
                "strategies": [{"label": lbl, "badge_cls": bcls} for lbl, bcls in s_items],
                "buy_criteria": crits,
                "exit_status": list(ticker_exit_status_map.get(tk_norm) or []),
            }
        )

    filter_specs_out = [
        {"key": skey, "label": slbl, "badge_cls": bcls}
        for skey, slbl, bcls in dyn_filter_specs
        if skey == UNAUTHORIZED_STRATEGY_KEY or skey in active_keys
    ]
    recent_trades = list((recent_10d_summary or {}).get("trades") or [])
    latest_ledger_date = _resolve_latest_ledger_date(
        as_of_date=as_of_date,
        strategy_overview=strat_ov,
        today_executions=today_executions,
        recent_trades=recent_trades,
        all_executions_history=all_executions_history,
        equity_history=equity_history,
    )
    comp = completed_10d_summary or {}
    return {
        "schema_version": "2.0",
        "as_of_date": as_of_date,
        "generated_at_kst": generated_at_kst,
        "generated_at_min_kst": _format_kst_minute(generated_at_kst),
        "latest_ledger_date": latest_ledger_date,
        "initial_capital_krw": int(initial_capital_krw),
        "account_summary": {
            "account_no_masked": str(account_summary.get("account_no_masked") or "모의계좌"),
            "total_equity_krw": int(account_summary.get("total_equity_krw") or 0),
            "cash_krw": int(account_summary.get("cash_krw") or 0),
            "deposit_krw": int(account_summary.get("deposit_krw") or 0),
            "d2_deposit_krw": int(account_summary.get("d2_deposit_krw") or 0),
            "total_purchase_krw": int(account_summary.get("total_purchase_krw") or 0),
            "total_eval_krw": int(account_summary.get("total_eval_krw") or 0),
            "total_unrealized_pnl_krw": int(account_summary.get("total_unrealized_pnl_krw") or 0),
            "total_unrealized_pnl_pct": float(account_summary.get("total_unrealized_pnl_pct") or 0.0),
            "holdings_count": len(holdings_out),
        },
        "holdings": holdings_out,
        "strategies": active_strats,
        "strategy_filter_specs": filter_specs_out,
        "completed_10d": {
            "total_count": int(comp.get("total_count") or 0),
            "realized_pnl_krw": int(comp.get("realized_pnl_krw") or 0),
            "strategy_counts": dict(comp.get("strategy_counts") or {}),
            "rows": list(comp.get("rows") or []),
        },
        "unauthorized": {
            "trade_count": int((recent_10d_summary or {}).get("unauthorized_trade_count") or 0),
            "holding_count": int((unified_summary or {}).get("unauthorized_holdings_count") or 0),
        },
    }


def write_dashboard_reports(
    html_content: str,
    *,
    report_path: Path | str = DEFAULT_REPORT_HTML,
    docs_path: Path | str = DEFAULT_DOCS_HTML,
    dashboard_data: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """reports/latest_account_dashboard.html 생성 및 docs/index.html 동일 복사 (+ 동적 dashboard_data.json)."""
    rep = Path(report_path)
    doc = Path(docs_path)
    rep.parent.mkdir(parents=True, exist_ok=True)
    doc.parent.mkdir(parents=True, exist_ok=True)

    rep.write_text(html_content, encoding="utf-8")
    doc.write_text(html_content, encoding="utf-8")
    if dashboard_data is not None:
        json_text = json.dumps(dashboard_data, ensure_ascii=False, indent=2)
        (rep.parent / "dashboard_data.json").write_text(json_text, encoding="utf-8")
        (doc.parent / "dashboard_data.json").write_text(json_text, encoding="utf-8")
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
    synced_ledgers_dir: Path | str | None = None,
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

    # 1-B) 3개 전략(3분봉 단타 · 주봉 마스터 · 거북선 라인) 원장 읽기 전용 집계
    strategy_overview = collect_strategy_ledgers(
        as_of_date=as_of_date,
        account_holdings=account_summary.get("holdings") or (),
        strategy_dirs=strategy_dirs,
        synced_ledgers_dir=synced_ledgers_dir,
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

    # 2-B) 최근 10거래일 통합 매매 기록 집계 (2단계 매칭 + 비인가 수동매매 감지)
    recent_10d_summary = build_recent_10d_trades(
        as_of_date=as_of_date,
        api_executions=api_recent_executions,
        cached_executions=all_executions,
        strategy_overview=strategy_overview,
        trading_days=recent_trading_days,
        api_query_meta=api.last_recent_query_meta,
    )

    # 2-C) 비인가 보유 감지용 요약 및 최근 10일간 매매완료 종목 집계
    unified_summary = build_unified_trade_summary(
        account_holdings=account_summary.get("holdings") or (),
        recent_trades=recent_10d_summary["trades"],
        all_executions_history=all_executions,
        strategy_overview=strategy_overview,
    )
    completed_10d_summary = build_completed_10d_trades(
        account_holdings=account_summary.get("holdings") or (),
        recent_trades=recent_10d_summary["trades"],
        all_executions_history=all_executions,
        strategy_overview=strategy_overview,
        window_start=str(recent_10d_summary.get("window_start") or ""),
        window_end=str(recent_10d_summary.get("window_end") or ""),
    )

    # 3) 순백색(#FFFFFF) PC+모바일 HTML 대시보드 생성 (그래프 제거, reports + docs 동일 복사 + 동적 JSON)
    html_doc = render_dashboard_html(
        account_summary=account_summary,
        today_executions=today_executions,
        equity_history=equity_history,
        all_executions_history=all_executions,
        chart_data_uri="",
        as_of_date=as_of_date,
        generated_at_kst=generated_at_kst,
        initial_capital_krw=cap_krw,
        strategy_overview=strategy_overview,
        recent_10d_summary=recent_10d_summary,
        unified_summary=unified_summary,
        completed_10d_summary=completed_10d_summary,
    )
    dashboard_json = build_dashboard_json_payload(
        account_summary=account_summary,
        today_executions=today_executions,
        equity_history=equity_history,
        all_executions_history=all_executions,
        as_of_date=as_of_date,
        generated_at_kst=generated_at_kst,
        initial_capital_krw=cap_krw,
        strategy_overview=strategy_overview,
        recent_10d_summary=recent_10d_summary,
        unified_summary=unified_summary,
        completed_10d_summary=completed_10d_summary,
    )
    rep_file, doc_file = write_dashboard_reports(
        html_doc,
        report_path=report_path,
        docs_path=docs_path,
        dashboard_data=dashboard_json,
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
        "completed_10d_summary": completed_10d_summary,
        "unified_summary": unified_summary,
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
