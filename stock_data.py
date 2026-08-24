# -*- coding: utf-8 -*-
"""주가 · 시가총액 · 펀더멘털 수집 모듈 (yfinance 기반).

pykrx 는 KRX 서버 정책 변경/로그인 요구/차단 등으로 환경에 따라 동작하지 않는
경우가 많아 이 모듈은 **yfinance 만으로** 동작하도록 작성했다.

다만 yfinance 는 "KOSPI/KOSDAQ 전 종목 시가총액 목록"과 같은 시장 스크리닝
기능을 제공하지 않는다. 그래서 종목 마스터(종목코드/종목명/시장구분)는
dart-fss 가 내부적으로 쓰는 KIND(한국거래소 상장공시시스템) 상장회사 목록
다운로드를 그대로 재사용하고(로그인·API 키 불필요), 시가총액·주가·재무는
종목별로 yfinance 를 병렬 호출해 채운다.

종목 수가 2,000개 이상이라 시가총액 스냅샷 1회 생성에 다소 시간이 걸릴 수
있다(수십 초~수 분, 네트워크 상태에 따라 다름). app.py 에서는 이 결과를
짧게 캐시해 반복 호출을 줄인다.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

import config

logger = logging.getLogger(__name__)

try:
    import yfinance as yf
except Exception as exc:                     # pragma: no cover
    yf = None
    logger.error("yfinance 로드 실패: %s", exc)

MARKET_SUFFIX = {"KOSPI": ".KS", "KOSDAQ": ".KQ", "KONEX": ".KQ"}
CORP_CLS_OF_MARKET = {"KOSPI": "Y", "KOSDAQ": "K", "KONEX": "N"}

MAX_RETRY = 3
RETRY_WAIT = 1.0
RATE_LIMIT_WAIT = 4.0                        # Yahoo Finance 요청 제한(429) 감지 시 대기(초)
_RATE_LIMIT_HINTS = ("429", "too many requests", "rate limit", "expecting value")

# 시가총액 스냅샷은 종목마다 yfinance 를 호출한다. 종목 하나씩 검색할 때는
# 잘 되다가 2,000개 넘게 한꺼번에 병렬 호출하면 Yahoo Finance 가 요청을
# 제한(429)하면서 대부분/전부 실패하는 경우가 흔하다. 그러면 시가총액 유니버스가
# (에러 없이) 텅 비거나 일부만 남아, 실제로 공시를 낸 기업과 겹치지 않아
# "검색 결과 없음"으로 조용히 실패한다. 이를 막기 위해
#   1) 초당 요청 수를 전역으로 제한하고
#   2) 429 로 보이는 오류는 더 길게 대기 후 재시도한다.
#
# 주의: 예전에는 여기서 requests.Session() 을 직접 만들어 모든 호출에 공유
# 시켰는데, 이건 오히려 상황을 100% 실패로 악화시켰다. yfinance(1.x)는
# 기본적으로 curl_cffi 로 크롬 브라우저의 TLS/HTTP2 지문을 흉내 내는
# 세션을 자체 생성해서 Yahoo Finance 의 봇 차단을 피하는데, 일반
# requests.Session 을 넘기면 이 위장이 꺼져 버려 모든 요청이 429 로
# 막힌다. 그래서 session 인자는 아예 넘기지 않고 yfinance 가 호출마다
# 자체적으로 위장 세션을 만들도록 둔다.
DEFAULT_WORKERS = 8
_RATE_LIMIT_PER_SEC = 6.0                    # 종목별 조회 속도. 너무 올리면 429 가 다시 늘 수 있다.
DEFAULT_SNAPSHOT_MAX_RETRY = 2                # 전체 시장 스냅샷은 재시도를 줄여 속도를 우선한다
                                               # (실패한 소수 종목은 이번 스냅샷에서만 빠짐 — 다음
                                               # 스냅샷이나 종목 지정 분석에서는 다시 정상 조회될 수 있다)


class _RateLimiter:
    """모든 스레드가 공유하는 초당 요청 수 제한기 (토큰 버킷 근사)."""

    def __init__(self, rate_per_sec: float):
        self._interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def wait(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_slot)
            self._next_slot = start + self._interval
        delay = start - now
        if delay > 0:
            time.sleep(delay)


_RATE_LIMITER = _RateLimiter(_RATE_LIMIT_PER_SEC)
_WARM_LOCK = threading.Lock()
_WARMED_UP = False

# 종목 마스터(코드/이름/시장)는 자주 바뀌지 않으므로 프로세스 내에서 짧게 캐시한다.
_MASTER_CACHE: Dict[str, Tuple[float, pd.DataFrame]] = {}
_MASTER_TTL = 6 * 60 * 60  # 6시간


def _ymd(value) -> str:
    if value is None:
        return datetime.now().strftime("%Y%m%d")
    if isinstance(value, str):
        return value.replace("-", "").replace(".", "")[:8]
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y%m%d")
    return str(value)


def _yf_symbol(code: str, market: Optional[str] = None) -> str:
    code = str(code).zfill(6)
    suffix = MARKET_SUFFIX.get((market or "").upper(), ".KS")
    return f"{code}{suffix}"


def _retry(func, *args, max_retry: int = MAX_RETRY, **kwargs):
    last = None
    for i in range(max(1, max_retry)):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            last = exc
            if i == max_retry - 1:
                break                     # 마지막 시도 실패 → 더 기다리지 않고 바로 포기(시간 절약)
            if any(hint in str(exc).lower() for hint in _RATE_LIMIT_HINTS):
                wait = RATE_LIMIT_WAIT * (i + 1)
                logger.debug("Yahoo Finance 요청 제한(429로 추정), %.1f초 대기 후 재시도: %s", wait, exc)
            else:
                wait = RETRY_WAIT * (i + 1)
            time.sleep(wait)
    logger.debug("재시도 실패(%s): %s", getattr(func, "__name__", func), last)
    return None


def _ensure_warmed_up() -> None:
    """스레드풀을 켜기 전에 종목 하나로 미리 요청을 보내 쿠키/크럼을 협상해둔다.

    여러 스레드가 동시에 첫 요청을 보내면 Yahoo Finance 인증 협상이 겹쳐
    실패율이 크게 올라가는 경우가 있어, 병렬 조회 시작 전 단일 요청으로
    미리 세션을 데워둔다. 실패해도 무시하고 넘어간다(치명적이지 않음).
    """
    global _WARMED_UP
    if _WARMED_UP or yf is None:
        return
    with _WARM_LOCK:
        if _WARMED_UP:
            return
        try:
            yf.Ticker("005930.KS").fast_info.get("market_cap")
        except Exception as exc:
            logger.debug("yfinance 예열 요청 실패(무시하고 진행): %s", exc)
        _WARMED_UP = True


def latest_trading_day(ref: Optional[str] = None, max_back: int = 10) -> str:
    """기준일로부터 거꾸로 훑어 최근 평일(YYYYMMDD)을 반환.

    pykrx 없이는 KRX 휴장일 캘린더를 알 수 없으므로 토·일요일만 건너뛰는
    근사치다. 공휴일이면 하루 이상 어긋날 수 있다.
    """
    base = datetime.strptime(_ymd(ref), "%Y%m%d") if ref else datetime.now()
    for i in range(max_back):
        day = base - timedelta(days=i)
        if day.weekday() < 5:                # 0=월 … 4=금
            return day.strftime("%Y%m%d")
    return _ymd(base)


# ──────────────────────────────────────────────────────────────────────────
# 종목 마스터 (종목코드 / 종목명 / 시장) — KIND 상장회사 목록, 로그인 불필요
# ──────────────────────────────────────────────────────────────────────────
def _fetch_market_list(corp_cls: str) -> pd.DataFrame:
    """dart-fss 의 KIND 상장회사 목록 다운로드를 재사용. DART API 키 불필요."""
    try:
        from dart_fss.api.market import get_stock_market_list
    except Exception as exc:
        logger.error("dart-fss market API 로드 실패: %s", exc)
        return pd.DataFrame(columns=["종목코드", "종목명", "시장"])

    raw = _retry(get_stock_market_list, corp_cls, True) or {}
    market_name = {"Y": "KOSPI", "K": "KOSDAQ", "N": "KONEX"}[corp_cls]
    rows = [
        {"종목코드": str(code).zfill(6), "종목명": info.get("corp_name", ""), "시장": market_name}
        for code, info in raw.items()
    ]
    return pd.DataFrame(rows, columns=["종목코드", "종목명", "시장"])


def ticker_master(markets: Iterable[str] = ("KOSPI", "KOSDAQ"), force_refresh: bool = False) -> pd.DataFrame:
    """전 종목 코드/이름/시장 목록. 6시간 캐시."""
    key = ",".join(sorted(markets))
    now = time.time()
    if not force_refresh and key in _MASTER_CACHE:
        ts, cached = _MASTER_CACHE[key]
        if now - ts < _MASTER_TTL:
            return cached.copy()

    frames = []
    for market in markets:
        corp_cls = CORP_CLS_OF_MARKET.get(market.upper())
        if not corp_cls:
            continue
        df = _fetch_market_list(corp_cls)
        if not df.empty:
            frames.append(df)
    result = (
        pd.concat(frames, ignore_index=True).drop_duplicates("종목코드").reset_index(drop=True)
        if frames
        else pd.DataFrame(columns=["종목코드", "종목명", "시장"])
    )
    _MASTER_CACHE[key] = (now, result)
    return result.copy()


# ──────────────────────────────────────────────────────────────────────────
# 시가총액 스냅샷 (yfinance 종목별 조회를 병렬 실행)
# ──────────────────────────────────────────────────────────────────────────
def _snapshot_one(code: str, name: str, market: str, max_retry: int = MAX_RETRY) -> Optional[Dict]:
    if yf is None:
        return None
    symbol = _yf_symbol(code, market)

    def _call():
        _RATE_LIMITER.wait()
        info = yf.Ticker(symbol).fast_info
        price = info.get("last_price")
        mcap = info.get("market_cap")
        shares = info.get("shares")
        volume = info.get("last_volume")
        if price is None and mcap is None:
            raise ValueError("empty fast_info")
        if mcap is None and price is not None and shares is not None:
            mcap = float(price) * float(shares)
        return price, mcap, shares, volume

    got = _retry(_call, max_retry=max_retry)
    if got is None:
        return None
    price, mcap, shares, volume = got
    if mcap is None:
        return None
    return {
        "종목코드": code,
        "종목명": name,
        "시장": market,
        "종가": float(price) if price is not None else None,
        "시가총액": float(mcap),
        "거래량": float(volume) if volume is not None else None,
        "상장주식수": float(shares) if shares is not None else None,
    }


def market_snapshot(
    target_date: Optional[str] = None,
    markets: Iterable[str] = ("KOSPI", "KOSDAQ"),
    max_workers: int = DEFAULT_WORKERS,
    progress: Optional[Callable[[int, int], None]] = None,
    master: Optional[pd.DataFrame] = None,
    stats: Optional[Dict] = None,
    max_retry: int = DEFAULT_SNAPSHOT_MAX_RETRY,
) -> pd.DataFrame:
    """전 종목 시가총액 스냅샷 (실시간, yfinance 종목별 조회).

    target_date 는 과거 시점 시총 재현이 불가능한 yfinance 특성상 무시되며
    항상 조회 시점의 최신 시세 기준이다(파라미터는 다른 데이터소스와의
    인터페이스 호환을 위해 유지).

    stats: {} 인 dict 를 넘기면 {"total": 전체 종목 수, "success": 조회 성공 수,
    "fail": 실패 수, "elapsed_sec": 소요 시간(초)} 를 채워 넣는다. 종목이 많을 때
    Yahoo Finance 요청 제한(429)으로 조회가 대량 실패해도 예외 없이 "일부만
    채워진 스냅샷"이 반환될 수 있어, 호출부가 성공률/소요시간을 확인해
    사용자에게 알릴 수 있도록 제공한다.

    max_retry: 종목 하나당 재시도 횟수. 전체 시장 스캔은 종목 수가 많아
    (KOSPI+KOSDAQ 약 2,500개) 재시도가 늘어날수록 전체 소요시간에 그대로
    더해지므로 기본값을 낮게(DEFAULT_SNAPSHOT_MAX_RETRY) 잡아 속도를 우선한다.
    실패한 소수 종목은 이번 스냅샷에서만 빠지며(다음 스냅샷·종목 지정 분석 시
    다시 정상 조회될 수 있음), 정확도가 더 중요한 소수 종목 조회는
    snapshot_for_tickers() 가 별도로 module 기본 재시도 횟수(MAX_RETRY)를 쓴다.

    진행 상황(성공/실패 건수·경과시간)은 10% 단위로 INFO 로그에 남는다.
    실행 환경(로컬 터미널, Streamlit Cloud 로그 뷰어)에서 확인할 수 있다.

    컬럼: 종목코드, 종목명, 시장, 종가, 시가총액, 거래량, 상장주식수, 기준일
    """
    if yf is None:
        raise RuntimeError("yfinance 가 설치되지 않았습니다. pip install yfinance")

    base = master if master is not None else ticker_master(markets)
    if base.empty:
        if stats is not None:
            stats.update(total=0, success=0, fail=0, elapsed_sec=0.0)
        return pd.DataFrame(
            columns=["종목코드", "종목명", "시장", "종가", "시가총액", "거래량", "상장주식수", "기준일"]
        )

    _ensure_warmed_up()      # 스레드들이 동시에 첫 요청을 보내 인증 협상이 겹치는 것을 방지

    start_ts = time.monotonic()
    rows: List[Dict] = []
    fail = 0
    total = len(base)
    done = 0
    log_every = max(1, total // 10)          # 대략 10% 단위로 진행 로그
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(_snapshot_one, r["종목코드"], r["종목명"], r["시장"], max_retry=max_retry): r["종목코드"]
            for _, r in base.iterrows()
        }
        for fut in as_completed(futures):
            done += 1
            if progress and done % 20 == 0:
                progress(done, total)
            try:
                res = fut.result()
            except Exception as exc:
                logger.debug("스냅샷 실패 %s: %s", futures[fut], exc)
                res = None
            if res:
                rows.append(res)
            else:
                fail += 1
            if done % log_every == 0 or done == total:
                elapsed = time.monotonic() - start_ts
                logger.info(
                    "시가총액 스냅샷 진행: %d/%d (성공 %d, 실패 %d) · 경과 %.1f초 · 평균 %.3f초/종목",
                    done, total, len(rows), fail, elapsed, elapsed / done if done else 0.0,
                )
    if progress:
        progress(total, total)

    elapsed_total = time.monotonic() - start_ts
    if stats is not None:
        stats.update(total=total, success=len(rows), fail=fail, elapsed_sec=round(elapsed_total, 1))
    logger.info(
        "시가총액 스냅샷 완료: %d/%d 성공(%.0f%%) · 총 %.1f초 소요 (max_retry=%d, %.1f req/sec 제한)",
        len(rows), total, (len(rows) / total * 100 if total else 0.0), elapsed_total,
        max_retry, _RATE_LIMIT_PER_SEC,
    )
    if len(rows) < total * 0.5:
        logger.warning(
            "시가총액 스냅샷 성공률이 낮습니다 (%d/%d). Yahoo Finance 요청 제한(429) 가능성이 있습니다.",
            len(rows), total,
        )

    if not rows:
        return pd.DataFrame(
            columns=["종목코드", "종목명", "시장", "종가", "시가총액", "거래량", "상장주식수", "기준일"]
        )
    snapshot = pd.DataFrame(rows)
    snapshot["기준일"] = datetime.now().strftime("%Y%m%d")
    return snapshot.sort_values("시가총액").reset_index(drop=True)


def small_cap_universe(
    cap_limit: int = config.MARKET_CAP_LIMIT,
    markets: Iterable[str] = ("KOSPI", "KOSDAQ"),
    target_date: Optional[str] = None,
    snapshot: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """시가총액이 cap_limit 미만인 종목만 남긴 유니버스."""
    snap = snapshot if snapshot is not None else market_snapshot(target_date, markets)
    if snap.empty:
        return snap
    out = snap[(snap["시가총액"] < cap_limit) & (snap["시장"].isin(list(markets)))]
    return out.reset_index(drop=True)


# ──────────────────────────────────────────────────────────────────────────
# 개별 종목 주가 / 펀더멘털
# ──────────────────────────────────────────────────────────────────────────
def _history(symbol: str, start, end) -> pd.DataFrame:
    if yf is None:
        return pd.DataFrame()
    try:
        _RATE_LIMITER.wait()
        raw = yf.Ticker(symbol).history(
            start=pd.to_datetime(_ymd(start)),
            end=pd.to_datetime(_ymd(end)) + timedelta(days=1),
            auto_adjust=False,
        )
    except Exception as exc:
        logger.debug("history 실패 %s: %s", symbol, exc)
        return pd.DataFrame()
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    out = raw.rename(
        columns={"Open": "시가", "High": "고가", "Low": "저가", "Close": "종가", "Volume": "거래량"}
    )
    keep = [c for c in ["시가", "고가", "저가", "종가", "거래량"] if c in out.columns]
    out = out[keep]
    out.index = pd.to_datetime(out.index).tz_localize(None)
    return out


def get_ohlcv(ticker: str, start, end, market: Optional[str] = None) -> pd.DataFrame:
    """일봉 OHLCV. 컬럼: 시가, 고가, 저가, 종가, 거래량 (index=날짜).

    market 을 모르면 KOSPI(.KS)로 먼저 시도하고, 빈 결과면 KOSDAQ(.KQ)으로
    재시도한다. 호출부가 시장 구분을 알고 있다면 넘겨주는 편이 두 배 빠르다.
    """
    ticker = str(ticker).zfill(6)
    tries = [market] if market else ["KOSPI", "KOSDAQ"]
    for m in tries:
        df = _history(_yf_symbol(ticker, m), start, end)
        if not df.empty:
            return df
    return pd.DataFrame(columns=["시가", "고가", "저가", "종가", "거래량"])


def get_fundamental(ticker: str, market: Optional[str] = None) -> Dict[str, Optional[float]]:
    """PER/PBR/EPS/BPS/배당수익률. yfinance `.info` 기반이라 한 건당 호출이
    다소 무거우므로(약 0.5~1.5초) 개별 종목 조회 용도로만 사용을 권장한다.
    """
    empty = {k: None for k in ("BPS", "PER", "PBR", "EPS", "DIV", "DPS")}
    if yf is None:
        return empty
    ticker = str(ticker).zfill(6)
    tries = [market] if market else ["KOSPI", "KOSDAQ"]
    for m in tries:
        symbol = _yf_symbol(ticker, m)

        def _call():
            _RATE_LIMITER.wait()
            return yf.Ticker(symbol).get_info()

        info = _retry(_call)
        if not info or info.get("regularMarketPrice") is None and info.get("currentPrice") is None:
            continue
        per = info.get("trailingPE")
        pbr = info.get("priceToBook")
        eps = info.get("trailingEps")
        bps = info.get("bookValue")
        div_yield = info.get("dividendYield")
        dps = info.get("lastDividendValue") or info.get("trailingAnnualDividendRate")
        return {
            "BPS": float(bps) if bps is not None else None,
            "PER": float(per) if per is not None else None,
            "PBR": float(pbr) if pbr is not None else None,
            "EPS": float(eps) if eps is not None else None,
            "DIV": round(float(div_yield) * 100, 2) if div_yield is not None else None,
            "DPS": float(dps) if dps is not None else None,
        }
    return empty


def price_on(ticker: str, target_date, market: Optional[str] = None, window: int = 7) -> Optional[float]:
    """특정일(휴장이면 직후 영업일) 종가."""
    start = pd.to_datetime(_ymd(target_date))
    df = get_ohlcv(ticker, start, start + timedelta(days=window), market=market)
    if df.empty:
        return None
    return float(df.iloc[0]["종가"])


def latest_price(ticker: str, market: Optional[str] = None, target_date: Optional[str] = None) -> Optional[float]:
    end = pd.to_datetime(_ymd(target_date)) if target_date else datetime.now()
    df = get_ohlcv(ticker, end - timedelta(days=15), end, market=market)
    if df.empty:
        return None
    return float(df.iloc[-1]["종가"])


# ──────────────────────────────────────────────────────────────────────────
# 종목 검색 / 지정 종목 스냅샷 (종목 지정 분석용)
# ──────────────────────────────────────────────────────────────────────────
def search_companies(
    query: str,
    master: Optional[pd.DataFrame] = None,
    markets: Iterable[str] = ("KOSPI", "KOSDAQ"),
    limit: int = 20,
) -> pd.DataFrame:
    """종목명 또는 종목코드 부분일치 검색 (시가총액 조건과 무관하게 전 종목 대상).

    컬럼: 종목코드, 종목명, 시장
    """
    query = str(query or "").strip()
    if not query:
        return pd.DataFrame(columns=["종목코드", "종목명", "시장"])
    base = master if master is not None else ticker_master(markets)
    if base.empty:
        return base

    name_norm = base["종목명"].astype(str).str.replace(" ", "", regex=False).str.upper()
    q_name = query.replace(" ", "").upper()
    code_norm = base["종목코드"].astype(str)
    q_code = re.sub(r"\D", "", query)

    mask = name_norm.str.contains(re.escape(q_name), regex=True)
    if q_code:
        mask = mask | code_norm.str.contains(q_code, regex=False)
    hits = base[mask].copy()
    # 이름이 검색어로 "시작"하는 종목을 우선 정렬 (예: "삼성" → 삼성전자가 삼성전자우보다 먼저)
    hits["_priority"] = ~name_norm[mask].str.startswith(q_name)
    hits = hits.sort_values(["_priority", "종목명"]).drop(columns="_priority")
    return hits.head(limit).reset_index(drop=True)


def snapshot_for_tickers(
    rows: Iterable[Dict],
    max_workers: int = DEFAULT_WORKERS,
    progress: Optional[Callable[[int, int], None]] = None,
    stats: Optional[Dict] = None,
    max_retry: int = MAX_RETRY,
) -> pd.DataFrame:
    """지정한 소수 종목만 골라 시가총액 스냅샷을 만든다.

    rows: [{"종목코드": ..., "종목명": ..., "시장": ...}, ...]
    전체 시장(market_snapshot, ~2,500종목)을 순회하지 않고 넘겨받은 종목만
    조회하므로 훨씬 빠르고, 종목당 재시도 횟수도 기본값(module MAX_RETRY)을
    그대로 써서 market_snapshot() 보다 안정적이다. '종목 지정 분석'뿐 아니라
    "공시를 낸 기업만" 처럼 이미 좁혀진 후보군의 시가총액을 조회할 때도 쓴다.

    stats: {} 인 dict 를 넘기면 market_snapshot() 과 동일한 형식으로
    {"total", "success", "fail", "elapsed_sec"} 를 채워 넣는다.
    """
    rows = list(rows)
    if not rows:
        if stats is not None:
            stats.update(total=0, success=0, fail=0, elapsed_sec=0.0)
        return pd.DataFrame(
            columns=["종목코드", "종목명", "시장", "종가", "시가총액", "거래량", "상장주식수", "기준일"]
        )
    start_ts = time.monotonic()
    total = len(rows)
    done = 0
    fail = 0
    out: List[Dict] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, max(total, 1))) as pool:
        futures = {
            pool.submit(
                _snapshot_one, str(r["종목코드"]).zfill(6), r.get("종목명", ""), r.get("시장", "KOSPI"),
                max_retry=max_retry,
            ): r
            for r in rows
        }
        for fut in as_completed(futures):
            done += 1
            if progress and (done % 20 == 0 or done == total):
                progress(done, total)
            try:
                res = fut.result()
            except Exception as exc:
                logger.debug("지정 종목 스냅샷 실패 %s: %s", futures[fut], exc)
                res = None
            if res:
                out.append(res)
            else:
                fail += 1
    elapsed = time.monotonic() - start_ts
    if stats is not None:
        stats.update(total=total, success=len(out), fail=fail, elapsed_sec=round(elapsed, 1))
    if total >= 20:                              # 소수 종목일 땐 굳이 찍지 않는다
        logger.info(
            "지정 종목 스냅샷 완료: %d/%d 성공(%.0f%%) · %.1f초 소요",
            len(out), total, (len(out) / total * 100 if total else 0.0), elapsed,
        )
    if not out:
        return pd.DataFrame(
            columns=["종목코드", "종목명", "시장", "종가", "시가총액", "거래량", "상장주식수", "기준일"]
        )
    df = pd.DataFrame(out)
    df["기준일"] = datetime.now().strftime("%Y%m%d")
    return df
