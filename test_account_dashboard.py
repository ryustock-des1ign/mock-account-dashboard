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
    assert "kt10003" not in src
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
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": tmp_path / "no_geobuk",
        },
        synced_ledgers_dir=tmp_path / "empty_ledgers",
    )

    assert res["account_summary"]["total_equity_krw"] == 50_000_000
    assert report_path.exists()
    assert docs_path.exists()
    assert report_path.read_bytes() == docs_path.read_bytes()

    html_text = report_path.read_text(encoding="utf-8")
    assert "background: #FFFFFF;" in html_text
    assert "오늘 체결 내역 없음" in html_text
    assert "최근 10일간 매매완료된 종목이 없습니다." in html_text
    assert "최근 30영업일 내 매매 발생 일자가 없습니다." in html_text
    assert "완결된 누적 체결 내역이 없습니다." in html_text
    assert 'id="section-unified-summary"' not in html_text
    assert "50,000,000원" in html_text
    # 4번 섹션 그래프(차트) 영역 완전 제거 검증
    assert "data:image/png;base64," not in html_text
    assert "chart-box" not in html_text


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
    # 평일 KST 15:35 (= UTC 06:35) 크론 · 15:45 KST 백업 크론 · 원장 푸시 자동 트리거 및 수동 실행
    assert "cron: '35 6 * * 1-5'" in text
    assert "cron: '45 6 * * 1-5'" in text
    assert "push:" in text
    assert "branches:" in text
    assert "- main" in text
    assert "'ledgers/**'" in text
    assert "'!docs/**'" in text
    assert "github-actions[bot]" in text
    assert "git pull --rebase origin main" in text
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
    assert "docs/index.html" in text
    assert ".env" in text

    # 실전 서버 및 주문 TR 미포함
    assert "https://api.kiwoom.com" not in text
    assert "kt10000" not in text
    assert "kt10001" not in text


def test_docs_index_html_has_no_chart_and_matches_latest_report() -> None:
    docs_html = ad.PROJECT_ROOT / "docs" / "index.html"
    rep_html = ad.PROJECT_ROOT / "reports" / "latest_account_dashboard.html"
    assert docs_html.exists()
    assert rep_html.exists()
    assert docs_html.read_bytes() == rep_html.read_bytes()
    content = docs_html.read_text(encoding="utf-8")
    # 4번 그래프 완전 제거 검증
    assert "data:image/png;base64," not in content
    assert "<div class='chart-box'>" not in content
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
        synced_ledgers_dir=tmp_path / "empty_ledgers",
    )
    by_key = {s["key"]: s for s in ov["strategies"]}
    assert by_key["daily_rebound_3m_scanner"]["connected"] is True
    assert by_key["daily_rebound_3m_scanner"]["allocated_capital_krw"] == 10_000_000
    assert by_key["daily_rebound_3m_scanner"]["unrealized_pnl_krw"] == 50_000
    assert by_key["weekly_box_master"]["connected"] is True
    assert by_key["weekly_box_master"]["allocated_capital_krw"] == 10_000_000
    assert by_key["weekly_box_master"]["today_realized_pnl_krw"] == 94_000
    assert by_key["weekly_box_master"]["unrealized_pnl_krw"] == 100_000
    assert by_key["geobukseon_line"]["connected"] is True
    assert by_key["geobukseon_line"]["allocated_capital_krw"] == 10_000_000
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
    assert geobuk_spec["default_capital_krw"] == 10_000_000

    assert "거북선 라인" in html_doc
    assert "히든종목 순환매" in html_doc
    assert "7시그널 B2" in html_doc
    assert "10,000,000원" in html_doc
    assert "50,000,000원" in html_doc
    assert "신규 전략 예비 슬롯" in html_doc
    assert "원익홀딩스" in html_doc
    assert "성호전자" in html_doc
    assert f"daily_mock_{ymd}.md" in html_doc
    # 중복 통합 요약표 제거 및 1번(보유) / 2번(매매완료) 역할 분리 검증
    assert 'id="section-unified-summary"' not in html_doc
    assert "2. 최근 10일간 매매완료 종목 (2종목)" in html_doc
    sec2_start = html_doc.index('id="section-recent-10d"')
    sec3_start = html_doc.index('id="section-strategies"')
    sec2_html = html_doc[sec2_start:sec3_start]
    # 보유 중인 삼성전자·SK하이닉스·원익홀딩스는 2번 표에서 제외되고, 전량 청산 NAVER·성호전자만 매매완료로 표시
    assert "삼성전자" not in sec2_html
    assert "SK하이닉스" not in sec2_html
    assert "원익홀딩스" not in sec2_html
    assert "NAVER" in sec2_html
    assert "성호전자" in sec2_html
    assert "<span class='pill-done'>매매완료</span>" in sec2_html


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
        synced_ledgers_dir=tmp_path / "empty_ledgers",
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

    assert by_tk["000660"]["strategy_label"] == "[경고] 비인가 수동매매 감지"
    assert by_tk["000660"]["is_unauthorized"] is True
    assert by_tk["000660"]["realized_pnl_krw"] == pytest.approx(100_000.0)
    assert by_tk["000660"]["realized_pnl_pct"] == pytest.approx(10.0)
    assert by_tk["000660"]["pnl_estimated"] is True

    assert by_tk["035420"]["strategy_label"] == "주봉 마스터"
    assert by_tk["035420"]["realized_pnl_krw"] == pytest.approx(94_000.0)
    assert by_tk["035420"]["realized_pnl_pct"] == pytest.approx(4.70)

    assert by_tk["030530"]["strategy_label"] == "거북선 라인"
    assert by_tk["030530"]["side"] == "BUY"
    assert by_tk["030530"]["realized_pnl_krw"] is None

    # 3개 전략 집계 실현손익은 비인가 수동매매(SK하이닉스 100,000원)를 제외: 50,000 + 94,000 = 144,000원
    assert summary["realized_pnl_krw"] == 144_000
    assert summary["unauthorized_trade_count"] == 1
    assert summary["unauthorized_realized_pnl_krw"] == 100_000
    assert summary["strategy_counts"]["daily_rebound_3m_scanner"] == 1
    assert summary["strategy_counts"]["weekly_box_master"] == 1
    assert summary["strategy_counts"]["geobukseon_line"] == 1
    assert summary["strategy_counts"]["unauthorized"] == 1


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
                            },
                            {
                                "ord_dt": "20261210",
                                "ord_tm": "100500",
                                "ord_no": "000101",
                                "stk_cd": "035420",
                                "stk_nm": "NAVER",
                                "io_tp_nm": "현금매수",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "200000",
                            },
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
                            },
                            {
                                "ord_dt": "20261216",
                                "ord_tm": "142500",
                                "ord_no": "000206",
                                "stk_cd": "035420",
                                "stk_nm": "NAVER",
                                "io_tp_nm": "현금매도",
                                "ord_qty": "10",
                                "cntr_qty": "10",
                                "ord_remnq": "0",
                                "cntr_uv": "210000",
                            },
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
        synced_ledgers_dir=tmp_path / "empty_ledgers",
    )

    # 1) 10거래일 키움 API 체결이 누적 CSV와 docs/index.html에 모두 반영됨
    assert res["executions_history_count"] == 4
    assert res["recent_10d_summary"]["total_count"] == 4
    # 보유 중 삼성전자(100주)는 2번 표에서 제외, 전량 청산 NAVER(0주)만 1줄 매매완료로 표시
    assert res["completed_10d_summary"]["total_count"] == 1
    assert res["completed_10d_summary"]["rows"][0]["ticker"] == "035420"
    assert res["completed_10d_summary"]["rows"][0]["status"] == "매매완료"
    assert report_path.read_bytes() == docs_path.read_bytes()

    html_text = docs_path.read_text(encoding="utf-8")
    # 2) 상단 갱신 시각 + 장중 수동 새로고침 안내 + 새로고침 버튼 + 비인가 수동매매 경고 배너
    assert "최근 갱신 시각: 2026-12-17 15:35:00 KST" in html_text
    assert "장중 수동 새로고침 안내" in html_text
    assert "window.location.reload()" in html_text
    assert 'id="unauthorized-warning-banner"' in html_text

    # 3) 중복 통합요약표 제거 및 섹션 순서: 1. 현재 보유 종목 -> 2. 최근 10일간 매매완료 종목 -> 3. 전략별 현황
    assert 'id="section-unified-summary"' not in html_text
    pos_holdings = html_text.index('id="section-holdings"')
    pos_recent10 = html_text.index('id="section-recent-10d"')
    pos_strat = html_text.index("3. 전략별 일일 매매·손익 통합 현황")
    assert pos_holdings < pos_recent10 < pos_strat

    # 4) 2번 표 전략별 필터 버튼, 9개 필수 컬럼, 보유 중 종목(삼성전자) 제외, 매매완료(NAVER) 1줄 표시 검증
    sec2_html = html_text[pos_recent10:pos_strat]
    for col_hdr in (
        "<th>#</th>",
        "<th>전략</th>",
        "<th>종목명 (코드)</th>",
        "<th>매수 일자 · 시간</th>",
        "<th>매수 가격 / 수량</th>",
        "<th>매도 일자 · 시간</th>",
        "<th>매도 가격 / 수량</th>",
        "<th>실현손익 (수익률%)</th>",
        "<th>상태</th>",
    ):
        assert col_hdr in sec2_html
    for attr in (
        "data-filter-strategy='ALL'",
        "data-filter-strategy='daily_rebound_3m_scanner'",
        "data-filter-strategy='weekly_box_master'",
        "data-filter-strategy='geobukseon_line'",
        "data-filter-strategy='unauthorized'",
    ):
        assert attr in sec2_html
    assert "삼성전자" not in sec2_html
    assert "NAVER" in sec2_html
    assert "2026-12-10" in sec2_html
    assert "2026-12-16" in sec2_html
    assert "+100,000원 (+5.00%)" in sec2_html
    assert "<span class='pill-done'>매매완료</span>" in sec2_html
    assert "[경고] 비인가 수동매매 감지" in html_text
    assert "계좌직접" not in html_text

    # 5) 모바일 세로 화면 반응형 CSS(overflow-x: auto + 카드형 레이아웃) 및 순백색 배경
    assert "background: #FFFFFF;" in html_text
    assert "overflow-x: auto;" in html_text
    assert "@media (max-width: 768px)" in html_text
    assert "holding-card" in html_text
    assert "trade-card" in html_text
    assert "mobile-cards mobile-only" in html_text


# =============================================================================
# 7. 2단계 원장 매칭(ord_no / ±60초) · 통합 매매 요약표 · 비인가 수동매매 분리 검증
# =============================================================================
def test_two_tier_matching_unified_summary_and_unauthorized_separation(tmp_path: Path) -> None:
    """1차 ord_no(0패딩 제거), 2차 (일자+종목+구분+수량+±60초), 61초 초과 미매칭, 통합요약표 및 손익 분리 검증."""
    as_of = "2026-12-18"
    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)

    # Synced standard 10-column ledger for daily_rebound_3m_scanner (simulates GCP push to mock-account-dashboard/ledgers/)
    (synced_dir / "daily_rebound_3m_scanner.csv").write_text(
        "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n"
        # 1) Tier-1 match via leading-zero stripped ord_no (0063651 <-> 63651)
        "2026-12-18,09:41:46,daily_rebound_3m_scanner,3분봉 단타,63651,115440,우리넷,BUY,60,12700\n"
        # 2) Tier-2 match via date+code+side+qty+time within ±60s (ord_no differs: LOCAL_002 vs 0063652, time diff=35s)
        "2026-12-18,09:45:00,daily_rebound_3m_scanner,3분봉 단타,LOCAL_002,115440,우리넷,BUY,40,12800\n"
        # 3) Partial sell matched via Tier-1
        "2026-12-18,09:52:27,daily_rebound_3m_scanner,3분봉 단타,0072523,115440,우리넷,SELL,50,14000\n"
        # 4) Closed trade matched via Tier-1 (single buy & sell)
        "2026-12-18,10:00:00,daily_rebound_3m_scanner,3분봉 단타,0080001,005930,삼성전자,BUY,20,70000\n"
        "2026-12-18,10:15:00,daily_rebound_3m_scanner,3분봉 단타,0080002,005930,삼성전자,SELL,20,71500\n"
        # 5) Split buy + split sell fully liquidated (4 executions -> 1 completed row!)
        "2026-12-18,10:20:00,daily_rebound_3m_scanner,3분봉 단타,0081001,005380,현대차,BUY,6,200000\n"
        "2026-12-18,10:25:00,daily_rebound_3m_scanner,3분봉 단타,0081002,005380,현대차,BUY,4,210000\n"
        "2026-12-18,10:40:00,daily_rebound_3m_scanner,3분봉 단타,0081003,005380,현대차,SELL,5,215000\n"
        "2026-12-18,10:50:00,daily_rebound_3m_scanner,3분봉 단타,0081004,005380,현대차,SELL,5,225000\n"
        # 6) Strategy entry at 11:00:00 -> Kiwoom execution at 11:02:30 (150s diff > 60s) must NOT match!
        "2026-12-18,11:00:00,daily_rebound_3m_scanner,3분봉 단타,LOCAL_LATE,000660,SK하이닉스,BUY,10,200000\n",
        encoding="utf-8-sig",
    )

    missing_dirs = {
        "daily_rebound_3m_scanner": tmp_path / "no_rebound",
        "weekly_box_master": tmp_path / "no_weekly",
        "geobukseon_line": tmp_path / "no_geobuk",
    }

    holdings = [
        # 우리넷: remaining 50주 owned by daily_rebound_3m_scanner (100 bought - 50 sold)
        {
            "ticker": "115440",
            "name": "우리넷",
            "qty": 50,
            "tradable_qty": 50,
            "avg_price": 12740.0,
            "current_price": 13900.0,
            "purchase_amount_krw": 637_000,
            "eval_amount_krw": 695_000,
            "unrealized_pnl_krw": 58_000,
            "unrealized_pnl_pct": 9.11,
            "weight_pct": 1.38,
        },
        # 비인가 수동매매 보유 종목 (원장 없음)
        {
            "ticker": "035720",
            "name": "카카오",
            "qty": 10,
            "tradable_qty": 10,
            "avg_price": 50_000.0,
            "current_price": 48_000.0,
            "purchase_amount_krw": 500_000,
            "eval_amount_krw": 480_000,
            "unrealized_pnl_krw": -20_000,
            "unrealized_pnl_pct": -4.0,
            "weight_pct": 0.96,
        },
    ]

    api_execs = [
        {"date": as_of, "exec_time": "09:41:46", "ord_no": "0063651", "ticker": "115440", "name": "우리넷", "side": "BUY", "cntr_qty": 60, "exec_price": 12700.0, "exec_amount_krw": 762_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "09:45:35", "ord_no": "0063652", "ticker": "115440", "name": "우리넷", "side": "BUY", "cntr_qty": 40, "exec_price": 12800.0, "exec_amount_krw": 512_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "09:52:27", "ord_no": "72523", "ticker": "115440", "name": "우리넷", "side": "SELL", "cntr_qty": 50, "exec_price": 14000.0, "exec_amount_krw": 700_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:00:00", "ord_no": "80001", "ticker": "005930", "name": "삼성전자", "side": "BUY", "cntr_qty": 20, "exec_price": 70000.0, "exec_amount_krw": 1_400_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:15:00", "ord_no": "80002", "ticker": "005930", "name": "삼성전자", "side": "SELL", "cntr_qty": 20, "exec_price": 71500.0, "exec_amount_krw": 1_430_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:20:00", "ord_no": "81001", "ticker": "005380", "name": "현대차", "side": "BUY", "cntr_qty": 6, "exec_price": 200000.0, "exec_amount_krw": 1_200_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:25:00", "ord_no": "81002", "ticker": "005380", "name": "현대차", "side": "BUY", "cntr_qty": 4, "exec_price": 210000.0, "exec_amount_krw": 840_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:40:00", "ord_no": "81003", "ticker": "005380", "name": "현대차", "side": "SELL", "cntr_qty": 5, "exec_price": 215000.0, "exec_amount_krw": 1_075_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "10:50:00", "ord_no": "81004", "ticker": "005380", "name": "현대차", "side": "SELL", "cntr_qty": 5, "exec_price": 225000.0, "exec_amount_krw": 1_125_000, "status": "체결", "is_filled": True},
        # Outside ±60s window (150s later) -> MUST NOT match Tier-2 -> flagged as unauthorized!
        {"date": as_of, "exec_time": "11:02:30", "ord_no": "0099991", "ticker": "000660", "name": "SK하이닉스", "side": "BUY", "cntr_qty": 10, "exec_price": 200000.0, "exec_amount_krw": 2_000_000, "status": "체결", "is_filled": True},
        # Completely manual buy & sell -> unauthorized
        {"date": as_of, "exec_time": "13:00:00", "ord_no": "0099992", "ticker": "035720", "name": "카카오", "side": "BUY", "cntr_qty": 20, "exec_price": 50000.0, "exec_amount_krw": 1_000_000, "status": "체결", "is_filled": True},
        {"date": as_of, "exec_time": "13:30:00", "ord_no": "0099993", "ticker": "035720", "name": "카카오", "side": "SELL", "cntr_qty": 10, "exec_price": 47000.0, "exec_amount_krw": 470_000, "status": "체결", "is_filled": True},
    ]

    strat_ov = ad.collect_strategy_ledgers(
        as_of_date=as_of,
        account_holdings=holdings,
        strategy_dirs=missing_dirs,
        synced_ledgers_dir=synced_dir,
    )
    by_s = {s["key"]: s for s in strat_ov["strategies"]}
    # Synced ledger marks daily_rebound_3m_scanner connected even without local folder!
    assert by_s["daily_rebound_3m_scanner"]["connected"] is True
    assert by_s["daily_rebound_3m_scanner"]["allocated_capital_krw"] == 10_000_000

    r10 = ad.build_recent_10d_trades(
        as_of_date=as_of,
        api_executions=api_execs,
        cached_executions=[],
        strategy_overview=strat_ov,
        trading_days=10,
    )
    by_ord = {ad._norm_order_no_key(t["ord_no"]): t for t in r10["trades"] if t.get("ord_no")}
    # Tier 1 matches
    assert by_ord["63651"]["strategy_key"] == "daily_rebound_3m_scanner"
    assert by_ord["63651"]["match_tier"] == "tier1_ord_no"
    assert by_ord["72523"]["strategy_key"] == "daily_rebound_3m_scanner"
    assert by_ord["72523"]["match_tier"] == "tier1_ord_no"
    # Tier 2 match (±35s <= 60s)
    assert by_ord["63652"]["strategy_key"] == "daily_rebound_3m_scanner"
    assert by_ord["63652"]["match_tier"] == "tier2_composite_60s"
    # 150s diff (> 60s) -> fails Tier 2 -> unauthorized!
    assert by_ord["99991"]["strategy_key"] == "unauthorized"
    assert by_ord["99991"]["is_unauthorized"] is True
    assert by_ord["99993"]["strategy_key"] == "unauthorized"
    # Unauthorized realized PnL (-30,000) excluded from authorized realized_pnl_krw!
    assert r10["unauthorized_realized_pnl_krw"] == -30_000
    assert r10["realized_pnl_krw"] == (63_000 + 30_000 + 160_000)  # 우리넷 + 삼성전자 + 현대차

    # Completed 10-day trades verification (Table 2: ONLY fully liquidated stocks, 1 row per stock/cycle)
    completed = ad.build_completed_10d_trades(
        account_holdings=holdings,
        recent_trades=r10["trades"],
        all_executions_history=api_execs,
        strategy_overview=strat_ov,
        window_start=r10["window_start"],
        window_end=r10["window_end"],
    )
    # 보유 중인 우리넷(50주)·카카오(10주) 및 매수만 있는 SK하이닉스는 2번 표에서 제외 -> 삼성전자·현대차 2종목만!
    assert completed["total_count"] == 2
    comp_by_tk = {r["ticker"]: r for r in completed["rows"]}
    assert set(comp_by_tk.keys()) == {"005930", "005380"}

    # 삼성전자: 단건 매수/매도 청산 완료 1줄
    samsung_c = comp_by_tk["005930"]
    assert samsung_c["buy_qty"] == 20 and samsung_c["sell_qty"] == 20
    assert samsung_c["realized_pnl_krw"] == 30_000
    assert samsung_c["realized_pnl_pct"] == pytest.approx(2.14)
    assert samsung_c["status"] == "매매완료"

    # 현대차: 2회 분할매수(avg 204,000 / 10주) + 2회 분할매도(avg 220,000 / 10주) -> 1줄 요약
    hyundai_c = comp_by_tk["005380"]
    assert hyundai_c["buy_count"] == 2 and hyundai_c["buy_qty"] == 10
    assert hyundai_c["buy_avg_price"] == pytest.approx(204_000.0)
    assert hyundai_c["sell_count"] == 2 and hyundai_c["sell_qty"] == 10
    assert hyundai_c["sell_avg_price"] == pytest.approx(220_000.0)
    assert hyundai_c["realized_pnl_krw"] == 160_000
    assert hyundai_c["realized_pnl_pct"] == pytest.approx(7.84)
    assert hyundai_c["status"] == "매매완료"

    # Unified helper still detects unauthorized holdings cleanly
    unified = ad.build_unified_trade_summary(
        account_holdings=holdings,
        recent_trades=r10["trades"],
        all_executions_history=api_execs,
        strategy_overview=strat_ov,
    )
    assert unified["unauthorized_holdings_count"] == 1
    assert unified["unauthorized_unrealized_pnl_krw"] == -20_000

    # Render HTML and verify layout separation + all required elements
    html_out = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 50_100_000,
            "cash_krw": 48_925_000,
            "deposit_krw": 48_925_000,
            "d2_deposit_krw": 48_925_000,
            "total_purchase_krw": 1_137_000,
            "total_eval_krw": 1_175_000,
            "total_unrealized_pnl_krw": 38_000,
            "total_unrealized_pnl_pct": 3.34,
            "holdings": holdings,
            "holdings_count": 2,
        },
        today_executions=api_execs,
        equity_history=[],
        all_executions_history=api_execs,
        chart_data_uri="data:image/png;base64,AAAA",
        as_of_date=as_of,
        generated_at_kst="2026-12-18 15:35:00 KST",
        strategy_overview=strat_ov,
        recent_10d_summary=r10,
        unified_summary=unified,
        completed_10d_summary=completed,
    )
    assert 'id="unauthorized-warning-banner"' in html_out
    assert 'id="section-unified-summary"' not in html_out
    assert "[경고] 비인가 수동매매 감지" in html_out
    assert "10,000,000원" in html_out
    assert "50,000,000원" in html_out
    assert "5개 전략 합계·수익률 집계 제외" in html_out

    # 1번 표(현재 보유) vs 2번 표(매매완료) 중복 없음 검증
    s1 = html_out[html_out.index('id="section-holdings"'):html_out.index('id="section-recent-10d"')]
    s2 = html_out[html_out.index('id="section-recent-10d"'):html_out.index('id="section-strategies"')]
    assert "우리넷" in s1 and "카카오" in s1
    assert "삼성전자" not in s1 and "현대차" not in s1
    assert "우리넷" not in s2 and "카카오" not in s2 and "SK하이닉스" not in s2
    assert "삼성전자" in s2 and "현대차" in s2
    assert "2회 분할 평균" in s2
    assert "+160,000원 (+7.84%)" in s2
    assert "<span class='pill-done'>매매완료</span>" in s2
    # 2번 표 데스크톱 tbody에 정확히 2줄만 존재 (종목당 1줄)
    tbody_s2 = s2[s2.index("<tbody>"):s2.index("</tbody>")]
    assert tbody_s2.count("<tr class='trade-item") == 2


def test_table2_shows_empty_message_when_only_held_stocks_exist(tmp_path: Path) -> None:
    """분할매도 후 잔여 보유 종목만 있을 때 1번 표에만 표시되고 2번 표는 매매완료 0건 안내 문구 표시."""
    as_of = "2026-12-18"
    holdings = [
        {
            "ticker": "115440",
            "name": "우리넷",
            "qty": 59,
            "tradable_qty": 59,
            "avg_price": 12764.0,
            "current_price": 13880.0,
            "purchase_amount_krw": 753_047,
            "eval_amount_krw": 818_920,
            "unrealized_pnl_krw": 58_745,
            "unrealized_pnl_pct": 7.80,
            "weight_pct": 1.63,
        }
    ]
    execs = [
        {"date": as_of, "exec_time": "09:41:46", "ord_no": "0063651", "ticker": "115440", "name": "우리넷", "side": "BUY", "qty": 117, "exec_price": 12764.0, "exec_amount_krw": 1_493_388, "status": "체결"},
        {"date": as_of, "exec_time": "09:52:27", "ord_no": "0072523", "ticker": "115440", "name": "우리넷", "side": "SELL", "qty": 58, "exec_price": 14090.0, "exec_amount_krw": 817_220, "status": "체결"},
    ]
    html_out = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 50_128_598,
            "cash_krw": 49_314_176,
            "deposit_krw": 50_000_000,
            "d2_deposit_krw": 50_000_000,
            "total_purchase_krw": 753_047,
            "total_eval_krw": 818_920,
            "total_unrealized_pnl_krw": 58_745,
            "total_unrealized_pnl_pct": 7.80,
            "holdings": holdings,
            "holdings_count": 1,
        },
        today_executions=execs,
        equity_history=[],
        all_executions_history=execs,
        chart_data_uri="data:image/png;base64,AAAA",
        as_of_date=as_of,
        generated_at_kst="2026-12-18 21:35:00 KST",
        strategy_overview=None,
    )
    assert 'id="section-unified-summary"' not in html_out
    s1 = html_out[html_out.index('id="section-holdings"'):html_out.index('id="section-recent-10d"')]
    s2 = html_out[html_out.index('id="section-recent-10d"'):html_out.index('id="section-daily-equity"')]
    s4 = html_out[html_out.index('id="section-daily-equity"'):html_out.index('id="section-cumulative-ledger"')]
    s5 = html_out[html_out.index('id="section-cumulative-ledger"'):]
    assert "우리넷" in s1
    assert "59주" in s1
    assert "<th>매수 기준 (조건식)</th>" in s1
    assert "미확인 (비인가 수동매매)" in s1
    assert "2. 최근 10일간 매매완료 종목 (0종목)" in s2
    assert "최근 10일간 매매완료된 종목이 없습니다." in s2
    assert "우리넷" not in s2
    # 4번 그래프 제거 및 5번 보유 중 종목 제외 검증
    assert "<div class='chart-box'>" not in s4
    assert "최근 30영업일 내 매매 발생 일자가 없습니다." in s4
    assert "완결된 누적 체결 내역이 없습니다." in s5
    assert "우리넷" not in s5


def test_sections_1_4_5_buy_criteria_no_chart_traded_days_only_and_completed_cumulative_ledger(
    tmp_path: Path,
) -> None:
    """
    1번 매수 기준(조건식) 표시(명시 사유 우선 + 전략 기본 조건식 fallback),
    4번 차트 제거 및 매매 0건 일자 생략,
    5번 보유 중 종목 제외·완결 거래만 핵심 5개 컬럼(이익가·손절가 포함) 표시 검증.
    """
    import json

    as_of = "2026-12-18"
    ymd = "20261218"

    # 1) daily_rebound_3m_scanner:
    #    - 005930(보유 중): mock_orders에 reason="M_PATTERN_BREAK" 기록 -> 명시 사유 우선 표시
    #    - 005380(전량 청산): closed_positions에 tp_price=225000, sl_price=195000 기록 -> 5번 이익가/손절가 표시
    d_rebound = tmp_path / "daily_rebound_3m_scanner"
    (d_rebound / "logs").mkdir(parents=True)
    (d_rebound / "logs" / "rebound_3m_positions.json").write_text(
        json.dumps(
            {
                "strategy_id": "daily_rebound_3m_scanner",
                "open_positions": {
                    "005930": {
                        "ticker": "005930",
                        "name": "삼성전자",
                        "qty": 30,
                        "entry_price": 70000.0,
                        "tp_price": 71050.0,
                        "sl_price": 68500.0,
                        "status": "OPEN",
                    }
                },
                "closed_positions": [
                    {
                        "ticker": "005380",
                        "name": "현대차",
                        "qty": 10,
                        "entry_price": 200000.0,
                        "tp_price": 225000.0,
                        "sl_price": 195000.0,
                        "status": "CLOSED",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d_rebound / "logs" / f"mock_orders_{ymd}.csv").write_text(
        "timestamp,trade_date,strategy_id,event_type,side,ticker,name,qty,price,order_amount_krw,order_no,status,reason,realized_pnl_krw,realized_pnl_pct\n"
        "2026-12-18 09:15:00,2026-12-18,daily_rebound_3m_scanner,BUY,BUY,005930,삼성전자,30,70000,2100000,001001,FILLED,M_PATTERN_BREAK,,\n"
        "2026-12-18 09:20:00,2026-12-18,daily_rebound_3m_scanner,BUY,BUY,005380,현대차,10,200000,2000000,001002,FILLED,M_PATTERN_BREAK,,\n"
        "2026-12-18 10:05:00,2026-12-18,daily_rebound_3m_scanner,EXIT,SELL,005380,현대차,10,220000,2200000,001003,FILLED,TP_HIT,200000,10.0\n",
        encoding="utf-8-sig",
    )

    # 2) weekly_box_master:
    #    - 000660(보유 중): 사유 필드 없음 -> 전략 대표 조건식("주간 박스 돌파 조건식") 자동 매핑
    d_weekly = tmp_path / "weekly_box_master"
    (d_weekly / "logs").mkdir(parents=True)
    (d_weekly / "logs" / "weekly_master_positions.json").write_text(
        json.dumps(
            {
                "strategy_id": "weekly_box_master",
                "positions": {
                    "000660": {"ticker": "000660", "name": "SK하이닉스", "qty": 10, "entry_price": 200000.0, "status": "OPEN"}
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 3) geobukseon_line:
    #    - 030530(보유 중): track="TRACK_A_BREAKOUT" -> 명시 진입 근거 표시
    #    - 043260(전량 청산): 목표 익절가/손절가 미기록, 실현 이익 +150,000 -> 5번 이익가에 실현 이익 +150,000원, 손절가 '-'
    d_geobuk = tmp_path / "geobukseon_line"
    (d_geobuk / "logs").mkdir(parents=True)
    (d_geobuk / "logs" / "geobukseon_positions.json").write_text(
        json.dumps(
            {
                "strategy_id": "geobukseon_line",
                "positions": [
                    {
                        "ticker": "030530",
                        "name": "원익홀딩스",
                        "remaining_qty": 50,
                        "entry_price": 30000.0,
                        "status": "OPEN",
                        "track": "TRACK_A_BREAKOUT",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    holdings = [
        {"ticker": "005930", "name": "삼성전자", "qty": 30, "tradable_qty": 30, "avg_price": 70000.0, "current_price": 71000.0, "purchase_amount_krw": 2_100_000, "eval_amount_krw": 2_130_000, "unrealized_pnl_krw": 30_000, "unrealized_pnl_pct": 1.43, "weight_pct": 4.2},
        {"ticker": "000660", "name": "SK하이닉스", "qty": 10, "tradable_qty": 10, "avg_price": 200000.0, "current_price": 202000.0, "purchase_amount_krw": 2_000_000, "eval_amount_krw": 2_020_000, "unrealized_pnl_krw": 20_000, "unrealized_pnl_pct": 1.0, "weight_pct": 4.0},
        {"ticker": "030530", "name": "원익홀딩스", "qty": 50, "tradable_qty": 50, "avg_price": 30000.0, "current_price": 31000.0, "purchase_amount_krw": 1_500_000, "eval_amount_krw": 1_550_000, "unrealized_pnl_krw": 50_000, "unrealized_pnl_pct": 3.33, "weight_pct": 3.1},
    ]

    all_execs = [
        # 2026-12-16: 성호전자 매수·매도 완결 (이익 +150,000, tp/sl 미기록)
        {"date": "2026-12-16", "exec_time": "09:30:00", "ord_no": "000901", "ticker": "043260", "name": "성호전자", "side": "BUY", "qty": 50, "exec_price": 30000.0, "exec_amount_krw": 1_500_000, "status": "체결"},
        {"date": "2026-12-16", "exec_time": "14:10:00", "ord_no": "000902", "ticker": "043260", "name": "성호전자", "side": "SELL", "qty": 50, "exec_price": 33000.0, "exec_amount_krw": 1_650_000, "status": "체결"},
        # 2026-12-18: 삼성전자(보유 중) + 현대차(완결, tp=225000, sl=195000)
        {"date": "2026-12-18", "exec_time": "09:15:00", "ord_no": "001001", "ticker": "005930", "name": "삼성전자", "side": "BUY", "qty": 30, "exec_price": 70000.0, "exec_amount_krw": 2_100_000, "status": "체결"},
        {"date": "2026-12-18", "exec_time": "09:20:00", "ord_no": "001002", "ticker": "005380", "name": "현대차", "side": "BUY", "qty": 10, "exec_price": 200000.0, "exec_amount_krw": 2_000_000, "status": "체결"},
        {"date": "2026-12-18", "exec_time": "10:05:00", "ord_no": "001003", "ticker": "005380", "name": "현대차", "side": "SELL", "qty": 10, "exec_price": 220000.0, "exec_amount_krw": 2_200_000, "status": "체결"},
    ]

    # 4번 일자별 기록: 12-14, 12-15, 12-17은 무매매(체결 0건) -> 생략! 12-16, 12-18만 표시되어야 함!
    equity_hist = [
        {"date": "2026-12-14", "total_equity_krw": 50_000_000, "cash_krw": 50_000_000, "total_purchase_krw": 0, "total_unrealized_pnl_krw": 0, "daily_change_krw": 0, "daily_change_pct": 0.0, "initial_capital_krw": 50_000_000, "cum_return_pct": 0.0, "holdings_count": 0},
        {"date": "2026-12-15", "total_equity_krw": 50_000_000, "cash_krw": 50_000_000, "total_purchase_krw": 0, "total_unrealized_pnl_krw": 0, "daily_change_krw": 0, "daily_change_pct": 0.0, "initial_capital_krw": 50_000_000, "cum_return_pct": 0.0, "holdings_count": 0},
        {"date": "2026-12-16", "total_equity_krw": 50_150_000, "cash_krw": 50_150_000, "total_purchase_krw": 0, "total_unrealized_pnl_krw": 0, "daily_change_krw": 150_000, "daily_change_pct": 0.30, "initial_capital_krw": 50_000_000, "cum_return_pct": 0.30, "holdings_count": 0},
        {"date": "2026-12-17", "total_equity_krw": 50_150_000, "cash_krw": 50_150_000, "total_purchase_krw": 0, "total_unrealized_pnl_krw": 0, "daily_change_krw": 0, "daily_change_pct": 0.0, "initial_capital_krw": 50_000_000, "cum_return_pct": 0.30, "holdings_count": 0},
        {"date": "2026-12-18", "total_equity_krw": 50_450_000, "cash_krw": 44_750_000, "total_purchase_krw": 5_600_000, "total_unrealized_pnl_krw": 100_000, "daily_change_krw": 300_000, "daily_change_pct": 0.60, "initial_capital_krw": 50_000_000, "cum_return_pct": 0.90, "holdings_count": 3},
    ]

    strat_ov = ad.collect_strategy_ledgers(
        as_of_date=as_of,
        account_holdings=holdings,
        strategy_dirs={
            "daily_rebound_3m_scanner": d_rebound,
            "weekly_box_master": d_weekly,
            "geobukseon_line": d_geobuk,
        },
        synced_ledgers_dir=tmp_path / "empty_ledgers",
    )

    html_out = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 50_450_000,
            "cash_krw": 44_750_000,
            "deposit_krw": 44_750_000,
            "d2_deposit_krw": 44_750_000,
            "total_purchase_krw": 5_600_000,
            "total_eval_krw": 5_700_000,
            "total_unrealized_pnl_krw": 100_000,
            "total_unrealized_pnl_pct": 1.79,
            "holdings": holdings,
            "holdings_count": 3,
        },
        today_executions=[e for e in all_execs if e["date"] == as_of],
        equity_history=equity_hist,
        all_executions_history=all_execs,
        chart_data_uri="data:image/png;base64,SHOULD_NOT_APPEAR",
        as_of_date=as_of,
        generated_at_kst="2026-12-18 21:55:00 KST",
        strategy_overview=strat_ov,
    )

    s1 = html_out[html_out.index('id="section-holdings"'):html_out.index('id="section-recent-10d"')]
    s4 = html_out[html_out.index('id="section-daily-equity"'):html_out.index('id="section-cumulative-ledger"')]
    s5 = html_out[html_out.index('id="section-cumulative-ledger"'):]

    # [검증 1] 1번 현재 보유 종목: 3개 전략 + 매수 기준(명시 사유 우선 / 기본 조건식 fallback)
    assert "<th>매수 기준 (조건식)</th>" in s1
    assert "M_PATTERN_BREAK" in s1
    assert "주간 박스 돌파 조건식" in s1
    assert "TRACK_A_BREAKOUT" in s1

    # [검증 2] 4번 최근 30영업일 일자별 결산: 그래프 완전 제거 + 무매매 일자 생략(12-16, 12-18만 표시)
    assert "data:image/png;base64," not in html_out
    assert "<div class='chart-box'>" not in s4
    assert "매매 발생일 2일" in s4
    assert "2026-12-18" in s4 and "2026-12-16" in s4
    assert "2026-12-14" not in s4
    assert "2026-12-15" not in s4
    assert "2026-12-17" not in s4

    # [검증 3] 5번 누적 체결 원장: 보유 중 종목(삼성전자·SK하이닉스·원익홀딩스) 제외, 완결 거래 2건(현대차·성호전자)만 핵심 5개 컬럼 표시
    for hdr in ("<th>종목명 (코드)</th>", "<th>매수 가격 / 수량</th>", "<th>매도 가격 / 수량</th>", "<th>이익가</th>", "<th>손절가</th>"):
        assert hdr in s5
    assert "<th>주문번호</th>" not in s5
    assert "삼성전자" not in s5 and "SK하이닉스" not in s5 and "원익홀딩스" not in s5
    assert "현대차" in s5 and "성호전자" in s5
    # 현대차: 목표 익절가 225,000원 & 손절 기준가 195,000원
    assert "225,000원" in s5 and "목표 익절가" in s5
    assert "195,000원" in s5 and "손절 기준가" in s5
    # 성호전자: 목표 익절가 미기록 -> 실현 이익 +150,000원 표시
    assert "+150,000원" in s5 and "실현 이익" in s5
    tbody_s5 = s5[s5.index("<tbody>"):s5.index("</tbody>")]
    assert tbody_s5.count("<tr>") == 2


def test_dashboard_strategy_limits_fallback_no_file_not_found(tmp_path: Path) -> None:
    """strategy_limits.json 부재 시에도 FileNotFoundError 없이 내장 기본값(10M) 로드 검증."""
    limits, src = ad.load_dashboard_strategy_limits(limits_path=tmp_path / "does_not_exist.json")
    assert limits["total_capital_krw"] == 50_000_000
    assert limits["strategies"]["daily_rebound_3m_scanner"]["strategy_budget"] == 10_000_000
    assert limits["strategies"]["weekly_box_master"]["strategy_budget"] == 10_000_000
    assert limits["strategies"]["geobukseon_line"]["strategy_budget"] == 10_000_000
    assert src != ""


def test_sync_github_ledgers_skips_in_pytest_and_github_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest 및 GITHUB_ACTIONS=true 환경에서는 외부 다운로드를 건너뛰어야 한다."""
    called = False

    class _FailSession:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal called
            called = True
            raise AssertionError("Should not perform HTTP request when skipped")

    res_pytest = ad.sync_github_ledgers(ledgers_dir=tmp_path, session=_FailSession())
    assert res_pytest["skipped"] is True
    assert called is False

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert ad._should_skip_github_ledger_sync() is True


def test_sync_github_ledgers_downloads_atomically_and_fallbacks_on_404_or_error(
    tmp_path: Path,
) -> None:
    """강제 동기화 시 ?t= 쿼리/5초 타임아웃 적용, 원자적 저장, 404/네트워크 오류 시 기존 파일 보존 검증."""
    # 기존 로컬 파일 준비 (404/네트워크 오류 시 유지되어야 함)
    existing_weekly = tmp_path / "weekly_box_master.csv"
    existing_weekly.write_text("date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n", encoding="utf-8-sig")
    existing_rebound = tmp_path / "daily_rebound_3m_scanner.csv"
    existing_rebound.write_text("LOCAL_KEEP\n", encoding="utf-8-sig")

    seen_calls: list[tuple[str, float]] = []

    class _MockResp:
        def __init__(self, status_code: int, content: bytes = b"") -> None:
            self.status_code = status_code
            self.content = content

    class _MockSession:
        def get(self, url: str, *, timeout: float, headers: dict[str, str] | None = None) -> Any:
            seen_calls.append((url, timeout))
            if "geobukseon_line.csv" in url:
                csv_body = (
                    "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n"
                    "2026-12-18,09:41:46,geobukseon_line,거북선 라인,0063651,115440,우리넷,BUY,117,12765\n"
                ).encode("utf-8-sig")
                return _MockResp(200, csv_body)
            if (
                "weekly_box_master.csv" in url
                or "hidden_stock_rotation_v2_c085.csv" in url
                or "daily_7signal_b2.csv" in url
            ):
                return _MockResp(404, b"404: Not Found")
            raise ad.requests.ConnectionError("network down")

    res = ad.sync_github_ledgers(
        ledgers_dir=tmp_path,
        session=_MockSession(),
        force=True,
    )
    assert res["skipped"] is False
    assert res["files"]["geobukseon_line.csv"] == "synced"
    assert res["files"]["weekly_box_master.csv"] == "fallback_http_404"
    assert res["files"]["hidden_stock_rotation_v2_c085.csv"] == "fallback_http_404"
    assert res["files"]["daily_7signal_b2.csv"] == "fallback_http_404"
    assert res["files"]["daily_rebound_3m_scanner.csv"].startswith("fallback_error:")

    assert len(seen_calls) == 5
    for url, timeout in seen_calls:
        assert url.startswith(ad.GITHUB_RAW_LEDGERS_BASE_URL)
        assert "?t=" in url
        assert timeout == 5.0

    # geobukseon_line.csv는 정상 저장, 기존 2개 파일은 손상 없이 유지, 임시 파일 미잔존
    assert (tmp_path / "geobukseon_line.csv").exists()
    assert "우리넷" in (tmp_path / "geobukseon_line.csv").read_text(encoding="utf-8-sig")
    assert existing_weekly.read_text(encoding="utf-8-sig").startswith("date,time,")
    assert existing_rebound.read_text(encoding="utf-8-sig") == "LOCAL_KEEP\n"
    assert list(tmp_path.glob("*.tmp")) == []


def test_collect_strategy_ledgers_reconciles_synced_csv_over_stale_empty_positions_json(
    tmp_path: Path,
) -> None:
    """로컬 geobukseon_positions.json이 비어 있는 구버전이어도 synced ledgers/geobukseon_line.csv로 보유 종목 귀속."""
    d_geobuk = tmp_path / "geobukseon_line"
    (d_geobuk / "logs").mkdir(parents=True)
    (d_geobuk / "logs" / "geobukseon_positions.json").write_text(
        '{"strategy_id": "geobukseon_line_v1", "updated_at": "2026-12-17T18:40:00", "positions": []}',
        encoding="utf-8",
    )
    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)
    (synced_dir / "geobukseon_line.csv").write_text(
        "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n"
        "2026-12-18,09:41:46,geobukseon_line,거북선 라인,0063651,115440,우리넷,BUY,117,12765\n"
        "2026-12-18,09:52:27,geobukseon_line,거북선 라인,0072523,115440,우리넷,SELL,58,14070\n",
        encoding="utf-8-sig",
    )

    holdings = [
        {
            "ticker": "115440",
            "name": "우리넷",
            "qty": 59,
            "tradable_qty": 59,
            "avg_price": 12764.0,
            "current_price": 13880.0,
            "purchase_amount_krw": 753_047,
            "eval_amount_krw": 818_920,
            "unrealized_pnl_krw": 58_746,
            "unrealized_pnl_pct": 7.80,
            "weight_pct": 1.63,
        }
    ]
    ov = ad.collect_strategy_ledgers(
        as_of_date="2026-12-19",
        account_holdings=holdings,
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": d_geobuk,
        },
        synced_ledgers_dir=synced_dir,
    )
    assert ov["ticker_to_strategy_keys"]["115440"] == ["geobukseon_line"]
    assert ov["ticker_to_strategies"]["115440"] == [("거북선 라인", "pill-strat-geobuk")]
    geobuk_row = next(s for s in ov["strategies"] if s["key"] == "geobukseon_line")
    assert geobuk_row["open_positions_count"] == 1
    assert geobuk_row["open_names"] == ["우리넷(59주)"]


def test_github_actions_weekly_box_master_header_only_ledger_shows_connected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub Actions(모바일) 환경에서 로컬 positions.json 없이 헤더만 있는 weekly_box_master.csv도 '연결됨' 표시."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)
    header_only = "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\r\n"
    (synced_dir / "weekly_box_master.csv").write_text(header_only, encoding="utf-8-sig")
    (synced_dir / "daily_rebound_3m_scanner.csv").write_text(header_only, encoding="utf-8-sig")
    (synced_dir / "geobukseon_line.csv").write_text(
        header_only
        + "2026-12-18,09:41:46,geobukseon_line,거북선 라인,0063651,115440,우리넷,BUY,117,12765\r\n",
        encoding="utf-8-sig",
    )

    ov = ad.collect_strategy_ledgers(
        as_of_date="2026-12-20",
        account_holdings=[],
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": tmp_path / "no_geobuk",
        },
        synced_ledgers_dir=synced_dir,
    )
    by_key = {s["key"]: s for s in ov["strategies"]}
    assert by_key["weekly_box_master"]["connected"] is True
    assert by_key["weekly_box_master"]["today_buys"] == 0
    assert by_key["weekly_box_master"]["today_sells"] == 0
    assert by_key["weekly_box_master"]["updated_at"] == "원장동기화"
    assert by_key["daily_rebound_3m_scanner"]["connected"] is True
    assert by_key["geobukseon_line"]["connected"] is True

    html = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****",
            "total_equity_krw": 50_000_000,
            "cash_krw": 50_000_000,
            "total_purchase_krw": 0,
            "total_eval_krw": 0,
            "total_unrealized_pnl_krw": 0,
            "total_unrealized_pnl_pct": 0.0,
            "holdings": [],
        },
        today_executions=[],
        equity_history=[],
        all_executions_history=[],
        chart_data_uri="",
        as_of_date="2026-12-20",
        generated_at_kst="2026-12-20 15:35:00 KST",
        strategy_overview=ov,
    )
    weekly_idx = html.index("weekly_box_master")
    weekly_row_slice = html[weekly_idx : weekly_idx + 350]
    assert "<span class='pill-ok'>연결됨</span>" in weekly_row_slice
    assert "로컬미연결" not in weekly_row_slice


def test_github_actions_missing_or_corrupted_synced_ledger_shows_disconnected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """표준 원장 CSV가 없거나 0바이트/헤더 손상 상태일 때는 미연결 경고를 유지해야 한다."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)
    # daily_rebound_3m_scanner.csv -> 0바이트 빈 파일
    (synced_dir / "daily_rebound_3m_scanner.csv").write_bytes(b"")
    # weekly_box_master.csv -> 손상된 헤더 (10컬럼 표준 헤더 누락)
    (synced_dir / "weekly_box_master.csv").write_text("bad_col1,bad_col2\n1,2\n", encoding="utf-8-sig")
    # geobukseon_line.csv -> 파일 미존재

    ov = ad.collect_strategy_ledgers(
        as_of_date="2026-12-20",
        account_holdings=[],
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": tmp_path / "no_geobuk",
        },
        synced_ledgers_dir=synced_dir,
    )
    by_key = {s["key"]: s for s in ov["strategies"]}
    assert by_key["daily_rebound_3m_scanner"]["connected"] is False
    assert by_key["weekly_box_master"]["connected"] is False
    assert by_key["geobukseon_line"]["connected"] is False


def test_mobile_cache_meta_freshness_badges_and_scrollable_tables(tmp_path: Path) -> None:
    """모바일 캐시 방지 메타태그, 최종 생성 시각(HH:MM KST)/최신 원장 기준일 배지, 테이블 비숨김(overflow-x:auto) 검증."""
    holdings = [
        {
            "ticker": "354320",
            "name": "알멕",
            "qty": 62,
            "tradable_qty": 62,
            "avg_price": 52719.0,
            "current_price": 51200.0,
            "purchase_amount_krw": 3_268_578,
            "eval_amount_krw": 3_174_400,
            "unrealized_pnl_krw": -94_178,
            "unrealized_pnl_pct": -2.88,
            "weight_pct": 6.36,
        }
    ]
    execs = [
        {
            "date": "2026-12-21",
            "exec_time": "09:25:08",
            "ord_no": "0050695",
            "ticker": "203650",
            "name": "드림시큐리티",
            "side": "BUY",
            "qty": 734,
            "exec_price": 4478.0,
            "exec_amount_krw": 3_286_852,
            "status": "체결",
        },
        {
            "date": "2026-12-21",
            "exec_time": "09:50:53",
            "ord_no": "0076736",
            "ticker": "203650",
            "name": "드림시큐리티",
            "side": "SELL",
            "qty": 734,
            "exec_price": 4253.0,
            "exec_amount_krw": 3_121_702,
            "status": "체결",
        },
    ]
    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)
    (synced_dir / "geobukseon_line.csv").write_text(
        "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n"
        "2026-12-21,09:25:07,geobukseon_line,거북선 라인,0050695,203650,드림시큐리티,BUY,734,4470\n"
        "2026-12-21,09:50:52,geobukseon_line,거북선 라인,0076736,203650,드림시큐리티,SELL,734,4255\n",
        encoding="utf-8-sig",
    )
    ov = ad.collect_strategy_ledgers(
        as_of_date="2026-12-22",
        account_holdings=holdings,
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": tmp_path / "no_geobuk",
            "hidden_stock_rotation_v2_c085": tmp_path / "no_hidden",
        },
        synced_ledgers_dir=synced_dir,
    )
    html_out = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 49_896_431,
            "cash_krw": 45_840_578,
            "deposit_krw": 50_000_000,
            "d2_deposit_krw": 45_840_578,
            "total_purchase_krw": 3_268_578,
            "total_eval_krw": 3_174_400,
            "total_unrealized_pnl_krw": -94_178,
            "total_unrealized_pnl_pct": -2.88,
            "holdings": holdings,
            "holdings_count": 1,
        },
        today_executions=[],
        equity_history=[
            {
                "date": "2026-12-22",
                "total_equity_krw": 49_896_431,
                "cash_krw": 45_840_578,
                "total_purchase_krw": 3_268_578,
                "total_unrealized_pnl_krw": -94_178,
                "daily_change_krw": 0,
                "daily_change_pct": 0.0,
                "initial_capital_krw": 50_000_000,
                "cum_return_pct": -0.21,
                "holdings_count": 1,
            }
        ],
        all_executions_history=execs,
        chart_data_uri="",
        as_of_date="2026-12-22",
        generated_at_kst="2026-12-22 15:45:12 KST",
        strategy_overview=ov,
    )

    # 1) <head> 내 모바일 브라우저 캐시 방지 메타태그 3종 검증
    head_html = html_out[: html_out.index("</head>")]
    assert '<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">' in head_html
    assert '<meta http-equiv="Pragma" content="no-cache">' in head_html
    assert '<meta http-equiv="Expires" content="0">' in head_html

    # 2) 상단 최종 생성 시각(YYYY-MM-DD HH:MM KST) & 최신 원장 기준일 배지 검증
    assert 'id="badge-generated-at"' in html_out
    assert "최종 생성 시각: 2026-12-22 15:45 KST" in html_out
    assert 'id="badge-latest-ledger-date"' in html_out
    # 2026-12-22에는 원장 체결이 없고 최신 원장 거래는 2026-12-21 -> 최신 원장 기준일 정확 표시
    assert "최신 원장 기준일: 2026-12-21" in html_out

    # 3) 모바일 @media CSS에서 보유종목/매매기록 테이블 display:none 숨김 제거 및 overflow-x: auto 보장 검증
    media_idx = html_out.index("@media (max-width: 768px)")
    style_end = html_out.index("</style>")
    media_css = html_out[media_idx:style_end]
    assert ".desktop-only { display: none; }" not in media_css
    assert "overflow-x: auto;" in media_css
    assert "<div class='table-wrap desktop-only'" not in html_out
    assert "<div class='table-wrap' id='holdings-table-wrap'><table id='holdings-table'>" in html_out
    assert "<div class='table-wrap' id='trades-10d-table-wrap'><table id='trades-10d-table'>" in html_out


# =============================================================================
# 8. 7시그널 B2 (daily_7signal_b2) 전략 연동 · 매수/청산 기준 요약 · 원장/보유 분리 검증
# =============================================================================
def test_daily_7signal_b2_strategy_limits_and_registry(tmp_path: Path) -> None:
    """daily_7signal_b2(7시그널 B2) 등록·배정금(1,000만)·슬롯(5)·종목한도(200만)·원장 동기화 목록 검증."""
    limits, _ = ad.load_dashboard_strategy_limits(limits_path=ad.PROJECT_ROOT / "strategy_limits.json")
    s7 = limits["strategies"]["daily_7signal_b2"]
    assert s7["strategy_name"] == "7시그널 B2"
    assert s7["strategy_budget"] == 10_000_000
    assert s7["max_positions"] == 5
    assert s7["per_stock_limit"] == 2_000_000
    assert s7["fee_buffer_ratio"] == pytest.approx(0.995)

    # Fallback default (when file does not exist) also contains daily_7signal_b2
    fb_limits, _ = ad.load_dashboard_strategy_limits(limits_path=tmp_path / "missing.json")
    assert fb_limits["strategies"]["daily_7signal_b2"]["strategy_budget"] == 10_000_000
    assert fb_limits["strategies"]["daily_7signal_b2"]["max_positions"] == 5
    assert fb_limits["strategies"]["daily_7signal_b2"]["per_stock_limit"] == 2_000_000

    spec = next(s for s in ad.STRATEGY_REGISTRY if s["key"] == "daily_7signal_b2")
    assert spec["label"] == "7시그널 B2"
    assert spec["default_capital_krw"] == 10_000_000
    assert spec["synced_ledger_file"] == "daily_7signal_b2.csv"
    assert "Trend-D -15%" in spec["default_condition"]
    assert "daily_7signal_b2.csv" in ad.GITHUB_SYNC_LEDGER_FILES


def test_daily_7signal_b2_positions_ledger_buy_exit_summary_and_isolation(tmp_path: Path) -> None:
    """7시그널 B2 보유종목(TP1 완료·본절·고점-15% 트레일링), 10일 매매완료, 매수/청산 기준 요약, 비인가 분리 검증."""
    import json

    as_of = "2026-12-21"
    d_7sig = tmp_path / "daily_7signal_ensemble"
    (d_7sig / "state").mkdir(parents=True)
    (d_7sig / "logs").mkdir(parents=True)
    (d_7sig / "reports").mkdir(parents=True)

    (d_7sig / "state" / "positions_state.json").write_text(
        json.dumps(
            {
                "strategy_id": "daily_7signal_b2",
                "strategy_name": "7시그널 B2",
                "updated_at_kst": "2026-12-21 15:15:10 KST",
                "positions": {
                    "073490": {
                        "code": "073490",
                        "ticker": "073490",
                        "name": "LIG아큐버",
                        "status": "OPEN",
                        "qty": 100,
                        "remaining_qty": 100,
                        "buy_price": 10000.0,
                        "entry_price": 10000.0,
                        "entry_date": "2026-12-10",
                        "tp1_done": True,
                        "tp1_filled": True,
                        "tp1_price": 13000.0,
                        "peak_price": 14000.0,
                        "breakeven_locked": True,
                        "breakeven_price": 10000.0,
                        "peak_trail_active": True,
                        "peak_trailing_stop_price": 11900.0,
                        "active_stop_price": 11900.0,
                        "condition_name": "Preset B2 6중첩 [🔥파동] [6중첩+ 지수면제] Trend-D -15%",
                    }
                },
                "daily_realized_pnl_krw": {"2026-12-21": 180000.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d_7sig / "reports" / "daily_7signal_trader_20261221.md").write_text("# report\n", encoding="utf-8")

    synced_dir = tmp_path / "ledgers"
    synced_dir.mkdir(parents=True)
    (synced_dir / "daily_7signal_b2.csv").write_text(
        "date,time,strategy_id,strategy_name,ord_no,code,name,side,qty,price\n"
        # 보유 중 종목 (1차 매수 200주 -> +30% 100주 분할익절 -> 100주 잔여 보유)
        "2026-12-10,15:15:02,daily_7signal_b2,7시그널 B2,0071001,073490,LIG아큐버,BUY,200,10000\n"
        "2026-12-18,10:15:05,daily_7signal_b2,7시그널 B2,0071002,073490,LIG아큐버,SELL,100,13000\n"
        # 전량 청산 종목 (2번 표 매매완료 대상)
        "2026-12-15,15:15:04,daily_7signal_b2,7시그널 B2,0072001,006910,보성파워텍,BUY,200,10000\n"
        "2026-12-21,15:15:06,daily_7signal_b2,7시그널 B2,0072002,006910,보성파워텍,SELL,200,10900\n",
        encoding="utf-8-sig",
    )

    holdings = [
        {
            "ticker": "073490",
            "name": "LIG아큐버",
            "qty": 100,
            "tradable_qty": 100,
            "avg_price": 10000.0,
            "current_price": 13500.0,
            "purchase_amount_krw": 1_000_000,
            "eval_amount_krw": 1_350_000,
            "unrealized_pnl_krw": 350_000,
            "unrealized_pnl_pct": 35.0,
            "weight_pct": 2.7,
        },
        # 비인가 수동매매 보유 종목
        {
            "ticker": "035720",
            "name": "카카오",
            "qty": 10,
            "tradable_qty": 10,
            "avg_price": 50_000.0,
            "current_price": 49_000.0,
            "purchase_amount_krw": 500_000,
            "eval_amount_krw": 490_000,
            "unrealized_pnl_krw": -10_000,
            "unrealized_pnl_pct": -2.0,
            "weight_pct": 0.98,
        },
    ]
    api_execs = [
        {"date": "2026-12-15", "exec_time": "15:15:04", "ord_no": "0072001", "ticker": "006910", "name": "보성파워텍", "side": "BUY", "cntr_qty": 200, "exec_price": 10000.0, "exec_amount_krw": 2_000_000, "status": "체결", "is_filled": True},
        {"date": "2026-12-21", "exec_time": "15:15:06", "ord_no": "0072002", "ticker": "006910", "name": "보성파워텍", "side": "SELL", "cntr_qty": 200, "exec_price": 10900.0, "exec_amount_krw": 2_180_000, "status": "체결", "is_filled": True},
    ]

    ov = ad.collect_strategy_ledgers(
        as_of_date=as_of,
        account_holdings=holdings,
        strategy_dirs={
            "daily_rebound_3m_scanner": tmp_path / "no_rebound",
            "weekly_box_master": tmp_path / "no_weekly",
            "geobukseon_line": tmp_path / "no_geobuk",
            "hidden_stock_rotation_v2_c085": tmp_path / "no_hidden",
            "daily_7signal_b2": d_7sig,
        },
        synced_ledgers_dir=synced_dir,
    )
    by_k = {s["key"]: s for s in ov["strategies"]}
    s7_row = by_k["daily_7signal_b2"]
    assert s7_row["connected"] is True
    assert s7_row["label"] == "7시그널 B2"
    assert s7_row["allocated_capital_krw"] == 10_000_000
    assert s7_row["open_positions_count"] == 1
    assert s7_row["unrealized_pnl_krw"] == 350_000
    assert s7_row["today_realized_pnl_krw"] == 180_000
    assert s7_row["daily_report_name"] == "daily_7signal_trader_20261221.md"
    assert ov["ticker_to_strategy_keys"]["073490"] == ["daily_7signal_b2"]

    r10 = ad.build_recent_10d_trades(
        as_of_date=as_of,
        api_executions=api_execs,
        cached_executions=[],
        strategy_overview=ov,
        trading_days=10,
    )
    completed = ad.build_completed_10d_trades(
        account_holdings=holdings,
        recent_trades=r10["trades"],
        all_executions_history=api_execs,
        strategy_overview=ov,
        window_start=r10["window_start"],
        window_end=r10["window_end"],
    )
    assert completed["total_count"] == 1
    assert completed["rows"][0]["ticker"] == "006910"
    assert completed["rows"][0]["strategy_key"] == "daily_7signal_b2"
    assert completed["rows"][0]["realized_pnl_krw"] == 180_000

    html_out = ad.render_dashboard_html(
        account_summary={
            "account_no_masked": "8123****-01",
            "total_equity_krw": 50_520_000,
            "cash_krw": 48_680_000,
            "deposit_krw": 48_680_000,
            "d2_deposit_krw": 48_680_000,
            "total_purchase_krw": 1_500_000,
            "total_eval_krw": 1_840_000,
            "total_unrealized_pnl_krw": 340_000,
            "total_unrealized_pnl_pct": 22.67,
            "holdings": holdings,
            "holdings_count": 2,
        },
        today_executions=[e for e in api_execs if e["date"] == as_of],
        equity_history=[],
        all_executions_history=api_execs,
        chart_data_uri="",
        as_of_date=as_of,
        generated_at_kst="2026-12-21 15:35:00 KST",
        strategy_overview=ov,
        recent_10d_summary=r10,
        completed_10d_summary=completed,
    )
    assert "7시그널 B2" in html_out
    assert "pill-strat-7signal" in html_out
    assert 'id="unauthorized-warning-banner"' in html_out
    s1 = html_out[html_out.index('id="section-holdings"') : html_out.index('id="section-recent-10d"')]
    s2 = html_out[html_out.index('id="section-recent-10d"') : html_out.index('id="section-strategies"')]
    assert "LIG아큐버" in s1 and "보성파워텍" not in s1
    assert "Preset B2 6중첩" in s1
    assert "TP1 완료" in s1 and "본절잠금" in s1 and "피크트레일 11,900" in s1
    assert "보성파워텍" in s2 and "LIG아큐버" not in s2







