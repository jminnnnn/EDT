# -*- coding: utf-8 -*-
"""자기주식(자사주) 취득·처분·소각·취득신탁계약 스캐너.

capital_raise.py 와 같은 방식으로 "주요사항보고"(pblntf_ty=B) 중 자기주식
관련 결정 공시를 찾아 항목-값 문서를 파싱한다. 자사주 매입/신탁계약체결은
주가 방어·주주환원 신호로, 처분/신탁해지는 반대로 매도 물량 출회 신호로
흔히 해석되므로 공시유형을 명확히 구분해 보여준다."""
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
    "자기주식취득결정",
    "자기주식처분결정",
    "자기주식소각결정",
    "자기주식취득신탁계약체결결정",
    "자기주식취득신탁계약해지결정",
)

# 공시유형별 방향성 태그 — 화면에서 매입 계열/매도 계열을 한눈에 구분하기 위함
DIRECTION_TAG: Dict[str, str] = {
    "자사주취득": "매입(호재 가능)",
    "자사주신탁체결": "매입(호재 가능)",
    "자사주소각": "매입(호재 가능)",
    "자사주처분": "매도(물량출회 주의)",
    "자사주신탁해지": "중립/확인필요",
    "기타": "확인필요",
}


def _classify_report(report_nm: str) -> str:
    text = str(report_nm or "")
    if "신탁계약해지" in text:
        return "자사주신탁해지"
    if "신탁계약체결" in text:
        return "자사주신탁체결"
    if "소각결정" in text:
        return "자사주소각"
    if "취득결정" in text:
        return "자사주취득"
    if "처분결정" in text:
        return "자사주처분"
    return "기타"


def extract_buyback_fields(report_nm: str, markup: str) -> Dict[str, Any]:
    """공시 원문에서 자사주 취득/처분/소각/신탁계약 핵심 항목을 추출한다."""
    pairs = extract_key_value_pairs(markup)
    kind = _classify_report(report_nm)

    qty_raw = (
        find_kv(pairs, ("취득", "예정", "주식"))
        or find_kv(pairs, ("처분", "예정", "주식"))
        or find_kv(pairs, ("소각", "주식"))
        or find_kv(pairs, ("보통주식", "수"))
    )
    amount_raw = (
        find_kv(pairs, ("취득", "예정", "금액"))
        or find_kv(pairs, ("처분", "예정", "금액"))
        or find_kv(pairs, "계약금액")
        or find_kv(pairs, ("소각", "금액"))
    )
    method = find_kv(pairs, "취득방법") or find_kv(pairs, "처분방법")
    period = (
        find_kv(pairs, ("취득", "기간"))
        or find_kv(pairs, ("처분", "기간"))
        or find_kv(pairs, ("신탁", "계약기간"))
        or find_kv(pairs, "계약기간")
    )
    board_date = find_kv(pairs, "이사회결의일")
    purpose = (
        find_kv(pairs, "취득목적") or find_kv(pairs, "처분목적")
        or find_kv(pairs, "소각목적") or find_kv(pairs, "목적")
    )
    broker = (
        find_kv(pairs, "위탁투자중개업자") or find_kv(pairs, "계약체결기관")
        or find_kv(pairs, "수탁자") or find_kv(pairs, "신탁업자")
    )
    holding_before = find_kv(pairs, ("취득전", "자기주식"))
    holding_ratio = find_kv(pairs, ("자기주식", "비율")) or find_kv(pairs, ("발행주식", "비율"))

    return {
        "공시유형": kind,
        "방향": DIRECTION_TAG.get(kind, "확인필요"),
        "주식수_원문": qty_raw,
        "주식수_숫자": to_number(qty_raw),
        "금액_원문": amount_raw,
        "금액_숫자": to_number(amount_raw),
        "취득처분방법": method,
        "기간": period,
        "이사회결의일": board_date,
        "목적": purpose,
        "위탁기관": broker,
        "취득전자기주식": holding_before,
        "자기주식비율": holding_ratio,
        "원문상세": pairs,
    }


# ──────────────────────────────────────────────────────────────────────────
# 스캔 파라미터 / 결과
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class BuybackParams:
    bgn_de: str
    end_de: str
    cap_limit: int = config.MARKET_CAP_LIMIT
    markets: Sequence[str] = ("KOSPI", "KOSDAQ")
    max_corps: Optional[int] = None
    report_keywords: Sequence[str] = REPORT_KEYWORDS
    directions: Sequence[str] = ()              # 비었으면 전체 (매입/매도/중립 필터)
    min_amount: float = 0.0
    target_companies: Sequence[Dict[str, str]] = ()
    apply_cap_filter: bool = True


@dataclass
class BuybackResult:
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
        fields = extract_buyback_fields(str(filing["report_nm"]), markup)
    except Exception as exc:
        note(f"{corp_name}: 원문 파싱 실패 ({exc})")
        return None

    return {
        "종목코드": stock_code,
        "종목명": corp_name,
        "시장": market_name,
        "시가총액(억)": round(market_cap / 1e8, 1) if market_cap else None,
        "공시일": str(filing["rcept_dt"]),
        "보고서명": str(filing["report_nm"]),
        "공시유형": fields["공시유형"],
        "방향": fields["방향"],
        "주식수": fields.get("주식수_숫자"),
        "금액(원)": fields.get("금액_숫자"),
        "취득처분방법": fields.get("취득처분방법"),
        "기간": fields.get("기간"),
        "이사회결의일": fields.get("이사회결의일"),
        "목적": fields.get("목적"),
        "위탁기관": fields.get("위탁기관"),
        "현재가": current_price,
        "접수번호": rcept_no,
        "공시링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
        "원문상세": fields.get("원문상세") or {},
    }


def _keep_row(row: Dict[str, Any], params: "BuybackParams") -> bool:
    if params.directions and row.get("방향") not in params.directions:
        return False
    if params.min_amount and (row.get("금액(원)") or 0) < params.min_amount:
        return False
    return True


def run_scan(
    client: DartClient,
    params: BuybackParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> BuybackResult:
    """전체 시장(또는 시가총액 조건) 스캔. target_companies 지정 시 위임.

    공시를 낸 기업 전체를 먼저 확보한 뒤, 그 기업들만 골라 시가총액을 조회한다
    (전체 상장기업이 아니라 공시를 낸 기업만 대상으로 하므로 '특정 종목 지정'
    분석과 동일하게 stock_data.snapshot_for_tickers() 를 쓴다 — 전체 시장을
    yfinance 로 훑을 때보다 빠르고, 조회 실패로 결과가 누락되는 문제도 줄어든다).
    """
    if params.target_companies:
        return run_scan_for_companies(client, params, progress=progress)

    result = BuybackResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    corp_cls = tuple({"KOSPI": "Y", "KOSDAQ": "K"}[m] for m in params.markets if m in ("KOSPI", "KOSDAQ"))

    tick(0.05, "자사주 취득·처분·소각 공시 목록 검색 중…")
    filings = client.search_filings_by_report(
        params.bgn_de, params.end_de,
        report_keywords=list(params.report_keywords),
        pblntf_ty=config.PBLNTF_TY_MAJOR_MATTER,
        corp_cls=corp_cls,
    )
    if filings.empty:
        note("해당 기간에 자사주 취득·처분·소각 공시가 없습니다.")
        return result
    filings["stock_code"] = filings["stock_code"].astype(str).str.zfill(6)
    filings = filings[filings["stock_code"] != "000000"]
    note(f"기간 내 자사주 관련 공시 {len(filings):,}건 / 기업 {filings['corp_code'].nunique():,}개")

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
            if row is None or not _keep_row(row, params):
                continue
            summary_rows.append(row)

    result.summary = pd.DataFrame(summary_rows)
    if not result.summary.empty:
        result.summary = result.summary.sort_values("공시일", ascending=False).reset_index(drop=True)
    note(f"자사주 취득·처분·소각 공시 {len(result.summary):,}건 확보")
    tick(1.0, "완료")
    return result


def run_scan_for_companies(
    client: DartClient,
    params: BuybackParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> BuybackResult:
    """지정한 종목만 골라 자사주 취득·처분·소각 공시를 분석한다."""
    result = BuybackResult()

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
            note(f"{corp_name}: 해당 기간에 자사주 관련 공시가 없습니다.")
            continue
        filings_sub = filings_sub.assign(stock_code=stock_code)
        filing_frames.append(filings_sub)

        base = cap_map.loc[stock_code] if len(cap_map) and stock_code in cap_map.index else None
        current_price = float(base["종가"]) if base is not None and pd.notna(base["종가"]) else None
        market_cap = float(base["시가총액"]) if base is not None and pd.notna(base["시가총액"]) else None
        market_name = str(base["시장"]) if base is not None else str(company.get("시장", ""))

        for _, filing in filings_sub.iterrows():
            row = _row_from_filing(filing, stock_code, corp_name, market_name, current_price, market_cap, client, note)
            if row is None or not _keep_row(row, params):
                continue
            summary_rows.append(row)

    result.filings = pd.concat(filing_frames, ignore_index=True) if filing_frames else pd.DataFrame()
    result.summary = pd.DataFrame(summary_rows)
    if not result.summary.empty:
        result.summary = result.summary.sort_values("공시일", ascending=False).reset_index(drop=True)
    note(f"지정 종목 {len(companies)}개 중 자사주 관련 공시 {len(result.summary):,}건 확보")
    tick(1.0, "완료")
    return result
