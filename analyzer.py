# -*- coding: utf-8 -*-
"""매수 유형 분류 · 평단가 계산 · 스캔 오케스트레이션."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

import config
import stock_data
from dart_client import DartClient, to_number

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────
# 취득/처분 방법 분류
# 앞쪽 규칙이 우선. (정규식, 거래유형, 매수구분, 방향)
# ──────────────────────────────────────────────────────────────────────────
METHOD_RULES: Tuple[Tuple[str, str, str, str], ...] = (
    (r"장내\s*매도|시장내\s*매도|장내\s*처분",         "장내매도",       "장내",   "매도"),
    (r"장외\s*매도|장외\s*처분|주식\s*양도",           "장외매도",       "장외",   "매도"),
    (r"시간외\s*(대량)?\s*매매|블록\s*딜|블록딜",       "시간외매매",     "시간외", "매수"),
    (r"장내\s*매수|시장내\s*매수|장내\s*취득|장내매집", "장내매수",       "장내",   "매수"),
    (r"장외\s*매수|장외\s*취득|상대\s*매매",           "장외매수",       "장외",   "매수"),
    (r"양수도|양수\s*계약|인수\s*계약|계약\s*인수|주식\s*양수", "계약인수(양수도)", "장외", "매수"),
    (r"유상\s*증자|제3자\s*배정|신주\s*인수|공모\s*참여", "유상증자 참여", "기타",  "매수"),
    (r"전환\s*청구|전환권|신주인수권\s*행사|워런트|스톡\s*옵션|주식\s*매수\s*선택권", "전환/행사", "기타", "매수"),
    (r"상속|증여",                                     "상속/증여",      "기타",   "매수"),
    (r"무상\s*증자|주식\s*배당|액면\s*분할|주식\s*분할", "무상증자/주식배당", "기타", "매수"),
    (r"현물\s*출자|합병|분할\s*합병|포괄적\s*교환",     "합병/현물출자",  "기타",   "매수"),
    (r"담보\s*(권)?\s*(실행|취득)|반대\s*매매|대물\s*변제", "담보권 실행",  "기타",   "매수"),
    (r"신탁|대차|대여|반환",                           "신탁/대차",      "기타",   "기타"),
    (r"매수|취득",                                     "기타매수",       "기타",   "매수"),
    (r"매도|처분",                                     "기타매도",       "기타",   "매도"),
)
_COMPILED = [(re.compile(p), t, c, d) for p, t, c, d in METHOD_RULES]

BUY_CATEGORY_ORDER = ["장내매수", "시간외매매", "장외매수", "계약인수(양수도)", "유상증자 참여",
                      "전환/행사", "상속/증여", "무상증자/주식배당", "합병/현물출자",
                      "담보권 실행", "기타매수"]


def classify_method(text: str, delta: Optional[float] = None) -> Dict[str, str]:
    """취득/처분 방법 문자열 → 거래유형 / 매수구분 / 방향."""
    blob = re.sub(r"\s+", " ", str(text or "")).strip()
    for pattern, ttype, cat, direction in _COMPILED:
        if pattern.search(blob):
            if delta is not None and delta != 0:
                direction = "매수" if delta > 0 else "매도"
                if direction == "매도" and ttype.endswith("매수"):
                    ttype = ttype.replace("매수", "매도")
            return {"거래유형": ttype, "매수구분": cat, "방향": direction}
    if delta is not None and delta != 0:
        return {"거래유형": "미상", "매수구분": "기타", "방향": "매수" if delta > 0 else "매도"}
    return {"거래유형": "미상", "매수구분": "기타", "방향": "기타"}


def enrich_changes(details: pd.DataFrame) -> pd.DataFrame:
    """세부변동내역에 거래유형·취득금액 컬럼 추가."""
    if details is None or details.empty:
        return pd.DataFrame(
            columns=["보고자", "변동일", "취득처분방법", "주식종류", "변동전", "증감", "변동후",
                     "단가", "거래유형", "매수구분", "방향", "거래금액"]
        )
    df = details.copy()
    tags = df.apply(lambda r: classify_method(r.get("취득처분방법"), r.get("증감")), axis=1)
    df["거래유형"] = [t["거래유형"] for t in tags]
    df["매수구분"] = [t["매수구분"] for t in tags]
    df["방향"] = [t["방향"] for t in tags]
    df["거래금액"] = df.apply(
        lambda r: abs(r["증감"]) * r["단가"]
        if pd.notna(r.get("증감")) and pd.notna(r.get("단가"))
        else np.nan,
        axis=1,
    )
    return df


def weighted_avg_price(details: pd.DataFrame) -> Tuple[Optional[float], float, float]:
    """매수 건에 대한 (수량가중 평균단가, 총 취득수량, 총 취득금액)."""
    if details is None or details.empty:
        return None, 0.0, 0.0
    buys = details[(details.get("방향") == "매수") & details["증감"].notna() & (details["증감"] > 0)]
    if buys.empty:
        return None, 0.0, 0.0
    qty_total = float(buys["증감"].sum())
    priced = buys[buys["단가"].notna() & (buys["단가"] > 0)]
    if priced.empty:
        return None, qty_total, 0.0
    amount = float((priced["증감"] * priced["단가"]).sum())
    qty_priced = float(priced["증감"].sum())
    avg = amount / qty_priced if qty_priced else None
    return avg, qty_total, amount


def return_vs_avg(avg_price: Optional[float], current_price: Optional[float]) -> Optional[float]:
    """평균 매수단가 대비 현재가 수익률(%)."""
    if not avg_price or not current_price:
        return None
    try:
        return round((float(current_price) / float(avg_price) - 1) * 100, 2)
    except ZeroDivisionError:
        return None


def summarize_pledges(pledges: pd.DataFrame, holding_shares: Optional[float] = None,
                      listed_shares: Optional[float] = None) -> Dict[str, Optional[float]]:
    """담보계약 요약: 총 담보주식수, 보유대비/상장주식수대비 비중, 담보권자 목록."""
    result = {"담보건수": 0, "담보주식수": None, "보유대비담보비중(%)": None,
              "상장주식대비담보비중(%)": None, "담보권자": ""}
    if pledges is None or pledges.empty:
        return result
    qty = pd.to_numeric(pledges.get("계약주식수"), errors="coerce")
    total = float(qty.sum()) if qty.notna().any() else None
    result["담보건수"] = int(len(pledges))
    result["담보주식수"] = total
    if total and holding_shares:
        result["보유대비담보비중(%)"] = round(total / float(holding_shares) * 100, 2)
    if total and listed_shares:
        result["상장주식대비담보비중(%)"] = round(total / float(listed_shares) * 100, 2)
    parties = [p for p in pledges.get("계약상대방", pd.Series(dtype=str)).astype(str).unique() if p.strip()]
    result["담보권자"] = ", ".join(parties[:5])
    return result


def stocks_with_transaction_type(summary: pd.DataFrame, tx_type: str = "장내매수") -> set:
    """스캔 요약(summary)에서 지정 거래유형이 한 번이라도 나타난 종목코드 집합.

    한 공시(요약 행)에 여러 거래유형이 섞여 있을 수 있어 '거래유형상세' 컬럼
    (해당 공시에 포함된 모든 거래유형을 콤마로 나열한 문자열)을 기준으로 판단한다.
    '주요거래유형'(공시별 최우선순위 1개)만 보면 같은 공시 안에 장내매수가 섞여
    있어도 다른 유형이 대표로 뽑혀 누락될 수 있어, 더 넓게 잡아내는 이 방식을 쓴다.

    조회 기간 내 대주주·특수관계인이 한 번이라도 장내매수한 종목만 스크리닝할 때
    사용한다: `codes = stocks_with_transaction_type(result.summary, "장내매수")`.
    """
    if summary is None or summary.empty or "거래유형상세" not in summary.columns:
        return set()
    mask = summary["거래유형상세"].astype(str).str.contains(tx_type, na=False, regex=False)
    return set(summary.loc[mask, "종목코드"])


# ──────────────────────────────────────────────────────────────────────────
# 스캔 파라미터 / 결과
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class ScanParams:
    bgn_de: str
    end_de: str
    cap_limit: int = config.MARKET_CAP_LIMIT
    markets: Sequence[str] = ("KOSPI", "KOSDAQ")
    max_corps: Optional[int] = None          # 원문까지 파싱할 최대 기업 수. None = 제한 없음(전체)
    min_buy_amount: float = 0.0              # 최소 취득금액(원)
    buy_categories: Sequence[str] = ()       # 비었으면 전체
    include_pledge: bool = True
    report_types: Sequence[str] = ("대량보유", "임원·주요주주")
    target_companies: Sequence[Dict[str, str]] = ()
    # 비어있지 않으면 시가총액 조건/전체 시장 스캔을 건너뛰고 지정한 종목만 분석한다.
    # 각 원소: {"corp_code": DART 8자리, "corp_name": ..., "stock_code": 6자리, "시장": "KOSPI"/"KOSDAQ"}
    guarantee_onmarket_buy: bool = False
    # True 면 시가총액 조건을 만족하는 기업만 원문을 열어보는 게 아니라, 공시를 낸 기업
    # 전체의 원문을 열어봐서 장내매수 이력이 있으면 시가총액 조건과 무관하게 무조건
    # 결과에 포함시킨다. 정확도는 더 높지만(대형주 장내매수를 놓치지 않음) 원문을 훨씬
    # 많이 열어봐야 해서 느리다. False(기본값)면 시가총액 조건을 만족하는 기업만 원문을
    # 분석해 빠르다(공시를 낸 기업만 대상으로 시가총액을 조회하므로 이미 전체 시장을
    # 훑는 것보다는 빠르고 안정적이다).


@dataclass
class ScanResult:
    summary: pd.DataFrame = field(default_factory=pd.DataFrame)
    details: pd.DataFrame = field(default_factory=pd.DataFrame)
    pledges: pd.DataFrame = field(default_factory=pd.DataFrame)
    filings: pd.DataFrame = field(default_factory=pd.DataFrame)
    universe: pd.DataFrame = field(default_factory=pd.DataFrame)
    snapshot: pd.DataFrame = field(default_factory=pd.DataFrame)
    log: List[str] = field(default_factory=list)


def _ratio_from_reports(major: pd.DataFrame, ele: pd.DataFrame, rcept_no: str) -> Dict[str, Optional[float]]:
    """공시 접수번호에 해당하는 지분율(변동 전/후) 추출."""
    out = {"변동전지분율(%)": None, "변동후지분율(%)": None, "보유주식수": None, "보고자": ""}
    if major is not None and not major.empty and "rcept_no" in major.columns:
        row = major[major["rcept_no"].astype(str) == str(rcept_no)]
        if len(row):
            r = row.iloc[0]
            after = to_number(r.get("stkrt"))
            delta = to_number(r.get("stkrt_irds"))
            out["변동후지분율(%)"] = after
            out["변동전지분율(%)"] = round(after - delta, 2) if (after is not None and delta is not None) else None
            out["보유주식수"] = to_number(r.get("stkqy"))
            out["보고자"] = str(r.get("repror", "")).strip()
            return out
    if ele is not None and not ele.empty and "rcept_no" in ele.columns:
        row = ele[ele["rcept_no"].astype(str) == str(rcept_no)]
        if len(row):
            r = row.iloc[0]
            out["변동후지분율(%)"] = to_number(r.get("sp_stock_lmp_rate"))
            irds = to_number(r.get("sp_stock_lmp_irds_rate"))
            if out["변동후지분율(%)"] is not None and irds is not None:
                out["변동전지분율(%)"] = round(out["변동후지분율(%)"] - irds, 2)
            out["보유주식수"] = to_number(r.get("sp_stock_lmp_cnt"))
            out["보고자"] = str(r.get("repror", "")).strip()
    return out


def _process_company_filings(
    client: DartClient,
    params: ScanParams,
    get_fund: Callable[[str, str], Dict[str, Optional[float]]],
    corp_code: str,
    corp_name: str,
    stock_code: str,
    market_name: str,
    current_price: Optional[float],
    listed_shares: Optional[float],
    market_cap: Optional[float],
    filings_sub: pd.DataFrame,
    note: Callable[[str], None],
) -> Tuple[List[Dict], List[pd.DataFrame], List[pd.DataFrame]]:
    """한 기업의 지분공시 목록을 순회하며 원문을 파싱해 요약/세부/담보 행을 만든다.

    전체 스캔과 종목 지정 분석이 이 로직을 공유한다.
    """
    summary_rows: List[Dict] = []
    detail_frames: List[pd.DataFrame] = []
    pledge_frames: List[pd.DataFrame] = []

    try:
        major = client.major_stock_reports(corp_code, params.bgn_de, params.end_de)
        ele = client.executive_reports(corp_code, params.bgn_de, params.end_de)
    except Exception as exc:
        note(f"{corp_name}: 지분공시 요약 조회 실패 ({exc})")
        major = ele = pd.DataFrame()

    for _, filing in filings_sub.iterrows():
        rcept_no = str(filing["rcept_no"])
        markup = client.document_text(rcept_no)
        if not markup:
            continue
        details = enrich_changes(client.parse_change_details(markup))
        pledges = client.parse_pledge_contracts(markup) if params.include_pledge else pd.DataFrame()

        if not details.empty:
            details = details.assign(종목코드=stock_code, 종목명=corp_name,
                                     공시일=str(filing["rcept_dt"]), 접수번호=rcept_no,
                                     보고서명=str(filing["report_nm"]))
            detail_frames.append(details)
        if pledges is not None and not pledges.empty:
            pledges = pledges.assign(종목코드=stock_code, 종목명=corp_name,
                                     공시일=str(filing["rcept_dt"]), 접수번호=rcept_no)
            pledge_frames.append(pledges)

        avg_price, buy_qty, buy_amount = weighted_avg_price(details)
        if buy_qty <= 0:
            continue                          # 순매수 없는 공시는 제외
        buys = details[details["방향"] == "매수"]
        categories = [c for c in BUY_CATEGORY_ORDER if c in set(buys["거래유형"])]
        main_cat = categories[0] if categories else "미상"
        coarse = buys["매수구분"].mode().iat[0] if len(buys) else "기타"

        if params.buy_categories and main_cat not in params.buy_categories:
            continue
        if buy_amount and buy_amount < params.min_buy_amount:
            continue

        ratio = _ratio_from_reports(major, ele, rcept_no)
        pledge_stat = summarize_pledges(pledges, ratio.get("보유주식수"), listed_shares)
        fund = get_fund(stock_code, market_name)

        summary_rows.append(
            {
                "종목코드": stock_code,
                "종목명": corp_name,
                "시장": market_name,
                "시가총액(억)": round(market_cap / 1e8, 1) if market_cap else None,
                "공시일": str(filing["rcept_dt"]),
                "보고서명": str(filing["report_nm"]),
                "보고자": ratio.get("보고자") or (buys["보고자"].iat[0] if len(buys) else ""),
                "매수구분": coarse,
                "주요거래유형": main_cat,
                "거래유형상세": ", ".join(sorted(set(buys["거래유형"]))),
                "취득수량": int(buy_qty),
                "평균취득단가": round(avg_price, 1) if avg_price else None,
                "취득금액(백만)": round(buy_amount / 1e6, 1) if buy_amount else None,
                "변동전지분율(%)": ratio.get("변동전지분율(%)"),
                "변동후지분율(%)": ratio.get("변동후지분율(%)"),
                "보유주식수": ratio.get("보유주식수"),
                "현재가": current_price,
                "단가대비수익률(%)": return_vs_avg(avg_price, current_price),
                "담보건수": pledge_stat["담보건수"],
                "담보주식수": pledge_stat["담보주식수"],
                "보유대비담보비중(%)": pledge_stat["보유대비담보비중(%)"],
                "담보권자": pledge_stat["담보권자"],
                "PER": fund.get("PER"),
                "PBR": fund.get("PBR"),
                "EPS": fund.get("EPS"),
                "BPS": fund.get("BPS"),
                "접수번호": rcept_no,
                "공시링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
            }
        )

    return summary_rows, detail_frames, pledge_frames


def _finalize(result: ScanResult, summary_rows: List[Dict], detail_frames: List[pd.DataFrame],
             pledge_frames: List[pd.DataFrame]) -> None:
    result.summary = pd.DataFrame(summary_rows)
    if not result.summary.empty:
        result.summary = result.summary.sort_values(["공시일", "취득금액(백만)"], ascending=[False, False])
        result.summary = result.summary.reset_index(drop=True)
    result.details = pd.concat(detail_frames, ignore_index=True) if detail_frames else pd.DataFrame()
    result.pledges = pd.concat(pledge_frames, ignore_index=True) if pledge_frames else pd.DataFrame()


def run_scan(
    client: DartClient,
    params: ScanParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> ScanResult:
    """전체 스캔 파이프라인.

    1) 기간 내 지분공시 목록을 먼저 전부 확보한다 (시가총액과 무관하게, DART 공시검색 API 1회 순회)
    2) 공시를 낸 기업만 골라 시가총액을 조회한다 — 전체 상장기업(~2,500개)이 아니라
       실제로 공시를 낸 기업(보통 수십~수백 개)만 대상으로 하므로, '특정 종목 지정'
       분석과 똑같이 stock_data.snapshot_for_tickers() 를 재사용한다. 재시도 횟수도
       더 넉넉하고 조회 대상도 훨씬 적어 전체 시장을 훑을 때보다 빠르고 안정적이다.
    3) params.guarantee_onmarket_buy 가 False(기본값)면 이 중 시가총액이 cap_limit
       미만인 기업만 남기고, 그 기업들의 원문만 연다(빠름). True 면 시가총액과
       무관하게 공시를 낸 기업 전체의 원문을 열어본 뒤, 장내매수 이력이 있는
       기업은 시가총액 조건과 무관하게 결과에 포함시킨다(느리지만 더 정확).
    4) 매수(증감>0) 공시의 원문을 내려받아 단가·방법·담보계약 파싱

    과거에는 순서가 반대였다: 전체 상장기업(KOSPI+KOSDAQ 약 2,500개)의 시가총액을
    먼저 스냅샷하고, 그중 소형주와 공시 목록을 교집합했다. 이 방식은 스냅샷 단계에서
    조회가 실패한(요청 제한 등) 종목이 있으면 그 종목이 실제로 공시를 냈고 시가총액
    조건도 만족하더라도 조용히 결과에서 빠지는 문제가 있었다 — "개별 종목 지정
    분석에서는 나오는데 전체 스캔에서는 안 나온다"는 현상의 원인이었다. 공시 목록을
    먼저 구하고 그 기업들만 시가총액을 조회하도록 순서를 바꿔 이 문제를 근본적으로
    없앴다(전체 시장을 훑지 않으므로 속도도 함께 개선된다).

    params.target_companies 가 채워져 있으면 시가총액 조건과 무관하게 지정한
    종목만 분석한다(run_scan_for_companies 로 위임).
    """
    if params.target_companies:
        return run_scan_for_companies(client, params, progress=progress)

    result = ScanResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    # 1) 지분공시 목록 (시가총액과 무관하게 전체 시장을 먼저 훑는다)
    tick(0.05, "지분공시 목록 검색 중…")
    corp_cls = tuple({"KOSPI": "Y", "KOSDAQ": "K"}[m] for m in params.markets if m in ("KOSPI", "KOSDAQ"))
    filings = client.search_ownership_filings(params.bgn_de, params.end_de, corp_cls=corp_cls)
    if filings.empty:
        note("해당 기간에 지분공시가 없습니다.")
        return result
    filings["stock_code"] = filings["stock_code"].astype(str).str.zfill(6)
    filings = filings[filings["stock_code"] != "000000"]
    filings = filings[filings["report_type"].isin(list(params.report_types))]
    if filings.empty:
        note("선택한 공시 종류(대량보유/임원·주요주주)에 해당하는 공시가 없습니다.")
        return result
    note(f"기간 내 지분공시 {len(filings):,}건 / 기업 {filings['corp_code'].nunique():,}개")

    # 2) 공시를 낸 기업만 골라 시가총액 조회 (전체 상장기업이 아니라 이 기업들만)
    market_name_of = {"Y": "KOSPI", "K": "KOSDAQ", "N": "KONEX"}
    filed = (
        filings[["corp_code", "corp_name", "stock_code", "corp_cls"]]
        .drop_duplicates("stock_code")
        .assign(시장=lambda d: d["corp_cls"].map(market_name_of).fillna("KOSPI"))
    )
    tick(0.15, f"공시를 낸 기업 {len(filed):,}개 시가총액 조회 중…")
    snap_rows = filed.rename(columns={"stock_code": "종목코드", "corp_name": "종목명"})[
        ["종목코드", "종목명", "시장"]
    ].to_dict("records")

    def _snap_progress(done: int, total: int) -> None:
        tick(0.15 + 0.05 * (done / total if total else 1), f"시가총액 조회 중… ({done}/{total}개 기업)")

    snap_stats: Dict = {}
    snapshot = stock_data.snapshot_for_tickers(snap_rows, progress=_snap_progress, stats=snap_stats)
    elapsed = snap_stats.get("elapsed_sec")
    note(
        f"공시 기업 {len(filed):,}개 중 시가총액 조회 성공 {len(snapshot):,}개"
        + (f" ({elapsed:.0f}초 소요)" if elapsed is not None else "")
    )
    if len(filed) and len(snapshot) < len(filed) * 0.7:
        note(
            "⚠ 시가총액 조회 성공률이 낮습니다. Yahoo Finance 요청 제한(rate limit)일 수 있어 "
            "일부 기업이 이번 결과에서 빠졌을 수 있습니다. 잠시 후 다시 시도하거나, 특정 "
            "종목이 안 보이면 '특정 종목 지정' 모드로 직접 확인해보세요."
        )

    # 3) 시가총액 조건 적용 시점 — 두 가지 방식
    #   기본값(guarantee_onmarket_buy=False, 빠름): 여기서 바로 cap_limit 미만
    #   기업만 남기고, 그 기업들의 원문만 연다. 조건을 넘는 대형주는 원문을
    #   열어보지 않으므로 빠르다.
    #   guarantee_onmarket_buy=True(느림, 더 정확): 장내매수 여부는 원문을
    #   파싱해봐야 알 수 있으므로, 여기서는 거르지 않고 공시를 낸 기업
    #   전체의 원문을 연 뒤, 최종 결과 단계에서 (a) 시가총액 조건을 만족하거나
    #   (b) 장내매수 이력이 있는 건만 남긴다(아래 5번 참고). 대형주의 장내매수도
    #   놓치지 않지만, 원문을 훨씬 많이 열어봐야 해서 느리다.
    if params.guarantee_onmarket_buy:
        result.snapshot = snapshot
        result.universe = snapshot
    else:
        universe = snapshot[snapshot["시가총액"] < params.cap_limit].reset_index(drop=True) if not snapshot.empty else snapshot
        result.snapshot, result.universe = snapshot, universe
        note(f"시가총액 {params.cap_limit/1e12:.2f}조 원 미만 종목 {len(universe):,}개")
        filings = filings[filings["stock_code"].isin(set(universe["종목코드"]))]

    filings = filings.sort_values("rcept_dt", ascending=False).reset_index(drop=True)
    result.filings = filings
    if not params.guarantee_onmarket_buy:
        note(f"기간 내 소형주 지분공시 {len(filings):,}건 / 기업 {filings['corp_code'].nunique():,}개")
    if filings.empty:
        return result

    # 4) 기업 단위 순회 (max_corps 가 None 이면 공시를 낸 기업 전체를 분석한다)
    cap_map = snapshot.set_index("종목코드") if not snapshot.empty else snapshot
    corp_order = list(dict.fromkeys(filings["corp_code"]))
    if params.max_corps:
        corp_order = corp_order[: params.max_corps]
    if params.max_corps and filings["corp_code"].nunique() > params.max_corps:
        note(f"'원문 분석 최대 기업 수' 제한으로 {params.max_corps}/{filings['corp_code'].nunique()}개 기업만 분석합니다.")

    summary_rows: List[Dict] = []
    detail_frames: List[pd.DataFrame] = []
    pledge_frames: List[pd.DataFrame] = []

    fund_cache: Dict[str, Dict[str, Optional[float]]] = {}

    def get_fund(stock_code: str, market: str) -> Dict[str, Optional[float]]:
        # yfinance .info 조회는 건당 다소 무거우므로(약 0.5~1.5초) 종목별로 한 번만 호출한다.
        if stock_code not in fund_cache:
            try:
                fund_cache[stock_code] = stock_data.get_fundamental(stock_code, market=market)
            except Exception:
                fund_cache[stock_code] = {}
        return fund_cache[stock_code]

    for idx, corp_code in enumerate(corp_order, start=1):
        sub = filings[filings["corp_code"] == corp_code]
        corp_name = str(sub.iloc[0]["corp_name"])
        stock_code = str(sub.iloc[0]["stock_code"])
        tick(0.15 + 0.8 * idx / max(len(corp_order), 1), f"[{idx}/{len(corp_order)}] {corp_name} 분석 중…")

        base = cap_map.loc[stock_code] if stock_code in cap_map.index else None
        current_price = float(base["종가"]) if base is not None and pd.notna(base["종가"]) else None
        listed_shares = float(base["상장주식수"]) if base is not None and pd.notna(base["상장주식수"]) else None
        market_cap = float(base["시가총액"]) if base is not None and pd.notna(base["시가총액"]) else None
        market_name = str(base["시장"]) if base is not None else ""

        rows, details, pledges = _process_company_filings(
            client, params, get_fund, corp_code, corp_name, stock_code, market_name,
            current_price, listed_shares, market_cap, sub, note,
        )
        summary_rows.extend(rows)
        detail_frames.extend(details)
        pledge_frames.extend(pledges)

    _finalize(result, summary_rows, detail_frames, pledge_frames)

    if params.guarantee_onmarket_buy and not result.summary.empty:
        # 5) 시가총액 조건 적용: 조건을 만족하거나(또는 시가총액 조회 실패로 알 수
        # 없거나) 장내매수 이력이 있는 건만 남긴다. 장내매수 이력이 있으면
        # 시가총액과 무관하게 무조건 리스트에 남는다.
        cap_ok = result.summary["시가총액(억)"].isna() | (result.summary["시가총액(억)"] < params.cap_limit / 1e8)
        onmarket = result.summary["거래유형상세"].astype(str).str.contains("장내매수", na=False)
        keep = cap_ok | onmarket
        dropped = int((~keep).sum())
        result.summary = result.summary[keep].reset_index(drop=True)
        kept_codes = set(result.summary["종목코드"])
        if not result.details.empty:
            result.details = result.details[result.details["종목코드"].isin(kept_codes)].reset_index(drop=True)
        if not result.pledges.empty:
            result.pledges = result.pledges[result.pledges["종목코드"].isin(kept_codes)].reset_index(drop=True)
        if dropped:
            note(f"시가총액 {params.cap_limit/1e12:.2f}조 원 이상이면서 장내매수 이력이 없는 {dropped:,}건 제외")
        note(f"대주주 매수 공시 {len(result.summary):,}건 확보 (장내매수 이력이 있으면 시가총액 조건과 무관하게 포함)")
    else:
        note(f"대주주 매수 공시 {len(result.summary):,}건 확보")

    tick(1.0, "완료")
    return result


def run_scan_for_companies(
    client: DartClient,
    params: ScanParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> ScanResult:
    """지정한 종목만 골라 분석한다 (시가총액 조건 없음).

    params.target_companies 의 각 원소는
    {"corp_code", "corp_name", "stock_code", "시장"} 를 담고 있어야 한다.
    기업별로 DART 검색 API 를 직접 호출하므로(corp_code 지정), 전체 시장을
    훑는 run_scan 보다 훨씬 빠르고 시가총액 상한과 무관하게 대형주도 분석할 수 있다.
    """
    result = ScanResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    companies = list(params.target_companies)
    if not companies:
        note("분석할 종목이 지정되지 않았습니다.")
        return result

    tick(0.05, f"지정 종목 {len(companies)}개 시세 조회 중…")
    snap_rows = [
        {"종목코드": c["stock_code"], "종목명": c.get("corp_name", ""), "시장": c.get("시장", "KOSPI")}
        for c in companies
    ]
    try:
        snapshot = stock_data.snapshot_for_tickers(snap_rows)
    except Exception as exc:
        note(f"시세 조회 실패: {exc}")
        snapshot = pd.DataFrame(columns=["종목코드", "종목명", "시장", "종가", "시가총액", "상장주식수"])
    result.snapshot = snapshot
    result.universe = snapshot
    cap_map = snapshot.set_index("종목코드") if not snapshot.empty else pd.DataFrame()

    summary_rows: List[Dict] = []
    detail_frames: List[pd.DataFrame] = []
    pledge_frames: List[pd.DataFrame] = []
    filing_frames: List[pd.DataFrame] = []
    fund_cache: Dict[str, Dict[str, Optional[float]]] = {}

    def get_fund(stock_code: str, market: str) -> Dict[str, Optional[float]]:
        if stock_code not in fund_cache:
            try:
                fund_cache[stock_code] = stock_data.get_fundamental(stock_code, market=market)
            except Exception:
                fund_cache[stock_code] = {}
        return fund_cache[stock_code]

    for idx, company in enumerate(companies, start=1):
        corp_code = str(company["corp_code"])
        corp_name = str(company.get("corp_name") or "")
        stock_code = str(company["stock_code"]).zfill(6)
        tick(0.10 + 0.85 * idx / max(len(companies), 1), f"[{idx}/{len(companies)}] {corp_name} 공시 조회 중…")

        try:
            filings_sub = client.search_filings_for_corp(corp_code, params.bgn_de, params.end_de)
        except Exception as exc:
            note(f"{corp_name}: 공시 검색 실패 ({exc})")
            continue
        if filings_sub.empty:
            note(f"{corp_name}: 해당 기간에 지분공시가 없습니다.")
            continue
        filings_sub = filings_sub[filings_sub["report_type"].isin(list(params.report_types))]
        if filings_sub.empty:
            continue
        filings_sub = filings_sub.assign(stock_code=stock_code)
        filing_frames.append(filings_sub)

        base = cap_map.loc[stock_code] if len(cap_map) and stock_code in cap_map.index else None
        current_price = float(base["종가"]) if base is not None and pd.notna(base["종가"]) else None
        listed_shares = float(base["상장주식수"]) if base is not None and pd.notna(base["상장주식수"]) else None
        market_cap = float(base["시가총액"]) if base is not None and pd.notna(base["시가총액"]) else None
        market_name = str(base["시장"]) if base is not None else str(company.get("시장", ""))

        rows, details, pledges = _process_company_filings(
            client, params, get_fund, corp_code, corp_name, stock_code, market_name,
            current_price, listed_shares, market_cap, filings_sub, note,
        )
        summary_rows.extend(rows)
        detail_frames.extend(details)
        pledge_frames.extend(pledges)

    result.filings = pd.concat(filing_frames, ignore_index=True) if filing_frames else pd.DataFrame()
    _finalize(result, summary_rows, detail_frames, pledge_frames)
    note(f"지정 종목 {len(companies)}개 중 대주주 매수 공시 {len(result.summary):,}건 확보")
    tick(1.0, "완료")
    return result


def stake_timeline(major: pd.DataFrame, ele: pd.DataFrame) -> pd.DataFrame:
    """지분율 변동 추이 (공시일, 보고자, 지분율)."""
    rows: List[Dict] = []
    if major is not None and not major.empty:
        for _, r in major.iterrows():
            rate = to_number(r.get("stkrt"))
            if rate is None:
                continue
            rows.append({"공시일": str(r.get("rcept_dt")), "보고자": str(r.get("repror", "")),
                         "지분율(%)": rate, "구분": "대량보유"})
    if ele is not None and not ele.empty:
        for _, r in ele.iterrows():
            rate = to_number(r.get("sp_stock_lmp_rate"))
            if rate is None:
                continue
            rows.append({"공시일": str(r.get("rcept_dt")), "보고자": str(r.get("repror", "")),
                         "지분율(%)": rate, "구분": "임원·주요주주"})
    if not rows:
        return pd.DataFrame(columns=["공시일", "보고자", "지분율(%)", "구분"])
    df = pd.DataFrame(rows)
    df["공시일"] = pd.to_datetime(df["공시일"], format="%Y%m%d", errors="coerce")
    return df.dropna(subset=["공시일"]).sort_values("공시일").reset_index(drop=True)


def to_excel(sheets: Dict[str, pd.DataFrame]) -> bytes:
    """여러 DataFrame 을 시트별로 담은 엑셀 파일 바이트를 반환."""
    import io

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        wrote = False
        for name, df in sheets.items():
            if df is None or len(df) == 0:
                continue
            frame = df.copy()
            for col in frame.columns:
                if pd.api.types.is_datetime64_any_dtype(frame[col]):
                    frame[col] = frame[col].dt.strftime("%Y-%m-%d")
            sheet_name = str(name)[:31]
            frame.to_excel(writer, sheet_name=sheet_name, index=False)
            wrote = True
            sheet = writer.sheets[sheet_name]
            for i, col in enumerate(frame.columns):
                try:
                    longest = int(frame[col].astype(str).str.len().max() or 10)
                except Exception:
                    longest = 10
                sheet.set_column(i, i, min(max(10, longest + 2), 40))
        if not wrote:
            pd.DataFrame({"결과": ["데이터 없음"]}).to_excel(writer, sheet_name="결과", index=False)
    return buffer.getvalue()
