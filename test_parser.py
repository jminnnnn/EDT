# -*- coding: utf-8 -*-
"""공시 원문 파서 단위 테스트 (네트워크 불필요).

실행: python test_parser.py
"""
from datetime import datetime

import pandas as pd

import stock_data
import dart_client
from dart_client import (
    DartClient,
    _date_chunks,
    extract_key_value_pairs,
    extract_tables,
    find_kv,
    normalize_markup,
    to_number,
)
import buyback
import capital_raise
import pledgee_search
from analyzer import (
    ScanParams,
    classify_method,
    enrich_changes,
    run_scan,
    stake_timeline,
    stocks_with_transaction_type,
    summarize_pledges,
    to_excel,
    weighted_avg_price,
)

SAMPLE_MAJOR = """<?xml version="1.0" encoding="utf-8"?>
<DOCUMENT>
<BODY>
<TITLE ATOC="Y">4. 세부변동내역</TITLE>
<TABLE ACLASS="NORMAL" BORDER="1">
<TBODY>
<TR>
<TE ACOLSPAN="1" AROWSPAN="2">성명(명칭)</TE>
<TE AROWSPAN="2">생년월일</TE>
<TE AROWSPAN="2">변동일</TE>
<TE AROWSPAN="2">취득/처분 방법</TE>
<TE AROWSPAN="2">주식등의 종류</TE>
<TE ACOLSPAN="3">주식등의 수</TE>
<TE AROWSPAN="2">취득/처분 단가</TE>
<TE AROWSPAN="2">비고</TE>
</TR>
<TR>
<TE>변동전</TE><TE>증감</TE><TE>변동후</TE>
</TR>
<TR>
<TD>김대표</TD><TD>1968년 03월</TD><TD>2026년 06월 12일</TD><TD>장내매수(+)</TD><TD>의결권있는 주식</TD>
<TD>1,200,000</TD><TD>50,000</TD><TD>1,250,000</TD><TD>3,450</TD><TD>-</TD>
</TR>
<TR>
<TD>김대표</TD><TD>1968년 03월</TD><TD>2026년 06월 15일</TD><TD>장외매수(주식양수도계약)</TD><TD>의결권있는 주식</TD>
<TD>1,250,000</TD><TD>100,000</TD><TD>1,350,000</TD><TD>3,700</TD><TD>-</TD>
</TR>
<TR>
<TD>이특수</TD><TD>1975년 11월</TD><TD>2026년 06월 20일</TD><TD>장내매도</TD><TD>의결권있는 주식</TD>
<TD>300,000</TD><TD>-20,000</TD><TD>280,000</TD><TD>3,900</TD><TD>-</TD>
</TR>
</TBODY>
</TABLE>

<TITLE ATOC="Y">5. 보유주식등에 관한 계약</TITLE>
<TABLE ACLASS="NORMAL" BORDER="1">
<TBODY>
<TR>
<TE>성명(명칭)</TE><TE>보고자와의 관계</TE><TE>계약상대방</TE><TE>계약의 종류</TE>
<TE>계약체결(변경)일</TE><TE>계약기간</TE><TE>주식등의 종류</TE><TE>주식등의 수</TE><TE>비율(%)</TE><TE>비고</TE>
</TR>
<TR>
<TD>김대표</TD><TD>본인</TD><TD>OO증권</TD><TD>담보계약(주식담보대출)</TD>
<TD>2026.05.20</TD><TD>2026.05.20 ~ 2027.05.19</TD><TD>보통주</TD><TD>500,000</TD><TD>4.12</TD><TD>대출금 15억원</TD>
</TR>
<TR>
<TD>김대표</TD><TD>본인</TD><TD>OO캐피탈</TD><TD>근질권 설정</TD>
<TD>2026.03.02</TD><TD>1년</TD><TD>보통주</TD><TD>200,000</TD><TD>1.65</TD><TD>-</TD>
</TR>
<TR>
<TD>이특수</TD><TD>친인척</TD><TD>OO은행</TD><TD>대차계약</TD>
<TD>2026.01.10</TD><TD>6개월</TD><TD>보통주</TD><TD>50,000</TD><TD>0.41</TD><TD>-</TD>
</TR>
</TBODY>
</TABLE>
</BODY>
</DOCUMENT>
"""

SAMPLE_ELE = """<?xml version="1.0" encoding="utf-8"?>
<DOCUMENT><BODY>
<TITLE>3. 특정증권등의 소유상황</TITLE>
<TABLE BORDER="1"><TBODY>
<TR>
<TE AROWSPAN="2">보고사유</TE><TE AROWSPAN="2">보고사유 발생일</TE><TE AROWSPAN="2">특정증권등의 종류</TE>
<TE ACOLSPAN="3">소유증권수</TE><TE AROWSPAN="2">취득/처분 단가</TE>
</TR>
<TR><TE>변동전</TE><TE>증감</TE><TE>변동후</TE></TR>
<TR>
<TD>장내매수</TD><TD>2026.07.03</TD><TD>보통주</TD><TD>10,000</TD><TD>5,000</TD><TD>15,000</TD><TD>2,150</TD>
</TR>
</TBODY></TABLE>
</BODY></DOCUMENT>
"""

# 유상증자결정 공시 원문(요약) — 표의 각 행이 '항목명 + 값' 으로 구성된
# 단일 레코드 문서. extract_key_value_pairs() 검증용 샘플.
SAMPLE_CAPITAL_RAISE = """<?xml version="1.0" encoding="utf-8"?>
<DOCUMENT><BODY>
<TITLE>유상증자 결정</TITLE>
<TABLE BORDER="1"><TBODY>
<TR><TE>1. 신주의 종류와 수</TE><TD>보통주식 (주)</TD><TD>2,000,000</TD></TR>
<TR><TE>2. 1주당 액면가액 (원)</TE><TD ACOLSPAN="2">500</TD></TR>
<TR><TE>3. 증자전 발행주식총수 (주)</TE><TD ACOLSPAN="2">20,000,000</TD></TR>
<TR><TE>4. 자금조달의 목적</TE><TE>시설자금 (원)</TE><TD>10,000,000,000</TD></TR>
<TR><TE></TE><TE>운영자금 (원)</TE><TD>5,000,000,000</TD></TR>
<TR><TE>5. 증자방식</TE><TD ACOLSPAN="2">주주배정후 실권주 일반공모</TD></TR>
<TR><TE>6. 신주 발행가액</TE><TE>확정발행가 (원)</TE><TD>7,500</TD></TR>
<TR><TE>7. 납입일</TE><TD ACOLSPAN="2">2026-09-15</TD></TR>
<TR><TE>8. 신주의 배당기산일</TE><TD ACOLSPAN="2">2026-01-01</TD></TR>
</TBODY></TABLE>
</BODY></DOCUMENT>
"""

# 자기주식취득결정 공시 원문(요약) — buyback.extract_buyback_fields() 검증용 샘플.
SAMPLE_BUYBACK = """<?xml version="1.0" encoding="utf-8"?>
<DOCUMENT><BODY>
<TITLE>자기주식취득 결정</TITLE>
<TABLE BORDER="1"><TBODY>
<TR><TE>1. 취득예정주식(주)</TE><TE>보통주식</TE><TD>500,000</TD></TR>
<TR><TE>2. 취득예정금액(원)</TE><TD ACOLSPAN="2">30,000,000,000</TD></TR>
<TR><TE>3. 취득예상기간</TE><TE>시작일</TE><TD>2026-09-01</TD></TR>
<TR><TE></TE><TE>종료일</TE><TD>2026-11-30</TD></TR>
<TR><TE>4. 취득방법</TE><TD ACOLSPAN="2">유가증권시장을 통한 장내 직접 취득</TD></TR>
<TR><TE>5. 위탁투자중개업자</TE><TD ACOLSPAN="2">OO증권</TD></TR>
<TR><TE>6. 취득목적</TE><TD ACOLSPAN="2">주주가치 제고 및 주가 안정</TD></TR>
<TR><TE>7. 이사회결의일</TE><TD ACOLSPAN="2">2026-08-20</TD></TR>
</TBODY></TABLE>
</BODY></DOCUMENT>
"""


def check(label, ok, extra=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {extra}")
    return ok


def main():
    client = DartClient.__new__(DartClient)     # API 키 없이 파서만 사용
    failures = 0

    # 1) 태그 정규화
    normalized = normalize_markup(SAMPLE_MAJOR)
    failures += not check("TE/ACOLSPAN 정규화", "<th" in normalized and "colspan=" in normalized)

    # 2) 표 추출
    tables = extract_tables(SAMPLE_MAJOR)
    failures += not check("표 2개 추출", len(tables) == 2, f"→ {len(tables)}개")

    # 3) 세부변동내역
    details = client.parse_change_details(SAMPLE_MAJOR)
    print(details.to_string(index=False))
    failures += not check("변동내역 3행", len(details) == 3, f"→ {len(details)}행")
    failures += not check("단가 파싱", set(details['단가'].dropna()) == {3450.0, 3700.0, 3900.0})
    failures += not check("증감 부호", sorted(details['증감'].dropna()) == [-20000.0, 50000.0, 100000.0])
    failures += not check("변동후 파싱", 1350000.0 in set(details['변동후'].dropna()))
    failures += not check("날짜 정규화", "2026-06-12" in set(details['변동일']))

    # 4) 매수 유형 분류 + 평단가
    enriched = enrich_changes(details)
    types = list(enriched['거래유형'])
    failures += not check("장내매수 분류", "장내매수" in types, f"→ {types}")
    failures += not check("장외매수 분류", any(t in ("장외매수", "계약인수(양수도)") for t in types))
    failures += not check("매도 분류", "장내매도" in types)
    avg, qty, amount = weighted_avg_price(enriched)
    expected = (50000 * 3450 + 100000 * 3700) / 150000
    failures += not check("가중평균 단가", abs(avg - expected) < 0.01, f"→ {avg:,.1f} (기대 {expected:,.1f})")
    failures += not check("총 취득수량", qty == 150000, f"→ {qty:,.0f}")

    # 5) 담보계약
    pledges = client.parse_pledge_contracts(SAMPLE_MAJOR, only_pledge=True)
    print(pledges.to_string(index=False))
    failures += not check("담보계약 2건(대차 제외)", len(pledges) == 2, f"→ {len(pledges)}건")
    failures += not check("담보권자 파싱", "OO증권" in set(pledges['계약상대방']))
    failures += not check("계약기간 파싱", any("2027" in str(v) for v in pledges['계약기간']))
    all_contracts = client.parse_pledge_contracts(SAMPLE_MAJOR, only_pledge=False)
    failures += not check("전체 계약 3건", len(all_contracts) == 3, f"→ {len(all_contracts)}건")

    stat = summarize_pledges(pledges, holding_shares=1350000, listed_shares=12_000_000)
    failures += not check("담보 합계 70만주", stat['담보주식수'] == 700000, f"→ {stat['담보주식수']}")
    failures += not check("보유대비 비중", abs(stat['보유대비담보비중(%)'] - 51.85) < 0.05,
                          f"→ {stat['보유대비담보비중(%)']}")

    # 5-0) 장내매수 이력 스크리닝 헬퍼 (analyzer.stocks_with_transaction_type)
    fake_summary = pd.DataFrame([
        {"종목코드": "005930", "거래유형상세": "장내매수"},
        {"종목코드": "005930", "거래유형상세": "장외매수"},          # 같은 종목, 다른 공시
        {"종목코드": "000660", "거래유형상세": "장외매수, 유상증자 참여"},  # 장내매수 없음
        {"종목코드": "035420", "거래유형상세": "장내매수, 전환/행사"},  # 한 공시에 섞여 있는 경우
    ])
    onmarket = stocks_with_transaction_type(fake_summary, "장내매수")
    failures += not check("장내매수 스크리닝 2종목", onmarket == {"005930", "035420"}, f"→ {onmarket}")
    failures += not check(
        "장내매수 스크리닝 빈 요약 처리", stocks_with_transaction_type(pd.DataFrame()) == set(),
    )

    # 5-1) 항목-값 단일 레코드 문서 파싱 (유상증자결정 등 '주요사항보고'류)
    pairs = extract_key_value_pairs(SAMPLE_CAPITAL_RAISE)
    print(pairs)
    failures += not check("항목-값 6개 이상 추출", len(pairs) >= 6, f"→ {len(pairs)}개")
    failures += not check(
        "신주 수 라벨 매칭", find_kv(pairs, ("신주", "종류", "수")) == "보통주식 (주) / 2,000,000",
        f"→ {find_kv(pairs, ('신주', '종류', '수'))}",
    )
    failures += not check(
        "발행주식총수 라벨 매칭", find_kv(pairs, "발행주식총수") == "20,000,000",
        f"→ {find_kv(pairs, '발행주식총수')}",
    )
    failures += not check(
        "확정발행가 라벨 매칭", find_kv(pairs, "확정발행가") == "7,500",
        f"→ {find_kv(pairs, '확정발행가')}",
    )
    failures += not check(
        "증자방식 라벨 매칭", find_kv(pairs, "증자방식") == "주주배정후 실권주 일반공모",
        f"→ {find_kv(pairs, '증자방식')}",
    )
    failures += not check(
        "납입일 라벨 매칭", find_kv(pairs, "납입일") == "2026-09-15",
        f"→ {find_kv(pairs, '납입일')}",
    )
    failures += not check(
        "없는 라벨은 None", find_kv(pairs, "존재하지않는라벨") is None,
    )
    failures += not check(
        "값 숫자 변환", to_number(find_kv(pairs, "확정발행가")) == 7500.0,
    )

    # 5-2) 범용 공시 검색 메서드가 report_keywords/pblntf_ty 를 올바르게 전달하는지
    calls = []

    def fake_search_filings(**kwargs):
        calls.append(kwargs)
        return {
            "total_page": 1,
            "list": [
                {"corp_code": "00126380", "corp_name": "삼성전자", "stock_code": "005930",
                 "corp_cls": "Y", "report_nm": "유상증자결정", "rcept_no": "20260101000001",
                 "rcept_dt": "20260101"},
                {"corp_code": "00164779", "corp_name": "테스트기업", "stock_code": "000001",
                 "corp_cls": "K", "report_nm": "전환사채권발행결정(제3자배정)", "rcept_no": "20260102000002",
                 "rcept_dt": "20260102"},
                {"corp_code": "00164780", "corp_name": "관계없는공시", "stock_code": "000002",
                 "corp_cls": "K", "report_nm": "감사보고서제출", "rcept_no": "20260103000003",
                 "rcept_dt": "20260103"},
            ],
        }

    import dart_client as _dc
    real_search_filings = _dc.search_filings
    _dc.search_filings = fake_search_filings
    try:
        df = client.search_filings_by_report(
            "20260101", "20260131",
            report_keywords=["유상증자결정", "전환사채권발행결정"],
            pblntf_ty=_dc.config.PBLNTF_TY_MAJOR_MATTER,
        )
        failures += not check("범용 검색 키워드 필터링 2건", len(df) == 2, f"→ {len(df)}건")
        failures += not check(
            "범용 검색 pblntf_ty 전달", calls and calls[-1].get("pblntf_ty") == "B", f"→ {calls[-1]}"
        )

        calls.clear()
        df2 = client.search_filings_for_corp_by_report(
            "00126380", "20260101", "20260131",
            report_keywords=["유상증자결정"],
            pblntf_ty=_dc.config.PBLNTF_TY_MAJOR_MATTER,
        )
        failures += not check("단일기업 범용 검색 corp_code 전달", calls and calls[-1].get("corp_code") == "00126380")
        failures += not check("단일기업 범용 검색 1건", len(df2) == 1, f"→ {len(df2)}건")
    finally:
        _dc.search_filings = real_search_filings

    # 6) 임원·주요주주 보고서 양식
    ele = client.parse_change_details(SAMPLE_ELE)
    failures += not check("임원보고서 1행", len(ele) == 1, f"→ {len(ele)}행")
    failures += not check("임원보고서 단가", ele.iloc[0]['단가'] == 2150.0)

    # 7) 매수 유형 분류 규칙
    cases = {
        "시간외매매(대량)": "시간외매매",
        "장외매수(주식양수도 계약)": "장외매수",
        "유상증자 참여(제3자배정)": "유상증자 참여",
        "전환청구권 행사": "전환/행사",
        "상속": "상속/증여",
        "장내매수": "장내매수",
    }
    for text, expected in cases.items():
        got = classify_method(text, delta=100)["거래유형"]
        failures += not check(f"분류 '{text}'", got == expected, f"→ {got}")

    # 8) 지분율 시계열
    major = pd.DataFrame([
        {"rcept_dt": "20260315", "repror": "김대표", "stkrt": "18.20", "stkrt_irds": "1.20"},
        {"rcept_dt": "20260612", "repror": "김대표", "stkrt": "20.15", "stkrt_irds": "1.95"},
    ])
    tl = stake_timeline(major, pd.DataFrame())
    failures += not check("지분율 시계열 2행", len(tl) == 2, f"→ {len(tl)}행")

    # 9) 엑셀 내보내기
    blob = to_excel({"매수요약": pd.DataFrame(details), "담보계약": pledges, "빈시트": pd.DataFrame()})
    failures += not check("엑셀 생성", blob[:2] == b"PK" and len(blob) > 3000, f"→ {len(blob):,} bytes")

    # 10) 숫자 변환 유틸
    failures += not check("△ 음수 처리", to_number("△1,000") == -1000)
    failures += not check("빈값 처리", to_number("-") is None)

    # 11) stock_data (yfinance 기반, 네트워크 없이 fast_info 를 흉내낸다)
    failures += not check("yf 심볼 KOSPI", stock_data._yf_symbol("5930", "KOSPI") == "005930.KS")
    failures += not check("yf 심볼 KOSDAQ", stock_data._yf_symbol("247540", "KOSDAQ") == "247540.KQ")

    class _FakeTicker:
        def __init__(self, symbol, session=None):   # 실제 yfinance 호출부와 동일하게 session kwarg 수신
            self.symbol = symbol

        @property
        def fast_info(self):
            code = self.symbol[:6]
            if code == "000099":                    # 실패 케이스 시뮬레이션
                raise RuntimeError("network down")
            price = 10_000 + int(code)
            return {"last_price": price, "market_cap": price * 1_000_000, "shares": 1_000_000, "last_volume": 1}

    class _FakeYF:
        Ticker = _FakeTicker

    real_yf, real_wait = stock_data.yf, stock_data.RETRY_WAIT
    real_warmed = stock_data._WARMED_UP
    stock_data.yf, stock_data.RETRY_WAIT = _FakeYF, 0.0
    stock_data._WARMED_UP = True             # 가짜 yf 로 예열 요청이 나가지 않도록
    try:
        master = pd.DataFrame(
            [
                {"종목코드": "000001", "종목명": "A", "시장": "KOSPI"},
                {"종목코드": "000099", "종목명": "실패", "시장": "KOSDAQ"},
                {"종목코드": "000003", "종목명": "B", "시장": "KOSPI"},
            ]
        )
        stats = {}
        snap = stock_data.market_snapshot(master=master, max_workers=4, stats=stats)
        failures += not check("스냅샷 실패종목 제외", len(snap) == 2, f"→ {len(snap)}행")
        failures += not check(
            "스냅샷 성공률 통계", stats.get("total") == 3 and stats.get("success") == 2 and stats.get("fail") == 1,
            f"→ {stats}",
        )
        failures += not check("스냅샷 소요시간 기록", "elapsed_sec" in stats and stats["elapsed_sec"] >= 0, f"→ {stats}")
        universe = stock_data.small_cap_universe(cap_limit=10_003_000_000, snapshot=snap,
                                                 markets=("KOSPI", "KOSDAQ"))
        failures += not check("소형주 필터", set(universe["종목코드"]) == {"000001"}, f"→ {set(universe['종목코드'])}")
    finally:
        stock_data.yf, stock_data.RETRY_WAIT = real_yf, real_wait
        stock_data._WARMED_UP = real_warmed

    # 12) 429 요청 제한 감지 시 더 긴 대기 적용 여부
    waits = []
    real_sleep = stock_data.time.sleep
    stock_data.time.sleep = lambda s: waits.append(s)
    try:
        def _boom():
            raise RuntimeError("429 Too Many Requests")
        stock_data._retry(_boom)
        # 마지막 시도가 실패하면 더 기다리지 않고 바로 포기하므로(시간 절약),
        # 대기 횟수는 MAX_RETRY 가 아니라 MAX_RETRY-1 이어야 한다.
        failures += not check(
            "429 감지 시 RATE_LIMIT_WAIT 사용",
            all(w >= stock_data.RATE_LIMIT_WAIT for w in waits) and len(waits) == stock_data.MAX_RETRY - 1,
            f"→ {waits}",
        )
    finally:
        stock_data.time.sleep = real_sleep

    # 12-1) 마지막 시도 실패 시 불필요한 대기를 하지 않는지 (재시도 시간 절약 확인)
    waits2 = []
    stock_data.time.sleep = lambda s: waits2.append(s)
    try:
        calls = {"n": 0}

        def _always_fail():
            calls["n"] += 1
            raise RuntimeError("network down")

        out = stock_data._retry(_always_fail, max_retry=2)
        failures += not check("max_retry 지정 시 시도 횟수 준수", calls["n"] == 2, f"→ {calls['n']}회")
        failures += not check("마지막 시도 후 대기 없음", len(waits2) == 1, f"→ {waits2}")
        failures += not check("모든 시도 실패 시 None 반환", out is None)
    finally:
        stock_data.time.sleep = real_sleep

    # 13) 유상증자·CB/BW 스캐너 (종목 지정 모드, 오프라인 목 클라이언트)
    class _FakeCapitalRaiseClient:
        def search_filings_for_corp_by_report(self, corp_code, bgn_de, end_de, report_keywords=(), pblntf_ty=None, max_pages=20):
            assert corp_code == "00126380"
            return pd.DataFrame([
                {"corp_code": corp_code, "corp_name": "테스트기업", "stock_code": "005930",
                 "corp_cls": "Y", "report_nm": "유상증자결정", "rcept_no": "20260815000001",
                 "rcept_dt": "20260815"},
            ])

        def document_text(self, rcept_no):
            return SAMPLE_CAPITAL_RAISE

    real_snapshot_for_tickers = stock_data.snapshot_for_tickers
    stock_data.snapshot_for_tickers = lambda rows, max_workers=8: pd.DataFrame([
        {"종목코드": "005930", "종목명": "테스트기업", "시장": "KOSPI",
         "종가": 71000.0, "시가총액": 4.2e14, "상장주식수": 5_900_000_000},
    ])
    try:
        cr_params = capital_raise.CapitalRaiseParams(
            bgn_de="20260101", end_de="20260831",
            target_companies=[{"corp_code": "00126380", "corp_name": "테스트기업",
                               "stock_code": "005930", "시장": "KOSPI"}],
        )
        cr_result = capital_raise.run_scan_for_companies(_FakeCapitalRaiseClient(), cr_params)
        print(cr_result.summary.drop(columns=["원문상세"], errors="ignore").to_string(index=False))
        failures += not check("유상증자 스캐너 1건", len(cr_result.summary) == 1, f"→ {len(cr_result.summary)}건")
        if len(cr_result.summary):
            row = cr_result.summary.iloc[0]
            failures += not check("유상증자 스캐너 공시유형", row["공시유형"] == "유상증자", f"→ {row['공시유형']}")
            failures += not check(
                "유상증자 스캐너 조달규모 합산", row["발행(조달)규모(원)"] == 15_000_000_000.0,
                f"→ {row['발행(조달)규모(원)']}",
            )
            failures += not check("유상증자 스캐너 발행가액", row["발행가액"] == "7,500", f"→ {row['발행가액']}")
            failures += not check("유상증자 스캐너 증자방식", row["증자방식"] == "주주배정후 실권주 일반공모")
            failures += not check("유상증자 스캐너 현재가 매칭", row["현재가"] == 71000.0)
    finally:
        stock_data.snapshot_for_tickers = real_snapshot_for_tickers

    # 14) 자사주 취득·처분·소각 스캐너 (종목 지정 모드, 오프라인 목 클라이언트)
    class _FakeBuybackClient:
        def search_filings_for_corp_by_report(self, corp_code, bgn_de, end_de, report_keywords=(), pblntf_ty=None, max_pages=20):
            assert corp_code == "00164742"
            return pd.DataFrame([
                {"corp_code": corp_code, "corp_name": "테스트기업2", "stock_code": "035420",
                 "corp_cls": "K", "report_nm": "자기주식취득결정", "rcept_no": "20260820000002",
                 "rcept_dt": "20260820"},
            ])

        def document_text(self, rcept_no):
            return SAMPLE_BUYBACK

    stock_data.snapshot_for_tickers = lambda rows, max_workers=8: pd.DataFrame([
        {"종목코드": "035420", "종목명": "테스트기업2", "시장": "KOSDAQ",
         "종가": 15000.0, "시가총액": 2.0e13, "상장주식수": 1_300_000_000},
    ])
    try:
        bb_params = buyback.BuybackParams(
            bgn_de="20260101", end_de="20260831",
            target_companies=[{"corp_code": "00164742", "corp_name": "테스트기업2",
                               "stock_code": "035420", "시장": "KOSDAQ"}],
        )
        bb_result = buyback.run_scan_for_companies(_FakeBuybackClient(), bb_params)
        print(bb_result.summary.drop(columns=["원문상세"], errors="ignore").to_string(index=False))
        failures += not check("자사주 스캐너 1건", len(bb_result.summary) == 1, f"→ {len(bb_result.summary)}건")
        if len(bb_result.summary):
            row = bb_result.summary.iloc[0]
            failures += not check("자사주 스캐너 공시유형", row["공시유형"] == "자사주취득", f"→ {row['공시유형']}")
            failures += not check("자사주 스캐너 방향 태그", row["방향"] == "매입(호재 가능)", f"→ {row['방향']}")
            failures += not check("자사주 스캐너 주식수", row["주식수"] == 500000.0, f"→ {row['주식수']}")
            failures += not check("자사주 스캐너 금액", row["금액(원)"] == 30_000_000_000.0, f"→ {row['금액(원)']}")
            failures += not check("자사주 스캐너 취득방법", row["취득처분방법"] == "유가증권시장을 통한 장내 직접 취득")
            failures += not check("자사주 스캐너 위탁기관", row["위탁기관"] == "OO증권")
            failures += not check("자사주 스캐너 이사회결의일", row["이사회결의일"] == "2026-08-20")

        # 방향 필터(매도 계열만) 적용 시 매입 건은 제외되는지 확인
        bb_params_sell_only = buyback.BuybackParams(
            bgn_de="20260101", end_de="20260831", directions=("매도(물량출회 주의)",),
            target_companies=[{"corp_code": "00164742", "corp_name": "테스트기업2",
                               "stock_code": "035420", "시장": "KOSDAQ"}],
        )
        bb_result_filtered = buyback.run_scan_for_companies(_FakeBuybackClient(), bb_params_sell_only)
        failures += not check(
            "자사주 스캐너 방향 필터", len(bb_result_filtered.summary) == 0, f"→ {len(bb_result_filtered.summary)}건"
        )
    finally:
        stock_data.snapshot_for_tickers = real_snapshot_for_tickers

    # 15) 담보권자(대여업체) 거래이력 검색 — 종목 지정 모드, 오프라인 목 클라이언트
    class _FakePledgeeClient:
        def search_filings_for_corp(self, corp_code, bgn_de, end_de, max_pages=20):
            assert corp_code == "00293886"
            return pd.DataFrame([
                {"corp_code": corp_code, "corp_name": "테스트기업3", "stock_code": "999999",
                 "corp_cls": "K", "report_nm": "주식등의대량보유상황보고서",
                 "rcept_no": "20260601000003", "rcept_dt": "20260601", "report_type": "대량보유"},
            ])

        def document_text(self, rcept_no):
            return SAMPLE_MAJOR

        def parse_pledge_contracts(self, markup, only_pledge=True):
            return DartClient.parse_pledge_contracts(client, markup, only_pledge=only_pledge)

    pg_params = pledgee_search.PledgeeSearchParams(
        bgn_de="20260101", end_de="20260831", counterparty_query="OO증권",
        target_companies=[{"corp_code": "00293886", "corp_name": "테스트기업3",
                           "stock_code": "999999", "시장": "KOSDAQ"}],
    )
    pg_result = pledgee_search.run_search_for_companies(_FakePledgeeClient(), pg_params)
    print(pg_result.contracts.to_string(index=False))
    print(pg_result.summary.to_string(index=False))
    failures += not check("담보권자 검색 계약 1건", len(pg_result.contracts) == 1, f"→ {len(pg_result.contracts)}건")
    failures += not check("담보권자 검색 요약 1종목", len(pg_result.summary) == 1, f"→ {len(pg_result.summary)}종목")
    if len(pg_result.summary):
        srow = pg_result.summary.iloc[0]
        failures += not check("담보권자 검색 총담보주식수", srow["총담보주식수"] == 500000.0, f"→ {srow['총담보주식수']}")
        failures += not check("담보권자 검색 계약상대방목록", srow["계약상대방목록"] == "OO증권", f"→ {srow['계약상대방목록']}")

    # 검색어와 무관한 상대방(OO캐피탈)만 조회하면 결과가 없어야 한다
    pg_params_miss = pledgee_search.PledgeeSearchParams(
        bgn_de="20260101", end_de="20260831", counterparty_query="존재하지않는대부업체",
        target_companies=[{"corp_code": "00293886", "corp_name": "테스트기업3",
                           "stock_code": "999999", "시장": "KOSDAQ"}],
    )
    pg_result_miss = pledgee_search.run_search_for_companies(_FakePledgeeClient(), pg_params_miss)
    failures += not check("담보권자 검색 무매칭 시 0건", len(pg_result_miss.contracts) == 0,
                          f"→ {len(pg_result_miss.contracts)}건")

    # 빈 검색어는 즉시 안내 로그와 함께 빈 결과를 반환해야 한다
    pg_params_empty = pledgee_search.PledgeeSearchParams(
        bgn_de="20260101", end_de="20260831", counterparty_query="   ",
        target_companies=[{"corp_code": "00293886", "corp_name": "테스트기업3",
                           "stock_code": "999999", "시장": "KOSDAQ"}],
    )
    pg_result_empty = pledgee_search.run_search_for_companies(_FakePledgeeClient(), pg_params_empty)
    failures += not check(
        "담보권자 검색 빈 검색어 안내", any("입력" in m for m in pg_result_empty.log), f"→ {pg_result_empty.log}"
    )

    # 15-a) 주식담보대출 전체현황(match_all=True) — 계약상대방을 지정하지 않아도
    # 담보 계약이 있는 종목이 전부 나와야 한다.
    pg_params_all = pledgee_search.PledgeeSearchParams(
        bgn_de="20260101", end_de="20260831", counterparty_query="", match_all=True,
        target_companies=[{"corp_code": "00293886", "corp_name": "테스트기업3",
                           "stock_code": "999999", "시장": "KOSDAQ"}],
    )
    pg_result_all = pledgee_search.run_search_for_companies(_FakePledgeeClient(), pg_params_all)
    failures += not check(
        "담보 전체현황(match_all) 계약상대방 무관 매칭", len(pg_result_all.contracts) == 2,
        f"→ {len(pg_result_all.contracts)}건",
    )

    # 15-1) 전체 시장 조회(corp_code 없음)는 3개월 제한에 걸리므로, 3개월보다
    # 긴 기간은 여러 구간으로 나눠 조회해야 한다. ("corp_code가 없는 경우
    # 검색기간은 3개월만 가능합니다" DART API 오류 회귀 테스트)
    failures += not check(
        "3개월 이하 기간은 그대로 1구간", _date_chunks("20260101", "20260201") == [("20260101", "20260201")],
        f"→ {_date_chunks('20260101', '20260201')}",
    )
    chunks_long = _date_chunks("20260101", "20260821")
    failures += not check(
        "3개월 초과 기간은 여러 구간으로 분할", len(chunks_long) > 1 and chunks_long[0][0] == "20260101"
        and chunks_long[-1][1] == "20260821",
        f"→ {chunks_long}",
    )
    failures += not check(
        "분할 구간은 90일 이하", all(
            (datetime.strptime(e, "%Y%m%d") - datetime.strptime(b, "%Y%m%d")).days < 90 for b, e in chunks_long
        ),
        f"→ {chunks_long}",
    )

    calls_by_range = []

    def _fake_search_filings(bgn_de, end_de, page_no, page_count=100, **kwargs):
        calls_by_range.append((bgn_de, end_de))
        if (bgn_de, end_de) != chunks_long[1]:
            return {"total_page": 1, "list": []}
        return {
            "total_page": 1,
            "list": [
                {"corp_code": "00126380", "corp_name": "테스트기업", "stock_code": "005930",
                 "corp_cls": "Y", "report_nm": "임원ㆍ주요주주특정증권등소유상황보고서",
                 "rcept_no": "20260501000001", "rcept_dt": "20260501"},
            ],
        }

    real_search_filings = dart_client.search_filings
    dart_client.search_filings = _fake_search_filings
    try:
        wide_filings = client.search_ownership_filings("20260101", "20260821")
        failures += not check(
            "긴 기간 전체 스캔이 구간을 나눠 모두 조회함", len(calls_by_range) == len(chunks_long),
            f"→ {len(calls_by_range)}회 / {len(chunks_long)}구간",
        )
        failures += not check(
            "긴 기간 전체 스캔이 중간 구간의 공시도 놓치지 않음", len(wide_filings) == 1
            and wide_filings.iloc[0]["stock_code"] == "005930",
            f"→ {len(wide_filings)}건",
        )
    finally:
        dart_client.search_filings = real_search_filings

    # 16) 전체 스캔("전체 스캔 vs 특정 종목 지정" 불일치 버그 회귀 테스트)
    # 과거에는 전체 시장(~2,500개) 시가총액 스냅샷을 먼저 구하고 공시 목록과 교집합했는데,
    # 스냅샷 실패 종목이 있으면 실제로 공시를 낸 기업이라도 조용히 빠지는 문제가 있었다.
    # 이제는 공시 목록을 먼저 구하고, 그 기업들만 골라 snapshot_for_tickers() 로 시가총액을
    # 조회한다. 즉 market_snapshot() 은 이 경로에서 더 이상 호출되지 않아야 한다.
    class _FakeBulkClient:
        def search_ownership_filings(self, bgn_de, end_de, corp_cls=("Y", "K")):
            return pd.DataFrame([
                {"corp_code": "00126380", "corp_name": "테스트기업", "stock_code": "005930",
                 "corp_cls": "Y", "report_nm": "임원ㆍ주요주주특정증권등소유상황보고서",
                 "rcept_no": "20260815000001", "rcept_dt": "20260815", "report_type": "임원·주요주주"},
            ])

        def major_stock_reports(self, corp_code, bgn_de, end_de):
            return pd.DataFrame()

        def executive_reports(self, corp_code, bgn_de, end_de):
            return pd.DataFrame()

        def document_text(self, rcept_no):
            return SAMPLE_MAJOR

        def parse_change_details(self, markup):
            return DartClient.parse_change_details(client, markup)

        def parse_pledge_contracts(self, markup, only_pledge=True):
            return DartClient.parse_pledge_contracts(client, markup, only_pledge=only_pledge)

    def _boom_market_snapshot(*args, **kwargs):
        raise AssertionError("run_scan()은 더 이상 전체 시장 market_snapshot() 을 호출하면 안 된다")

    real_market_snapshot = stock_data.market_snapshot
    stock_data.market_snapshot = _boom_market_snapshot
    stock_data.snapshot_for_tickers = lambda rows, max_workers=8, progress=None, stats=None, max_retry=None: pd.DataFrame([
        {"종목코드": "005930", "종목명": "테스트기업", "시장": "KOSPI",
         "종가": 71000.0, "시가총액": 4.2e14, "상장주식수": 5_900_000_000},
    ])
    try:
        scan_params = ScanParams(bgn_de="20260101", end_de="20260831", cap_limit=1e15)
        scan_result = run_scan(_FakeBulkClient(), scan_params)
        failures += not check(
            "전체 스캔: 공시 낸 기업이 시가총액 스냅샷 실패 없이 발견됨",
            len(scan_result.summary) == 1, f"→ {len(scan_result.summary)}건, log={scan_result.log}",
        )
        if len(scan_result.summary):
            row = scan_result.summary.iloc[0]
            failures += not check("전체 스캔 종목코드", row["종목코드"] == "005930", f"→ {row['종목코드']}")

        # 17) guarantee_onmarket_buy 옵션: 시가총액 조건(작은 상한)을 넘는 대형주라도
        # 장내매수 이력이 있으면 True 일 때만 결과에 남아야 하고, False(기본값,
        # 빠른 경로)면 조건을 넘는 즉시 원문도 열어보지 않고 제외되어야 한다.
        small_cap_params = ScanParams(bgn_de="20260101", end_de="20260831", cap_limit=1e10)
        fast_result = run_scan(_FakeBulkClient(), small_cap_params)
        failures += not check(
            "guarantee_onmarket_buy=False(기본): 시가총액 조건 넘는 대형주 제외",
            len(fast_result.summary) == 0, f"→ {len(fast_result.summary)}건",
        )

        guaranteed_params = ScanParams(
            bgn_de="20260101", end_de="20260831", cap_limit=1e10, guarantee_onmarket_buy=True,
        )
        guaranteed_result = run_scan(_FakeBulkClient(), guaranteed_params)
        failures += not check(
            "guarantee_onmarket_buy=True: 장내매수 이력 있으면 시가총액 조건 무시하고 포함",
            len(guaranteed_result.summary) == 1, f"→ {len(guaranteed_result.summary)}건",
        )
    finally:
        stock_data.market_snapshot = real_market_snapshot
        stock_data.snapshot_for_tickers = real_snapshot_for_tickers

    print("\n" + ("모든 테스트 통과" if failures == 0 else f"실패 {failures}건"))
    return failures


if __name__ == "__main__":
    raise SystemExit(1 if main() else 0)
