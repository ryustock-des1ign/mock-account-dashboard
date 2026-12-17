"""
키움 모의투자 통합 계좌 대시보드(mock_account_dashboard) 단위 테스트.

검증 항목:
  1. 실전 URL(api.kiwoom.com) 및 비허용 호스트/모드 원천 차단
  2. 100% 조회 전용(Read-Only) TR 화이트리스트 및 주문 API 코드 미포함 정적 감사
  3. 예수금(kt00001) · 보유종목(kt00018) · 당일체결(kt00007) 파싱 및 정렬·비중 계산
  4. 일별 자산 원장(daily_equity_history.csv) 당일 재실행 중복 방지 및 수익률 산출
  5. 누적 체결 원장(all_executions_history.csv) 주문번호 기준 중복 제거
  6. 순백색(#FFFFFF) 차트 · PC/모바일 HTML 리포트 생성 및 docs/index.html 동일 복사
  7. run_account_dashboard_silent.vbs 순수 7-bit ASCII + Windows CRLF + WMI 정리 검증
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import account_dashboard as ad


class _FakeResponse:
    def __init__(
        self,
        payload: dict[str, Any],
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.text = str(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, *, headers=None, json=None, timeout=None):
        call = {"url": url, "headers": headers or {}, "json": json or {}, "timeout": timeout}
        self.calls.append(call)
        return self._handler(call)


# =============================================================================
# 1. 실전 URL 차단 및 100% Read-Only 검증
# =============================================================================
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.kiwoom.com",
        "http://api.kiwoom.com",
        "https://api.kiwoom.com/api/dostk/acnt",
        "http://mockapi.kiwoom.com",
        "https://mockapi.kiwoom.com:8443",
        "https://mockapi.kiwoom.com/extra",
        "https://evil.example.com/mockapi.kiwoom.com",
    ],
)
def test_validate_mock_only_url_blocks_live_and_invalid_urls(bad_url: str) -> None:
    with pytest.raises(ad.LiveServerBlockedError):
        ad.validate_mock_only_url(bad_url)


def test_validate_mock_only_url_allows_only_mock_host() -> None:
    assert ad.validate_mock_only_url("https://mockapi.kiwoom.com") == "https://mockapi.kiwoom.com"
    assert ad.validate_mock_only_url("") == "https://mockapi.kiwoom.com"


def test_from_env_blocks_live_mode_and_live_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("MODE", "KIWOOM_BASE_URL", "KIWOOM_APP_KEY", "KIWOOM_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)

    env_live = tmp_path / ".env.live"
    env_live.write_text(
        "MODE=LIVE\nKIWOOM_BASE_URL=https://mockapi.kiwoom.com\nKIWOOM_APP_KEY=k\nKIWOOM_SECRET_KEY=s\n",
        encoding="utf-8",
    )
    with pytest.raises(ad.LiveServerBlockedError):
        ad.KiwoomMockReadOnlyClient.from_env(env_path=env_live)

    env_real_url = tmp_path / ".env.realurl"
    env_real_url.write_text(
        "MODE=MOCK\nKIWOOM_BASE_URL=https://api.kiwoom.com\nKIWOOM_APP_KEY=k\nKIWOOM_SECRET_KEY=s\n",
        encoding="utf-8",
    )
    with pytest.raises(ad.LiveServerBlockedError):
        ad.KiwoomMockReadOnlyClient.from_env(env_path=env_real_url)


def test_read_only_whitelist_and_no_order_api_in_source() -> None:
    for tr in ("kt00001", "kt00018", "kt00007"):
        ad.validate_read_only_tr("/api/dostk/acnt", tr)

    with pytest.raises(ad.ReadOnlyViolationError):
        ad.validate_read_only_tr("/api/dostk/ordr", "kt10000")
    with pytest.raises(ad.ReadOnlyViolationError):
        ad.validate_read_only_tr("/api/dostk/ordr", "kt10001")
    with pytest.raises(ad.ReadOnlyViolationError):
        ad.validate_read_only_tr("/api/dostk/acnt", "kt10000")

    src = (ad.PROJECT_ROOT / "account_dashboard.py").read_text(encoding="utf-8")
    assert "kt10000" not in src
    assert "kt10001" not in src
    assert "/api/dostk/ordr" not in src


# =============================================================================
# 2. 보유 종목(kt00018) 및 당일 체결 내역(kt00007) 파싱
# =============================================================================
def _build_mock_client(tmp_path: Path, handler) -> ad.KiwoomMockReadOnlyClient:
    return ad.KiwoomMockReadOnlyClient(
        app_key="test_key",
        app_secret="test_secret",
        account_no="81234567-01",
        token_cache_path=tmp_path / "token.json",
        error_log_path=tmp_path / "api.log",
        session=_FakeSession(handler),
        now_fn=lambda: datetime(2026, 12, 14, 15, 25, 0, tzinfo=ad.KST),
        sleep_fn=lambda _: None,
    )


def test_parse_balance_and_holdings_pagination_and_sorting(tmp_path: Path) -> None:
    def handler(call: dict[str, Any]) -> _FakeResponse:
        url = call["url"]
        api_id = call["headers"].get("api-id", "")
        cont_yn = call["headers"].get("cont-yn", "N")

        if url.endswith("/oauth2/token"):
            return _FakeResponse({"token": "mock_tok", "expires_in": 3600})
        if api_id == "kt00001":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "entr": "000030000000",
                    "ord_alow_amt": "000028500000",
                    "d2_entra": "000030000000",
                }
            )
        if api_id == "kt00018" and cont_yn == "N":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "prsm_dpst_aset_amt": "000051200000",
                    "tot_evlt_amt": "000022700000",
                    "tot_pur_amt": "000021500000",
                    "tot_evlt_pl": "+1200000",
                    "tot_prft_rt": "+5.58",
                    "acnt_evlt_remn_indv_tot": [
                        {
                            "stk_cd": "A005930",
                            "stk_nm": "삼성전자",
                            "rmnd_qty": "100",
                            "trde_able_qty": "100",
                            "pur_pric": "75000",
                            "cur_prc": "-72000",
                            "evlt_amt": "7200000",
                            "evltv_prft": "-300000",
                            "prft_rt": "-4.00",
                        },
                        {
                            "stk_cd": "000660",
                            "stk_nm": "SK하이닉스",
                            "rmnd_qty": "50",
                            "trde_able_qty": "50",
                            "pur_pric": "200000",
                            "cur_prc": "+230000",
                            "evlt_amt": "11500000",
                            "evltv_prft": "+1500000",
                            "prft_rt": "+15.00",
                        },
                    ],
                },
                headers={"cont-yn": "Y", "next-key": "PAGE2"},
            )
        if api_id == "kt00018" and cont_yn == "Y":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "acnt_evlt_remn_indv_tot": [
                        {
                            "stk_cd": "35420",
                            "stk_nm": "NAVER",
                            "rmnd_qty": "20",
                            "trde_able_qty": "20",
                            "pur_pric": "200000",
                            "cur_prc": "200000",
                            "evlt_amt": "4000000",
                            "evltv_prft": "0",
                            "prft_rt": "0.00",
                        }
                    ],
                },
                headers={"cont-yn": "N", "next-key": ""},
            )
        raise AssertionError(f"Unexpected call: {call}")

    client = _build_mock_client(tmp_path, handler)
    summary = client.get_account_summary_and_holdings()

    assert summary["total_equity_krw"] == 51_200_000
    assert summary["cash_krw"] == 28_500_000
    assert summary["total_purchase_krw"] == 21_500_000
    assert summary["total_eval_krw"] == 22_700_000
    assert summary["total_unrealized_pnl_krw"] == 1_200_000
    assert summary["total_unrealized_pnl_pct"] == pytest.approx(5.58)
    assert summary["holdings_count"] == 3
    assert summary["account_no_masked"] == "8123****-01"

    # 수익률 높은 순 정렬 검증: SK하이닉스(+15%) -> NAVER(0%) -> 삼성전자(-4%)
    tickers = [h["ticker"] for h in summary["holdings"]]
    assert tickers == ["000660", "035420", "005930"]
    assert summary["holdings"][0]["weight_pct"] == pytest.approx(round(11_500_000 / 51_200_000 * 100, 2))
    assert summary["holdings"][1]["unrealized_pnl_krw"] == 0
    assert summary["holdings"][1]["unrealized_pnl_pct"] == 0.0
    assert summary["holdings"][2]["unrealized_pnl_krw"] == -300_000


def test_parse_daily_executions_filters_cancelled_and_formats_time(tmp_path: Path) -> None:
    def handler(call: dict[str, Any]) -> _FakeResponse:
        if call["url"].endswith("/oauth2/token"):
            return _FakeResponse({"token": "mock_tok", "expires_in": 3600})
        if call["headers"].get("api-id") == "kt00007":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "acnt_ord_cntr_prps_dtl": [
                        {
                            "ord_dt": "20261214",
                            "ord_tm": "091523",
                            "ord_no": "000101",
                            "stk_cd": "A005930",
                            "stk_nm": "삼성전자",
                            "io_tp_nm": "현금매수",
                            "ord_qty": "10",
                            "cntr_qty": "10",
                            "ord_remnq": "0",
                            "ord_uv": "72000",
                            "cntr_uv": "71900",
                        },
                        {
                            "ord_dt": "20261214",
                            "ord_tm": "143005",
                            "ord_no": "000102",
                            "stk_cd": "000660",
                            "stk_nm": "SK하이닉스",
                            "io_tp_nm": "현금매도",
                            "ord_qty": "5",
                            "cntr_qty": "3",
                            "ord_remnq": "2",
                            "ord_uv": "230000",
                            "cntr_uv": "231000",
                        },
                        {
                            "ord_dt": "20261214",
                            "ord_tm": "100000",
                            "ord_no": "000103",
                            "stk_cd": "035420",
                            "stk_nm": "NAVER",
                            "io_tp_nm": "현금매수",
                            "ord_qty": "10",
                            "cntr_qty": "0",
                            "ord_remnq": "0",
                            "ord_uv": "200000",
                        },
                        {
                            "ord_dt": "20261214",
                            "ord_tm": "100100",
                            "ord_no": "000104",
                            "orig_ord_no": "000103",
                            "stk_cd": "035420",
                            "stk_nm": "NAVER",
                            "io_tp_nm": "매수취소",
                            "ord_qty": "10",
                            "cnfm_qty": "10",
                        },
                    ],
                }
            )
        raise AssertionError(f"Unexpected call: {call}")

    client = _build_mock_client(tmp_path, handler)
    rows = client.get_daily_executions(trade_date="20261214")

    assert len(rows) == 2
    # 최신 시각 우선 정렬
    assert rows[0]["ord_no"] == "000102"
    assert rows[0]["exec_time"] == "14:30:05"
    assert rows[0]["side"] == "SELL"
    assert rows[0]["qty"] == 3
    assert rows[0]["exec_amount_krw"] == 693_000
    assert rows[0]["status"] == "부분체결"

    assert rows[1]["ord_no"] == "000101"
    assert rows[1]["exec_time"] == "09:15:23"
    assert rows[1]["ticker"] == "005930"
    assert rows[1]["side"] == "BUY"
    assert rows[1]["exec_amount_krw"] == 719_000
    assert rows[1]["status"] == "체결"


# =============================================================================
# 3. 일별 누적 원장 당일 중복 방지 및 체결 원장 주문번호 중복 제거
# =============================================================================
def test_daily_equity_history_prevents_same_day_duplicates(tmp_path: Path) -> None:
    csv_path = tmp_path / "daily_equity_history.csv"

    day1_v1 = {
        "total_equity_krw": 50_000_000,
        "cash_krw": 50_000_000,
        "deposit_krw": 50_000_000,
        "total_purchase_krw": 0,
        "total_eval_krw": 0,
        "total_unrealized_pnl_krw": 0,
        "total_unrealized_pnl_pct": 0.0,
        "holdings_count": 0,
    }
    res1 = ad.update_daily_equity_history(
        day1_v1,
        as_of_date="2026-12-11",
        updated_at_kst="2026-12-11 10:00:00 KST",
        initial_capital_krw=50_000_000,
        csv_path=csv_path,
    )
    assert len(res1) == 1
    assert res1[0]["cum_return_pct"] == 0.0

    # 같은 날 재실행 -> 당일 행만 갱신 (중복 행 0)
    day1_v2 = dict(day1_v1, total_equity_krw=50_500_000, cash_krw=40_000_000, total_eval_krw=10_500_000, total_purchase_krw=10_000_000, total_unrealized_pnl_krw=500_000, total_unrealized_pnl_pct=5.0, holdings_count=1)
    res2 = ad.update_daily_equity_history(
        day1_v2,
        as_of_date="2026-12-11",
        updated_at_kst="2026-12-11 15:30:00 KST",
        initial_capital_krw=50_000_000,
        csv_path=csv_path,
    )
    assert len(res2) == 1
    assert res2[0]["total_equity_krw"] == 50_500_000
    assert res2[0]["cum_return_pct"] == pytest.approx(1.0)
    assert res2[0]["daily_change_krw"] == 0

    # 다음 영업일 추가 -> 전일 대비 증감 및 누적 수익률 정확 계산
    day2 = dict(day1_v2, total_equity_krw=51_510_000, total_eval_krw=11_510_000, total_unrealized_pnl_krw=1_510_000)
    res3 = ad.update_daily_equity_history(
        day2,
        as_of_date="2026-12-14",
        updated_at_kst="2026-12-14 15:30:00 KST",
        initial_capital_krw=50_000_000,
        csv_path=csv_path,
    )
    assert len(res3) == 2
    assert res3[1]["daily_change_krw"] == 1_010_000
    assert res3[1]["daily_change_pct"] == pytest.approx(2.0)
    assert res3[1]["cum_return_pct"] == pytest.approx(3.02)

    # 파일 재로드 일관성 확인
    reloaded = ad.load_daily_equity_history(csv_path)
    assert len(reloaded) == 2
    assert [r["date"] for r in reloaded] == ["2026-12-11", "2026-12-14"]


def test_executions_history_deduplicates_by_order_no(tmp_path: Path) -> None:
    csv_path = tmp_path / "all_executions_history.csv"
    batch1 = [
        {
            "date": "2026-12-14",
            "exec_time": "09:15:00",
            "ord_no": "000101",
            "ticker": "005930",
            "name": "삼성전자",
            "side": "BUY",
            "cntr_qty": 5,
            "exec_price": 72000.0,
            "exec_amount_krw": 360000,
            "status": "부분체결",
            "is_filled": True,
        },
        {
            "date": "2026-12-14",
            "exec_time": "09:20:00",
            "ord_no": "000102",
            "ticker": "000660",
            "name": "SK하이닉스",
            "side": "BUY",
            "cntr_qty": 0,
            "exec_price": 220000.0,
            "exec_amount_krw": 0,
            "status": "미체결",
            "is_filled": False,
        },
    ]
    r1 = ad.update_executions_history(batch1, csv_path=csv_path)
    assert len(r1) == 1
    assert r1[0]["qty"] == 5

    # 같은 주문번호("101" vs "000101")가 전량 체결로 갱신돼도 행이 중복되지 않음
    batch2 = [
        {
            "date": "2026-12-14",
            "exec_time": "09:15:00",
            "ord_no": "101",
            "ticker": "005930",
            "name": "삼성전자",
            "side": "BUY",
            "cntr_qty": 10,
            "exec_price": 72000.0,
            "exec_amount_krw": 720000,
            "status": "체결",
            "is_filled": True,
        },
    ]
    r2 = ad.update_executions_history(batch2, csv_path=csv_path)
    assert len(r2) == 1
    assert r2[0]["qty"] == 10
    assert r2[0]["status"] == "체결"


# =============================================================================
# 4. 통합 리포트 생성 · docs/index.html 동기화 · 순백색 차트
# =============================================================================
def test_end_to_end_pipeline_generates_white_dashboard_and_docs_copy(tmp_path: Path) -> None:
    def handler(call: dict[str, Any]) -> _FakeResponse:
        if call["url"].endswith("/oauth2/token"):
            return _FakeResponse({"token": "mock_tok", "expires_in": 3600})
        api_id = call["headers"].get("api-id")
        if api_id == "kt00001":
            return _FakeResponse(
                {"return_code": 0, "entr": "50000000", "ord_alow_amt": "50000000", "d2_entra": "50000000"}
            )
        if api_id == "kt00018":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "prsm_dpst_aset_amt": "50000000",
                    "tot_evlt_amt": "0",
                    "tot_pur_amt": "0",
                    "tot_evlt_pl": "0",
                    "acnt_evlt_remn_indv_tot": [],
                }
            )
        if api_id == "kt00007":
            return _FakeResponse({"return_code": 0, "acnt_ord_cntr_prps_dtl": []})
        raise AssertionError(f"Unexpected call: {call}")

    client = _build_mock_client(tmp_path, handler)
    report_path = tmp_path / "reports" / "latest_account_dashboard.html"
    docs_path = tmp_path / "docs" / "index.html"
    chart_path = tmp_path / "reports" / "equity_curve.png"

    res = ad.run_account_dashboard(
        client=client,
        initial_capital_krw=50_000_000,
        daily_equity_csv=tmp_path / "data" / "daily_equity_history.csv",
        executions_csv=tmp_path / "data" / "all_executions_history.csv",
        report_path=report_path,
        docs_path=docs_path,
        chart_png_path=chart_path,
        now_kst=datetime(2026, 12, 14, 15, 30, 0, tzinfo=ad.KST),
        open_browser=False,
    )

    assert res["account_summary"]["total_equity_krw"] == 50_000_000
    assert report_path.exists()
    assert docs_path.exists()
    assert chart_path.exists()
    assert report_path.read_bytes() == docs_path.read_bytes()

    html_text = report_path.read_text(encoding="utf-8")
    assert "background: #FFFFFF;" in html_text
    assert "오늘 체결 내역 없음" in html_text
    assert "50,000,000원" in html_text
    assert "data:image/png;base64," in html_text
    assert chart_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


# =============================================================================
# 5. VBS 순수 7-bit ASCII + Windows CRLF 및 .gitignore 검증
# =============================================================================
def test_vbs_launcher_pure_ascii_crlf_and_wmi_cleanup() -> None:
    vbs_path = ad.PROJECT_ROOT / "run_account_dashboard_silent.vbs"
    assert vbs_path.exists()

    raw = vbs_path.read_bytes()
    assert len(raw) > 0
    # 순수 7-bit ASCII 검증
    assert all(b < 128 for b in raw), "VBS file contains non-ASCII bytes"
    # 엄격한 Windows CRLF 검증 (단독 LF 또는 단독 CR 불허)
    assert b"\r\n" in raw
    stripped = raw.replace(b"\r\n", b"")
    assert b"\n" not in stripped, "VBS file contains bare LF"
    assert b"\r" not in stripped, "VBS file contains bare CR"

    text = raw.decode("ascii")
    assert r"C:\Users\user\Desktop\krx_quant\_shared\status_bar.hta" in text
    assert "Win32_Process" in text
    assert "mshta.exe" in text
    assert "CleanupLock" in text
    assert "account_dashboard.py" in text


def test_gitignore_protects_env_and_token_cache() -> None:
    gi_path = ad.PROJECT_ROOT / ".gitignore"
    assert gi_path.exists()
    lines = [ln.strip() for ln in gi_path.read_text(encoding="utf-8").splitlines()]
    assert ".env" in lines
    assert "data/kiwoom_mock_token_cache.json" in lines


def test_github_actions_workflow_schedule_secrets_and_safety() -> None:
    wf_path = ad.PROJECT_ROOT / ".github" / "workflows" / "daily_account_dashboard.yml"
    assert wf_path.exists()

    text = wf_path.read_text(encoding="utf-8")
    # 평일 KST 15:35 (= UTC 06:35) 크론 및 수동 실행
    assert "cron: '35 6 * * 1-5'" in text
    assert "workflow_dispatch:" in text
    assert "contents: write" in text

    # 모의투자 전용 환경변수 및 시크릿 매핑
    assert "MODE: MOCK" in text
    assert "KIWOOM_BASE_URL: https://mockapi.kiwoom.com" in text
    assert "KIWOOM_APP_KEY: ${{ secrets.KIWOOM_APP_KEY }}" in text
    assert "KIWOOM_SECRET_KEY: ${{ secrets.KIWOOM_SECRET_KEY }}" in text
    assert "KIWOOM_ACCOUNT_NO: ${{ secrets.KIWOOM_ACCOUNT_NO }}" in text

    # 실행·보안검사·커밋 대상 파일 검증
    assert "pip install -r requirements.txt" in text
    assert "python account_dashboard.py" in text
    assert "data/daily_equity_history.csv" in text
    assert "data/all_executions_history.csv" in text
    assert "reports/latest_account_dashboard.html" in text
    assert "reports/equity_curve.png" in text
    assert "docs/index.html" in text
    assert ".env" in text

    # 실전 서버 및 주문 TR 미포함
    assert "https://api.kiwoom.com" not in text
    assert "kt10000" not in text
    assert "kt10001" not in text


def test_docs_index_html_has_self_contained_inline_chart() -> None:
    docs_html = ad.PROJECT_ROOT / "docs" / "index.html"
    assert docs_html.exists()
    content = docs_html.read_text(encoding="utf-8")
    # 모바일 웹(GitHub Pages)에서 깨지지 않도록 base64 인라인 PNG 임베드 확인
    assert "src='data:image/png;base64," in content
    # 외부 로컬 파일 경로 참조 없음
    assert "reports/equity_curve.png" not in content


def test_three_strategy_unified_aggregation_and_html_rendering(tmp_path: Path) -> None:
    """Verify daily_rebound_3m_scanner + weekly_box_master + geobukseon_line aggregate cleanly."""
    import json

    as_of = "2026-12-18"
    ymd = "20261218"

    # 1) daily_rebound_3m_scanner fixture (dict positions + mock_orders CSV)
    d_rebound = tmp_path / "daily_rebound_3m_scanner"
    (d_rebound / "logs").mkdir(parents=True)
    (d_rebound / "logs" / "rebound_3m_positions.json").write_text(
        json.dumps(
            {
                "strategy_id": "daily_rebound_3m_scanner",
                "allocated_capital_krw": 15_000_000,
                "updated_at_kst": "2026-12-18 15:20:00 KST",
                "positions": {
                    "005930": {"ticker": "005930", "name": "삼성전자", "qty": 50, "entry_price": 70000.0, "status": "OPEN"}
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d_rebound / "logs" / f"mock_orders_{ymd}.csv").write_text(
        "timestamp,trade_date,strategy_id,event_type,side,ticker,name,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        "2026-12-18 09:21:00,2026-12-18,daily_rebound_3m_scanner,BUY,BUY,005930,삼성전자,50,70000,3500000,0001001,FILLED,M_PATTERN_BREAK,,\n",
        encoding="utf-8-sig",
    )

    # 2) weekly_box_master fixture (dict positions + paper_ledger_weekly.csv)
    d_weekly = tmp_path / "weekly_box_master"
    (d_weekly / "logs").mkdir(parents=True)
    (d_weekly / "logs" / "weekly_master_positions.json").write_text(
        json.dumps(
            {
                "strategy_id": "weekly_box_master",
                "budget_policy": {"strategy_budget_krw": 15_000_000},
                "updated_at_kst": "2026-12-18 15:30:00 KST",
                "positions": {
                    "000660": {"ticker": "000660", "name": "SK하이닉스", "qty": 20, "entry_price": 200000.0, "status": "OPEN"}
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d_weekly / "logs" / "paper_ledger_weekly.csv").write_text(
        "진입일,청산일,섹션,종목코드,종목명,진입가,청산가,청산수량,청산비중,청산사유,순수익률(%),원화순손익(원),누적가상자산(원)\n"
        "2026-12-10,2026-12-18,SECTION1,035420,NAVER,200000,210000,10,100%,TP1,4.70,94000,15094000\n",
        encoding="utf-8-sig",
    )

    # 3) geobukseon_line fixture (list positions + mock_orders CSV + daily_mock report)
    d_geobuk = tmp_path / "geobukseon_line"
    (d_geobuk / "logs").mkdir(parents=True)
    (d_geobuk / "reports").mkdir(parents=True)
    (d_geobuk / "logs" / "geobukseon_positions.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "strategy_id": "geobukseon_line_v1",
                "mode": "MOCK",
                "allocated_capital_krw": 15_000_000,
                "updated_at": "2026-12-18T15:35:00",
                "positions": [
                    {
                        "ticker": "030530",
                        "name": "원익홀딩스",
                        "remaining_qty": 100,
                        "entry_price": 30000.0,
                        "status": "OPEN",
                        "track": "TRACK_A_BREAKOUT",
                    }
                ],
                "daily_realized_pnl_krw": {"2026-12-18": 150000.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d_geobuk / "logs" / f"mock_orders_{ymd}.csv").write_text(
        "timestamp,trade_date,strategy_id,track,event_type,side,ticker,name,order_type,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        "2026-12-18 09:35:00,2026-12-18,geobukseon_line_v1,TRACK_A_BREAKOUT,BUY,BUY,030530,원익홀딩스,market,100,30000,3000000,0002002,MOCK_FILLED,TRACK_A_BREAKOUT,,\n"
        "2026-12-18 11:10:00,2026-12-18,geobukseon_line_v1,TRACK_A_BREAKOUT,TP1_PARTIAL_EXIT,SELL,043260,성호전자,market,50,33000,1650000,0002003,MOCK_FILLED,TP1_HIT,150000,10.0\n",
        encoding="utf-8-sig",
    )
    (d_geobuk / "reports" / f"daily_mock_{ymd}.md").write_text("# daily mock\n", encoding="utf-8")

    holdings = [
        {"ticker": "005930", "name": "삼성전자", "qty": 50, "tradable_qty": 50, "avg_price": 70000.0, "current_price": 71000.0, "purchase_amount_krw": 3500000, "eval_amount_krw": 3550000, "unrealized_pnl_krw": 50000, "unrealized_pnl_pct": 1.43, "weight_pct": 7.1},
        {"ticker": "000660", "name": "SK하이닉스", "qty": 20, "tradable_qty": 20, "avg_price": 200000.0, "current_price": 205000.0, "purchase_amount_krw": 4000000, "eval_amount_krw": 4100000, "unrealized_pnl_krw": 100000, "unrealized_pnl_pct": 2.5, "weight_pct": 8.2},
        {"ticker": "030530", "name": "원익홀딩스", "qty": 100, "tradable_qty": 100, "avg_price": 30000.0, "current_price": 31500.0, "purchase_amount_krw": 3000000, "eval_amount_krw": 3150000, "unrealized_pnl_krw": 150000, "unrealized_pnl_pct": 5.0, "weight_pct": 6.3},
    ]
    today_execs = [
        {"date": as_of, "exec_time": "09:35:00", "ord_no": "0002002", "ticker": "030530", "name": "원익홀딩스", "side": "BUY", "qty": 100, "exec_price": 30000.0, "exec_amount_krw": 3000000, "status": "체결"},
        {"date": as_of, "exec_time": "09:21:00", "ord_no": "0001001", "ticker": "005930", "name": "삼성전자", "side": "BUY", "qty": 50, "exec_price": 70000.0, "exec_amount_krw": 3500000, "status": "체결"},
    ]

    ov = ad.collect_strategy_ledgers(
        as_of_date=as_of,
        account_holdings=holdings,
        strategy_dirs={
            "daily_rebound_3m_scanner": d_rebound,
            "weekly_box_master": d_weekly,
            "geobukseon_line": d_geobuk,
        },
    )
    by_key = {s["key"]: s for s in ov["strategies"]}
    assert by_key["daily_rebound_3m_scanner"]["connected"] is True
    assert by_key["daily_rebound_3m_scanner"]["unrealized_pnl_krw"] == 50_000
    assert by_key["weekly_box_master"]["connected"] is True
    assert by_key["weekly_box_master"]["today_realized_pnl_krw"] == 94_000
    assert by_key["weekly_box_master"]["unrealized_pnl_krw"] == 100_000
    assert by_key["geobukseon_line"]["connected"] is True
    assert by_key["geobukseon_line"]["allocated_capital_krw"] == 15_000_000
    assert by_key["geobukseon_line"]["open_positions_count"] == 1
    assert by_key["geobukseon_line"]["today_buys"] == 1
    assert by_key["geobukseon_line"]["today_sells"] == 1
    assert by_key["geobukseon_line"]["today_realized_pnl_krw"] == 150_000
    assert by_key["geobukseon_line"]["unrealized_pnl_krw"] == 150_000
    assert by_key["geobukseon_line"]["daily_report_name"] == f"daily_mock_{ymd}.md"

    html_doc = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 50_544_000,
            "cash_krw": 39_744_000,
            "deposit_krw": 39_744_000,
            "d2_deposit_krw": 39_744_000,
            "total_purchase_krw": 10_500_000,
            "total_eval_krw": 10_800_000,
            "total_unrealized_pnl_krw": 300_000,
            "total_unrealized_pnl_pct": 2.86,
            "holdings": holdings,
            "holdings_count": 3,
        },
        today_executions=today_execs,
        equity_history=[],
        all_executions_history=[],
        chart_data_uri="data:image/png;base64,AAAA",
        as_of_date=as_of,
        generated_at_kst="2026-12-18 15:35:00 KST",
        strategy_overview=ov,
    )
    assert "3분봉 단타" in html_doc
    assert "주봉 마스터" in html_doc
    geobuk_spec = next(s for s in ad.STRATEGY_REGISTRY if s["key"] == "geobukseon_line")
    assert geobuk_spec["default_capital_krw"] == 15_000_000

    assert "거북선 라인" in html_doc
    assert "15,000,000원" in html_doc
    assert "45,000,000원" in html_doc
    assert "원익홀딩스" in html_doc
    assert "성호전자" in html_doc
    assert f"daily_mock_{ymd}.md" in html_doc


# =============================================================================
# 6. 최근 10거래일 조회 · 중복 제거 · 로컬/캐시 폴백 · 모바일 반응형 HTML 검증
# =============================================================================
def test_get_recent_business_dates_spans_10_trading_days_excluding_weekends() -> None:
    # 목요일(2026-12-17) 기준 최근 10거래일 -> 20261217 ~ 20261204 (14 캘린더일)
    dates_thu = ad.get_recent_business_dates("2026-12-17", trading_days=10)
    assert len(dates_thu) == 10
    assert dates_thu[0] == "20261217"
    assert dates_thu[-1] == "20261204"
    for ymd in dates_thu:
        assert datetime.strptime(ymd, "%Y%m%d").weekday() < 5

    # 일요일(2026-12-20) 기준 -> 직전 금요일(20261218)부터 10거래일 (20261207까지)
    dates_sun = ad.get_recent_business_dates("2026-12-20", trading_days=10)
    assert len(dates_sun) == 10
    assert dates_sun[0] == "20261218"
    assert dates_sun[-1] == "20261207"


def test_get_recent_executions_10_days_dedup_and_api_partial_failure_fallback(
    tmp_path: Path,
) -> None:
    queried_dates: list[str] = []

    def handler(call: dict[str, Any]) -> _FakeResponse:
        if call["url"].endswith("/oauth2/token"):
            return _FakeResponse({"token": "mock_tok", "expires_in": 3600})
        if call["headers"].get("api-id") == "kt00007":
            ord_dt = str(call["json"].get("ord_dt") or "")
            queried_dates.append(ord_dt)
            if ord_dt == "20261215":
                # 과거 특정 일자 API 오류 시뮬레이션 -> 중단 없이 나머지 일자 수집 지속
                return _FakeResponse({"return_code": 9999, "return_msg": "과거일자 조회 불가"})
            if ord_dt == "20261217":
                return _FakeResponse(
                    {
                        "return_code": 0,
                        "acnt_ord_cntr_prps_dtl": [
                            {
                                "ord_dt": "20261217",
                                "ord_tm": "101500",
                                "ord_no": "000301",
                                "stk_cd": "A005930",
                                "stk_nm": "삼성전자",
                                "io_tp_nm": "현금매도",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "75000",
                            },
                            # 동일 주문번호 중복 응답 방어 테스트
                            {
                                "ord_dt": "20261217",
                                "ord_tm": "101500",
                                "ord_no": "301",
                                "stk_cd": "A005930",
                                "stk_nm": "삼성전자",
                                "io_tp_nm": "현금매도",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "75000",
                            },
                        ],
                    }
                )
            if ord_dt == "20261210":
                return _FakeResponse(
                    {
                        "return_code": 0,
                        "acnt_ord_cntr_prps_dtl": [
                            {
                                "ord_dt": "20261210",
                                "ord_tm": "092000",
                                "ord_no": "000101",
                                "stk_cd": "005930",
                                "stk_nm": "삼성전자",
                                "io_tp_nm": "현금매수",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "70000",
                            }
                        ],
                    }
                )
            return _FakeResponse({"return_code": 0, "acnt_ord_cntr_prps_dtl": []})
        raise AssertionError(f"Unexpected call: {call}")

    client = _build_mock_client(tmp_path, handler)
    rows = client.get_recent_executions(as_of_date="2026-12-17", trading_days=10)

    assert len(queried_dates) == 10
    assert queried_dates[0] == "20261217"
    assert queried_dates[-1] == "20261204"
    assert len(rows) == 2
    assert [r["date"] for r in rows] == ["2026-12-17", "2026-12-10"]
    assert client.last_recent_query_meta["queried_days"] == 10
    assert client.last_recent_query_meta["succeeded_days"] == 9
    assert client.last_recent_query_meta["failed_dates"] == ["2026-12-15"]


def test_build_recent_10d_trades_merges_api_cached_and_strategy_csvs_without_duplicates(
    tmp_path: Path,
) -> None:
    as_of = "2026-12-17"

    # 1) 로컬 전략 CSV 픽스처 (3분봉 단타 / 주봉 마스터 / 거북선 라인)
    d_rebound = tmp_path / "daily_rebound_3m_scanner"
    (d_rebound / "logs").mkdir(parents=True)
    (d_rebound / "logs" / "mock_orders_20261217.csv").write_text(
        "timestamp,trade_date,strategy_id,event_type,side,ticker,name,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        # API와 동일 주문번호(leading-zero 차이) -> 1건으로 병합 + 실현손익 보강
        "2026-12-17 10:15:00,2026-12-17,daily_rebound_3m_scanner,EXIT,SELL,005930,삼성전자,10,75000,750000,301,FILLED,TP1_HIT,50000,7.14\n"
        # BLOCKED 행은 매매 집계에서 제외
        "2026-12-17 10:20:00,2026-12-17,daily_rebound_3m_scanner,BUY,BUY,005930,삼성전자,5,75000,375000,302,BLOCKED,DUP_BLOCK,,\n",
        encoding="utf-8-sig",
    )

    d_weekly = tmp_path / "weekly_box_master"
    (d_weekly / "logs").mkdir(parents=True)
    # API 실패일(2026-12-15)에 mock_orders + paper_ledger_weekly 모두 존재 -> 중복 없이 1건 + 실현손익 보강
    (d_weekly / "logs" / "mock_orders_20261215.csv").write_text(
        "timestamp,trade_date,strategy_id,event_type,side,ticker,name,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        "2026-12-15 14:20:00,2026-12-15,weekly_box_master,EXIT,SELL,035420,NAVER,10,210000,2100000,000501,FILLED,TP1,,\n",
        encoding="utf-8-sig",
    )
    (d_weekly / "logs" / "paper_ledger_weekly.csv").write_text(
        "진입일,청산일,섹션,종목코드,종목명,진입가,청산가,청산수량,청산비중,청산사유,순수익률(%),원화순손익(원),누적가상자산(원)\n"
        "2026-12-08,2026-12-15,SECTION1,035420,NAVER,200000,210000,10,100%,TP1,4.70,94000,15094000\n",
        encoding="utf-8-sig",
    )

    d_geobuk = tmp_path / "geobukseon_line"
    (d_geobuk / "logs").mkdir(parents=True)
    (d_geobuk / "logs" / "mock_orders_20261211.csv").write_text(
        "timestamp,trade_date,strategy_id,track,event_type,side,ticker,name,order_type,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        "2026-12-11 09:30:00,2026-12-11,geobukseon_line_v1,TRACK_A,BUY,BUY,030530,원익홀딩스,market,100,30000,3000000,000701,MOCK_FILLED,BREAKOUT,,\n",
        encoding="utf-8-sig",
    )

    strat_ov = ad.collect_strategy_ledgers(
        as_of_date=as_of,
        strategy_dirs={
            "daily_rebound_3m_scanner": d_rebound,
            "weekly_box_master": d_weekly,
            "geobukseon_line": d_geobuk,
        },
    )

    # 2) 키움 API 10거래일 체결 + 캐시 원장 (10일 이전 매수 건 포함 -> 계좌직접 매도 손익 자동 추정용)
    api_execs = [
        {
            "date": "2026-12-17",
            "exec_time": "10:15:00",
            "ord_no": "000301",
            "ticker": "005930",
            "name": "삼성전자",
            "side": "SELL",
            "cntr_qty": 10,
            "exec_price": 75000.0,
            "exec_amount_krw": 750000,
            "status": "체결",
            "is_filled": True,
        },
        {
            "date": "2026-12-16",
            "exec_time": "11:00:00",
            "ord_no": "000902",
            "ticker": "000660",
            "name": "SK하이닉스",
            "side": "SELL",
            "cntr_qty": 5,
            "exec_price": 220000.0,
            "exec_amount_krw": 1100000,
            "status": "체결",
            "is_filled": True,
        },
    ]
    cached_execs = [
        # 10거래일 이전(2026-11-25) 매수 -> 10일 목록에서는 제외되지만 SK하이닉스 매도 손익 추정의 원가로 사용
        {
            "date": "2026-11-25",
            "exec_time": "09:10:00",
            "ord_no": "000010",
            "ticker": "000660",
            "name": "SK하이닉스",
            "side": "BUY",
            "qty": 5,
            "exec_price": 200000.0,
            "exec_amount_krw": 1000000,
            "status": "체결",
        },
        # API와 중복되는 2026-12-17 주문 -> 중복 제거 검증
        {
            "date": "2026-12-17",
            "exec_time": "10:15:00",
            "ord_no": "000301",
            "ticker": "005930",
            "name": "삼성전자",
            "side": "SELL",
            "qty": 10,
            "exec_price": 75000.0,
            "exec_amount_krw": 750000,
            "status": "체결",
        },
    ]

    summary = ad.build_recent_10d_trades(
        as_of_date=as_of,
        api_executions=api_execs,
        cached_executions=cached_execs,
        strategy_overview=strat_ov,
        trading_days=10,
    )

    trades = summary["trades"]
    # 정확히 4건: 삼성전자(3분봉 단타), SK하이닉스(계좌직접), NAVER(주봉 마스터), 원익홀딩스(거북선 라인)
    assert summary["total_count"] == 4
    assert summary["buy_count"] == 1
    assert summary["sell_count"] == 3
    assert [t["ticker"] for t in trades] == ["005930", "000660", "035420", "030530"]

    by_tk = {t["ticker"]: t for t in trades}
    assert by_tk["005930"]["strategy_label"] == "3분봉 단타"
    assert by_tk["005930"]["realized_pnl_krw"] == pytest.approx(50_000.0)
    assert by_tk["005930"]["realized_pnl_pct"] == pytest.approx(7.14)

    assert by_tk["000660"]["strategy_label"] == "계좌직접"
    assert by_tk["000660"]["realized_pnl_krw"] == pytest.approx(100_000.0)
    assert by_tk["000660"]["realized_pnl_pct"] == pytest.approx(10.0)
    assert by_tk["000660"]["pnl_estimated"] is True

    assert by_tk["035420"]["strategy_label"] == "주봉 마스터"
    assert by_tk["035420"]["realized_pnl_krw"] == pytest.approx(94_000.0)
    assert by_tk["035420"]["realized_pnl_pct"] == pytest.approx(4.70)

    assert by_tk["030530"]["strategy_label"] == "거북선 라인"
    assert by_tk["030530"]["side"] == "BUY"
    assert by_tk["030530"]["realized_pnl_krw"] is None

    assert summary["realized_pnl_krw"] == 244_000
    assert summary["strategy_counts"]["daily_rebound_3m_scanner"] == 1
    assert summary["strategy_counts"]["weekly_box_master"] == 1
    assert summary["strategy_counts"]["geobukseon_line"] == 1
    assert summary["strategy_counts"]["direct"] == 1


def test_github_pages_without_local_logs_embeds_10d_api_history_and_mobile_responsive_html(
    tmp_path: Path,
) -> None:
    def handler(call: dict[str, Any]) -> _FakeResponse:
        if call["url"].endswith("/oauth2/token"):
            return _FakeResponse({"token": "mock_tok", "expires_in": 3600})
        api_id = call["headers"].get("api-id")
        if api_id == "kt00001":
            return _FakeResponse(
                {"return_code": 0, "entr": "42800000", "ord_alow_amt": "42800000", "d2_entra": "42800000"}
            )
        if api_id == "kt00018":
            return _FakeResponse(
                {
                    "return_code": 0,
                    "prsm_dpst_aset_amt": "50300000",
                    "tot_evlt_amt": "7500000",
                    "tot_pur_amt": "7200000",
                    "tot_evlt_pl": "+300000",
                    "tot_prft_rt": "+4.17",
                    "acnt_evlt_remn_indv_tot": [
                        {
                            "stk_cd": "A005930",
                            "stk_nm": "삼성전자",
                            "rmnd_qty": "100",
                            "trde_able_qty": "100",
                            "pur_pric": "72000",
                            "cur_prc": "75000",
                            "evlt_amt": "7500000",
                            "evltv_prft": "+300000",
                            "prft_rt": "+4.17",
                        }
                    ],
                }
            )
        if api_id == "kt00007":
            ord_dt = str(call["json"].get("ord_dt") or "")
            if ord_dt == "20261210":
                return _FakeResponse(
                    {
                        "return_code": 0,
                        "acnt_ord_cntr_prps_dtl": [
                            {
                                "ord_dt": "20261210",
                                "ord_tm": "091500",
                                "ord_no": "000100",
                                "stk_cd": "005930",
                                "stk_nm": "삼성전자",
                                "io_tp_nm": "현금매수",
                                "ord_qty": "100",
                                "cntr_qty": "100",
                                "ord_remnq": "0",
                                "cntr_uv": "72000",
                            }
                        ],
                    }
                )
            if ord_dt == "20261216":
                return _FakeResponse(
                    {
                        "return_code": 0,
                        "acnt_ord_cntr_prps_dtl": [
                            {
                                "ord_dt": "20261216",
                                "ord_tm": "141000",
                                "ord_no": "000205",
                                "stk_cd": "005930",
                                "stk_nm": "삼성전자",
                                "io_tp_nm": "현금매도",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "75600",
                            }
                        ],
                    }
                )
            return _FakeResponse({"return_code": 0, "acnt_ord_cntr_prps_dtl": []})
        raise AssertionError(f"Unexpected call: {call}")

    client = _build_mock_client(tmp_path, handler)
    report_path = tmp_path / "reports" / "latest_account_dashboard.html"
    docs_path = tmp_path / "docs" / "index.html"
    exec_csv = tmp_path / "data" / "all_executions_history.csv"

    # 로컬 logs/ 없는 GitHub Pages 환경 시뮬레이션
    missing_dirs = {
        "daily_rebound_3m_scanner": tmp_path / "missing_rebound",
        "weekly_box_master": tmp_path / "missing_weekly",
        "geobukseon_line": tmp_path / "missing_geobuk",
    }

    res = ad.run_account_dashboard(
        client=client,
        initial_capital_krw=50_000_000,
        daily_equity_csv=tmp_path / "data" / "daily_equity_history.csv",
        executions_csv=exec_csv,
        report_path=report_path,
        docs_path=docs_path,
        chart_png_path=tmp_path / "reports" / "equity_curve.png",
        now_kst=datetime(2026, 12, 17, 15, 35, 0, tzinfo=ad.KST),
        open_browser=False,
        strategy_dirs=missing_dirs,
    )

    # 1) 10거래일 키움 API 체결이 누적 CSV와 docs/index.html에 모두 반영됨
    assert res["executions_history_count"] == 2
    assert res["recent_10d_summary"]["total_count"] == 2
    assert report_path.read_bytes() == docs_path.read_bytes()

    html_text = docs_path.read_text(encoding="utf-8")
    # 2) 상단 갱신 시각 + 장중 수동 새로고침 안내 + 새로고침 버튼
    assert "최근 갱신 시각: 2026-12-17 15:35:00 KST" in html_text
    assert "장중 수동 새로고침 안내" in html_text
    assert "window.location.reload()" in html_text

    # 3) 섹션 순서: 현재 보유 종목 최상단 -> 최근 10일 매매 -> 전략별 현황
    pos_holdings = html_text.index('id="section-holdings"')
    pos_recent10 = html_text.index('id="section-recent-10d"')
    pos_strat = html_text.index("3. 전략별 일일 매매·손익 통합 현황")
    assert pos_holdings < pos_recent10 < pos_strat

    # 4) 전략별/구분별 필터 버튼 및 최근 10일 체결 + 자동 추정 실현손익 표시
    for attr in (
        "data-filter-strategy='ALL'",
        "data-filter-strategy='daily_rebound_3m_scanner'",
        "data-filter-strategy='weekly_box_master'",
        "data-filter-strategy='geobukseon_line'",
        "data-filter-strategy='direct'",
        "data-filter-side='ALL'",
        "data-filter-side='BUY'",
        "data-filter-side='SELL'",
    ):
        assert attr in html_text
    assert "2026-12-16" in html_text
    assert "2026-12-10" in html_text
    assert "+36,000원 (+5.00%)" in html_text
    assert "계좌직접" in html_text

    # 5) 모바일 세로 화면 반응형 CSS(overflow-x: auto + 카드형 레이아웃) 및 순백색 배경
    assert "background: #FFFFFF;" in html_text
    assert "overflow-x: auto;" in html_text
    assert "@media (max-width: 768px)" in html_text
    assert "holding-card" in html_text
    assert "trade-card" in html_text
    assert "mobile-cards mobile-only" in html_text



