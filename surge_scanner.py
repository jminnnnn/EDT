# -*- coding: utf-8 -*-
"""급등 주식 스크리닝 & 재무/시장/지배구조/담보대출 검토.

원래 독립 실행 Streamlit 앱(app5.py)이었던 것을 이 프로젝트의 5번째 도구
탭으로 옮겨왔다. 핵심 로직(시세/재무/최대주주/담보 조회 함수)은 그대로
유지하고, 사이드바에 흩어져 있던 설정값을 함수 인자로 바꿔서 다른 탭들과
공존할 수 있게 했다.

핵심 로직 요약:
    1) FinanceDataReader 로 KOSPI/KOSDAQ 종목 리스트 + 시가총액 + 업종을 가져와
       시가총액 상위 N개 종목으로 유니버스를 제한한다(전 종목 스캔은 매우 느림).
    2) 각 종목에 대해 작년(전년도) 평균 종가 대비 현재가 상승률
       [(현재가 − 작년 평균가) ÷ 작년 평균가 × 100] 을 계산해 "급등 종목"을 선별한다.
    3) 선별된 종목에 대해서만 dart-fss / OpenDART API 로
       - 최근 사업연도 매출액/당기순이익
       - 최대주주 "및 특수관계인 전체"의 합산 지분율과 상세 명단
       - 최신 반기보고서(11012) 원문 텍스트 내 주식담보대출/Repo 관련 키워드 검출
       을 조회해 매핑한다.
    4) Streamlit + Plotly 로 요약 테이블과 각종 차트를 대화형으로 제공하고,
       CSV / 서식이 적용된 Excel(.xlsx) 다운로드를 지원한다.

이 프로젝트의 다른 탭들이 쓰는 시가총액 데이터(stock_data.py, yfinance
기반)와는 별개로 FinanceDataReader 를 그대로 사용한다 — 원본 앱의 계산
결과(상승률, 평균가 등)를 그대로 재현하기 위해서다.
"""
from __future__ import annotations

import io
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import requests
import streamlit as st

try:
    import FinanceDataReader as fdr
    FDR_AVAILABLE = True
    FDR_IMPORT_ERROR = None
except Exception as _e:  # pragma: no cover - 환경에 따라 다름
    FDR_AVAILABLE = False
    FDR_IMPORT_ERROR = f"{type(_e).__name__}: {_e}"

try:
    import dart_fss
    DART_FSS_AVAILABLE = True
    DART_FSS_IMPORT_ERROR = None
except Exception as _e:  # pragma: no cover
    DART_FSS_AVAILABLE = False
    DART_FSS_IMPORT_ERROR = f"{type(_e).__name__}: {_e}"

try:
    import xlsxwriter  # noqa: F401
    XLSXWRITER_AVAILABLE = True
except Exception:
    XLSXWRITER_AVAILABLE = False


REPRT_CODE_LABELS = {
    "11011": "사업보고서",
    "11012": "반기보고서",
    "11013": "1분기보고서",
    "11014": "3분기보고서",
}
SUMMARY_ROW_NAMES = {"계", "합계", "소계", "총계"}
PLEDGE_RESN_KEYWORDS = ["담보", "질권"]
DEFAULT_PLEDGE_KEYWORDS = "주식담보대출, 주식담보, 담보제공, 환매조건부, Repo"

# ──────────────────────────────────────────────────────────────────────────
# 네트워크 호출 타임아웃 보호
# ──────────────────────────────────────────────────────────────────────────
# FinanceDataReader/dart-fss 의 일부 함수는 자체 타임아웃이 없어서, 응답이
# 안 오면 스크립트 전체가 무한정 멈춘다. 로컬(국내 네트워크)에서는 보통
# 문제없이 빠르게 응답하지만, Streamlit Community Cloud 는 해외(미국)
# 데이터센터에서 실행되고 여러 앱이 IP를 공유하기 때문에, 국내 시세
# 데이터 소스(KRX/네이버 등, FinanceDataReader 가 사용)나 OpenDART 접속이
# 눈에 띄게 느려지거나 아예 응답이 없는 경우가 흔하다 — 이게 "로컬에서는
# 되는데 배포하면 계속 로딩만 되고 멈춘다"의 가장 흔한 원인이다.
# 아래 헬퍼로 이런 호출을 감싸서, 정해진 시간(NET_TIMEOUT_SEC) 안에 응답이
# 없으면 그 호출만 실패 처리하고 넘어가게 만든다 — 앱 전체가 멈추는 대신
# "일부 조회 실패"로 끝난다.
NET_TIMEOUT_SEC = 20
_NETWORK_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="surge_net")


def _with_timeout(fn: Callable, *args, timeout: float = NET_TIMEOUT_SEC, **kwargs):
    """fn(*args, **kwargs) 을 timeout 초 안에 끝내지 못하면 None 을 반환한다.

    타임아웃된 스레드 자체는 백그라운드에서 계속 돌다가 끝나지만(파이썬은
    스레드를 강제 종료할 수 없음), 메인 스크립트는 더 기다리지 않고 다음
    종목으로 넘어간다 — 무한 로딩 대신 "일부 실패"로 끝나게 하는 것이 목적이다.
    """
    future = _NETWORK_EXECUTOR.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError:
        return None
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────
# 데이터 로딩 함수 (캐시 처리) — app5.py 원본과 동일
# ──────────────────────────────────────────────────────────────────────────
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def load_universe(selected_markets: tuple) -> pd.DataFrame:
    """KOSPI/KOSDAQ 종목 리스트 + 시가총액 + 업종 정보 로드.

    fdr.StockListing() 은 자체 타임아웃이 없어서, 이 소스에 접속이 안 되면
    (예: Streamlit Cloud 처럼 해외 서버에서 실행돼 국내 데이터 소스 접속이
    막히거나 매우 느린 경우) 여기서 스크립트 전체가 무한정 멈춘다. 이를
    막기 위해 _with_timeout() 으로 감싸 일정 시간 안에 응답이 없으면
    그 시장은 건너뛴다.
    """
    dfs = []
    for m in selected_markets:
        df = _with_timeout(fdr.StockListing, m)
        if df is None or df.empty:
            continue
        df["Market"] = m
        dfs.append(df)
    if not dfs:
        return pd.DataFrame()
    universe = pd.concat(dfs, ignore_index=True)

    col_map = {}
    for c in universe.columns:
        lc = c.lower()
        if lc == "code":
            col_map[c] = "Code"
        elif lc == "name":
            col_map[c] = "Name"
        elif lc in ("marcap", "market_cap", "marketcap"):
            col_map[c] = "Marcap"
        elif lc == "sector":
            col_map[c] = "Sector"
        elif lc == "industry":
            col_map[c] = "Industry"
    universe = universe.rename(columns=col_map)

    if "Marcap" not in universe.columns:
        universe["Marcap"] = np.nan

    universe = universe.dropna(subset=["Code", "Name"])

    market_division_terms = [
        "우량기업부", "중견기업부", "벤처기업부", "기술성장기업부", "소속부없음",
        "관리종목", "투자주의환기종목", "정리매매", "KOSPI200", "코스피200", "우선주",
    ]

    def _clean_sector(v):
        s = str(v).strip() if pd.notna(v) else ""
        if not s or s.lower() == "nan":
            return None
        if any(term in s for term in market_division_terms):
            return None
        return s

    if "Sector" in universe.columns:
        universe["Sector"] = universe["Sector"].map(_clean_sector)
    else:
        universe["Sector"] = None

    if universe["Sector"].isna().any():
        industry_frames = []
        for m in selected_markets:
            desc_df = _with_timeout(fdr.StockListing, f"{m}-DESC")
            if desc_df is None or desc_df.empty:
                continue
            desc_col_map = {}
            for c in desc_df.columns:
                lc = c.lower()
                if lc == "code":
                    desc_col_map[c] = "Code"
                elif lc == "industry":
                    desc_col_map[c] = "Industry"
            desc_df = desc_df.rename(columns=desc_col_map)
            if "Code" in desc_df.columns and "Industry" in desc_df.columns:
                industry_frames.append(desc_df[["Code", "Industry"]])

        if industry_frames:
            industry_info = pd.concat(industry_frames, ignore_index=True).drop_duplicates(subset=["Code"])
            universe = universe.merge(industry_info, on="Code", how="left", suffixes=("", "_desc"))
            fallback_col = "Industry_desc" if "Industry_desc" in universe.columns else "Industry"
            if fallback_col in universe.columns:
                fallback = universe[fallback_col].map(_clean_sector)
                universe["Sector"] = universe["Sector"].fillna(fallback)

    universe["Sector"] = universe["Sector"].fillna("N/A")
    universe = universe.sort_values("Marcap", ascending=False)
    return universe.reset_index(drop=True)


# 종목별로 최대 200번까지 반복 호출되므로(스캔할 종목 수만큼), 시장 리스트
# 조회(NET_TIMEOUT_SEC=20초)보다 짧은 타임아웃을 쓴다 — 응답이 없는 소스를
# 붙잡고 종목마다 오래 기다리지 않기 위해서다.
PRICE_HISTORY_TIMEOUT_SEC = 10


@st.cache_data(ttl=3600, show_spinner=False)
def get_price_history(code: str, start, end) -> Optional[pd.DataFrame]:
    df = _with_timeout(fdr.DataReader, code, start, end, timeout=PRICE_HISTORY_TIMEOUT_SEC)
    if df is None or df.empty:
        return None
    return df


def compute_surge(df: Optional[pd.DataFrame], today) -> Optional[Dict]:
    """상승률 = (현재가 − 작년 평균가) / 작년 평균가 × 100."""
    if df is None or df.empty:
        return None
    last_year = today.year - 1
    base_start = pd.Timestamp(f"{last_year}-01-01")
    base_end = pd.Timestamp(f"{last_year}-12-31")
    base_df = df[(df.index >= base_start) & (df.index <= base_end)]
    if base_df.empty:
        return None
    base_avg = base_df["Close"].mean()
    if base_avg == 0 or pd.isna(base_avg):
        return None
    last_close = df["Close"].iloc[-1]
    surge_pct = (last_close - base_avg) / base_avg * 100.0
    return {"base_avg": base_avg, "surge_pct": surge_pct, "last_close": last_close}


def compute_extra_price_stats(df: Optional[pd.DataFrame], today) -> Optional[Dict]:
    if df is None or df.empty:
        return None
    last_year = today.year - 1
    three_year_start = last_year - 2

    recent_start_1m = today - pd.DateOffset(months=1)
    recent_df = df[(df.index >= recent_start_1m) & (df.index <= today)]
    recent_1m_avg = recent_df["Close"].mean() if not recent_df.empty else np.nan
    recent_1m_vol_avg = recent_df["Volume"].mean() if not recent_df.empty else np.nan

    recent_start_1w = today - pd.DateOffset(weeks=1)
    recent_1w_df = df[(df.index >= recent_start_1w) & (df.index <= today)]
    recent_1w_vol_avg = recent_1w_df["Volume"].mean() if not recent_1w_df.empty else np.nan

    df_last_year = df[
        (df.index >= pd.Timestamp(f"{last_year}-01-01")) & (df.index <= pd.Timestamp(f"{last_year}-12-31"))
    ]
    avg_last_year = df_last_year["Close"].mean() if not df_last_year.empty else np.nan

    df_3y = df[
        (df.index >= pd.Timestamp(f"{three_year_start}-01-01")) & (df.index <= pd.Timestamp(f"{last_year}-12-31"))
    ]
    avg_3y = df_3y["Close"].mean() if not df_3y.empty else np.nan

    last_close = df["Close"].iloc[-1]
    if pd.notna(avg_last_year) and avg_last_year != 0:
        yoy_pct = (last_close - avg_last_year) / avg_last_year * 100.0
    else:
        yoy_pct = np.nan

    return {
        "last_year": last_year, "three_year_start": three_year_start,
        "recent_1m_avg": recent_1m_avg, "recent_1m_vol_avg": recent_1m_vol_avg,
        "recent_1w_vol_avg": recent_1w_vol_avg, "avg_last_year": avg_last_year,
        "avg_3y": avg_3y, "yoy_pct_vs_last_year": yoy_pct, "last_close": last_close,
    }


@st.cache_resource(show_spinner=False)
def get_dart_client(api_key: str):
    if not api_key or not DART_FSS_AVAILABLE:
        return None
    try:
        dart_fss.set_api_key(api_key=api_key)
    except Exception:
        return None
    # get_corp_list() 는 전체 상장기업 목록을 내려받는 무거운 호출이라, 이 소스
    # 접속이 안 되면 여기서 스크립트 전체가 멈춘다 — 타임아웃으로 보호한다.
    return _with_timeout(dart_fss.get_corp_list, timeout=NET_TIMEOUT_SEC)


def find_dart_corp_code(corp_list, stock_code: str) -> Optional[str]:
    if corp_list is None:
        return None
    try:
        corp = corp_list.find_by_stock_code(stock_code)
    except Exception:
        return None
    if not corp:
        return None
    return getattr(corp, "corp_code", None)


def get_dart_company_address(corp_code: Optional[str], api_key: str) -> Dict:
    if not corp_code or not DART_FSS_AVAILABLE:
        return {"address": None, "status": "기업코드 없음"}
    if not api_key:
        return {"address": None, "status": "DART Key 미입력"}
    info = _with_timeout(dart_fss.api.filings.get_corp_info, corp_code=corp_code)
    if not isinstance(info, dict):
        return {"address": None, "status": "조회 실패/데이터 없음"}
    address = info.get("adres")
    if address:
        return {"address": str(address).strip(), "status": "OK"}
    return {"address": None, "status": "조회 실패/데이터 없음"}


def get_dart_financials(corp_code: Optional[str], api_key: str, years_to_try) -> Dict:
    if not corp_code:
        return {"year": None, "revenue": None, "net_income": None, "status": "기업코드 없음"}
    for yr in years_to_try:
        for fs_div in ("CFS", "OFS"):
            try:
                data = _with_timeout(
                    dart_fss.api.finance.fnltt_singl_acnt_all,
                    corp_code=corp_code, bsns_year=str(yr), reprt_code="11011",
                    fs_div=fs_div, api_key=api_key,
                )
                records = data.get("list", []) if isinstance(data, dict) else []
                if not records:
                    continue
                fs_df = pd.DataFrame(records)
                if "account_nm" not in fs_df.columns or "thstrm_amount" not in fs_df.columns:
                    continue
                rev_row = fs_df[fs_df["account_nm"].astype(str).str.contains("매출액", na=False)]
                ni_row = fs_df[fs_df["account_nm"].astype(str).str.contains("당기순이익", na=False)]
                revenue = None
                net_income = None
                if not rev_row.empty:
                    revenue = pd.to_numeric(
                        rev_row.iloc[0]["thstrm_amount"].__str__().replace(",", ""), errors="coerce"
                    )
                if not ni_row.empty:
                    net_income = pd.to_numeric(
                        ni_row.iloc[0]["thstrm_amount"].__str__().replace(",", ""), errors="coerce"
                    )
                if revenue is not None or net_income is not None:
                    return {"year": yr, "revenue": revenue, "net_income": net_income, "status": f"OK ({fs_div})"}
            except Exception:
                continue
    return {"year": None, "revenue": None, "net_income": None, "status": "조회 실패/데이터 없음"}


def get_major_shareholder_group(corp_code: Optional[str], api_key: str, report_attempts) -> Dict:
    empty_result = {
        "year": None, "report_type": None, "total_stake_pct": None, "total_shares": None,
        "holder_count": 0, "top_holder_name": None, "detail": None, "status": "기업코드 없음",
    }
    if not corp_code:
        return empty_result

    for yr, reprt_code in report_attempts:
        try:
            data = _with_timeout(
                dart_fss.api.info.hyslr_sttus,
                corp_code=corp_code, bsns_year=str(yr), reprt_code=reprt_code, api_key=api_key
            )
            records = data.get("list", []) if isinstance(data, dict) else []
            if not records:
                continue
            df = pd.DataFrame(records)
            if "trmend_posesn_stock_qota_rt" not in df.columns:
                continue
            stake = pd.to_numeric(
                df["trmend_posesn_stock_qota_rt"].astype(str).str.replace(",", ""), errors="coerce"
            )
            shares = pd.to_numeric(
                df.get("trmend_posesn_stock_co", pd.Series([None] * len(df))).astype(str).str.replace(",", ""),
                errors="coerce",
            )
            df = df.assign(_stake=stake, _shares=shares)

            if "nm" in df.columns:
                name_stripped = df["nm"].astype(str).str.strip()
                summary_row_mask = name_stripped.isin(SUMMARY_ROW_NAMES)
            else:
                summary_row_mask = pd.Series([False] * len(df))

            df_detail = df[~summary_row_mask].dropna(subset=["_stake"])
            if df_detail.empty:
                continue

            df_detail = df_detail.sort_values("_stake", ascending=False)
            total_stake = float(df_detail["_stake"].sum())
            total_shares = df_detail["_shares"].sum(skipna=True)

            detail_items = []
            for _, hrow in df_detail.iterrows():
                nm = str(hrow.get("nm") or "-").strip()
                relate = str(hrow.get("relate") or "").strip() if "relate" in df_detail.columns else ""
                stake_v = hrow["_stake"]
                if relate:
                    detail_items.append(f"{nm}({relate}) {stake_v:.2f}%")
                else:
                    detail_items.append(f"{nm} {stake_v:.2f}%")
            detail_str = "; ".join(detail_items)

            top = df_detail.iloc[0]
            return {
                "year": yr, "report_type": REPRT_CODE_LABELS.get(reprt_code, reprt_code),
                "total_stake_pct": total_stake, "total_shares": total_shares,
                "holder_count": len(df_detail), "top_holder_name": top.get("nm"),
                "detail": detail_str, "status": "OK",
            }
        except Exception:
            continue

    return {
        "year": None, "report_type": None, "total_stake_pct": None, "total_shares": None,
        "holder_count": 0, "top_holder_name": None, "detail": None, "status": "조회 실패/데이터 없음",
    }


def find_latest_report(corp_code: Optional[str], api_key: str, years_to_try, pblntf_detail_ty: str = "A002") -> Optional[Dict]:
    if not corp_code or not DART_FSS_AVAILABLE:
        return None
    for yr in years_to_try:
        try:
            data = _with_timeout(
                dart_fss.api.filings.search_filings,
                corp_code=corp_code, bgn_de=f"{yr}0101", end_de=f"{yr}1231",
                pblntf_detail_ty=pblntf_detail_ty, last_reprt_at="Y",
            )
            records = data.get("list", []) if isinstance(data, dict) else []
            if not records:
                continue
            rep_df = pd.DataFrame(records)
            if "rcept_dt" in rep_df.columns:
                rep_df = rep_df.sort_values("rcept_dt", ascending=False)
            top = rep_df.iloc[0]
            return {
                "rcept_no": top.get("rcept_no"), "report_nm": top.get("report_nm"),
                "rcept_dt": top.get("rcept_dt"), "year": yr,
            }
        except Exception:
            continue
    return None


def download_report_plain_text(rcept_no: Optional[str], api_key: str, timeout: int = 30) -> Optional[str]:
    if not rcept_no or not api_key:
        return None
    try:
        resp = requests.get(
            "https://opendart.fss.or.kr/api/document.xml",
            params={"crtfc_key": api_key, "rcept_no": rcept_no}, timeout=timeout,
        )
        resp.raise_for_status()
        content = resp.content
        if content[:2] != b"PK":
            return None
        texts = []
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            for name in zf.namelist():
                try:
                    raw = zf.read(name)
                except Exception:
                    continue
                text = None
                for enc in ("utf-8", "euc-kr", "cp949"):
                    try:
                        text = raw.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if text is None:
                    text = raw.decode("utf-8", errors="ignore")
                texts.append(text)
        full_text = "\n".join(texts)
        plain = re.sub(r"<[^>]+>", " ", full_text)
        plain = re.sub(r"&[a-zA-Z#0-9]+;", " ", plain)
        plain = re.sub(r"\s+", " ", plain).strip()
        return plain
    except Exception:
        return None


def extract_keyword_excerpts(text: Optional[str], keyword: str, window: int = 100, max_snippets: int = 2) -> List[str]:
    snippets: List[str] = []
    if not text or not keyword:
        return snippets
    try:
        pattern = re.compile(re.escape(keyword), re.IGNORECASE)
    except re.error:
        return snippets
    for m in pattern.finditer(text):
        start = max(0, m.start() - window)
        end = min(len(text), m.end() + window)
        snippet = re.sub(r"\s+", " ", text[start:end]).strip()
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        snippets.append(f"{prefix}{snippet}{suffix}")
        if len(snippets) >= max_snippets:
            break
    return snippets


def screen_pledge_repo(corp_code: Optional[str], api_key: str, years_to_try, keywords) -> Dict:
    base = {
        "flag": False, "matched_keywords": [], "excerpt_text": None, "status": "기업코드 없음",
        "report_nm": None, "rcept_no": None, "rcept_dt": None, "year": None,
    }
    if not corp_code:
        return base
    if not api_key or not DART_FSS_AVAILABLE:
        base["status"] = "DART Key 미입력"
        return base

    report = find_latest_report(corp_code, api_key, years_to_try, pblntf_detail_ty="A002")
    if report is None or not report.get("rcept_no"):
        base["status"] = "반기보고서 없음"
        return base

    text = download_report_plain_text(report["rcept_no"], api_key)
    if text is None:
        return {
            "flag": False, "matched_keywords": [], "excerpt_text": None, "status": "원문 다운로드 실패",
            "report_nm": report.get("report_nm"), "rcept_no": report.get("rcept_no"),
            "rcept_dt": report.get("rcept_dt"), "year": report.get("year"),
        }

    matched = []
    excerpt_parts = []
    seen = set()
    for kw in keywords:
        kw = kw.strip()
        if not kw or kw.lower() in seen:
            continue
        seen.add(kw.lower())
        snippets = extract_keyword_excerpts(text, kw, window=100, max_snippets=2)
        if snippets:
            matched.append(kw)
            for sn in snippets:
                excerpt_parts.append(f"[{kw}] {sn}")

    excerpt_text = " / ".join(excerpt_parts) if excerpt_parts else None
    if excerpt_text and len(excerpt_text) > 1500:
        excerpt_text = excerpt_text[:1500] + "…(이하 생략, 원문 확인 필요)"

    return {
        "flag": len(matched) > 0, "matched_keywords": matched, "excerpt_text": excerpt_text, "status": "OK",
        "report_nm": report.get("report_nm"), "rcept_no": report.get("rcept_no"),
        "rcept_dt": report.get("rcept_dt"), "year": report.get("year"),
    }


def get_majorstock_pledge_signal(corp_code: Optional[str], api_key: str, months_back: int = 6, timeout: int = 20) -> Dict:
    base = {"flag": False, "matches": [], "status": "기업코드 없음"}
    if not corp_code:
        return base
    if not api_key:
        return {"flag": False, "matches": [], "status": "DART Key 미입력"}
    try:
        resp = requests.get(
            "https://opendart.fss.or.kr/api/majorstock.json",
            params={"crtfc_key": api_key, "corp_code": corp_code}, timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("status") != "000":
            msg = data.get("message") if isinstance(data, dict) else None
            return {"flag": False, "matches": [], "status": msg or "조회 실패/데이터 없음"}

        records = data.get("list", []) or []
        if not records:
            return {"flag": False, "matches": [], "status": "보고 이력 없음"}

        cutoff = datetime.now() - pd.DateOffset(months=months_back)
        matches = []
        for rec in records:
            rcept_dt = str(rec.get("rcept_dt") or "")
            resn = str(rec.get("report_resn") or "")
            if len(rcept_dt) != 8 or not resn:
                continue
            try:
                dt = datetime.strptime(rcept_dt, "%Y%m%d")
            except ValueError:
                continue
            if dt < cutoff:
                continue
            if any(kw in resn for kw in PLEDGE_RESN_KEYWORDS):
                date_label = f"{rcept_dt[:4]}-{rcept_dt[4:6]}-{rcept_dt[6:]}"
                repror = rec.get("repror", "")
                matches.append(f"{date_label} {repror}: {resn}")

        matches.sort(reverse=True)
        return {"flag": len(matches) > 0, "matches": matches, "status": "OK"}
    except Exception:
        return {"flag": False, "matches": [], "status": "조회 실패/데이터 없음"}


def check_pledge_status(
    corp_code: Optional[str], api_key: str, years_to_try, keywords,
    enable_text_screening: bool = True, months_back: int = 6,
) -> Dict:
    majorstock = get_majorstock_pledge_signal(corp_code, api_key, months_back=months_back)
    if enable_text_screening:
        text_signal = screen_pledge_repo(corp_code, api_key, years_to_try, keywords)
    else:
        text_signal = {
            "flag": False, "matched_keywords": [], "excerpt_text": None,
            "status": "스크리닝 미실행", "report_nm": None,
        }
    return {
        "flag": bool(majorstock.get("flag")) or bool(text_signal.get("flag")),
        "majorstock_flag": majorstock.get("flag", False),
        "majorstock_matches": majorstock.get("matches", []),
        "majorstock_status": majorstock.get("status"),
        "matched_keywords": text_signal.get("matched_keywords", []),
        "excerpt_text": text_signal.get("excerpt_text"),
        "text_status": text_signal.get("status"),
        "report_nm": text_signal.get("report_nm"),
    }


def fetch_dart_profile(
    corp_code, dart_api_key, corp_list_available,
    fin_years_to_try, holder_report_attempts, pledge_years_to_try,
    pledge_keywords, enable_text_pledge_screening,
) -> Dict:
    na_status = None if corp_list_available else "DART Key 미입력"

    fin = get_dart_financials(corp_code, dart_api_key, fin_years_to_try)
    holder = get_major_shareholder_group(corp_code, dart_api_key, holder_report_attempts)
    pledge = check_pledge_status(
        corp_code, dart_api_key, pledge_years_to_try, pledge_keywords,
        enable_text_screening=enable_text_pledge_screening,
    )
    addr = get_dart_company_address(corp_code, dart_api_key)

    return {
        "Revenue": fin["revenue"], "NetIncome": fin["net_income"], "FinYear": fin["year"],
        "FinStatus": na_status or fin["status"],
        "HolderTotalStakePct": holder["total_stake_pct"], "HolderDetail": holder["detail"],
        "HolderCount": holder["holder_count"], "HolderYear": holder["year"],
        "HolderReportType": holder["report_type"], "HolderTopName": holder["top_holder_name"],
        "HolderStatus": na_status or holder["status"],
        "PledgeFlag": pledge["flag"],
        "PledgeKeywords": ", ".join(pledge["matched_keywords"]) if pledge["matched_keywords"] else "",
        "PledgeExcerpt": pledge.get("excerpt_text"), "PledgeReportNm": pledge.get("report_nm"),
        "PledgeStatus": na_status or pledge.get("text_status"),
        "PledgeMajorstockFlag": pledge.get("majorstock_flag", False),
        "PledgeMajorstockMatches": " | ".join(pledge.get("majorstock_matches", []))
        if pledge.get("majorstock_matches") else "",
        "PledgeMajorstockStatus": na_status or pledge.get("majorstock_status"),
        "Address": addr["address"], "AddressStatus": na_status or addr["status"],
    }


def parse_manual_query(query_text: Optional[str]) -> List[str]:
    if not query_text:
        return []
    raw_tokens = re.split(r"[,\n]+", query_text)
    return [t.strip() for t in raw_tokens if t.strip()]


def resolve_stock_tokens(tokens: List[str], universe: pd.DataFrame):
    resolved, not_found = [], []
    if universe is None or universe.empty:
        return resolved, tokens

    name_series = universe["Name"].astype(str).str.strip()
    code_series = universe["Code"].astype(str).str.strip()

    for tok in tokens:
        tok_clean = tok.strip()
        row = None
        if tok_clean.isdigit():
            code_match = universe[code_series == tok_clean.zfill(6)]
            if not code_match.empty:
                row = code_match.iloc[0]
        if row is None:
            exact_match = universe[name_series == tok_clean]
            if not exact_match.empty:
                row = exact_match.iloc[0]
        if row is None:
            contains_match = universe[name_series.str.contains(re.escape(tok_clean), case=False, na=False)]
            if not contains_match.empty:
                exact_ci = contains_match[name_series.loc[contains_match.index].str.lower() == tok_clean.lower()]
                row = exact_ci.iloc[0] if not exact_ci.empty else contains_match.iloc[0]
        if row is None:
            not_found.append(tok_clean)
        else:
            resolved.append(row)

    return resolved, not_found


# ──────────────────────────────────────────────────────────────────────────
# 메인 스크리닝 로직 (원본의 전역변수/사이드바 의존을 함수 인자로 대체)
# ──────────────────────────────────────────────────────────────────────────
def run_screening(
    markets: List[str], surge_threshold: float, top_n_universe: int, max_results: int,
    dart_api_key: str, enable_pledge_screening: bool, pledge_keyword_input: str,
) -> Optional[Dict]:
    """급등 종목 자동 스크리닝. 성공 시 {"result_df", "today", "start_date"} 반환, 실패 시 None."""
    today = pd.Timestamp(datetime.now().date())
    last_year = today.year - 1
    three_year_start = last_year - 2
    start_date = min(today - pd.DateOffset(years=2), pd.Timestamp(f"{three_year_start}-01-01"))

    with st.spinner("종목 리스트 로딩 중..."):
        universe = load_universe(tuple(markets))

    if universe.empty:
        st.error("종목 리스트를 불러오지 못했습니다. 네트워크 연결을 확인해주세요.")
        return None

    universe = universe.head(int(top_n_universe))
    st.info(f"시가총액 상위 {len(universe)}개 종목을 대상으로 스크리닝합니다.")

    progress = st.progress(0, text="주가 데이터 수집 및 상승률 계산 중...")
    results = []
    total = len(universe)

    # 시세 데이터 소스에 아예 접속이 안 되는 상황(예: 이 서버에서 국내 데이터
    # 소스가 막혀있음)이면 종목마다 타임아웃을 다 채우며 기다리다 결국 아무
    # 결과도 없이 끝나버린다. 앞쪽 몇 종목이 연속으로 전부 실패하면 그 즉시
    # 중단하고 원인을 알려준다 — 나머지 종목까지 똑같이 실패하며 오래
    # 기다리게 하지 않기 위해서다.
    consecutive_failures = 0
    FAILURE_CIRCUIT_BREAK = 8

    for i, row in enumerate(universe.itertuples(index=False)):
        code = getattr(row, "Code")
        name = getattr(row, "Name")
        marcap = getattr(row, "Marcap", np.nan)
        mkt = getattr(row, "Market", "")
        sector = getattr(row, "Sector", "N/A")

        df = get_price_history(code, start_date, today)
        if df is None:
            consecutive_failures += 1
            if consecutive_failures >= FAILURE_CIRCUIT_BREAK and i + 1 >= FAILURE_CIRCUIT_BREAK:
                progress.empty()
                st.error(
                    f"연속 {consecutive_failures}개 종목의 시세 데이터를 가져오지 못해 스크리닝을 중단합니다. "
                    "이 서버에서 국내 시세 데이터 소스(FinanceDataReader)에 접속이 안 되거나 너무 느린 "
                    "것으로 보입니다. Streamlit Community Cloud처럼 해외 서버에서 실행 중이면 국내 데이터 "
                    "소스 접속이 막히거나 느린 경우가 흔합니다 — 잠시 후 다시 시도하거나, 다른 호스팅 "
                    "환경을 고려해보세요."
                )
                return None
        else:
            consecutive_failures = 0
        surge = compute_surge(df, today)

        if surge is not None and surge["surge_pct"] >= surge_threshold:
            extra = compute_extra_price_stats(df, today)
            results.append({
                "Code": code, "Name": name, "Market": mkt, "Sector": sector, "Marcap": marcap,
                "SurgePct": surge["surge_pct"], "LastClose": surge["last_close"],
                "Recent1MAvgPrice": extra["recent_1m_avg"] if extra else np.nan,
                "Recent1MAvgVolume": extra["recent_1m_vol_avg"] if extra else np.nan,
                "Recent1WAvgVolume": extra["recent_1w_vol_avg"] if extra else np.nan,
                "LastYearAvgPrice": extra["avg_last_year"] if extra else np.nan,
                "ThreeYearAvgPrice": extra["avg_3y"] if extra else np.nan,
                "YoyPct": extra["yoy_pct_vs_last_year"] if extra else np.nan,
                "LastYear": extra["last_year"] if extra else last_year,
                "ThreeYearStart": extra["three_year_start"] if extra else three_year_start,
            })

        if i % 5 == 0 or i == total - 1:
            progress.progress((i + 1) / total, text=f"주가 분석 중... ({i+1}/{total})")

    progress.empty()

    if not results:
        st.warning("조건에 맞는 급등 종목이 없습니다. 임계값을 낮추거나 스캔 종목 수를 늘려보세요.")
        return None

    result_df = pd.DataFrame(results).sort_values("SurgePct", ascending=False).head(int(max_results))

    corp_list = get_dart_client(dart_api_key)
    fin_years_to_try = [today.year - 1, today.year - 2, today.year - 3]
    holder_report_attempts = [
        (today.year, "11012"), (today.year, "11013"),
        (today.year - 1, "11011"), (today.year - 2, "11011"),
    ]
    pledge_years_to_try = [today.year, today.year - 1]

    pledge_keywords = [k.strip() for k in pledge_keyword_input.split(",") if k.strip()]
    if not pledge_keywords:
        pledge_keywords = [k.strip() for k in DEFAULT_PLEDGE_KEYWORDS.split(",")]

    corp_list_available = corp_list is not None

    profiles = []
    dart_progress = st.progress(0, text="DART 재무데이터/최대주주/담보(Repo) 정보 조회 중...")
    for i, r in enumerate(result_df.itertuples(index=False)):
        stock_code = getattr(r, "Code")
        corp_code = find_dart_corp_code(corp_list, stock_code) if corp_list_available else None
        profile = fetch_dart_profile(
            corp_code, dart_api_key, corp_list_available,
            fin_years_to_try, holder_report_attempts, pledge_years_to_try,
            pledge_keywords, enable_pledge_screening,
        )
        profiles.append(profile)
        dart_progress.progress(
            (i + 1) / len(result_df),
            text=f"DART 재무데이터/최대주주/담보(Repo) 정보 조회 중... ({i+1}/{len(result_df)})",
        )
        time.sleep(0.05)
    dart_progress.empty()

    profile_df = pd.DataFrame(profiles)
    for col in profile_df.columns:
        result_df[col] = profile_df[col].values

    result_df["Revenue"] = pd.to_numeric(result_df["Revenue"], errors="coerce")
    result_df["NetIncome"] = pd.to_numeric(result_df["NetIncome"], errors="coerce")
    result_df["HolderTotalStakePct"] = pd.to_numeric(result_df["HolderTotalStakePct"], errors="coerce")

    return {"result_df": result_df, "today": today, "start_date": start_date}


def run_manual_lookup(
    query_text: str, dart_api_key: str, enable_pledge_screening: bool, pledge_keyword_input: str,
) -> Optional[Dict]:
    """급등 여부와 무관하게 지정한 종목들을 동일한 항목으로 조회."""
    tokens = parse_manual_query(query_text)
    if not tokens:
        st.warning("조회할 종목명 또는 종목코드를 입력해주세요.")
        return None

    today = pd.Timestamp(datetime.now().date())
    last_year = today.year - 1
    three_year_start = last_year - 2
    start_date = min(today - pd.DateOffset(years=2), pd.Timestamp(f"{three_year_start}-01-01"))

    with st.spinner("종목 리스트 로딩 중..."):
        universe = load_universe(("KOSPI", "KOSDAQ"))

    if universe.empty:
        st.error("종목 리스트를 불러오지 못했습니다. 네트워크 연결을 확인해주세요.")
        return None

    matched_rows, not_found = resolve_stock_tokens(tokens, universe)
    if not_found:
        st.warning(f"다음 항목은 종목명/종목코드로 찾지 못했습니다: {', '.join(not_found)}")
    if not matched_rows:
        st.error("조회 가능한 종목이 없습니다. 종목명(정확한 명칭) 또는 6자리 종목코드로 입력해주세요.")
        return None

    corp_list = get_dart_client(dart_api_key)
    corp_list_available = corp_list is not None
    fin_years_to_try = [today.year - 1, today.year - 2, today.year - 3]
    holder_report_attempts = [
        (today.year, "11012"), (today.year, "11013"),
        (today.year - 1, "11011"), (today.year - 2, "11011"),
    ]
    pledge_years_to_try = [today.year, today.year - 1]

    pledge_keywords = [k.strip() for k in pledge_keyword_input.split(",") if k.strip()]
    if not pledge_keywords:
        pledge_keywords = [k.strip() for k in DEFAULT_PLEDGE_KEYWORDS.split(",")]

    records = []
    total = len(matched_rows)
    progress = st.progress(0, text="선택 종목 정보 조회 중...")
    for i, row in enumerate(matched_rows):
        code = str(row["Code"])
        name = row["Name"]
        marcap = row.get("Marcap", np.nan)
        mkt = row.get("Market", "")
        sector = row.get("Sector", "N/A")

        df = get_price_history(code, start_date, today)
        surge = compute_surge(df, today)
        extra = compute_extra_price_stats(df, today)

        corp_code = find_dart_corp_code(corp_list, code) if corp_list_available else None
        profile = fetch_dart_profile(
            corp_code, dart_api_key, corp_list_available,
            fin_years_to_try, holder_report_attempts, pledge_years_to_try,
            pledge_keywords, enable_pledge_screening,
        )

        record = {
            "Code": code, "Name": name, "Market": mkt, "Sector": sector, "Marcap": marcap,
            "SurgePct": surge["surge_pct"] if surge else np.nan,
            "LastClose": surge["last_close"] if surge else (extra["last_close"] if extra else np.nan),
            "Recent1MAvgPrice": extra["recent_1m_avg"] if extra else np.nan,
            "Recent1MAvgVolume": extra["recent_1m_vol_avg"] if extra else np.nan,
            "Recent1WAvgVolume": extra["recent_1w_vol_avg"] if extra else np.nan,
            "LastYearAvgPrice": extra["avg_last_year"] if extra else np.nan,
            "ThreeYearAvgPrice": extra["avg_3y"] if extra else np.nan,
            "YoyPct": extra["yoy_pct_vs_last_year"] if extra else np.nan,
            "LastYear": extra["last_year"] if extra else last_year,
            "ThreeYearStart": extra["three_year_start"] if extra else three_year_start,
        }
        record.update(profile)
        records.append(record)

        progress.progress((i + 1) / total, text=f"선택 종목 정보 조회 중... ({i+1}/{total})")
        time.sleep(0.05)
    progress.empty()

    manual_df = pd.DataFrame(records)
    manual_df["Revenue"] = pd.to_numeric(manual_df["Revenue"], errors="coerce")
    manual_df["NetIncome"] = pd.to_numeric(manual_df["NetIncome"], errors="coerce")
    manual_df["HolderTotalStakePct"] = pd.to_numeric(manual_df["HolderTotalStakePct"], errors="coerce")

    return {"result_df": manual_df, "today": today, "start_date": start_date}


# ──────────────────────────────────────────────────────────────────────────
# 엑셀(.xlsx) 생성
# ──────────────────────────────────────────────────────────────────────────
def _format_excel_sheet(writer, df, sheet_name, engine):
    workbook = writer.book
    worksheet = writer.sheets[sheet_name]

    if engine == "xlsxwriter":
        header_fmt = workbook.add_format({
            "bold": True, "bg_color": "#F2F2F2", "border": 1,
            "align": "center", "valign": "vcenter", "text_wrap": True, "font_size": 11,
        })
        int_fmt = workbook.add_format({"num_format": "#,##0", "font_size": 11})
        price_fmt = workbook.add_format({"num_format": "#,##0", "font_size": 11})
        pct_fmt = workbook.add_format({"num_format": "0.00", "font_size": 11})
        text_fmt = workbook.add_format({"font_size": 11, "text_wrap": True, "valign": "top"})

        for col_idx, col_name in enumerate(df.columns):
            worksheet.write(0, col_idx, col_name, header_fmt)
            if "(%)" in col_name or any(k in col_name for k in ["율(%)", "상승률", "Pct"]):
                fmt, width = pct_fmt, 14
            elif any(k in col_name for k in ["평균가", "현재가", "종가", "금액", "매출액", "순이익", "시가총액"]):
                fmt, width = price_fmt, 16
            elif any(k in col_name for k in ["거래량", "주식수"]):
                fmt, width = int_fmt, 16
            elif any(k in col_name for k in ["명단", "키워드", "상세", "발췌", "주소", "보고서", "근거"]):
                fmt, width = text_fmt, 45
            else:
                fmt, width = text_fmt, 16
            worksheet.set_column(col_idx, col_idx, width, fmt)

        worksheet.freeze_panes(1, 1)
        worksheet.autofilter(0, 0, len(df), len(df.columns) - 1)
    else:
        from openpyxl.styles import Alignment, Font, PatternFill

        header_font = Font(bold=True, size=11)
        header_fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
        for col_idx, col_name in enumerate(df.columns, start=1):
            cell = worksheet.cell(row=1, column=col_idx, value=col_name)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            worksheet.column_dimensions[cell.column_letter].width = 18
        worksheet.freeze_panes = "B2"


def build_excel_bytes(display_df, sheet_name="급등종목요약", extra_sheets=None) -> bytes:
    output = io.BytesIO()
    engine = "xlsxwriter" if XLSXWRITER_AVAILABLE else "openpyxl"
    with pd.ExcelWriter(output, engine=engine) as writer:
        display_df.to_excel(writer, index=False, sheet_name=sheet_name, startrow=1, header=False)
        _format_excel_sheet(writer, display_df, sheet_name, engine)
        for extra_name, extra_df in (extra_sheets or {}).items():
            if extra_df is None or extra_df.empty:
                continue
            safe_name = extra_name[:31]
            extra_df.to_excel(writer, index=False, sheet_name=safe_name, startrow=1, header=False)
            _format_excel_sheet(writer, extra_df, safe_name, engine)
    return output.getvalue()


# ──────────────────────────────────────────────────────────────────────────
# 결과 표시용 파생 컬럼 계산
# ──────────────────────────────────────────────────────────────────────────
def build_display_columns(result_df: pd.DataFrame):
    display_df = result_df.copy()

    numeric_cols = [
        "Marcap", "Revenue", "NetIncome", "SurgePct", "LastClose",
        "Recent1MAvgPrice", "Recent1MAvgVolume", "Recent1WAvgVolume", "LastYearAvgPrice", "ThreeYearAvgPrice",
        "HolderTotalStakePct",
    ]
    for col in numeric_cols:
        if col in display_df.columns:
            display_df[col] = pd.to_numeric(display_df[col], errors="coerce")

    last_year_label = (
        int(display_df["LastYear"].iloc[0])
        if "LastYear" in display_df.columns and pd.notna(display_df["LastYear"].iloc[0])
        else datetime.now().year - 1
    )
    three_year_start_label = (
        int(display_df["ThreeYearStart"].iloc[0])
        if "ThreeYearStart" in display_df.columns and pd.notna(display_df["ThreeYearStart"].iloc[0])
        else last_year_label - 2
    )

    display_df["시가총액(억원)"] = (display_df["Marcap"] / 1e8).round(1)
    display_df[f"{last_year_label}년 매출액(백만원)"] = (display_df["Revenue"] / 1e6).round(0)
    display_df[f"{last_year_label}년 당기순이익(백만원)"] = (display_df["NetIncome"] / 1e6).round(0)
    display_df["상승률(%)"] = display_df["SurgePct"].round(2)
    display_df["최근 1개월 평균가"] = display_df["Recent1MAvgPrice"].round(0)
    display_df[f"작년({last_year_label}) 평균가"] = display_df["LastYearAvgPrice"].round(0)
    display_df[f"최근 3개년({three_year_start_label}~{last_year_label}) 평균가"] = display_df["ThreeYearAvgPrice"].round(0)
    display_df["현재가"] = display_df["LastClose"].round(0)
    display_df["최근 1개월 평균거래량"] = display_df["Recent1MAvgVolume"].round(0)
    display_df["최근 1주일 평균거래량"] = display_df["Recent1WAvgVolume"].round(0)
    turnover_1w = (display_df["Recent1WAvgVolume"] * display_df["LastClose"]) / display_df["Marcap"] * 100.0
    display_df["최근1주 평균거래대금 시가총액대비 비율(%)"] = turnover_1w.round(3)
    turnover_1m = (display_df["Recent1MAvgVolume"] * display_df["LastClose"]) / display_df["Marcap"] * 100.0
    display_df["최근1개월 평균거래대금 시가총액대비 비율(%)"] = turnover_1m.round(3)
    display_df["최대주주+특수관계인 합산 지분율(%)"] = display_df["HolderTotalStakePct"].round(2)
    display_df["최대주주기준"] = display_df.apply(
        lambda r: f"{int(r['HolderYear'])} {r['HolderReportType']}"
        if pd.notna(r.get("HolderYear")) and r.get("HolderReportType") else "-",
        axis=1,
    )
    display_df["주식담보/Repo 설정 여부"] = display_df["PledgeFlag"].map(
        lambda v: "⚠ 담보/Repo 신호 있음" if v else "미검출"
    )
    display_df["담보/Repo 근거"] = display_df.apply(
        lambda r: " | ".join(
            [
                s for s in [
                    f"대량보유공시: {r.get('PledgeMajorstockMatches')}"
                    if r.get("PledgeMajorstockFlag") and r.get("PledgeMajorstockMatches") else None,
                    f"반기보고서 키워드: {r.get('PledgeKeywords')}" if r.get("PledgeKeywords") else None,
                ]
                if s
            ]
        ) or "-",
        axis=1,
    )
    display_df["회사 주소"] = display_df["Address"].fillna("N/A")
    display_df["회사 주소"] = display_df["회사 주소"].replace("", "N/A")

    return display_df, last_year_label, three_year_start_label


def render_result_section(
    result_df: pd.DataFrame, today_val, start_date_val, key_prefix: str, section_title: str,
    show_filters: bool, default_surge_threshold: float = 50.0,
) -> None:
    """스크리닝/개별조회 결과를 표 + 다운로드 + 차트로 렌더링한다 (탭 안에 표시)."""
    st.markdown("---")
    st.subheader(f"{section_title} ({len(result_df)}개)")

    display_df, last_year_label, three_year_start_label = build_display_columns(result_df)

    if show_filters:
        with st.expander("🔍 결과 필터", expanded=False):
            available_markets = sorted(display_df["Market"].dropna().unique().tolist())
            market_filter = st.multiselect(
                "시장(코스피/코스닥) 필터", options=available_markets, default=available_markets,
                key=f"{key_prefix}_market_filter",
            )
            max_surge_in_result = float(display_df["상승률(%)"].max()) if not display_df.empty else float(default_surge_threshold)
            min_surge_filter = st.slider(
                "표시할 최소 상승률(%) — 작년 평균가 대비 현재가 상승률", min_value=0.0,
                max_value=max(float(default_surge_threshold), round(max_surge_in_result, 1)),
                value=float(default_surge_threshold), step=5.0,
                key=f"{key_prefix}_surge_filter",
            )
            pledge_filter = st.radio(
                "주식담보/Repo 설정 여부로 필터링",
                ["전체 보기", "⚠ 담보/Repo 신호 있는 종목만 보기", "미검출만 보기"], index=0,
                key=f"{key_prefix}_pledge_filter",
            )

        if market_filter:
            display_df = display_df[display_df["Market"].isin(market_filter)]
        else:
            display_df = display_df.iloc[0:0]
        display_df = display_df[display_df["상승률(%)"] >= min_surge_filter]
        if pledge_filter == "⚠ 담보/Repo 신호 있는 종목만 보기":
            display_df = display_df[display_df["PledgeFlag"] == True]  # noqa: E712
        elif pledge_filter == "미검출만 보기":
            display_df = display_df[display_df["PledgeFlag"] == False]  # noqa: E712

    if display_df.empty:
        st.warning("필터 조건에 맞는 종목이 없습니다." if show_filters else "표시할 종목이 없습니다.")
        return

    show_cols = [
        "Name", "Market", "Sector", "회사 주소", "상승률(%)", "현재가",
        "최근 1개월 평균가", f"작년({last_year_label}) 평균가",
        f"최근 3개년({three_year_start_label}~{last_year_label}) 평균가",
        "시가총액(억원)", "최근 1개월 평균거래량", "최근 1주일 평균거래량",
        "최근1주 평균거래대금 시가총액대비 비율(%)", "최근1개월 평균거래대금 시가총액대비 비율(%)",
        f"{last_year_label}년 매출액(백만원)", f"{last_year_label}년 당기순이익(백만원)",
        "최대주주+특수관계인 합산 지분율(%)", "최대주주기준",
        "주식담보/Repo 설정 여부", "담보/Repo 근거",
    ]
    rename_map = {"Name": "종목명", "Market": "시장", "Sector": "업종"}
    table_view = display_df[show_cols].rename(columns=rename_map)

    st.dataframe(table_view, use_container_width=True, hide_index=True)

    with st.expander("최대주주 및 특수관계인 상세 명단 보기"):
        detail_view = display_df[["Name", "최대주주+특수관계인 합산 지분율(%)", "HolderDetail"]].rename(
            columns={"Name": "종목명", "HolderDetail": "상세 명단 (성명(관계) 지분율)"}
        )
        st.dataframe(detail_view, use_container_width=True, hide_index=True)

    pledge_hit_df = display_df[display_df["PledgeFlag"] == True]  # noqa: E712
    with st.expander(f"⚠ 주식담보/Repo 신호 상세 보기 ({len(pledge_hit_df)}개)"):
        if pledge_hit_df.empty:
            st.caption("검출된 종목이 없습니다.")
        else:
            excerpt_view = pledge_hit_df[["Name", "담보/Repo 근거", "PledgeExcerpt", "PledgeReportNm"]].rename(
                columns={"Name": "종목명", "PledgeExcerpt": "반기보고서 원문 발췌 (키워드 앞뒤 약 100자)", "PledgeReportNm": "참조 보고서"}
            )
            st.dataframe(excerpt_view, use_container_width=True, hide_index=True)
            st.caption(
                "'담보/Repo 근거'는 대량보유상황보고서(5% 이상 보유자)의 보고사유 문구와 "
                "반기보고서 원문 키워드 검출 결과를 함께 보여줍니다. 5% 미만 보유자의 담보 설정은 "
                "반영되지 않을 수 있으니, 실제 계약 조건은 반드시 DART 원문 공시를 직접 확인하세요."
            )

    dl_col1, dl_col2 = st.columns(2)
    with dl_col1:
        csv = table_view.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            "결과 CSV 다운로드", csv, f"{key_prefix}_stocks.csv", "text/csv",
            use_container_width=True, key=f"{key_prefix}_csv_dl",
        )
    with dl_col2:
        excerpt_export = pledge_hit_df[["Name", "담보/Repo 근거", "PledgeExcerpt", "PledgeReportNm"]].rename(
            columns={"Name": "종목명", "PledgeExcerpt": "원문 발췌", "PledgeReportNm": "참조 보고서"}
        )
        excel_bytes = build_excel_bytes(table_view, sheet_name="결과요약", extra_sheets={"담보Repo_근거": excerpt_export})
        st.download_button(
            "결과 Excel(.xlsx) 다운로드", excel_bytes, f"{key_prefix}_stocks.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True, key=f"{key_prefix}_excel_dl",
        )

    filtered_result_df = result_df[result_df["Name"].isin(display_df["Name"])]

    st.subheader("상승률 비교")
    bar_df = filtered_result_df.sort_values("SurgePct", ascending=True).copy()
    bar_df["담보/Repo"] = bar_df["PledgeFlag"].map(lambda v: "신호 있음" if v else "미검출")
    fig_bar = px.bar(
        bar_df, x="SurgePct", y="Name", orientation="h",
        labels={"SurgePct": "상승률 (%)", "Name": "종목명", "담보/Repo": "주식담보/Repo"},
        color="담보/Repo", color_discrete_map={"신호 있음": "#D62728", "미검출": "#4C78A8"},
    )
    fig_bar.update_layout(height=max(400, 20 * len(bar_df)))
    st.plotly_chart(fig_bar, use_container_width=True)

    valid_fin = filtered_result_df.dropna(subset=["Revenue", "NetIncome"])
    if not valid_fin.empty:
        st.subheader("재무 지표 vs 시가총액")
        fig_bubble = px.scatter(
            valid_fin, x="Revenue", y="NetIncome", size="Marcap", color="SurgePct", hover_name="Name",
            labels={"Revenue": "매출액(원)", "NetIncome": "당기순이익(원)", "SurgePct": "상승률(%)"},
            color_continuous_scale="Viridis",
        )
        st.plotly_chart(fig_bubble, use_container_width=True)
    else:
        st.caption("DART 재무데이터가 없어 재무 버블차트는 생략되었습니다. (API Key 확인 필요)")

    st.markdown("---")
    st.subheader("개별 종목 상세 차트")
    selected_name = st.selectbox("종목 선택", filtered_result_df["Name"].tolist(), key=f"{key_prefix}_stock_select")
    selected_row = filtered_result_df[filtered_result_df["Name"] == selected_name].iloc[0]
    selected_code = selected_row["Code"]

    pledge_note = ""
    if selected_row.get("PledgeFlag"):
        evid = display_df.loc[display_df["Name"] == selected_name, "담보/Repo 근거"]
        evid_str = evid.iloc[0] if not evid.empty else ""
        pledge_note = f" — ⚠ 담보/Repo 신호: {evid_str}"

    hist = get_price_history(selected_code, start_date_val, today_val)
    if hist is not None:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=hist.index, y=hist["Close"], name="종가", line=dict(color="royalblue")))
        fig.update_layout(
            title=f"{selected_name} ({selected_code}) 주가 추이{pledge_note}",
            xaxis_title="날짜", yaxis_title="종가(원)", height=400,
        )
        st.plotly_chart(fig, use_container_width=True)

        fig_vol = go.Figure()
        fig_vol.add_trace(go.Bar(x=hist.index, y=hist["Volume"], name="거래량", marker_color="orange"))
        fig_vol.update_layout(
            title=f"{selected_name} ({selected_code}) 거래량 추이",
            xaxis_title="날짜", yaxis_title="거래량", height=300,
        )
        st.plotly_chart(fig_vol, use_container_width=True)
    else:
        st.warning("해당 종목의 시세 데이터를 불러오지 못했습니다.")


# ──────────────────────────────────────────────────────────────────────────
# 탭 렌더링 진입점 — app.py 에서 `with tab_sg: surge_scanner.render_tab(api_key)` 로 호출
# ──────────────────────────────────────────────────────────────────────────
def render_tab(dart_api_key: str) -> None:
    st.subheader("급등 주식 스크리너 + 재무/최대주주/담보대출 검토")
    st.caption(
        "⚠ 본 도구는 데이터 조회/분석을 위한 참고용입니다. 투자 자문·매매 추천이 아니며, "
        "투자 판단과 책임은 본인에게 있습니다. 주식담보대출/Repo 항목은 원문 키워드/보고사유 검출 "
        "결과이므로, 실제 계약 존재 여부는 반드시 DART 원문 공시를 직접 확인해야 합니다."
    )

    if not FDR_AVAILABLE:
        st.error(
            "FinanceDataReader 패키지를 불러오지 못했습니다. `pip install -U finance-datareader` 로 "
            f"설치해주세요.\n\n상세 에러: `{FDR_IMPORT_ERROR}`"
        )
        return

    with st.expander("스크리닝 설정", expanded=True):
        sg_markets = st.multiselect("시장 선택", ["KOSPI", "KOSDAQ"], default=["KOSPI", "KOSDAQ"], key="sg_markets")
        st.caption(
            "상승률 계산 기준: **작년(전년도) 평균 종가 대비 현재가**로 고정되어 있습니다. "
            "(상승률(%) = (현재가 − 작년 평균가) ÷ 작년 평균가 × 100)"
        )
        sg_surge_threshold = st.number_input(
            "급등 판정 기준 상승률(%) — 작년 평균가 대비 현재가", value=50.0, step=5.0, min_value=0.0, key="sg_threshold",
        )
        sg_top_n = st.number_input(
            "스캔할 최대 종목 수 (시가총액 상위 순, 속도조절용)", value=200, min_value=20, max_value=2000, step=20,
            key="sg_top_n",
            help="KOSPI+KOSDAQ 전체는 2,000개가 넘어 전종목 스캔 시 매우 오래 걸립니다. 시가총액 상위 N개 안에서만 스크리닝합니다.",
        )
        sg_max_results = st.number_input(
            "결과로 표시할 최대 종목 수", value=30, min_value=5, max_value=200, step=5, key="sg_max_results",
        )
        sg_enable_pledge = st.checkbox(
            "주식담보대출/Repo 원문 키워드 스크리닝 실행", value=True, key="sg_enable_pledge",
            help="최신 반기보고서 원문(zip)을 종목별로 내려받아 키워드를 검색합니다. 결과 종목 수가 많을수록 다소 시간이 걸릴 수 있습니다.",
        )
        sg_pledge_keywords = st.text_input(
            "검색 키워드(쉼표로 구분)", value=DEFAULT_PLEDGE_KEYWORDS, key="sg_pledge_keywords",
        )
        sg_run = st.button("스크리닝 실행", type="primary", use_container_width=True, key="sg_run")

    with st.expander("개별 종목 직접 조회", expanded=False):
        st.caption(
            "급등 여부와 무관하게, 원하는 종목을 직접 지정해서 동일한 항목(가격 통계, 재무, "
            "최대주주+특수관계인 지분율, 담보/Repo 여부, 주소)을 조회합니다."
        )
        sg_manual_query = st.text_area(
            "종목명 또는 종목코드 (쉼표 또는 줄바꿈으로 구분)", placeholder="예) 삼성전자, 000660\nNAVER",
            height=90, key="sg_manual_query",
        )
        sg_manual_run = st.button("선택 종목 조회", use_container_width=True, key="sg_manual_run")

    if not DART_FSS_AVAILABLE and dart_api_key:
        st.info(
            "dart-fss 패키지를 불러오지 못해 재무데이터/최대주주/담보대출 검토 항목은 'N/A'로 표시됩니다. "
            f"상세: `{DART_FSS_IMPORT_ERROR}`"
        )
    if not dart_api_key:
        st.caption("사이드바에 OpenDART API 키를 입력하면 재무데이터/최대주주/담보대출 검토 항목이 함께 표시됩니다.")

    if sg_run:
        outcome = run_screening(
            sg_markets, float(sg_surge_threshold), int(sg_top_n), int(sg_max_results),
            dart_api_key, sg_enable_pledge, sg_pledge_keywords,
        )
        if outcome is not None:
            st.session_state["surge_result"] = outcome

    if sg_manual_run:
        outcome = run_manual_lookup(sg_manual_query, dart_api_key, sg_enable_pledge, sg_pledge_keywords)
        if outcome is not None:
            st.session_state["surge_manual_result"] = outcome

    has_auto = "surge_result" in st.session_state
    has_manual = "surge_manual_result" in st.session_state

    if has_auto:
        auto = st.session_state["surge_result"]
        render_result_section(
            auto["result_df"], auto["today"], auto["start_date"], key_prefix="sg_auto",
            section_title="급등 종목 요약", show_filters=True, default_surge_threshold=float(sg_surge_threshold),
        )

    if has_manual:
        manual = st.session_state["surge_manual_result"]
        render_result_section(
            manual["result_df"], manual["today"], manual["start_date"], key_prefix="sg_manual",
            section_title="개별 종목 조회 결과", show_filters=False,
        )

    if not has_auto and not has_manual:
        st.info("위에서 조건을 설정하고 '스크리닝 실행'을 누르거나, '개별 종목 직접 조회'에 종목을 입력해보세요.")
