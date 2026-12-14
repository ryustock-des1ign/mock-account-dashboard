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

