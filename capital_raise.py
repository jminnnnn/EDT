# -*- coding: utf-8 -*-
"""유상증자·전환사채(CB)·신주인수권부사채(BW)·교환사채(EB) 발행결정 스캐너.

대주주 지분매수 스캐너(analyzer.py)와 달리 이 공시들은 "주요사항보고"
(pblntf_ty=B) 로 분류되며, 한 건의 공시가 여러 거래 행이 아니라 하나의
이벤트를 요약하는 항목-값(라벨-값) 문서다. 그래서 dart_client.py 의
extract_key_value_pairs()/find_kv() 를 사용해 파싱한다.

파이프라인은 analyzer.py 의 대주주 스캐너와 최대한 같은 모양을 유지한다
(전체 시가총액 조건 스캔 / 종목 지정 분석 두 가지 모드, ScanResult 형태의
결과 객체, 진행률 콜백)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

import pandas as pd

import config
import stock_data
from dart_client import DartClient, extract_key_value_pairs, find_kv, to_number

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────
# 대상 공시 종류
# ──────────────────────────────────────────────────────────────────────────
REPORT_KEYWORDS: Sequence[str] = (
    "유상증자결정",
    "전환사채권발행결정",
    "신주인수권부사채권발행결정",
    "교환사채권발행결정",
)

FUND_PURPOSE_LABELS: Sequence[str] = (
    "시설자금", "영업양수자금", "운영자금", "채무상환자금", "타법인증권취득자금", "기타자금",
)


def _classify_report(report_nm: str) -> str:
    text = str(report_nm or "")
    if "유상증자" in text:
        return "유상증자"
    if "전환사채" in text:
        return "전환사채(CB)"
    if "신주인수권부사채" in text:
        return "신주인수권부사채(BW)"
    if "교환사채" in text:
        return "교환사채(EB)"
    return "기타"


def _sum_funding_purpose(pairs: Dict[str, str]) -> Optional[float]:
    """자금조달의 목적 세부 항목(시설/운영/채무상환 등) 합계."""
    total, found = 0.0, False
    for label in FUND_PURPOSE_LABELS:
        val = find_kv(pairs, label)
        if val is None:
            continue
        num = to_number(val)
        if num is not None:
            total += num
            found = True
    return total if found else None


def extract_capital_raise_fields(report_nm: str, markup: str) -> Dict[str, Any]:
    """공시 원문에서 유상증자/CB/BW/EB 핵심 항목을 추출한다.

    반환 딕셔너리의 '원문상세' 키에는 파싱된 전체 라벨-값 딕셔너리를 그대로
    담아, 화면에서 표로 못 뽑아낸 항목도 상세보기로 확인할 수 있게 한다.
    """
    pairs = extract_key_value_pairs(markup)
    kind = _classify_report(report_nm)

    qty_raw = (
        find_kv(pairs, ("신주", "종류", "수"))
        or find_kv(pairs, ("사채", "종류", "총액"))
        or find_kv(pairs, ("사채", "권면", "총액"))
    )
    price_raw = (
        find_kv(pairs, "확정발행가")
        or find_kv(pairs, "예정발행가")
        or find_kv(pairs, ("1주", "발행가액"))
        or find_kv(pairs, "발행가액")
    )
    conv_price_raw = find_kv(pairs, "전환가액") or find_kv(pairs, "행사가액")
    face_value_raw = find_kv(pairs, ("사채", "권면", "총액")) or find_kv(pairs, ("사채", "총액"))

    return {
        "공시유형": kind,
        "신주사채수량_원문": qty_raw,
        "발행가액": price_raw,
        "발행가액_숫자": to_number(price_raw),
        "전환행사가액": conv_price_raw,
        "전환행사가액_숫자": to_number(conv_price_raw),
        "표면이자율": find_kv(pairs, "표면이자율"),
        "만기이자율": find_kv(pairs, "만기이자율"),
        "사채만기일": find_kv(pairs, ("사채", "만기일")) or find_kv(pairs, "만기일"),
        "납입일": find_kv(pairs, "납입일"),
        "증자방식": find_kv(pairs, "증자방식"),
        "인수인주관사": find_kv(pairs, "대표주관회사") or find_kv(pairs, "인수인"),
        "자금조달목적금액": _sum_funding_purpose(pairs),
        "사채총액": face_value_raw,
        "사채총액_숫자": to_number(face_value_raw),
        "원문상세": pairs,
    }


# ──────────────────────────────────────────────────────────────────────────
# 스캔 파라미터 / 결과 (analyzer.ScanParams/ScanResult 와 같은 모양)
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class CapitalRaiseParams:
    bgn_de: str
    end_de: str
    cap_limit: int = config.MARKET_CAP_LIMIT
    markets: Sequence[str] = ("KOSPI", "KOSDAQ")
    max_corps: Optional[int] = None            # None = 제한 없음(전체)
    report_keywords: Sequence[str] = REPORT_KEYWORDS
    min_amount: float = 0.0                    # 자금조달목적금액/사채총액 중 큰 값 기준 최소 필터(원)
    target_companies: Sequence[Dict[str, str]] = ()
    apply_cap_filter: bool = True               # False 면 시가총액 조건 없이 전체 상장기업 대상


@dataclass
class CapitalRaiseResult:
    summary: pd.DataFrame = field(default_factory=pd.DataFrame)
    filings: pd.DataFrame = field(default_factory=pd.DataFrame)
    universe: pd.DataFrame = field(default_factory=pd.DataFrame)
    snapshot: pd.DataFrame = field(default_factory=pd.DataFrame)
    log: List[str] = field(default_factory=list)


def _row_from_filing(
    filing: pd.Series,
    stock_code: str,
    corp_name: str,
    market_name: str,
    current_price: Optional[float],
    market_cap: Optional[float],
    client: DartClient,
    note: Callable[[str], None],
) -> Optional[Dict[str, Any]]:
    rcept_no = str(filing["rcept_no"])
    markup = client.document_text(rcept_no)
    if not markup:
        return None
    try:
        fields = extract_capital_raise_fields(str(filing["report_nm"]), markup)
    except Exception as exc:
        note(f"{corp_name}: 원문 파싱 실패 ({exc})")
        return None

    amount = max(
        fields.get("자금조달목적금액") or 0.0,
        fields.get("사채총액_숫자") or 0.0,
    ) or None

    return {
        "종목코드": stock_code,
        "종목명": corp_name,
        "시장": market_name,
        "시가총액(억)": round(market_cap / 1e8, 1) if market_cap else None,
        "공시일": str(filing["rcept_dt"]),
        "보고서명": str(filing["report_nm"]),
        "공시유형": fields["공시유형"],
        "발행(조달)규모(원)": amount,
        "발행가액": fields.get("발행가액"),
        "전환행사가액": fields.get("전환행사가액"),
        "증자방식": fields.get("증자방식"),
        "표면이자율": fields.get("표면이자율"),
        "만기이자율": fields.get("만기이자율"),
        "사채만기일": fields.get("사채만기일"),
        "납입일": fields.get("납입일"),
        "인수인주관사": fields.get("인수인주관사"),
        "현재가": current_price,
        "접수번호": rcept_no,
        "공시링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
        "원문상세": fields.get("원문상세") or {},
    }


def run_scan(
    client: DartClient,
    params: CapitalRaiseParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> CapitalRaiseResult:
    """전체 시장(또는 시가총액 조건) 스캔.

    공시를 낸 기업 전체를 먼저 확보한 뒤, 그 기업들만 골라 시가총액을 조회한다
    (전체 상장기업이 아니라 공시를 낸 기업만 대상으로 하므로 '특정 종목 지정'
    분석과 동일하게 stock_data.snapshot_for_tickers() 를 쓴다 — 전체 시장을
    yfinance 로 훑을 때보다 빠르고, 조회 실패로 결과가 누락되는 문제도 줄어든다).

    params.target_companies 가 채워져 있으면 run_scan_for_companies 로 위임한다.
    """
    if params.target_companies:
        return run_scan_for_companies(client, params, progress=progress)

    result = CapitalRaiseResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    corp_cls = tuple({"KOSPI": "Y", "KOSDAQ": "K"}[m] for m in params.markets if m in ("KOSPI", "KOSDAQ"))

    tick(0.05, "유상증자·CB/BW 공시 목록 검색 중…")
    filings = client.search_filings_by_report(
        params.bgn_de, params.end_de,
        report_keywords=list(params.report_keywords),
        pblntf_ty=config.PBLNTF_TY_MAJOR_MATTER,
        corp_cls=corp_cls,
    )
    if filings.empty:
        note("해당 기간에 유상증자·CB/BW 발행결정 공시가 없습니다.")
        return result
    filings["stock_code"] = filings["stock_code"].astype(str).str.zfill(6)
    filings = filings[filings["stock_code"] != "000000"]
    note(f"기간 내 유상증자·CB/BW 발행결정 공시 {len(filings):,}건 / 기업 {filings['corp_code'].nunique():,}개")

    # 공시를 낸 기업만 골라 시가총액 조회 (전체 상장기업이 아니라 이 기업들만)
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

    if params.apply_cap_filter:
        universe = snapshot[snapshot["시가총액"] < params.cap_limit].reset_index(drop=True) if not snapshot.empty else snapshot
        result.snapshot, result.universe = snapshot, universe
        filings = filings[filings["stock_code"].isin(set(universe["종목코드"]))]
        note(f"시가총액 {params.cap_limit/1e12:.2f}조 원 미만으로 필터링 → {len(filings):,}건")
        if filings.empty:
            return result
        cap_map = universe.set_index("종목코드")
    else:
        result.snapshot = snapshot
        result.universe = snapshot
        cap_map = snapshot.set_index("종목코드") if not snapshot.empty else pd.DataFrame()

    filings = filings.sort_values("rcept_dt", ascending=False).reset_index(drop=True)
    result.filings = filings

    corp_order = list(dict.fromkeys(filings["corp_code"]))
    if params.max_corps:
        corp_order = corp_order[: params.max_corps]
        if filings["corp_code"].nunique() > params.max_corps:
            note(f"'최대 기업 수' 제한으로 {params.max_corps}/{filings['corp_code'].nunique()}개 기업만 분석합니다.")

    summary_rows: List[Dict] = []
    for idx, corp_code in enumerate(corp_order, start=1):
        sub = filings[filings["corp_code"] == corp_code]
        corp_name = str(sub.iloc[0]["corp_name"])
        stock_code = str(sub.iloc[0]["stock_code"])
        tick(0.2 + 0.75 * idx / max(len(corp_order), 1), f"[{idx}/{len(corp_order)}] {corp_name} 원문 분석 중…")

        base = cap_map.loc[stock_code] if len(cap_map) and stock_code in cap_map.index else None
        current_price = float(base["종가"]) if base is not None and pd.notna(base["종가"]) else None
        market_cap = float(base["시가총액"]) if base is not None and pd.notna(base["시가총액"]) else None
        market_name = str(base["시장"]) if base is not None else str(sub.iloc[0].get("corp_cls", ""))

        for _, filing in sub.iterrows():
            row = _row_from_filing(filing, stock_code, corp_name, market_name, current_price, market_cap, client, note)
            if row is None:
                continue
            if params.min_amount and (row.get("발행(조달)규모(원)") or 0) < params.min_amount:
                continue
            summary_rows.append(row)

    result.summary = pd.DataFrame(summary_rows)
    if not result.summary.empty:
        result.summary = result.summary.sort_values("공시일", ascending=False).reset_index(drop=True)
    note(f"유상증자·CB/BW 발행결정 {len(result.summary):,}건 확보")
    tick(1.0, "완료")
    return result


def run_scan_for_companies(
    client: DartClient,
    params: CapitalRaiseParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> CapitalRaiseResult:
    """지정한 종목만 골라 유상증자·CB/BW 발행결정 공시를 분석한다."""
    result = CapitalRaiseResult()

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

    filing_frames: List[pd.DataFrame] = []
    summary_rows: List[Dict] = []

    for idx, company in enumerate(companies, start=1):
        corp_code = str(company["corp_code"])
        corp_name = str(company.get("corp_name") or "")
        stock_code = str(company["stock_code"]).zfill(6)
        tick(0.10 + 0.85 * idx / max(len(companies), 1), f"[{idx}/{len(companies)}] {corp_name} 공시 조회 중…")

        try:
            filings_sub = client.search_filings_for_corp_by_report(
                corp_code, params.bgn_de, params.end_de,
                report_keywords=list(params.report_keywords),
                pblntf_ty=config.PBLNTF_TY_MAJOR_MATTER,
            )
        except Exception as exc:
            note(f"{corp_name}: 공시 검색 실패 ({exc})")
            continue
        if filings_sub.empty:
            note(f"{corp_name}: 해당 기간에 유상증자·CB/BW 발행결정 공시가 없습니다.")
            continue
        filings_sub = filings_sub.assign(stock_code=stock_code)
        filing_frames.append(filings_sub)

        base = cap_map.loc[stock_code] if len(cap_map) and stock_code in cap_map.index else None
        current_price = float(base["종가"]) if base is not None and pd.notna(base["종가"]) else None
        market_cap = float(base["시가총액"]) if base is not None and pd.notna(base["시가총액"]) else None
        market_name = str(base["시장"]) if base is not None else str(company.get("시장", ""))

        for _, filing in filings_sub.iterrows():
            row = _row_from_filing(filing, stock_code, corp_name, market_name, current_price, market_cap, client, note)
            if row is None:
                continue
            if params.min_amount and (row.get("발행(조달)규모(원)") or 0) < params.min_amount:
                continue
            summary_rows.append(row)

    result.filings = pd.concat(filing_frames, ignore_index=True) if filing_frames else pd.DataFrame()
    result.summary = pd.DataFrame(summary_rows)
    if not result.summary.empty:
        result.summary = result.summary.sort_values("공시일", ascending=False).reset_index(drop=True)
    note(f"지정 종목 {len(companies)}개 중 유상증자·CB/BW 발행결정 {len(result.summary):,}건 확보")
    tick(1.0, "완료")
    return result
