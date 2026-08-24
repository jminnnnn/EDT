# -*- coding: utf-8 -*-
"""특정 담보권자(주식담보대출·대여업체 등)와의 종목별 과거 거래 내역 검색.

지분공시(대량보유/임원·주요주주 소유상황보고서) 원문의 "보유주식등에 관한
계약" 표에는 담보제공자(대주주)뿐 아니라 계약상대방(담보권자/대여업체)
이름이 함께 나온다. 이 모듈은 기간 내 지분공시를 모두 훑어 계약상대방
컬럼에 사용자가 지정한 상호(예: '에퀴티퍼스트')가 포함된 계약만 골라낸다.

대주주 지분매수 스캐너(analyzer.py)와 달리 시가총액 상한을 기본적으로
적용하지 않는다 — 특정 대여업체가 어떤 회사들과 거래해왔는지 살펴보는
것이 목적이므로 대형주도 포함해야 의미가 있다. 시장 구분(코스피/코스닥)
표시를 위해 KIND 상장종목 목록만 가볍게 조회하고, 시가총액이 굳이
필요하면(cap_limit 지정 시에만) yfinance 스냅샷을 추가로 사용한다."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

import pandas as pd

import stock_data
from dart_client import DartClient, normalize


logger = logging.getLogger(__name__)


def _match_counterparty(value: str, query: str) -> bool:
    q = normalize(query)
    if not q:
        return False
    return q in normalize(value)


# ──────────────────────────────────────────────────────────────────────────
# 파라미터 / 결과
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class PledgeeSearchParams:
    bgn_de: str
    end_de: str
    counterparty_query: str = ""                # 검색할 계약상대방 상호(부분일치). match_all=True 면 무시된다.
    markets: Sequence[str] = ("KOSPI", "KOSDAQ")
    only_pledge: bool = True                    # False 면 대차·신탁 등 담보 외 계약도 포함
    cap_limit: Optional[int] = None             # 지정하면 이 시가총액 미만 종목으로만 제한
    max_corps: Optional[int] = None
    target_companies: Sequence[Dict[str, str]] = ()
    match_all: bool = False                     # True 면 계약상대방과 무관하게 담보(대여) 계약이 있는 종목을 전부 찾는다


@dataclass
class PledgeeSearchResult:
    contracts: pd.DataFrame = field(default_factory=pd.DataFrame)   # 매칭된 계약 상세(행 단위)
    summary: pd.DataFrame = field(default_factory=pd.DataFrame)     # 종목별 집계
    filings: pd.DataFrame = field(default_factory=pd.DataFrame)
    universe: pd.DataFrame = field(default_factory=pd.DataFrame)
    snapshot: pd.DataFrame = field(default_factory=pd.DataFrame)
    log: List[str] = field(default_factory=list)


def _market_lookup(markets: Sequence[str]) -> pd.DataFrame:
    """시가총액 조회 없이 종목코드→시장 매핑만 가볍게 얻는다 (KIND 목록)."""
    try:
        return stock_data.ticker_master(markets=markets)
    except Exception as exc:
        logger.warning("종목 마스터 조회 실패: %s", exc)
        return pd.DataFrame(columns=["종목코드", "종목명", "시장"])


def _build_summary(contracts: pd.DataFrame) -> pd.DataFrame:
    cols = ["종목코드", "종목명", "시장", "거래건수", "총담보주식수",
            "최초계약일", "최근계약일", "계약종류", "계약상대방목록"]
    if contracts is None or contracts.empty:
        return pd.DataFrame(columns=cols)
    rows: List[Dict] = []
    for (code, name, market), g in contracts.groupby(["종목코드", "종목명", "시장"], dropna=False):
        qty = pd.to_numeric(g.get("계약주식수"), errors="coerce")
        dates = g.get("계약체결일", pd.Series(dtype=str)).astype(str)
        dates = dates[dates.str.strip() != ""]
        rows.append(
            {
                "종목코드": code,
                "종목명": name,
                "시장": market,
                "거래건수": int(len(g)),
                "총담보주식수": float(qty.sum()) if qty.notna().any() else None,
                "최초계약일": dates.min() if len(dates) else "",
                "최근계약일": dates.max() if len(dates) else "",
                "계약종류": ", ".join(sorted(set(g.get("계약종류", pd.Series(dtype=str)).astype(str)) - {""})),
                "계약상대방목록": ", ".join(sorted(set(g.get("계약상대방", pd.Series(dtype=str)).astype(str)) - {""})),
            }
        )
    df = pd.DataFrame(rows, columns=cols)
    if not df.empty:
        df = df.sort_values("최근계약일", ascending=False).reset_index(drop=True)
    return df


def _collect_contracts_for_filings(
    client: DartClient,
    filings: pd.DataFrame,
    market_map: Dict[str, str],
    corp_name_col: str,
    params: PledgeeSearchParams,
    note: Callable[[str], None],
    tick: Callable[[float, str], None],
    progress_base: float,
    progress_span: float,
) -> List[pd.DataFrame]:
    contract_frames: List[pd.DataFrame] = []
    corp_order = list(dict.fromkeys(filings["corp_code"]))
    if params.max_corps:
        corp_order = corp_order[: params.max_corps]
        if filings["corp_code"].nunique() > params.max_corps:
            note(f"'최대 기업 수' 제한으로 {params.max_corps}/{filings['corp_code'].nunique()}개 기업만 조회합니다.")

    for idx, corp_code in enumerate(corp_order, start=1):
        sub = filings[filings["corp_code"] == corp_code]
        corp_name = str(sub.iloc[0][corp_name_col])
        stock_code = str(sub.iloc[0]["stock_code"]).zfill(6)
        market_name = market_map.get(stock_code, "")
        tick(progress_base + progress_span * idx / max(len(corp_order), 1),
             f"[{idx}/{len(corp_order)}] {corp_name} 계약내역 조회 중…")

        for _, filing in sub.iterrows():
            rcept_no = str(filing["rcept_no"])
            markup = client.document_text(rcept_no)
            if not markup:
                continue
            try:
                pledges = client.parse_pledge_contracts(markup, only_pledge=params.only_pledge)
            except Exception as exc:
                note(f"{corp_name}: 원문 파싱 실패 ({exc})")
                continue
            if pledges.empty:
                continue
            if params.match_all:
                matched = pledges
            else:
                if "계약상대방" not in pledges.columns:
                    continue
                matched = pledges[pledges["계약상대방"].apply(lambda v: _match_counterparty(v, params.counterparty_query))]
            if matched.empty:
                continue
            matched = matched.assign(
                종목코드=stock_code,
                종목명=corp_name,
                시장=market_name,
                공시일=str(filing["rcept_dt"]),
                접수번호=rcept_no,
                보고서명=str(filing.get("report_nm", "")),
                공시링크=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
            )
            contract_frames.append(matched)

    return contract_frames


def run_search(
    client: DartClient,
    params: PledgeeSearchParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> PledgeeSearchResult:
    """기간 내 전체 시장 지분공시를 훑어 지정 계약상대방과의 거래를 찾는다.

    시가총액 상한(cap_limit)을 지정한 경우, 전체 상장기업이 아니라 공시를 낸
    기업만 골라 시가총액을 조회한다(stock_data.snapshot_for_tickers 재사용) —
    전체 시장을 yfinance 로 훑으면 조회 실패로 실제 공시를 낸 기업이 결과에서
    누락될 수 있기 때문이다.
    """
    if params.target_companies:
        return run_search_for_companies(client, params, progress=progress)

    result = PledgeeSearchResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    if not params.match_all and not str(params.counterparty_query or "").strip():
        note("검색할 계약상대방(대여업체 등) 이름을 입력하세요.")
        return result

    tick(0.03, "상장종목 목록 조회 중…")
    master = _market_lookup(params.markets)
    market_map = (
        master.assign(종목코드=master["종목코드"].astype(str).str.zfill(6))
              .set_index("종목코드")["시장"].to_dict()
        if not master.empty else {}
    )

    corp_cls = tuple({"KOSPI": "Y", "KOSDAQ": "K"}[m] for m in params.markets if m in ("KOSPI", "KOSDAQ"))

    tick(0.08, "기간 내 지분공시 목록 검색 중…")
    filings = client.search_ownership_filings(params.bgn_de, params.end_de, corp_cls=corp_cls)
    if filings.empty:
        note("해당 기간에 지분공시가 없습니다.")
        return result
    filings["stock_code"] = filings["stock_code"].astype(str).str.zfill(6)
    filings = filings[filings["stock_code"] != "000000"]
    note(f"기간 내 지분공시 {len(filings):,}건 / 기업 {filings['corp_code'].nunique():,}개")

    if params.cap_limit:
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
        universe = snapshot[snapshot["시가총액"] < params.cap_limit].reset_index(drop=True) if not snapshot.empty else snapshot
        result.snapshot, result.universe = snapshot, universe
        filings = filings[filings["stock_code"].isin(set(universe["종목코드"]))]
        note(f"시가총액 {params.cap_limit/1e12:.2f}조 원 미만으로 필터링 → {len(filings):,}건")
        if filings.empty:
            return result

    filings = filings.sort_values("rcept_dt", ascending=False).reset_index(drop=True)
    result.filings = filings

    contract_frames = _collect_contracts_for_filings(
        client, filings, market_map, "corp_name", params, note, tick, 0.2, 0.75
    )
    result.contracts = pd.concat(contract_frames, ignore_index=True) if contract_frames else pd.DataFrame()
    result.summary = _build_summary(result.contracts)
    if params.match_all:
        note(f"주식담보대출(담보계약) {len(result.contracts):,}건 / 종목 {len(result.summary):,}개 확인")
    else:
        note(f"'{params.counterparty_query}' 와(과)의 계약 {len(result.contracts):,}건 / 종목 {len(result.summary):,}개 확인")
    tick(1.0, "완료")
    return result


def run_search_for_companies(
    client: DartClient,
    params: PledgeeSearchParams,
    progress: Optional[Callable[[float, str], None]] = None,
) -> PledgeeSearchResult:
    """지정한 종목만 골라 특정 계약상대방과의 거래를 검색한다."""
    result = PledgeeSearchResult()

    def note(msg: str) -> None:
        result.log.append(msg)
        logger.info(msg)

    def tick(pct: float, msg: str) -> None:
        if progress:
            progress(min(max(pct, 0.0), 1.0), msg)

    if not params.match_all and not str(params.counterparty_query or "").strip():
        note("검색할 계약상대방(대여업체 등) 이름을 입력하세요.")
        return result

    companies = list(params.target_companies)
    if not companies:
        note("분석할 종목이 지정되지 않았습니다.")
        return result

    market_map = {str(c["stock_code"]).zfill(6): c.get("시장", "") for c in companies}

    filing_frames: List[pd.DataFrame] = []
    for idx, company in enumerate(companies, start=1):
        corp_code = str(company["corp_code"])
        corp_name = str(company.get("corp_name") or "")
        stock_code = str(company["stock_code"]).zfill(6)
        tick(0.05 + 0.15 * idx / max(len(companies), 1), f"[{idx}/{len(companies)}] {corp_name} 공시 조회 중…")

        try:
            filings_sub = client.search_filings_for_corp(corp_code, params.bgn_de, params.end_de)
        except Exception as exc:
            note(f"{corp_name}: 공시 검색 실패 ({exc})")
            continue
        if filings_sub.empty:
            note(f"{corp_name}: 해당 기간에 지분공시가 없습니다.")
            continue
        filings_sub = filings_sub.assign(stock_code=stock_code)
        filing_frames.append(filings_sub)

    if not filing_frames:
        return result
    filings = pd.concat(filing_frames, ignore_index=True)
    result.filings = filings

    contract_frames = _collect_contracts_for_filings(
        client, filings, market_map, "corp_name", params, note, tick, 0.25, 0.7
    )
    result.contracts = pd.concat(contract_frames, ignore_index=True) if contract_frames else pd.DataFrame()
    result.summary = _build_summary(result.contracts)
    if params.match_all:
        note(
            f"지정 종목 {len(companies)}개 중 주식담보대출(담보계약) "
            f"{len(result.contracts):,}건 / 종목 {len(result.summary):,}개 확인"
        )
    else:
        note(
            f"지정 종목 {len(companies)}개 중 '{params.counterparty_query}' 와(과)의 계약 "
            f"{len(result.contracts):,}건 / 종목 {len(result.summary):,}개 확인"
        )
    tick(1.0, "완료")
    return result
