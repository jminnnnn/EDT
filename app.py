# -*- coding: utf-8 -*-
"""DART 공시 스캐너 모음 - Streamlit 통합 대시보드.

아래 4개 도구를 탭으로 묶어 하나의 페이지에서 제공한다.
  1. 대주주 지분매수 스캐너 (기존 기능)
  2. 유상증자·전환사채(CB)/신주인수권부사채(BW) 스캐너
  3. 자사주 매입·처분·소각 스캐너
  4. 담보권자(대여업체) 거래이력 검색

실행:  streamlit run app.py
배포:  Streamlit Community Cloud + st.secrets 의 DART_API_KEY (README 참고)
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import buyback
import capital_raise
import config
import news_scraper
import pledgee_search
import stock_data
import surge_scanner
from analyzer import (
    BUY_CATEGORY_ORDER,
    ScanParams,
    run_scan,
    run_scan_for_companies,
    stake_timeline,
    stocks_with_transaction_type,
    to_excel,
)
from dart_client import DartClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s")

st.set_page_config(page_title="DART 공시 스캐너 모음", layout="wide")
st.markdown(
    """
    <style>
      html, body, [class*="st-"] { font-size: 11pt; }
      .news-card { border: 1px solid #dcdcdc; border-radius: 6px; padding: 10px 12px; margin-bottom: 8px; }
      .news-meta { color: #666; font-size: 10pt; }
      div[data-testid="stMetricValue"] { font-size: 18pt; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("DART 공시 스캐너 모음")
st.caption(
    "대주주 지분매수 · 유상증자/CB·BW · 자사주 매입·소각 · 담보권자 거래이력, "
    "네 가지 스캐너를 탭으로 모아 제공합니다. DART 원문 공시를 직접 파싱합니다."
)


# ──────────────────────────────────────────────────────────────────────────
# 캐시 (기업 고유번호·종목 마스터만 캐시. DART 원문/시세는 실행 시마다 조회)
# ──────────────────────────────────────────────────────────────────────────
@st.cache_resource(show_spinner=False)
def get_client(api_key: str) -> DartClient:
    return DartClient(api_key=api_key)


@st.cache_data(ttl=60 * 60 * 6, show_spinner=False)
def load_corp_master(api_key: str) -> pd.DataFrame:
    """전체 기업 고유번호(약 3천 종목). 하루 한 번 바뀌므로 6시간 캐시."""
    return get_client(api_key).corp_code_table()




@st.cache_data(ttl=60 * 60 * 6, show_spinner=False)
def load_ticker_master(markets: tuple) -> pd.DataFrame:
    """종목명/코드 검색용 KOSPI+KOSDAQ 전 종목 목록. DART API 키 없이도 조회 가능."""
    return stock_data.ticker_master(markets=markets)


def _resolve_api_key() -> str:
    """st.secrets 의 서버 공용 키를 우선 사용하고, 없으면 .env 값을 쓴다."""
    try:
        secret_key = str(st.secrets.get("DART_API_KEY", "")).strip()
    except Exception:
        secret_key = ""
    return secret_key or config.DART_API_KEY or ""


def resolve_corp_codes(api_key: str, target_rows: List[Dict]) -> List[Dict]:
    """검색 UI 에서 고른 (종목코드/종목명/시장) 목록에 DART corp_code 를 채운다."""
    corp_master = load_corp_master(api_key)
    resolved: List[Dict] = []
    missing: List[str] = []
    for row in target_rows:
        code = str(row["종목코드"]).zfill(6)
        hit = corp_master.loc[corp_master["stock_code"] == code]
        if hit.empty:
            missing.append(row["종목명"])
            continue
        resolved.append(
            {
                "corp_code": str(hit.iloc[0]["corp_code"]),
                "corp_name": str(hit.iloc[0]["corp_name"]) or row["종목명"],
                "stock_code": code,
                "시장": row["시장"],
            }
        )
    if missing:
        st.warning(f"DART 고유번호를 찾지 못해 제외된 종목: {', '.join(missing)}")
    return resolved


def company_search_ui(key_prefix: str, help_text: str = "") -> List[Dict]:
    """종목명/코드 검색 + 다중선택 UI. {'종목코드','종목명','시장'} 딕셔너리 목록 반환."""
    query = st.text_input(
        "종목명 또는 종목코드 검색", placeholder="예: 삼성전자 / 005930",
        key=f"{key_prefix}_query", help=help_text or None,
    )
    target_rows: List[Dict] = []
    if query.strip():
        try:
            master = load_ticker_master(("KOSPI", "KOSDAQ"))
            matches = stock_data.search_companies(query, master=master)
        except Exception as exc:
            matches = pd.DataFrame()
            st.caption(f"종목 검색 실패: {exc}")
        if matches.empty:
            st.caption("검색 결과가 없습니다.")
        else:
            labels = (matches["종목명"] + " (" + matches["종목코드"] + " · " + matches["시장"] + ")").tolist()
            label_to_row = dict(zip(labels, matches.to_dict("records")))
            picked = st.multiselect("분석할 종목 선택 (여러 개 가능)", labels, key=f"{key_prefix}_picked")
            target_rows = [label_to_row[p] for p in picked]
    if target_rows:
        st.caption(f"선택됨: {', '.join(r['종목명'] for r in target_rows)}")
    return target_rows


def date_range_ui(key_prefix: str, lookback_days: int = config.DEFAULT_LOOKBACK_DAYS):
    today = date.today()
    col_a, col_b = st.columns(2)
    with col_a:
        bgn = st.date_input("시작일", value=today - timedelta(days=lookback_days), key=f"{key_prefix}_bgn")
    with col_b:
        end = st.date_input("종료일", value=today, key=f"{key_prefix}_end")
    return bgn, end


# ──────────────────────────────────────────────────────────────────────────
# 사이드바 (도구 공통 설정)
# ──────────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("공용 설정")
    server_key = _resolve_api_key()
    if server_key:
        st.success("서버에 저장된 DART API 키를 사용합니다.")
        api_key = server_key
        with st.expander("다른 API 키 사용 (선택)"):
            override = st.text_input("OpenDART API 키 직접 입력", type="password", key="api_key_override")
        if override.strip():
            api_key = override.strip()
    else:
        st.warning("서버에 저장된 공용 키가 없습니다. 아래에 직접 입력하세요.")
        api_key = st.text_input(
            "OpenDART API 키", type="password", key="api_key_manual",
            help="opendart.fss.or.kr 에서 발급.",
        )

    st.divider()
    if st.button("전체 캐시 초기화", use_container_width=True):
        st.cache_data.clear()
        st.cache_resource.clear()
        for k in ("scan_ib", "scan_cr", "scan_bb", "scan_pg", "news"):
            st.session_state.pop(k, None)
        st.success("캐시를 비웠습니다.")

    st.divider()
    st.caption(
        "OpenDART 는 분당 1,000회 초과 시 IP 가 차단됩니다. 호출 간 지연과 재시도가 "
        "적용되어 있습니다. 여러 사람이 동시에 쓰면 API 호출 한도와 yfinance 요청 제한을 "
        "함께 나눠 쓰게 되니, 전체 시장 스캔은 몰리는 시간대를 피해 실행해주세요."
    )


tab_ib, tab_cr, tab_bb, tab_pg, tab_pa, tab_sg = st.tabs(
    ["대주주 지분매수 스캐너", "유상증자·CB/BW 스캐너", "자사주 매입·소각 스캐너",
     "담보권자 거래이력 검색", "주식담보대출 전체현황", "급등주 스크리너"]
)


# ══════════════════════════════════════════════════════════════════════════
# 탭 1: 대주주 지분매수 스캐너
# ══════════════════════════════════════════════════════════════════════════
with tab_ib:
    st.subheader("시가총액 조건 · 대주주 지분매수 스캐너")
    st.caption(
        "DART 지분공시(대량보유상황보고서 · 임원/주요주주 소유상황보고서) 원문을 파싱해 "
        "취득 단가·수량·지분율과 주식담보대출 현황을 정리합니다."
    )

    with st.expander("조회 조건", expanded=True):
        bgn, end = date_range_ui("ib")
        mode = st.radio(
            "분석 방식", ["시가총액 조건으로 전체 스캔", "특정 종목 지정"], key="ib_mode",
            help="'특정 종목 지정'을 선택하면 시가총액 조건과 무관하게 고른 종목만 분석합니다.",
        )

        target_rows: List[Dict] = []
        cap_limit_eok = int(config.MARKET_CAP_LIMIT / 1e8)
        markets: List[str] = ["KOSPI", "KOSDAQ"]
        max_corps: Optional[int] = None
        guarantee_onmarket_buy = False

        if mode == "특정 종목 지정":
            target_rows = company_search_ui("ib")
        else:
            cap_limit_eok = st.number_input(
                "시가총액 상한 (억 원)", min_value=100, max_value=100_000,
                value=int(config.MARKET_CAP_LIMIT / 1e8), step=500, key="ib_cap",
            )
            markets = st.multiselect("시장", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="ib_markets")
            unlimited_corps = st.checkbox(
                "전체 상장기업 대상 (제한 없음)", value=True, key="ib_unlimited",
                help="조건에 맞는 기업 전체의 공시 원문을 분석합니다. 대상이 많으면 시간이 오래 걸릴 수 있습니다.",
            )
            if not unlimited_corps:
                max_corps = int(st.number_input(
                    "원문 분석 최대 기업 수", min_value=1, value=60, step=10, key="ib_max_corps",
                    help="공시 원문을 한 건씩 내려받아 파싱하므로 값이 클수록 오래 걸립니다.",
                ))
            guarantee_onmarket_buy = st.checkbox(
                "장내매수 이력은 시가총액 조건 무시하고 무조건 포함 (느려짐)", value=False, key="ib_guarantee_onmarket",
                help="기본은 꺼져 있어 시가총액 조건을 만족하는 기업의 원문만 열어봐서 빠릅니다. 켜면 공시를 "
                "낸 기업 전체(대형주 포함)의 원문을 다 열어봐서, 장내매수 이력이 있는 기업은 시가총액과 "
                "무관하게 결과에 포함시킵니다 — 훨씬 오래 걸립니다.",
            )

        report_types = st.multiselect(
            "공시 종류", ["대량보유", "임원·주요주주"], default=["대량보유", "임원·주요주주"], key="ib_report_types",
        )
        buy_categories = st.multiselect("매수 유형 필터 (비우면 전체)", BUY_CATEGORY_ORDER, default=[], key="ib_buy_cat")
        min_amount_eok = st.number_input("최소 취득금액 (억 원)", min_value=0.0, value=0.0, step=0.5, key="ib_min_amt")
        include_pledge = st.checkbox("담보계약 파싱", value=True, key="ib_include_pledge")
        run_ib = st.button("스캔 실행", type="primary", use_container_width=True, key="ib_run")

    if run_ib:
        if not api_key:
            st.error("사이드바에서 OpenDART API 키를 입력하세요.")
        elif bgn > end:
            st.error("시작일이 종료일보다 늦습니다.")
        elif mode == "특정 종목 지정" and not target_rows:
            st.error("분석할 종목을 1개 이상 검색해 선택하세요.")
        else:
            progress_bar = st.progress(0.0, text="시작")
            status = st.empty()

            def on_progress_ib(pct: float, msg: str) -> None:
                progress_bar.progress(pct, text=msg)
                status.write(msg)

            try:
                client = get_client(api_key)
                target_companies = resolve_corp_codes(api_key, target_rows) if mode == "특정 종목 지정" else []
                if mode == "특정 종목 지정" and not target_companies:
                    st.error("선택한 종목의 DART 고유번호를 찾지 못했습니다.")
                else:
                    params = ScanParams(
                        bgn_de=bgn.strftime("%Y%m%d"),
                        end_de=end.strftime("%Y%m%d"),
                        cap_limit=int(cap_limit_eok * 1e8),
                        markets=tuple(markets) or ("KOSPI", "KOSDAQ"),
                        max_corps=max_corps,
                        min_buy_amount=float(min_amount_eok) * 1e8,
                        buy_categories=tuple(buy_categories),
                        include_pledge=include_pledge,
                        report_types=tuple(report_types) or ("대량보유", "임원·주요주주"),
                        target_companies=tuple(target_companies),
                        guarantee_onmarket_buy=guarantee_onmarket_buy,
                    )
                    if mode == "특정 종목 지정":
                        with st.spinner("지정 종목 분석 중"):
                            result = run_scan_for_companies(client, params, progress=on_progress_ib)
                    else:
                        with st.spinner("DART 지분공시 조회 및 시가총액 확인 중"):
                            result = run_scan(client, params, progress=on_progress_ib)
                    st.session_state["scan_ib"] = result
                    st.session_state["api_key"] = api_key
            except Exception as exc:
                st.error(f"스캔 중 오류: {exc}")
            finally:
                progress_bar.empty()
                status.empty()

    result = st.session_state.get("scan_ib")
    if result is None:
        st.info("위에서 조건을 설정하고 '스캔 실행'을 누르세요.")
    else:
        summary = result.summary
        if summary is None or summary.empty:
            st.warning("조건에 해당하는 대주주 매수 공시를 찾지 못했습니다. 기간이나 시가총액 상한을 넓혀보세요.")
            with st.expander("실행 로그"):
                for line in result.log:
                    st.text(line)
        else:
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("매수 공시 건수", f"{len(summary):,}")
            m2.metric("대상 종목 수", f"{summary['종목코드'].nunique():,}")
            m3.metric("총 취득금액", f"{summary['취득금액(백만)'].sum():,.0f} 백만원")
            avg_ret = summary["단가대비수익률(%)"].dropna()
            m4.metric("평균 단가대비 수익률", f"{avg_ret.mean():.1f}%" if len(avg_ret) else "-")

            sub_sum, sub_detail, sub_pledge, sub_news, sub_log = st.tabs(
                ["종합 요약", "종목 상세", "담보대출 현황", "관련 뉴스", "실행 로그"]
            )

            with sub_sum:
                f1, f2, f3 = st.columns([2, 2, 3])
                with f1:
                    sel_cat = st.multiselect("매수구분", sorted(summary["매수구분"].unique()), default=[], key="ib_sel_cat")
                with f2:
                    sel_type = st.multiselect("거래유형", sorted(summary["주요거래유형"].unique()), default=[], key="ib_sel_type")
                with f3:
                    min_ret = st.slider("단가대비 수익률 하한(%)", -90, 200, -90, step=5, key="ib_min_ret")

                onmarket_stocks = stocks_with_transaction_type(summary, "장내매수")
                only_onmarket = st.checkbox(
                    f"기간 내 장내매수 이력 있는 종목만 스크리닝 (해당 {len(onmarket_stocks):,}개 종목)",
                    value=False, key="ib_only_onmarket",
                    help="선택한 조회 기간 중 대주주·특수관계인이 한 번이라도 장내매수 공시를 낸 "
                         "종목만 남깁니다. 표에는 그 종목의 모든 공시가 함께 보입니다 — 장내매수 "
                         "건만 보려면 위 '거래유형' 필터에서 장내매수를 선택하세요.",
                )

                view = summary.copy()
                if sel_cat:
                    view = view[view["매수구분"].isin(sel_cat)]
                if sel_type:
                    view = view[view["주요거래유형"].isin(sel_type)]
                view = view[view["단가대비수익률(%)"].isna() | (view["단가대비수익률(%)"] >= min_ret)]
                if only_onmarket:
                    view = view[view["종목코드"].isin(onmarket_stocks)]

                st.dataframe(
                    view, use_container_width=True, hide_index=True,
                    column_config={
                        "공시링크": st.column_config.LinkColumn("공시", display_text="DART"),
                        "시가총액(억)": st.column_config.NumberColumn(format="%.0f"),
                        "취득수량": st.column_config.NumberColumn(format="%d"),
                        "평균취득단가": st.column_config.NumberColumn(format="%.0f"),
                        "취득금액(백만)": st.column_config.NumberColumn(format="%.1f"),
                        "단가대비수익률(%)": st.column_config.NumberColumn(format="%.2f"),
                    },
                )

                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "엑셀 다운로드 (전체 시트)",
                        data=to_excel(
                            {
                                "매수요약": view, "세부변동내역": result.details, "담보계약": result.pledges,
                                "공시목록": result.filings, "소형주유니버스": result.universe,
                            }
                        ),
                        file_name=f"insider_buy_{datetime.now():%Y%m%d_%H%M}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True, key="ib_dl_xlsx",
                    )
                with d2:
                    st.download_button(
                        "CSV 다운로드 (요약)", data=view.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"insider_buy_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                        use_container_width=True, key="ib_dl_csv",
                    )

                st.subheader("매수 유형별 분포")
                dist = view.groupby("주요거래유형", as_index=False).agg(
                    건수=("접수번호", "count"), 취득금액=("취득금액(백만)", "sum")
                )
                fig = make_subplots(specs=[[{"secondary_y": True}]])
                fig.add_bar(x=dist["주요거래유형"], y=dist["건수"], name="건수", marker_color="#4C78A8")
                fig.add_scatter(
                    x=dist["주요거래유형"], y=dist["취득금액"], name="취득금액(백만)",
                    mode="markers+lines", marker=dict(color="#E45756"), yaxis="y2",
                )
                fig.update_layout(height=330, margin=dict(l=10, r=10, t=30, b=10), legend=dict(orientation="h"))
                fig.update_yaxes(title_text="건수", secondary_y=False)
                fig.update_yaxes(title_text="취득금액(백만)", secondary_y=True)
                st.plotly_chart(fig, use_container_width=True)

            with sub_detail:
                options = (
                    summary[["종목코드", "종목명"]].drop_duplicates()
                    .assign(label=lambda d: d["종목명"] + " (" + d["종목코드"] + ")")
                )
                label = st.selectbox("종목 선택", options["label"].tolist(), key="ib_detail_select")
                ticker = options.loc[options["label"] == label, "종목코드"].iat[0]

                rows = summary[summary["종목코드"] == ticker]
                market_name = str(rows["시장"].iat[0]) if len(rows) and rows["시장"].iat[0] else None
                lookback = st.slider("주가 조회 기간(개월)", 3, 36, 12, step=3, key="ib_lookback")
                start = datetime.now() - timedelta(days=30 * lookback)
                ohlcv = stock_data.get_ohlcv(ticker, start, datetime.now(), market=market_name)

                if ohlcv.empty:
                    st.warning("주가 데이터를 가져오지 못했습니다.")
                else:
                    fig = go.Figure()
                    fig.add_candlestick(
                        x=ohlcv.index, open=ohlcv["시가"], high=ohlcv["고가"],
                        low=ohlcv["저가"], close=ohlcv["종가"], name="주가",
                        increasing_line_color="#D62728", decreasing_line_color="#1F77B4",
                    )
                    buy_points = rows.dropna(subset=["평균취득단가"])
                    if not buy_points.empty:
                        fig.add_scatter(
                            x=pd.to_datetime(buy_points["공시일"], format="%Y%m%d", errors="coerce"),
                            y=buy_points["평균취득단가"], mode="markers+text",
                            marker=dict(symbol="triangle-up", size=13, color="#2CA02C"),
                            text=buy_points["주요거래유형"], textposition="bottom center", name="대주주 매수 공시",
                        )
                        avg = float(
                            (buy_points["평균취득단가"] * buy_points["취득수량"]).sum()
                            / max(buy_points["취득수량"].sum(), 1)
                        )
                        fig.add_hline(
                            y=avg, line_dash="dash", line_color="#2CA02C",
                            annotation_text=f"평균 매수단가 {avg:,.0f}원", annotation_position="top left",
                        )
                    fig.update_layout(
                        height=480, margin=dict(l=10, r=10, t=30, b=10),
                        xaxis_rangeslider_visible=False, legend=dict(orientation="h"),
                    )
                    st.plotly_chart(fig, use_container_width=True)

                c1, c2 = st.columns(2)
                with c1:
                    st.subheader("지분율 변동 추이")
                    try:
                        client = get_client(st.session_state.get("api_key", api_key))
                        master = load_corp_master(st.session_state.get("api_key", api_key))
                        hit = master.loc[master["stock_code"] == ticker, "corp_code"]
                        corp_code = hit.iat[0] if len(hit) else None
                        timeline = (
                            stake_timeline(client.major_stock_reports(corp_code), client.executive_reports(corp_code))
                            if corp_code else pd.DataFrame()
                        )
                    except Exception as exc:
                        timeline = pd.DataFrame()
                        st.caption(f"지분율 조회 실패: {exc}")

                    if timeline.empty:
                        st.info("지분율 시계열 데이터가 없습니다.")
                    else:
                        fig2 = go.Figure()
                        for reporter, grp in timeline.groupby("보고자"):
                            fig2.add_scatter(x=grp["공시일"], y=grp["지분율(%)"], mode="lines+markers", name=str(reporter)[:18])
                        fig2.update_layout(height=340, margin=dict(l=10, r=10, t=30, b=10),
                                           yaxis_title="지분율(%)", legend=dict(orientation="h"))
                        st.plotly_chart(fig2, use_container_width=True)

                with c2:
                    st.subheader("주식담보 계약 비중")
                    pl = result.pledges
                    pl = pl[pl["종목코드"] == ticker] if (pl is not None and not pl.empty) else pd.DataFrame()
                    if pl.empty:
                        st.info("해당 종목의 담보계약 내역이 없습니다.")
                    else:
                        agg = (
                            pl.assign(계약주식수=pd.to_numeric(pl["계약주식수"], errors="coerce"))
                            .groupby("계약상대방", as_index=False)["계약주식수"].sum()
                            .sort_values("계약주식수", ascending=False).head(12)
                        )
                        fig3 = go.Figure(go.Bar(x=agg["계약주식수"], y=agg["계약상대방"], orientation="h", marker_color="#F58518"))
                        fig3.update_layout(height=340, margin=dict(l=10, r=10, t=30, b=10), xaxis_title="담보 설정 주식수")
                        st.plotly_chart(fig3, use_container_width=True)

                st.subheader("공시별 취득 내역")
                st.dataframe(rows, use_container_width=True, hide_index=True,
                             column_config={"공시링크": st.column_config.LinkColumn("공시", display_text="DART")})

                if result.details is not None and not result.details.empty:
                    st.subheader("세부 변동내역 (원문 파싱)")
                    st.dataframe(result.details[result.details["종목코드"] == ticker], use_container_width=True, hide_index=True)

            with sub_pledge:
                pledges = result.pledges
                if pledges is None or pledges.empty:
                    st.info("파싱된 담보계약이 없습니다. 담보계약 파싱 옵션을 켜고 다시 실행해보세요.")
                else:
                    p1, p2 = st.columns(2)
                    with p1:
                        sel_stock = st.multiselect("종목", sorted(pledges["종목명"].unique()), default=[], key="ib_pl_stock")
                    with p2:
                        sel_kind = st.multiselect("계약 종류", sorted(pledges["계약종류"].dropna().unique()), default=[], key="ib_pl_kind")
                    pv = pledges.copy()
                    if sel_stock:
                        pv = pv[pv["종목명"].isin(sel_stock)]
                    if sel_kind:
                        pv = pv[pv["계약종류"].isin(sel_kind)]

                    st.dataframe(pv, use_container_width=True, hide_index=True)
                    st.download_button(
                        "담보계약 CSV 다운로드", data=pv.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"pledge_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv", key="ib_pl_dl",
                    )
                    agg = (
                        pv.assign(계약주식수=pd.to_numeric(pv["계약주식수"], errors="coerce"))
                        .groupby("종목명", as_index=False)["계약주식수"].sum()
                        .sort_values("계약주식수", ascending=False).head(20)
                    )
                    fig4 = go.Figure(go.Bar(x=agg["종목명"], y=agg["계약주식수"], marker_color="#F58518"))
                    fig4.update_layout(height=380, margin=dict(l=10, r=10, t=30, b=10), yaxis_title="담보 설정 주식수")
                    st.plotly_chart(fig4, use_container_width=True)

            with sub_news:
                news_options = summary[["종목코드", "종목명"]].drop_duplicates()
                news_name = st.selectbox("종목 선택", news_options["종목명"].tolist(), key="ib_news_stock")
                extra = st.text_input("추가 검색어", value="지분 최대주주", key="ib_news_extra")
                days = st.slider("기간(일)", 7, 365, 90, step=7, key="ib_news_days")
                limit = st.slider("최대 기사 수", 5, 50, 20, step=5, key="ib_news_limit")

                if st.button("뉴스 불러오기", key="ib_news_fetch"):
                    with st.spinner("뉴스 수집 중"):
                        st.session_state["news"] = news_scraper.fetch_news(news_name, extra_query=extra, days=days, limit=limit)

                news_df = st.session_state.get("news")
                if news_df is None:
                    st.info("'뉴스 불러오기' 를 눌러 최신 기사를 수집하세요.")
                elif news_df.empty:
                    st.warning("수집된 기사가 없습니다.")
                else:
                    for _, row in news_df.iterrows():
                        tags = f" · {row['키워드']}" if row.get("키워드") else ""
                        st.markdown(
                            f"""
                            <div class="news-card">
                              <a href="{row['링크']}" target="_blank"><b>{row['제목']}</b></a><br>
                              <span class="news-meta">{row.get('발행일') or '날짜미상'} · {row.get('출처','')}
                              · 감성: {row.get('감성','')}{tags}</span>
                              <div>{(row.get('요약') or '')[:180]}</div>
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )
                    st.download_button(
                        "뉴스 CSV 다운로드", data=news_df.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"news_{news_name}_{datetime.now():%Y%m%d}.csv", mime="text/csv", key="ib_news_dl",
                    )

            with sub_log:
                for line in result.log:
                    st.text(line)
                st.caption(f"조회 대상 소형주 {len(result.universe):,}개 · 지분공시 {len(result.filings):,}건")


# ══════════════════════════════════════════════════════════════════════════
# 탭 2: 유상증자·CB/BW 스캐너
# ══════════════════════════════════════════════════════════════════════════
with tab_cr:
    st.subheader("유상증자 · 전환사채(CB) · 신주인수권부사채(BW) 스캐너")
    st.caption(
        "DART 주요사항보고(유상증자결정 / 전환사채권발행결정 / 신주인수권부사채권발행결정 / "
        "교환사채권발행결정) 원문을 파싱해 발행 규모·발행가액·전환가액 등을 정리합니다."
    )

    with st.expander("조회 조건", expanded=True):
        bgn_cr, end_cr = date_range_ui("cr")
        mode_cr = st.radio(
            "분석 방식", ["시가총액 조건으로 전체 스캔", "특정 종목 지정"], key="cr_mode",
        )
        selected_keywords = st.multiselect(
            "공시 종류", list(capital_raise.REPORT_KEYWORDS), default=list(capital_raise.REPORT_KEYWORDS), key="cr_keywords",
        )

        target_rows_cr: List[Dict] = []
        cap_limit_eok_cr = int(config.MARKET_CAP_LIMIT / 1e8)
        markets_cr: List[str] = ["KOSPI", "KOSDAQ"]
        max_corps_cr: Optional[int] = None
        apply_cap_cr = True

        if mode_cr == "특정 종목 지정":
            target_rows_cr = company_search_ui("cr")
        else:
            apply_cap_cr = st.checkbox("시가총액 조건 적용", value=True, key="cr_apply_cap")
            if apply_cap_cr:
                cap_limit_eok_cr = st.number_input(
                    "시가총액 상한 (억 원)", min_value=100, max_value=100_000,
                    value=int(config.MARKET_CAP_LIMIT / 1e8), step=500, key="cr_cap",
                )
            markets_cr = st.multiselect("시장", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="cr_markets")
            unlimited_cr = st.checkbox("전체 상장기업 대상 (제한 없음)", value=True, key="cr_unlimited")
            if not unlimited_cr:
                max_corps_cr = int(st.number_input(
                    "원문 분석 최대 기업 수", min_value=1, value=60, step=10, key="cr_max_corps",
                ))

        min_amount_eok_cr = st.number_input(
            "최소 발행(조달)규모 (억 원)", min_value=0.0, value=0.0, step=1.0, key="cr_min_amt",
            help="자금조달목적금액 또는 사채총액 중 큰 값 기준.",
        )
        run_cr = st.button("스캔 실행", type="primary", use_container_width=True, key="cr_run")

    if run_cr:
        if not api_key:
            st.error("사이드바에서 OpenDART API 키를 입력하세요.")
        elif bgn_cr > end_cr:
            st.error("시작일이 종료일보다 늦습니다.")
        elif mode_cr == "특정 종목 지정" and not target_rows_cr:
            st.error("분석할 종목을 1개 이상 검색해 선택하세요.")
        elif not selected_keywords:
            st.error("공시 종류를 1개 이상 선택하세요.")
        else:
            progress_bar = st.progress(0.0, text="시작")
            status = st.empty()

            def on_progress_cr(pct: float, msg: str) -> None:
                progress_bar.progress(pct, text=msg)
                status.write(msg)

            try:
                client = get_client(api_key)
                target_companies_cr = resolve_corp_codes(api_key, target_rows_cr) if mode_cr == "특정 종목 지정" else []
                if mode_cr == "특정 종목 지정" and not target_companies_cr:
                    st.error("선택한 종목의 DART 고유번호를 찾지 못했습니다.")
                else:
                    params_cr = capital_raise.CapitalRaiseParams(
                        bgn_de=bgn_cr.strftime("%Y%m%d"),
                        end_de=end_cr.strftime("%Y%m%d"),
                        cap_limit=int(cap_limit_eok_cr * 1e8),
                        markets=tuple(markets_cr) or ("KOSPI", "KOSDAQ"),
                        max_corps=max_corps_cr,
                        report_keywords=tuple(selected_keywords),
                        min_amount=float(min_amount_eok_cr) * 1e8,
                        target_companies=tuple(target_companies_cr),
                        apply_cap_filter=apply_cap_cr,
                    )
                    if mode_cr == "특정 종목 지정":
                        with st.spinner("지정 종목 분석 중"):
                            result_cr = capital_raise.run_scan_for_companies(client, params_cr, progress=on_progress_cr)
                    else:
                        with st.spinner("DART 유상증자·CB/BW 공시 조회 및 시가총액 확인 중"):
                            result_cr = capital_raise.run_scan(client, params_cr, progress=on_progress_cr)
                    st.session_state["scan_cr"] = result_cr
                    st.session_state["api_key"] = api_key
            except Exception as exc:
                st.error(f"스캔 중 오류: {exc}")
            finally:
                progress_bar.empty()
                status.empty()

    result_cr = st.session_state.get("scan_cr")
    if result_cr is None:
        st.info("위에서 조건을 설정하고 '스캔 실행'을 누르세요.")
    else:
        summary_cr = result_cr.summary
        if summary_cr is None or summary_cr.empty:
            st.warning("조건에 해당하는 공시를 찾지 못했습니다. 기간·공시 종류·시가총액 조건을 넓혀보세요.")
            with st.expander("실행 로그"):
                for line in result_cr.log:
                    st.text(line)
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("공시 건수", f"{len(summary_cr):,}")
            m2.metric("대상 종목 수", f"{summary_cr['종목코드'].nunique():,}")
            total_amt = summary_cr["발행(조달)규모(원)"].dropna()
            m3.metric("총 발행(조달)규모", f"{total_amt.sum()/1e8:,.0f} 억원" if len(total_amt) else "-")

            sub_sum_cr, sub_detail_cr, sub_log_cr = st.tabs(["종합 요약", "종목 상세", "실행 로그"])

            with sub_sum_cr:
                f1, f2 = st.columns(2)
                with f1:
                    sel_kind_cr = st.multiselect("공시유형", sorted(summary_cr["공시유형"].unique()), default=[], key="cr_sel_kind")
                with f2:
                    sel_stock_cr = st.multiselect("종목", sorted(summary_cr["종목명"].unique()), default=[], key="cr_sel_stock")
                view_cr = summary_cr.copy()
                if sel_kind_cr:
                    view_cr = view_cr[view_cr["공시유형"].isin(sel_kind_cr)]
                if sel_stock_cr:
                    view_cr = view_cr[view_cr["종목명"].isin(sel_stock_cr)]

                st.dataframe(
                    view_cr.drop(columns=["원문상세"], errors="ignore"), use_container_width=True, hide_index=True,
                    column_config={
                        "공시링크": st.column_config.LinkColumn("공시", display_text="DART"),
                        "발행(조달)규모(원)": st.column_config.NumberColumn(format="%.0f"),
                    },
                )
                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "엑셀 다운로드",
                        data=to_excel({"유상증자CB_BW": view_cr.drop(columns=["원문상세"], errors="ignore"),
                                       "공시목록": result_cr.filings}),
                        file_name=f"capital_raise_{datetime.now():%Y%m%d_%H%M}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True, key="cr_dl_xlsx",
                    )
                with d2:
                    st.download_button(
                        "CSV 다운로드", data=view_cr.drop(columns=["원문상세"], errors="ignore").to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"capital_raise_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                        use_container_width=True, key="cr_dl_csv",
                    )

                st.subheader("공시유형별 분포")
                dist_cr = view_cr.groupby("공시유형", as_index=False).agg(건수=("접수번호", "count"))
                fig_cr = go.Figure(go.Bar(x=dist_cr["공시유형"], y=dist_cr["건수"], marker_color="#4C78A8"))
                fig_cr.update_layout(height=300, margin=dict(l=10, r=10, t=30, b=10))
                st.plotly_chart(fig_cr, use_container_width=True)

            with sub_detail_cr:
                options_cr = summary_cr[["종목코드", "종목명"]].drop_duplicates().assign(
                    label=lambda d: d["종목명"] + " (" + d["종목코드"] + ")"
                )
                label_cr = st.selectbox("종목 선택", options_cr["label"].tolist(), key="cr_detail_select")
                code_cr = options_cr.loc[options_cr["label"] == label_cr, "종목코드"].iat[0]
                rows_cr = summary_cr[summary_cr["종목코드"] == code_cr]
                st.dataframe(rows_cr.drop(columns=["원문상세"], errors="ignore"), use_container_width=True, hide_index=True,
                             column_config={"공시링크": st.column_config.LinkColumn("공시", display_text="DART")})
                st.subheader("공시 원문 상세 (라벨-값)")
                for _, r in rows_cr.iterrows():
                    with st.expander(f"{r['공시일']} · {r['보고서명']}"):
                        detail = r.get("원문상세") or {}
                        if detail:
                            st.dataframe(pd.DataFrame(sorted(detail.items()), columns=["항목", "값"]),
                                        use_container_width=True, hide_index=True)
                        else:
                            st.caption("추출된 상세 항목이 없습니다.")

            with sub_log_cr:
                for line in result_cr.log:
                    st.text(line)


# ══════════════════════════════════════════════════════════════════════════
# 탭 3: 자사주 매입·소각 스캐너
# ══════════════════════════════════════════════════════════════════════════
with tab_bb:
    st.subheader("자기주식(자사주) 매입 · 처분 · 소각 스캐너")
    st.caption(
        "DART 주요사항보고(자기주식취득/처분/소각결정, 자기주식취득신탁계약체결/해지결정) "
        "원문을 파싱해 매입/매도 방향과 규모를 정리합니다."
    )

    with st.expander("조회 조건", expanded=True):
        bgn_bb, end_bb = date_range_ui("bb")
        mode_bb = st.radio("분석 방식", ["시가총액 조건으로 전체 스캔", "특정 종목 지정"], key="bb_mode")
        selected_keywords_bb = st.multiselect(
            "공시 종류", list(buyback.REPORT_KEYWORDS), default=list(buyback.REPORT_KEYWORDS), key="bb_keywords",
        )
        direction_options = sorted(set(buyback.DIRECTION_TAG.values()))
        selected_directions = st.multiselect("방향 필터 (비우면 전체)", direction_options, default=[], key="bb_directions")

        target_rows_bb: List[Dict] = []
        cap_limit_eok_bb = int(config.MARKET_CAP_LIMIT / 1e8)
        markets_bb: List[str] = ["KOSPI", "KOSDAQ"]
        max_corps_bb: Optional[int] = None
        apply_cap_bb = True

        if mode_bb == "특정 종목 지정":
            target_rows_bb = company_search_ui("bb")
        else:
            apply_cap_bb = st.checkbox("시가총액 조건 적용", value=True, key="bb_apply_cap")
            if apply_cap_bb:
                cap_limit_eok_bb = st.number_input(
                    "시가총액 상한 (억 원)", min_value=100, max_value=100_000,
                    value=int(config.MARKET_CAP_LIMIT / 1e8), step=500, key="bb_cap",
                )
            markets_bb = st.multiselect("시장", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="bb_markets")
            unlimited_bb = st.checkbox("전체 상장기업 대상 (제한 없음)", value=True, key="bb_unlimited")
            if not unlimited_bb:
                max_corps_bb = int(st.number_input(
                    "원문 분석 최대 기업 수", min_value=1, value=60, step=10, key="bb_max_corps",
                ))

        min_amount_eok_bb = st.number_input("최소 금액 (억 원)", min_value=0.0, value=0.0, step=1.0, key="bb_min_amt")
        run_bb = st.button("스캔 실행", type="primary", use_container_width=True, key="bb_run")

    if run_bb:
        if not api_key:
            st.error("사이드바에서 OpenDART API 키를 입력하세요.")
        elif bgn_bb > end_bb:
            st.error("시작일이 종료일보다 늦습니다.")
        elif mode_bb == "특정 종목 지정" and not target_rows_bb:
            st.error("분석할 종목을 1개 이상 검색해 선택하세요.")
        elif not selected_keywords_bb:
            st.error("공시 종류를 1개 이상 선택하세요.")
        else:
            progress_bar = st.progress(0.0, text="시작")
            status = st.empty()

            def on_progress_bb(pct: float, msg: str) -> None:
                progress_bar.progress(pct, text=msg)
                status.write(msg)

            try:
                client = get_client(api_key)
                target_companies_bb = resolve_corp_codes(api_key, target_rows_bb) if mode_bb == "특정 종목 지정" else []
                if mode_bb == "특정 종목 지정" and not target_companies_bb:
                    st.error("선택한 종목의 DART 고유번호를 찾지 못했습니다.")
                else:
                    params_bb = buyback.BuybackParams(
                        bgn_de=bgn_bb.strftime("%Y%m%d"),
                        end_de=end_bb.strftime("%Y%m%d"),
                        cap_limit=int(cap_limit_eok_bb * 1e8),
                        markets=tuple(markets_bb) or ("KOSPI", "KOSDAQ"),
                        max_corps=max_corps_bb,
                        report_keywords=tuple(selected_keywords_bb),
                        directions=tuple(selected_directions),
                        min_amount=float(min_amount_eok_bb) * 1e8,
                        target_companies=tuple(target_companies_bb),
                        apply_cap_filter=apply_cap_bb,
                    )
                    if mode_bb == "특정 종목 지정":
                        with st.spinner("지정 종목 분석 중"):
                            result_bb = buyback.run_scan_for_companies(client, params_bb, progress=on_progress_bb)
                    else:
                        with st.spinner("DART 자사주 관련 공시 조회 및 시가총액 확인 중"):
                            result_bb = buyback.run_scan(client, params_bb, progress=on_progress_bb)
                    st.session_state["scan_bb"] = result_bb
                    st.session_state["api_key"] = api_key
            except Exception as exc:
                st.error(f"스캔 중 오류: {exc}")
            finally:
                progress_bar.empty()
                status.empty()

    result_bb = st.session_state.get("scan_bb")
    if result_bb is None:
        st.info("위에서 조건을 설정하고 '스캔 실행'을 누르세요.")
    else:
        summary_bb = result_bb.summary
        if summary_bb is None or summary_bb.empty:
            st.warning("조건에 해당하는 공시를 찾지 못했습니다. 기간·공시 종류·시가총액 조건을 넓혀보세요.")
            with st.expander("실행 로그"):
                for line in result_bb.log:
                    st.text(line)
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("공시 건수", f"{len(summary_bb):,}")
            m2.metric("대상 종목 수", f"{summary_bb['종목코드'].nunique():,}")
            buy_side = summary_bb[summary_bb["방향"] == "매입(호재 가능)"]["금액(원)"].dropna()
            m3.metric("매입 계열 합계 금액", f"{buy_side.sum()/1e8:,.0f} 억원" if len(buy_side) else "-")

            sub_sum_bb, sub_detail_bb, sub_log_bb = st.tabs(["종합 요약", "종목 상세", "실행 로그"])

            with sub_sum_bb:
                f1, f2 = st.columns(2)
                with f1:
                    sel_kind_bb = st.multiselect("공시유형", sorted(summary_bb["공시유형"].unique()), default=[], key="bb_sel_kind")
                with f2:
                    sel_stock_bb = st.multiselect("종목", sorted(summary_bb["종목명"].unique()), default=[], key="bb_sel_stock")
                view_bb = summary_bb.copy()
                if sel_kind_bb:
                    view_bb = view_bb[view_bb["공시유형"].isin(sel_kind_bb)]
                if sel_stock_bb:
                    view_bb = view_bb[view_bb["종목명"].isin(sel_stock_bb)]

                st.dataframe(
                    view_bb.drop(columns=["원문상세"], errors="ignore"), use_container_width=True, hide_index=True,
                    column_config={
                        "공시링크": st.column_config.LinkColumn("공시", display_text="DART"),
                        "금액(원)": st.column_config.NumberColumn(format="%.0f"),
                    },
                )
                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "엑셀 다운로드",
                        data=to_excel({"자사주매입소각": view_bb.drop(columns=["원문상세"], errors="ignore"),
                                       "공시목록": result_bb.filings}),
                        file_name=f"buyback_{datetime.now():%Y%m%d_%H%M}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True, key="bb_dl_xlsx",
                    )
                with d2:
                    st.download_button(
                        "CSV 다운로드", data=view_bb.drop(columns=["원문상세"], errors="ignore").to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"buyback_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                        use_container_width=True, key="bb_dl_csv",
                    )

                st.subheader("방향별 분포")
                dist_bb = view_bb.groupby("방향", as_index=False).agg(건수=("접수번호", "count"))
                fig_bb = go.Figure(go.Bar(x=dist_bb["방향"], y=dist_bb["건수"], marker_color="#54A24B"))
                fig_bb.update_layout(height=300, margin=dict(l=10, r=10, t=30, b=10))
                st.plotly_chart(fig_bb, use_container_width=True)

            with sub_detail_bb:
                options_bb = summary_bb[["종목코드", "종목명"]].drop_duplicates().assign(
                    label=lambda d: d["종목명"] + " (" + d["종목코드"] + ")"
                )
                label_bb = st.selectbox("종목 선택", options_bb["label"].tolist(), key="bb_detail_select")
                code_bb = options_bb.loc[options_bb["label"] == label_bb, "종목코드"].iat[0]
                rows_bb = summary_bb[summary_bb["종목코드"] == code_bb]
                st.dataframe(rows_bb.drop(columns=["원문상세"], errors="ignore"), use_container_width=True, hide_index=True,
                             column_config={"공시링크": st.column_config.LinkColumn("공시", display_text="DART")})
                st.subheader("공시 원문 상세 (라벨-값)")
                for _, r in rows_bb.iterrows():
                    with st.expander(f"{r['공시일']} · {r['보고서명']}"):
                        detail = r.get("원문상세") or {}
                        if detail:
                            st.dataframe(pd.DataFrame(sorted(detail.items()), columns=["항목", "값"]),
                                        use_container_width=True, hide_index=True)
                        else:
                            st.caption("추출된 상세 항목이 없습니다.")

            with sub_log_bb:
                for line in result_bb.log:
                    st.text(line)


# ══════════════════════════════════════════════════════════════════════════
# 탭 4: 담보권자(대여업체) 거래이력 검색
# ══════════════════════════════════════════════════════════════════════════
with tab_pg:
    st.subheader("담보권자(대여업체) 거래이력 검색")
    st.caption(
        "지분공시 원문의 '보유주식등에 관한 계약' 표에서 계약상대방(담보권자·대여업체) 이름에 "
        "특정 상호가 포함된 계약을 찾습니다. 예: 특정 대부업체와 주식담보대출 계약을 맺은 종목 전체 조회."
    )

    with st.expander("조회 조건", expanded=True):
        bgn_pg, end_pg = date_range_ui("pg", lookback_days=365)
        counterparty_query = st.text_input(
            "계약상대방(대여업체 등) 검색어", placeholder="예: 에퀴티퍼스트", key="pg_query",
            help="부분일치로 검색합니다. 공백·특수문자는 무시하고 비교합니다.",
        )
        only_pledge_pg = st.checkbox(
            "담보/근질권 계약만 (해제)하면 대차·신탁 등 모든 계약 포함", value=True, key="pg_only_pledge",
        )
        mode_pg = st.radio("분석 방식", ["전체 시장 스캔", "특정 종목 지정"], key="pg_mode")

        target_rows_pg: List[Dict] = []
        markets_pg: List[str] = ["KOSPI", "KOSDAQ"]
        max_corps_pg: Optional[int] = None
        cap_limit_pg: Optional[int] = None

        if mode_pg == "특정 종목 지정":
            target_rows_pg = company_search_ui("pg", help_text="특정 종목이 그 대여업체와 거래한 적이 있는지 확인할 때 사용하세요.")
        else:
            markets_pg = st.multiselect("시장", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="pg_markets")
            apply_cap_pg = st.checkbox(
                "시가총액 상한 적용 (기본: 미적용, 전체 상장기업 대상)", value=False, key="pg_apply_cap",
            )
            if apply_cap_pg:
                cap_limit_pg = int(st.number_input(
                    "시가총액 상한 (억 원)", min_value=100, max_value=1_000_000,
                    value=int(config.MARKET_CAP_LIMIT / 1e8), step=500, key="pg_cap",
                ) * 1e8)
            unlimited_pg = st.checkbox("전체 상장기업 대상 (기업 수 제한 없음)", value=True, key="pg_unlimited")
            if not unlimited_pg:
                max_corps_pg = int(st.number_input(
                    "원문 분석 최대 기업 수", min_value=1, value=200, step=50, key="pg_max_corps",
                    help="지분공시 원문을 모두 열어봐야 하므로 전체 시장 스캔은 시간이 오래 걸릴 수 있습니다.",
                ))

        run_pg = st.button("검색 실행", type="primary", use_container_width=True, key="pg_run")

    if run_pg:
        if not api_key:
            st.error("사이드바에서 OpenDART API 키를 입력하세요.")
        elif bgn_pg > end_pg:
            st.error("시작일이 종료일보다 늦습니다.")
        elif not counterparty_query.strip():
            st.error("검색할 계약상대방(대여업체 등) 이름을 입력하세요.")
        elif mode_pg == "특정 종목 지정" and not target_rows_pg:
            st.error("분석할 종목을 1개 이상 검색해 선택하세요.")
        else:
            progress_bar = st.progress(0.0, text="시작")
            status = st.empty()

            def on_progress_pg(pct: float, msg: str) -> None:
                progress_bar.progress(pct, text=msg)
                status.write(msg)

            try:
                client = get_client(api_key)
                target_companies_pg = resolve_corp_codes(api_key, target_rows_pg) if mode_pg == "특정 종목 지정" else []
                if mode_pg == "특정 종목 지정" and not target_companies_pg:
                    st.error("선택한 종목의 DART 고유번호를 찾지 못했습니다.")
                else:
                    params_pg = pledgee_search.PledgeeSearchParams(
                        bgn_de=bgn_pg.strftime("%Y%m%d"),
                        end_de=end_pg.strftime("%Y%m%d"),
                        counterparty_query=counterparty_query.strip(),
                        markets=tuple(markets_pg) or ("KOSPI", "KOSDAQ"),
                        only_pledge=only_pledge_pg,
                        cap_limit=cap_limit_pg,
                        max_corps=max_corps_pg,
                        target_companies=tuple(target_companies_pg),
                    )
                    if mode_pg == "특정 종목 지정":
                        with st.spinner("지정 종목 계약내역 조회 중"):
                            result_pg = pledgee_search.run_search_for_companies(client, params_pg, progress=on_progress_pg)
                    else:
                        with st.spinner("DART 지분공시 원문에서 계약상대방 검색 중 (기업 수가 많으면 오래 걸릴 수 있습니다)"):
                            result_pg = pledgee_search.run_search(client, params_pg, progress=on_progress_pg)
                    st.session_state["scan_pg"] = result_pg
                    st.session_state["api_key"] = api_key
            except Exception as exc:
                st.error(f"검색 중 오류: {exc}")
            finally:
                progress_bar.empty()
                status.empty()

    result_pg = st.session_state.get("scan_pg")
    if result_pg is None:
        st.info("위에서 조건을 설정하고 '검색 실행'을 누르세요.")
    else:
        contracts_pg = result_pg.contracts
        if contracts_pg is None or contracts_pg.empty:
            st.warning("검색어에 해당하는 계약을 찾지 못했습니다. 검색어 철자나 기간을 확인해보세요.")
            with st.expander("실행 로그"):
                for line in result_pg.log:
                    st.text(line)
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("매칭 계약 건수", f"{len(contracts_pg):,}")
            m2.metric("관련 종목 수", f"{result_pg.summary['종목코드'].nunique():,}")
            qty_sum = pd.to_numeric(contracts_pg.get("계약주식수"), errors="coerce").dropna()
            m3.metric("총 담보주식수", f"{qty_sum.sum():,.0f} 주" if len(qty_sum) else "-")

            sub_summary_pg, sub_contracts_pg, sub_log_pg = st.tabs(["종목별 요약", "계약 상세", "실행 로그"])

            with sub_summary_pg:
                st.dataframe(result_pg.summary, use_container_width=True, hide_index=True,
                             column_config={"총담보주식수": st.column_config.NumberColumn(format="%.0f")})
                st.download_button(
                    "종목별 요약 CSV 다운로드", data=result_pg.summary.to_csv(index=False).encode("utf-8-sig"),
                    file_name=f"pledgee_summary_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv", key="pg_dl_summary",
                )
                agg_pg = result_pg.summary.sort_values("총담보주식수", ascending=False).head(20)
                if not agg_pg.empty:
                    fig_pg = go.Figure(go.Bar(x=agg_pg["종목명"], y=agg_pg["총담보주식수"], marker_color="#B279A2"))
                    fig_pg.update_layout(height=340, margin=dict(l=10, r=10, t=30, b=10), yaxis_title="총 담보주식수")
                    st.plotly_chart(fig_pg, use_container_width=True)

            with sub_contracts_pg:
                st.dataframe(
                    contracts_pg, use_container_width=True, hide_index=True,
                    column_config={"공시링크": st.column_config.LinkColumn("공시", display_text="DART")},
                )
                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "엑셀 다운로드", data=to_excel({"계약상세": contracts_pg, "종목별요약": result_pg.summary}),
                        file_name=f"pledgee_search_{datetime.now():%Y%m%d_%H%M}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True, key="pg_dl_xlsx",
                    )
                with d2:
                    st.download_button(
                        "CSV 다운로드", data=contracts_pg.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"pledgee_contracts_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                        use_container_width=True, key="pg_dl_csv",
                    )

            with sub_log_pg:
                for line in result_pg.log:
                    st.text(line)


# ══════════════════════════════════════════════════════════════════════════
# 탭 5: 주식담보대출 전체현황 (계약상대방 지정 없이, 담보 계약이 있는 종목 전부)
# ══════════════════════════════════════════════════════════════════════════
with tab_pa:
    st.subheader("주식담보대출 전체현황")
    st.caption(
        "특정 대여업체를 몰라도 됩니다. 기간 내 지분공시 원문에서 주식담보대출(근질권 등) 계약이 "
        "하나라도 있는 종목을 계약상대방과 무관하게 전부 찾아 보여줍니다."
    )

    with st.expander("조회 조건", expanded=True):
        bgn_pa, end_pa = date_range_ui("pa", lookback_days=365)
        only_pledge_pa = st.checkbox(
            "담보/근질권 계약만 (해제)하면 대차·신탁 등 모든 계약 포함", value=True, key="pa_only_pledge",
        )
        mode_pa = st.radio("분석 방식", ["전체 시장 스캔", "특정 종목 지정"], key="pa_mode")

        target_rows_pa: List[Dict] = []
        markets_pa: List[str] = ["KOSPI", "KOSDAQ"]
        max_corps_pa: Optional[int] = None
        cap_limit_pa: Optional[int] = None

        if mode_pa == "특정 종목 지정":
            target_rows_pa = company_search_ui("pa", help_text="특정 종목에 담보 계약 이력이 있는지 확인할 때 사용하세요.")
        else:
            markets_pa = st.multiselect("시장", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="pa_markets")
            apply_cap_pa = st.checkbox(
                "시가총액 상한 적용 (기본: 미적용, 전체 상장기업 대상)", value=False, key="pa_apply_cap",
            )
            if apply_cap_pa:
                cap_limit_pa = int(st.number_input(
                    "시가총액 상한 (억 원)", min_value=100, max_value=1_000_000,
                    value=int(config.MARKET_CAP_LIMIT / 1e8), step=500, key="pa_cap",
                ) * 1e8)
            unlimited_pa = st.checkbox("전체 상장기업 대상 (기업 수 제한 없음)", value=True, key="pa_unlimited")
            if not unlimited_pa:
                max_corps_pa = int(st.number_input(
                    "원문 분석 최대 기업 수", min_value=1, value=200, step=50, key="pa_max_corps",
                    help="지분공시 원문을 모두 열어봐야 하므로 전체 시장 스캔은 시간이 오래 걸릴 수 있습니다.",
                ))

        run_pa = st.button("검색 실행", type="primary", use_container_width=True, key="pa_run")

    if run_pa:
        if not api_key:
            st.error("사이드바에서 OpenDART API 키를 입력하세요.")
        elif bgn_pa > end_pa:
            st.error("시작일이 종료일보다 늦습니다.")
        elif mode_pa == "특정 종목 지정" and not target_rows_pa:
            st.error("분석할 종목을 1개 이상 검색해 선택하세요.")
        else:
            progress_bar = st.progress(0.0, text="시작")
            status = st.empty()

            def on_progress_pa(pct: float, msg: str) -> None:
                progress_bar.progress(pct, text=msg)
                status.write(msg)

            try:
                client = get_client(api_key)
                target_companies_pa = resolve_corp_codes(api_key, target_rows_pa) if mode_pa == "특정 종목 지정" else []
                if mode_pa == "특정 종목 지정" and not target_companies_pa:
                    st.error("선택한 종목의 DART 고유번호를 찾지 못했습니다.")
                else:
                    params_pa = pledgee_search.PledgeeSearchParams(
                        bgn_de=bgn_pa.strftime("%Y%m%d"),
                        end_de=end_pa.strftime("%Y%m%d"),
                        counterparty_query="",
                        markets=tuple(markets_pa) or ("KOSPI", "KOSDAQ"),
                        only_pledge=only_pledge_pa,
                        cap_limit=cap_limit_pa,
                        max_corps=max_corps_pa,
                        target_companies=tuple(target_companies_pa),
                        match_all=True,
                    )
                    if mode_pa == "특정 종목 지정":
                        with st.spinner("지정 종목 담보계약 조회 중"):
                            result_pa = pledgee_search.run_search_for_companies(client, params_pa, progress=on_progress_pa)
                    else:
                        with st.spinner("DART 지분공시 원문에서 담보계약 전수 조사 중 (기업 수가 많으면 오래 걸릴 수 있습니다)"):
                            result_pa = pledgee_search.run_search(client, params_pa, progress=on_progress_pa)
                    st.session_state["scan_pa"] = result_pa
                    st.session_state["api_key"] = api_key
            except Exception as exc:
                st.error(f"검색 중 오류: {exc}")
            finally:
                progress_bar.empty()
                status.empty()

    result_pa = st.session_state.get("scan_pa")
    if result_pa is None:
        st.info("위에서 조건을 설정하고 '검색 실행'을 누르세요.")
    else:
        contracts_pa = result_pa.contracts
        if contracts_pa is None or contracts_pa.empty:
            st.warning("해당 기간에 담보(대여) 계약을 찾지 못했습니다.")
            with st.expander("실행 로그"):
                for line in result_pa.log:
                    st.text(line)
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("담보계약 건수", f"{len(contracts_pa):,}")
            m2.metric("관련 종목 수", f"{result_pa.summary['종목코드'].nunique():,}")
            qty_sum = pd.to_numeric(contracts_pa.get("계약주식수"), errors="coerce").dropna()
            m3.metric("총 담보주식수", f"{qty_sum.sum():,.0f} 주" if len(qty_sum) else "-")

            sub_summary_pa, sub_contracts_pa, sub_log_pa = st.tabs(["종목별 요약", "계약 상세", "실행 로그"])

            with sub_summary_pa:
                st.dataframe(result_pa.summary, use_container_width=True, hide_index=True,
                             column_config={"총담보주식수": st.column_config.NumberColumn(format="%.0f")})
                st.download_button(
                    "종목별 요약 CSV 다운로드", data=result_pa.summary.to_csv(index=False).encode("utf-8-sig"),
                    file_name=f"pledge_all_summary_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv", key="pa_dl_summary",
                )
                agg_pa = result_pa.summary.sort_values("총담보주식수", ascending=False).head(20)
                if not agg_pa.empty:
                    fig_pa = go.Figure(go.Bar(x=agg_pa["종목명"], y=agg_pa["총담보주식수"], marker_color="#B279A2"))
                    fig_pa.update_layout(height=340, margin=dict(l=10, r=10, t=30, b=10), yaxis_title="총 담보주식수")
                    st.plotly_chart(fig_pa, use_container_width=True)

            with sub_contracts_pa:
                st.dataframe(
                    contracts_pa, use_container_width=True, hide_index=True,
                    column_config={"공시링크": st.column_config.LinkColumn("공시", display_text="DART")},
                )
                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "엑셀 다운로드", data=to_excel({"계약상세": contracts_pa, "종목별요약": result_pa.summary}),
                        file_name=f"pledge_all_{datetime.now():%Y%m%d_%H%M}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True, key="pa_dl_xlsx",
                    )
                with d2:
                    st.download_button(
                        "CSV 다운로드", data=contracts_pa.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"pledge_all_contracts_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                        use_container_width=True, key="pa_dl_csv",
                    )

            with sub_log_pa:
                for line in result_pa.log:
                    st.text(line)


# ══════════════════════════════════════════════════════════════════════════
# 탭 6: 급등 주식 스크리너 + 재무/최대주주/담보대출 검토
# ══════════════════════════════════════════════════════════════════════════
with tab_sg:
    surge_scanner.render_tab(api_key)
