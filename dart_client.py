# -*- coding: utf-8 -*-
"""DART Open API 수집 · 공시 원문 파싱 모듈.

제공 기능
---------
1. 기간 내 지분공시(대량보유상황보고서 / 임원·주요주주 소유상황보고서) 목록 검색
2. 종목별 지분 변동 요약(majorstock, elestock API)
3. 공시 원문(XML) 다운로드 후 세부변동내역·담보계약 테이블 파싱
   - 취득 단가, 취득 수량, 변동 전/후 지분율
   - 담보제공자, 담보권자(계약상대방), 계약 종류, 수량, 계약기간
4. 단일회사 주요계정(재무제표) 조회

OpenDART 는 분당 1,000회를 넘기면 IP 가 24시간 차단되므로 호출 간 지연과
지수 백오프 재시도를 기본 적용한다.
"""
from __future__ import annotations

import io
import os
import re
import time
import zipfile
import logging
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import warnings

import pandas as pd
import requests
from bs4 import BeautifulSoup

try:                                          # DART 원문은 XML 이지만 HTML 파서로 읽는다
    from bs4 import XMLParsedAsHTMLWarning
    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
except ImportError:
    pass

import dart_fss as dart
from dart_fss.api.filings import search_filings, get_corp_code, download_document
from dart_fss.api.shareholder import elestock, majorstock
from dart_fss.api.finance import fnltt_singl_acnt
from dart_fss.errors import (
    APIKeyError,
    NoDataReceived,
    OverQueryLimit,
    ServiceClose,
    TemporaryLocked,
    UnknownError,
)
from dart_fss.utils import request as dart_request

import config

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────
# 공통 유틸
# ──────────────────────────────────────────────────────────────────────────
_NUM_RE = re.compile(r"-?\d[\d,]*\.?\d*")


def to_number(value: Any) -> Optional[float]:
    """'1,234주', '△1,000', '(-)500', '-' 같은 문자열을 숫자로 변환. 실패 시 None."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if text in ("", "-", "―", "–", "—", "N/A", "해당사항없음", "해당없음"):
        return None
    neg = False
    if text.startswith(("△", "▲", "▽", "▼")) or text.startswith("(-)"):
        neg = True
    if text.startswith("(") and text.endswith(")"):
        neg = True
    text = text.replace("△", "").replace("▲", "").replace("▽", "").replace("▼", "")
    text = text.replace("(-)", "-").replace("(", "").replace(")", "")
    m = _NUM_RE.search(text.replace(" ", ""))
    if not m:
        return None
    try:
        num = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    return -abs(num) if neg else num


def normalize(text: Any) -> str:
    """공백·특수문자를 제거한 비교용 문자열."""
    return re.sub(r"[\s ·ㆍ,()\[\]/\\.\-_:]", "", str(text or ""))


def retry_on_dart_error(func):
    """OpenDART 일시 오류(Rate limit 등)에 대한 지수 백오프 재시도 데코레이터."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        last_exc: Optional[Exception] = None
        for attempt in range(config.DART_MAX_RETRY):
            try:
                return func(*args, **kwargs)
            except NoDataReceived:
                raise                       # 데이터 없음은 정상 흐름 → 상위에서 처리
            except APIKeyError:
                raise                       # 키 문제는 재시도해도 소용 없음
            except (OverQueryLimit, TemporaryLocked, ServiceClose) as exc:
                last_exc = exc
                wait = config.DART_BACKOFF * (2 ** attempt)
                logger.warning("DART 호출 제한/일시오류(%s). %.1f초 후 재시도", type(exc).__name__, wait)
                time.sleep(wait)
            except (requests.exceptions.RequestException, UnknownError) as exc:
                last_exc = exc
                wait = config.DART_BACKOFF * (2 ** attempt)
                logger.warning("네트워크 오류(%s). %.1f초 후 재시도", exc, wait)
                time.sleep(wait)
        if last_exc:
            raise last_exc
        return None

    return wrapper


# ──────────────────────────────────────────────────────────────────────────
# XML(HTML) 표 파싱 헬퍼
# ──────────────────────────────────────────────────────────────────────────
# DART 공시 원문 XML 은 표준 HTML 이 아니라 자체 태그를 쓴다.
#   <TE>  : 표 머리(헤더) 셀      <TU> : 단위 표기 셀
#   ACOLSPAN / AROWSPAN : colspan / rowspan
# 파서가 안전하게 다룰 수 있도록 표준 HTML 태그로 먼저 치환한다.
def normalize_markup(markup: str) -> str:
    text = str(markup or "")
    text = re.sub(r"\bACOLSPAN\s*=", "colspan=", text, flags=re.I)
    text = re.sub(r"\bAROWSPAN\s*=", "rowspan=", text, flags=re.I)
    text = re.sub(r"<\s*TE\b", "<th", text, flags=re.I)
    text = re.sub(r"<\s*/\s*TE\s*>", "</th>", text, flags=re.I)
    text = re.sub(r"<\s*TU\b", "<td", text, flags=re.I)
    text = re.sub(r"<\s*/\s*TU\s*>", "</td>", text, flags=re.I)
    return text


def _make_soup(markup: str) -> BeautifulSoup:
    """DART 원문 전용 파서.

    lxml 의 HTML 파서는 표 안의 비표준 태그를 표 밖으로 옮겨버리는 경우가 있어
    html.parser 를 우선 사용한다.
    """
    markup = normalize_markup(markup)
    for parser in ("html.parser", "lxml"):
        try:
            return BeautifulSoup(markup, parser)
        except Exception:
            continue
    return BeautifulSoup(markup, "html.parser")


def _cell_text(cell) -> str:
    text = cell.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _table_to_grid(table) -> List[List[Tuple[str, bool]]]:
    """rowspan/colspan 을 펼쳐 (텍스트, 헤더여부) 2차원 배열로 변환."""
    grid: List[List[Optional[Tuple[str, bool]]]] = []
    for r_idx, row in enumerate(table.find_all("tr")):
        while len(grid) <= r_idx:
            grid.append([])
        col = 0
        for cell in row.find_all(["td", "th", "te", "tu"], recursive=False) or row.find_all(["td", "th", "te", "tu"]):
            while col < len(grid[r_idx]) and grid[r_idx][col] is not None:
                col += 1
            try:
                rowspan = max(1, int(cell.get("rowspan", 1)))
                colspan = max(1, int(cell.get("colspan", 1)))
            except (TypeError, ValueError):
                rowspan = colspan = 1
            rowspan, colspan = min(rowspan, 50), min(colspan, 50)
            value = (_cell_text(cell), cell.name in ("th", "te"))
            for dr in range(rowspan):
                rr = r_idx + dr
                while len(grid) <= rr:
                    grid.append([])
                for dc in range(colspan):
                    cc = col + dc
                    while len(grid[rr]) <= cc:
                        grid[rr].append(None)
                    if grid[rr][cc] is None:
                        grid[rr][cc] = value
            col += colspan
    width = max((len(r) for r in grid), default=0)
    return [[(c if c is not None else ("", False)) for c in row] + [("", False)] * (width - len(row))
            for row in grid]


def _grid_to_dataframe(grid: List[List[Tuple[str, bool]]]) -> pd.DataFrame:
    """헤더 행을 추정해 병합한 컬럼명을 가진 DataFrame 으로 변환."""
    if not grid:
        return pd.DataFrame()

    header_rows = 0
    for row in grid:
        cells = [c for c in row if c[0]]
        if cells and all(c[1] for c in cells):
            header_rows += 1
        else:
            break
    if header_rows == 0:
        header_rows = 1                      # TH 가 없는 문서 → 첫 행을 헤더로 간주
    header_rows = min(header_rows, max(1, len(grid) - 1))

    columns: List[str] = []
    width = len(grid[0])
    for c in range(width):
        parts: List[str] = []
        for r in range(header_rows):
            token = grid[r][c][0].strip()
            if token and (not parts or parts[-1] != token):
                parts.append(token)
        name = " ".join(parts).strip() or f"col{c}"
        base, n = name, 1
        while name in columns:
            n += 1
            name = f"{base}_{n}"
        columns.append(name)

    data = [[cell[0] for cell in row] for row in grid[header_rows:]]
    df = pd.DataFrame(data, columns=columns)
    if df.empty:
        return df
    df = df.loc[~(df.apply(lambda s: s.astype(str).str.strip()).eq("").all(axis=1))]
    return df.reset_index(drop=True)


def extract_tables(markup: str) -> List[Tuple[str, pd.DataFrame]]:
    """문서 내 모든 표를 (직전 제목 텍스트, DataFrame) 목록으로 반환."""
    soup = _make_soup(markup)
    results: List[Tuple[str, pd.DataFrame]] = []
    for table in soup.find_all("table"):
        try:
            df = _grid_to_dataframe(_table_to_grid(table))
        except Exception as exc:             # 비정상 표는 건너뛴다
            logger.debug("표 파싱 실패: %s", exc)
            continue
        if df.empty:
            continue
        title_parts: List[str] = []
        for text in table.find_all_previous(string=True, limit=60):
            token = re.sub(r"\s+", " ", str(text)).strip()
            if token and not token.startswith("<"):
                title_parts.append(token)
            if len(title_parts) >= 6:
                break
        results.append((" ".join(reversed(title_parts))[-200:], df))
    return results


def _find_column(df: pd.DataFrame, *keyword_groups: Sequence[str]) -> Optional[str]:
    """컬럼명에 키워드가 포함된 첫 컬럼명을 반환. 앞선 그룹에 우선순위."""
    normalized = {col: normalize(col) for col in df.columns}
    for keywords in keyword_groups:
        for col, norm in normalized.items():
            if all(normalize(k) in norm for k in ([keywords] if isinstance(keywords, str) else keywords)):
                return col
    return None


def _match_table(title: str, df: pd.DataFrame, keyword_sets: Sequence[Sequence[str]]) -> bool:
    """제목 + 컬럼명 합본에 키워드 세트 중 하나라도 모두 포함되면 True."""
    blob = normalize(title) + normalize(" ".join(map(str, df.columns)))
    return any(all(normalize(k) in blob for k in group) for group in keyword_sets)


# ──────────────────────────────────────────────────────────────────────────
# 단일 레코드(항목-값) 문서 파싱
# ──────────────────────────────────────────────────────────────────────────
# 지분공시의 표는 여러 행이 하나의 거래내역인 '표 형식'이지만, 유상증자결정/
# CB·BW발행결정/자기주식취득결정 같은 "주요사항보고"류 문서는 표 한 행이
# '항목명(헤더 셀) + 값(데이터 셀)' 으로 구성된 요약 문서다. 이런 문서는
# extract_tables() 의 다중 컬럼 DataFrame 구조로 다루기 어려우므로 별도로
# {라벨: 값} 딕셔너리를 만드는 파서를 둔다.
def extract_key_value_pairs(markup: str) -> Dict[str, str]:
    """'결정' 공시(유상증자·CB/BW발행·자기주식취득 등)처럼 각 행이
    '항목명(헤더 셀) + 값(데이터 셀)' 으로 구성된 단일 레코드 문서에서
    {정규화된 라벨: 값} 딕셔너리를 만든다.

    문서 안의 모든 표를 훑으며, 같은 라벨이 여러 번 나오면 나중 값으로
    덮어쓴다(정정신고서 등에서 뒤에 나오는 값이 최신/확정값인 경우가 많음).
    """
    soup = _make_soup(markup)
    result: Dict[str, str] = {}
    for table in soup.find_all("table"):
        try:
            grid = _table_to_grid(table)
        except Exception as exc:
            logger.debug("항목-값 표 파싱 실패: %s", exc)
            continue
        for row in grid:
            header_cells = [c[0].strip() for c in row if c[1] and c[0].strip()]
            data_cells = [c[0].strip() for c in row if not c[1] and c[0].strip()]
            if not header_cells:
                continue
            label = " ".join(header_cells)
            label = re.sub(r"^[0-9①-⑳㉑-㉟\.\-\s]+", "", label).strip()
            if not label:
                continue
            value = " / ".join(dict.fromkeys(data_cells))   # 중복 제거, 순서 유지
            if value:
                result[label] = value
    return result


def find_kv(pairs: Dict[str, str], *keyword_groups: Sequence[str]) -> Optional[str]:
    """extract_key_value_pairs() 결과에서 라벨에 키워드가 모두 포함된 첫 값을 반환.

    앞선 keyword_groups 일수록 우선순위가 높다 (첫 매치에서 반환).
    """
    normalized = {label: normalize(label) for label in pairs}
    for keywords in keyword_groups:
        kws = [keywords] if isinstance(keywords, str) else keywords
        for label, norm in normalized.items():
            if all(normalize(k) in norm for k in kws):
                return pairs[label]
    return None


def _date_chunks(bgn_de: str, end_de: str, max_days: int = 90) -> List[Tuple[str, str]]:
    """(bgn_de, end_de) 구간을 max_days 이하 길이의 여러 구간으로 쪼갠다.

    DART 공시검색 API 는 corp_code 를 지정하지 않고 조회할 경우(즉, 전체
    시장을 훑는 검색) 한 번에 조회 가능한 기간이 3개월(약 90일)로 제한된다.
    corp_code 를 지정한 조회(특정 종목 지정 분석)에는 이 제한이 없다.
    전체 스캔 모드에서 사용자가 3개월보다 긴 기간을 선택하면 API 가
    "corp_code가 없는 경우 검색기간은 3개월만 가능합니다" 오류를 던지므로,
    긴 기간은 여기서 여러 구간으로 나눠 각각 조회한 뒤 합친다.
    """
    start = datetime.strptime(str(bgn_de), "%Y%m%d").date()
    end = datetime.strptime(str(end_de), "%Y%m%d").date()
    if start > end:
        start, end = end, start
    chunks: List[Tuple[str, str]] = []
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=max_days - 1), end)
        chunks.append((cur.strftime("%Y%m%d"), chunk_end.strftime("%Y%m%d")))
        cur = chunk_end + timedelta(days=1)
    return chunks or [(bgn_de, end_de)]


# ──────────────────────────────────────────────────────────────────────────
# DART 클라이언트
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class DartClient:
    api_key: str = field(default_factory=lambda: config.DART_API_KEY)
    delay: float = config.DART_DELAY

    def __post_init__(self) -> None:
        if not self.api_key:
            raise ValueError(
                "DART API 키가 없습니다. .env 파일의 DART_API_KEY 를 설정하거나 "
                "대시보드 사이드바에 키를 입력하세요."
            )
        dart.set_api_key(self.api_key)
        os.environ["DART_API_KEY"] = self.api_key
        try:
            dart_request.set_delay(self.delay)     # 라이브러리 전역 호출 간 지연
        except Exception:
            pass

    # ── 기업 고유번호 ────────────────────────────────────────────────────
    @retry_on_dart_error
    def corp_code_table(self) -> pd.DataFrame:
        """전체 기업 고유번호 목록 (corp_code / corp_name / stock_code)."""
        records = get_corp_code()
        df = pd.DataFrame(records)
        for col in ("corp_code", "corp_name", "stock_code"):
            if col not in df.columns:
                df[col] = ""
        df["stock_code"] = df["stock_code"].fillna("").astype(str).str.strip()
        return df[df["stock_code"] != ""].reset_index(drop=True)

    def corp_code_of(self, stock_code: str) -> Optional[str]:
        table = self.corp_code_table()
        hit = table.loc[table["stock_code"] == str(stock_code).zfill(6), "corp_code"]
        return hit.iloc[0] if len(hit) else None

    # ── 지분공시 목록 검색 ───────────────────────────────────────────────
    @retry_on_dart_error
    def _search_page(self, bgn_de: str, end_de: str, page_no: int, page_count: int = 100) -> Dict:
        return search_filings(
            bgn_de=bgn_de,
            end_de=end_de,
            pblntf_ty=config.PBLNTF_TY_OWNERSHIP,
            page_no=page_no,
            page_count=page_count,
            sort="date",
            sort_mth="desc",
        )

    def search_ownership_filings(
        self,
        bgn_de: str,
        end_de: str,
        corp_cls: Sequence[str] = ("Y", "K"),
        max_pages: int = 100,
    ) -> pd.DataFrame:
        """기간 내 전체 지분공시 목록.

        종목별로 API 를 도는 대신 공시검색 API 로 한 번에 훑어야 호출 수가 줄어든다.
        corp_cls: Y=유가증권, K=코스닥, N=코넥스, E=기타

        DART 공시검색 API 는 corp_code 없이 조회할 경우 한 번에 조회 가능한
        기간이 3개월로 제한되므로, 3개월보다 긴 기간은 여러 구간으로 나눠
        각각 조회한 뒤 합친다(_date_chunks 참고).
        """
        rows: List[Dict] = []
        for chunk_bgn, chunk_end in _date_chunks(bgn_de, end_de):
            page_no, total_page = 1, 1
            while page_no <= min(total_page, max_pages):
                try:
                    resp = self._search_page(chunk_bgn, chunk_end, page_no)
                except NoDataReceived:
                    break
                total_page = int(resp.get("total_page", 1) or 1)
                rows.extend(resp.get("list", []) or [])
                page_no += 1
        if not rows:
            return pd.DataFrame(
                columns=["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "rcept_dt"]
            )
        df = pd.DataFrame(rows)
        if corp_cls and "corp_cls" in df.columns:
            df = df[df["corp_cls"].isin(list(corp_cls))]
        keep = ("대량보유", "임원", "주요주주")
        if "report_nm" in df.columns:
            df = df[df["report_nm"].astype(str).str.contains("|".join(keep))]
        df["report_type"] = df["report_nm"].astype(str).apply(
            lambda x: "대량보유" if "대량보유" in x else "임원·주요주주"
        )
        df = df.drop_duplicates("rcept_no") if "rcept_no" in df.columns else df
        return df.reset_index(drop=True)

    @retry_on_dart_error
    def _search_page_for_corp(
        self, corp_code: str, bgn_de: str, end_de: str, page_no: int, page_count: int = 100
    ) -> Dict:
        return search_filings(
            corp_code=corp_code,
            bgn_de=bgn_de,
            end_de=end_de,
            pblntf_ty=config.PBLNTF_TY_OWNERSHIP,
            page_no=page_no,
            page_count=page_count,
            sort="date",
            sort_mth="desc",
        )

    def search_filings_for_corp(
        self, corp_code: str, bgn_de: str, end_de: str, max_pages: int = 20
    ) -> pd.DataFrame:
        """특정 기업 하나의 지분공시 목록 (종목 지정 분석용).

        DART 검색 API 에 corp_code 를 직접 넘겨 조회하므로, 전체 시장을 훑는
        search_ownership_filings 보다 훨씬 빠르다. 한 기업의 공시 건수는
        보통 수십 건 이내라 max_pages 는 넉넉히 잡아도 무방하다.
        """
        rows: List[Dict] = []
        page_no, total_page = 1, 1
        while page_no <= min(total_page, max_pages):
            try:
                resp = self._search_page_for_corp(corp_code, bgn_de, end_de, page_no)
            except NoDataReceived:
                break
            total_page = int(resp.get("total_page", 1) or 1)
            rows.extend(resp.get("list", []) or [])
            page_no += 1
        if not rows:
            return pd.DataFrame(
                columns=["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "rcept_dt"]
            )
        df = pd.DataFrame(rows)
        keep = ("대량보유", "임원", "주요주주")
        if "report_nm" in df.columns:
            df = df[df["report_nm"].astype(str).str.contains("|".join(keep))]
        df["report_type"] = df["report_nm"].astype(str).apply(
            lambda x: "대량보유" if "대량보유" in x else "임원·주요주주"
        )
        return df.sort_values("rcept_dt", ascending=False).reset_index(drop=True)

    # ── 범용 공시 검색 (보고서명 키워드 + 공시유형 지정) ─────────────────
    # 유상증자·CB/BW발행·자기주식취득 등 다른 목적의 스캐너를 추가할 때,
    # 지분공시 전용인 search_ownership_filings / search_filings_for_corp 를
    # 복사해 고치는 대신 report_keywords / pblntf_ty 를 인자로 받는 범용
    # 버전을 사용한다.
    @retry_on_dart_error
    def _search_page_generic(
        self,
        bgn_de: str,
        end_de: str,
        page_no: int,
        page_count: int = 100,
        corp_code: Optional[str] = None,
        pblntf_ty: Optional[str] = None,
    ) -> Dict:
        kwargs: Dict[str, Any] = dict(
            bgn_de=bgn_de,
            end_de=end_de,
            page_no=page_no,
            page_count=page_count,
            sort="date",
            sort_mth="desc",
        )
        if corp_code:
            kwargs["corp_code"] = corp_code
        if pblntf_ty:
            kwargs["pblntf_ty"] = pblntf_ty
        return search_filings(**kwargs)

    def search_filings_by_report(
        self,
        bgn_de: str,
        end_de: str,
        report_keywords: Sequence[str] = (),
        pblntf_ty: Optional[str] = None,
        corp_cls: Sequence[str] = ("Y", "K"),
        max_pages: int = 100,
    ) -> pd.DataFrame:
        """기간 내, 보고서명에 지정 키워드가 하나라도 포함된 전체 공시 목록.

        report_keywords: 예) ["유상증자결정", "전환사채권발행결정"]. 비어 있으면
                          필터 없이 pblntf_ty 로 걸러진 전체를 반환한다.
        pblntf_ty: DART 공시유형 코드(B=주요사항보고, D=지분공시 등). None 이면
                   유형 제한 없이 검색한다(호출량이 커질 수 있어 report_keywords
                   와 함께 쓰는 것을 권장).

        DART 공시검색 API 는 corp_code 없이 조회할 경우 한 번에 조회 가능한
        기간이 3개월로 제한되므로, 3개월보다 긴 기간은 여러 구간으로 나눠
        각각 조회한 뒤 합친다(_date_chunks 참고).
        """
        rows: List[Dict] = []
        for chunk_bgn, chunk_end in _date_chunks(bgn_de, end_de):
            page_no, total_page = 1, 1
            while page_no <= min(total_page, max_pages):
                try:
                    resp = self._search_page_generic(chunk_bgn, chunk_end, page_no, pblntf_ty=pblntf_ty)
                except NoDataReceived:
                    break
                total_page = int(resp.get("total_page", 1) or 1)
                rows.extend(resp.get("list", []) or [])
                page_no += 1
        cols = ["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "rcept_dt"]
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows)
        if corp_cls and "corp_cls" in df.columns:
            df = df[df["corp_cls"].isin(list(corp_cls))]
        if report_keywords and "report_nm" in df.columns:
            pattern = "|".join(re.escape(k) for k in report_keywords)
            df = df[df["report_nm"].astype(str).str.contains(pattern)]
        df = df.drop_duplicates("rcept_no") if "rcept_no" in df.columns else df
        return df.sort_values("rcept_dt", ascending=False).reset_index(drop=True)

    def search_filings_for_corp_by_report(
        self,
        corp_code: str,
        bgn_de: str,
        end_de: str,
        report_keywords: Sequence[str] = (),
        pblntf_ty: Optional[str] = None,
        max_pages: int = 20,
    ) -> pd.DataFrame:
        """특정 기업 하나에 대해, 보고서명에 지정 키워드가 포함된 공시 목록."""
        rows: List[Dict] = []
        page_no, total_page = 1, 1
        while page_no <= min(total_page, max_pages):
            try:
                resp = self._search_page_generic(
                    bgn_de, end_de, page_no, corp_code=corp_code, pblntf_ty=pblntf_ty
                )
            except NoDataReceived:
                break
            total_page = int(resp.get("total_page", 1) or 1)
            rows.extend(resp.get("list", []) or [])
            page_no += 1
        cols = ["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "rcept_dt"]
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows)
        if report_keywords and "report_nm" in df.columns:
            pattern = "|".join(re.escape(k) for k in report_keywords)
            df = df[df["report_nm"].astype(str).str.contains(pattern)]
        return df.sort_values("rcept_dt", ascending=False).reset_index(drop=True)

    # ── 종목별 지분 변동 요약 ────────────────────────────────────────────
    @retry_on_dart_error
    def _majorstock(self, corp_code: str) -> Dict:
        return majorstock(corp_code)

    @retry_on_dart_error
    def _elestock(self, corp_code: str) -> Dict:
        return elestock(corp_code)

    def major_stock_reports(self, corp_code: str, bgn_de: str = "", end_de: str = "") -> pd.DataFrame:
        """주식등의 대량보유상황보고 (5% 룰). 기간 필터는 rcept_dt 기준."""
        try:
            resp = self._majorstock(corp_code)
        except NoDataReceived:
            return pd.DataFrame()
        df = pd.DataFrame(resp.get("list", []) or [])
        return self._filter_period(df, bgn_de, end_de)

    def executive_reports(self, corp_code: str, bgn_de: str = "", end_de: str = "") -> pd.DataFrame:
        """임원·주요주주 특정증권등 소유상황보고."""
        try:
            resp = self._elestock(corp_code)
        except NoDataReceived:
            return pd.DataFrame()
        df = pd.DataFrame(resp.get("list", []) or [])
        return self._filter_period(df, bgn_de, end_de)

    @staticmethod
    def _filter_period(df: pd.DataFrame, bgn_de: str, end_de: str) -> pd.DataFrame:
        if df.empty or "rcept_dt" not in df.columns:
            return df
        dt = df["rcept_dt"].astype(str).str.replace(r"\D", "", regex=True)
        mask = pd.Series(True, index=df.index)
        if bgn_de:
            mask &= dt >= str(bgn_de)
        if end_de:
            mask &= dt <= str(end_de)
        return df[mask].reset_index(drop=True)

    # ── 공시 원문 ────────────────────────────────────────────────────────
    @retry_on_dart_error
    def _download(self, rcept_no: str) -> str:
        return download_document(str(config.TMP_DIR), rcept_no)

    def document_text(self, rcept_no: str) -> str:
        """공시 원문 XML 을 내려받아 문자열로 반환. 실패 시 빈 문자열."""
        try:
            path = self._download(rcept_no)
        except (NoDataReceived, APIKeyError):
            return ""
        except Exception as exc:
            logger.warning("원문 다운로드 실패 rcept_no=%s: %s", rcept_no, exc)
            return ""
        if not path or not os.path.exists(path):
            return ""
        try:
            if zipfile.is_zipfile(path):
                chunks: List[str] = []
                with zipfile.ZipFile(path) as zf:
                    for name in zf.namelist():
                        if name.lower().endswith((".xml", ".html", ".htm")):
                            chunks.append(self._decode(zf.read(name)))
                text = "\n".join(chunks)
            else:
                with open(path, "rb") as fp:
                    text = self._decode(fp.read())
        except Exception as exc:
            logger.warning("원문 해제 실패 rcept_no=%s: %s", rcept_no, exc)
            return ""
        finally:
            try:
                os.remove(path)              # 캐시를 남기지 않는다
            except OSError:
                pass
        return text

    @staticmethod
    def _decode(raw: bytes) -> str:
        for enc in ("utf-8", "cp949", "euc-kr"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")

    # ── 원문 내 세부변동내역 파싱 ────────────────────────────────────────
    CHANGE_KEYWORDS: Tuple[Tuple[str, ...], ...] = (
        ("변동일", "단가"),
        ("변동", "취득", "처분", "방법"),
        ("보고사유", "증감"),
        ("변동내역", "종류"),
    )

    def parse_change_details(self, markup: str) -> pd.DataFrame:
        """세부 변동내역(취득 단가·수량·방법) 표 파싱.

        반환 컬럼: 보고자, 변동일, 취득처분방법, 주식종류, 변동전, 증감, 변동후, 단가
        """
        rows: List[Dict[str, Any]] = []
        for title, df in extract_tables(markup):
            if not _match_table(title, df, self.CHANGE_KEYWORDS):
                continue
            col_name = _find_column(df, ("성명",), ("명칭",), ("보고자",))
            col_date = _find_column(df, ("변동일",), ("거래일",), ("발생일",), ("취득처분일",))
            col_method = _find_column(df, ("취득", "처분", "방법"), ("변동", "방법"), ("보고사유",), ("방법",))
            col_kind = _find_column(df, ("주식등의종류",), ("증권등의종류",), ("종류",))
            col_price = _find_column(df, ("단가",), ("취득처분단가",), ("가격",))
            col_before = _find_column(df, ("변동전",), ("변동전주식수",))
            col_delta = _find_column(df, ("증감",), ("변동수량",))
            col_after = _find_column(df, ("변동후",), ("변동후주식수",))
            if col_delta is None and col_price is None:
                continue
            for _, row in df.iterrows():
                delta = to_number(row.get(col_delta)) if col_delta else None
                price = to_number(row.get(col_price)) if col_price else None
                if delta is None and price is None:
                    continue
                raw_delta = str(row.get(col_delta, "")) if col_delta else ""
                if delta is not None and raw_delta.strip().startswith("-"):
                    delta = -abs(delta)
                rows.append(
                    {
                        "보고자": str(row.get(col_name, "")).strip() if col_name else "",
                        "변동일": self._clean_date(row.get(col_date)) if col_date else "",
                        "취득처분방법": str(row.get(col_method, "")).strip() if col_method else "",
                        "주식종류": str(row.get(col_kind, "")).strip() if col_kind else "",
                        "변동전": to_number(row.get(col_before)) if col_before else None,
                        "증감": delta,
                        "변동후": to_number(row.get(col_after)) if col_after else None,
                        "단가": price,
                    }
                )
        result = pd.DataFrame(rows)
        if result.empty:
            return pd.DataFrame(
                columns=["보고자", "변동일", "취득처분방법", "주식종류", "변동전", "증감", "변동후", "단가"]
            )
        return result.drop_duplicates().reset_index(drop=True)

    # ── 원문 내 담보(주식담보대출) 계약 파싱 ─────────────────────────────
    PLEDGE_KEYWORDS: Tuple[Tuple[str, ...], ...] = (
        ("계약상대방",),
        ("계약의종류",),
        ("담보권자",),
        ("담보", "계약"),
    )
    PLEDGE_TYPE_RE = re.compile(r"담보|근질권|질권|양도담보|대출|차입")

    def parse_pledge_contracts(self, markup: str, only_pledge: bool = True) -> pd.DataFrame:
        """보유주식등에 관한 계약(담보·대차·신탁) 표 파싱.

        반환 컬럼: 담보제공자, 계약상대방, 계약종류, 계약체결일, 계약기간, 주식종류,
                  계약주식수, 비율, 비고
        """
        rows: List[Dict[str, Any]] = []
        for title, df in extract_tables(markup):
            if not _match_table(title, df, self.PLEDGE_KEYWORDS):
                continue
            col_name = _find_column(df, ("성명",), ("명칭",), ("담보제공자",), ("보고자",))
            col_party = _find_column(df, ("계약상대방",), ("담보권자",), ("상대방",))
            col_type = _find_column(df, ("계약의종류",), ("계약종류",), ("종류",))
            col_date = _find_column(df, ("계약체결",), ("체결일",), ("설정일",))
            col_period = _find_column(df, ("계약기간",), ("기간",))
            col_kind = _find_column(df, ("주식등의종류",), ("증권등의종류",))
            col_qty = _find_column(df, ("주식등의수",), ("계약주식수",), ("수량",), ("주식수",))
            col_rate = _find_column(df, ("비율",), ("지분율",))
            col_note = _find_column(df, ("비고",))
            if col_party is None and col_type is None:
                continue
            for _, row in df.iterrows():
                ctype = str(row.get(col_type, "")).strip() if col_type else ""
                party = str(row.get(col_party, "")).strip() if col_party else ""
                qty = to_number(row.get(col_qty)) if col_qty else None
                if not (ctype or party) or (qty is None and not ctype):
                    continue
                if only_pledge and ctype and not self.PLEDGE_TYPE_RE.search(ctype):
                    continue
                rows.append(
                    {
                        "담보제공자": str(row.get(col_name, "")).strip() if col_name else "",
                        "계약상대방": party,
                        "계약종류": ctype,
                        "계약체결일": self._clean_date(row.get(col_date)) if col_date else "",
                        "계약기간": str(row.get(col_period, "")).strip() if col_period else "",
                        "주식종류": str(row.get(col_kind, "")).strip() if col_kind else "",
                        "계약주식수": qty,
                        "비율(%)": to_number(row.get(col_rate)) if col_rate else None,
                        "비고": str(row.get(col_note, "")).strip() if col_note else "",
                    }
                )
        result = pd.DataFrame(rows)
        if result.empty:
            return pd.DataFrame(
                columns=["담보제공자", "계약상대방", "계약종류", "계약체결일", "계약기간",
                         "주식종류", "계약주식수", "비율(%)", "비고"]
            )
        return result.drop_duplicates().reset_index(drop=True)

    @staticmethod
    def _clean_date(value: Any) -> str:
        """'2026년 03월 05일', '2026.03.05' → '2026-03-05'."""
        text = str(value or "")
        digits = re.findall(r"\d+", text)
        if len(digits) >= 3 and len(digits[0]) == 4:
            return f"{digits[0]}-{int(digits[1]):02d}-{int(digits[2]):02d}"
        if len(digits) == 1 and len(digits[0]) == 8:
            d = digits[0]
            return f"{d[:4]}-{d[4:6]}-{d[6:]}"
        return text.strip()

    # ── 재무 정보 ────────────────────────────────────────────────────────
    @retry_on_dart_error
    def _fnltt(self, corp_code: str, year: str, reprt_code: str) -> Dict:
        return fnltt_singl_acnt(corp_code, year, reprt_code)

    def financial_summary(self, corp_code: str, year: str, reprt_code: str = "11011") -> Dict[str, Optional[float]]:
        """단일회사 주요계정 → 매출액/영업이익/당기순이익/자산/부채/자본 (연결 우선)."""
        empty = {k: None for k in ("매출액", "영업이익", "당기순이익", "자산총계", "부채총계", "자본총계", "부채비율(%)")}
        try:
            resp = self._fnltt(corp_code, str(year), reprt_code)
        except NoDataReceived:
            return empty
        except Exception as exc:
            logger.warning("재무 조회 실패 %s/%s: %s", corp_code, year, exc)
            return empty
        df = pd.DataFrame(resp.get("list", []) or [])
        if df.empty:
            return empty
        if "fs_div" in df.columns and (df["fs_div"] == "CFS").any():
            df = df[df["fs_div"] == "CFS"]
        result = dict(empty)
        wanted = {
            "매출액": ("매출액", "수익(매출액)", "영업수익"),
            "영업이익": ("영업이익", "영업이익(손실)"),
            "당기순이익": ("당기순이익", "당기순이익(손실)"),
            "자산총계": ("자산총계",),
            "부채총계": ("부채총계",),
            "자본총계": ("자본총계",),
        }
        for key, names in wanted.items():
            norm_names = [normalize(n) for n in names]
            hit = df[df["account_nm"].astype(str).apply(normalize).isin(norm_names)]
            if len(hit):
                result[key] = to_number(hit.iloc[0].get("thstrm_amount"))
        if result["자본총계"]:
            result["부채비율(%)"] = round((result["부채총계"] or 0) / result["자본총계"] * 100, 2)
        return result
