# -*- coding: utf-8 -*-
"""뉴스 수집 모듈 (네이버 검색 API / 네이버 뉴스 HTML / 구글 뉴스 RSS)."""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence
from urllib.parse import quote

import pandas as pd
import requests

import config

logger = logging.getLogger(__name__)

try:
    import feedparser
except Exception:                            # pragma: no cover
    feedparser = None

try:
    from bs4 import BeautifulSoup
except Exception:                            # pragma: no cover
    BeautifulSoup = None

HEADERS = {
    "User-Agent": config.USER_AGENT,
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    "Referer": "https://www.naver.com/",
}

# 종목 관련 이슈 키워드 (제목·요약에서 탐지)
ISSUE_KEYWORDS: Dict[str, Sequence[str]] = {
    "지분매수": ["지분 매수", "지분매수", "장내매수", "지분 확대", "주식 취득", "자사주 매입"],
    "최대주주": ["최대주주", "대주주", "지배주주", "특수관계인"],
    "경영권": ["경영권", "적대적 M&A", "인수", "합병", "지분 경쟁", "주주제안"],
    "담보/대출": ["담보", "질권", "반대매매", "대출", "차입"],
    "실적": ["실적", "영업이익", "매출", "흑자", "적자", "어닝"],
    "자금조달": ["유상증자", "무상증자", "전환사채", "CB", "BW", "신주인수권"],
    "리스크": ["감사의견", "상장폐지", "거래정지", "횡령", "배임", "소송"],
}

POSITIVE_WORDS = [
    "상승", "급등", "강세", "호실적", "흑자", "성장", "수주", "신고가", "개선", "확대",
    "인수", "호재", "최대", "돌파", "기대", "회복", "매수", "상향",
]
NEGATIVE_WORDS = [
    "하락", "급락", "약세", "적자", "손실", "감소", "부진", "우려", "리스크", "악재",
    "감사의견", "상장폐지", "거래정지", "횡령", "배임", "소송", "반대매매", "하향", "매도",
]


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _to_date(value) -> Optional[str]:
    if not value:
        return None
    if isinstance(value, (datetime,)):
        return value.strftime("%Y-%m-%d")
    text = str(value)
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y.%m.%d.", "%Y.%m.%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    m = re.search(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None


# ──────────────────────────────────────────────────────────────────────────
# 소스별 수집기
# ──────────────────────────────────────────────────────────────────────────
def fetch_naver_api(query: str, display: int = 30) -> List[Dict]:
    """네이버 검색 API (CLIENT_ID/SECRET 필요). 없으면 빈 리스트."""
    if not (config.NAVER_CLIENT_ID and config.NAVER_CLIENT_SECRET):
        return []
    url = "https://openapi.naver.com/v1/search/news.json"
    headers = {
        "X-Naver-Client-Id": config.NAVER_CLIENT_ID,
        "X-Naver-Client-Secret": config.NAVER_CLIENT_SECRET,
    }
    try:
        resp = requests.get(
            url,
            headers=headers,
            params={"query": query, "display": min(display, 100), "sort": "date"},
            timeout=config.HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
    except Exception as exc:
        logger.warning("네이버 API 실패(%s): %s", query, exc)
        return []
    return [
        {
            "제목": _clean(item.get("title")),
            "요약": _clean(item.get("description")),
            "발행일": _to_date(item.get("pubDate")),
            "링크": item.get("originallink") or item.get("link"),
            "출처": "네이버(API)",
        }
        for item in items
    ]


def fetch_naver_html(query: str, limit: int = 20) -> List[Dict]:
    """네이버 뉴스 검색 결과 HTML 파싱 (API 키가 없을 때의 대체 수단).

    네이버는 마크업이 자주 바뀌므로 실패해도 조용히 빈 리스트를 반환한다.
    """
    if BeautifulSoup is None:
        return []
    url = f"https://search.naver.com/search.naver?where=news&query={quote(query)}&sort=1"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=config.HTTP_TIMEOUT)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("네이버 HTML 실패(%s): %s", query, exc)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    items: List[Dict] = []
    anchors = soup.select("a.news_tit") or soup.select("a[class*=headline]") or []
    for a in anchors[:limit]:
        title = a.get("title") or a.get_text(strip=True)
        link = a.get("href")
        if not (title and link):
            continue
        block = a.find_parent(class_=re.compile("news_area|sds-comps-vertical-layout")) or a.parent
        summary, published = "", None
        if block is not None:
            desc = block.select_one(".news_dsc, .dsc_txt_wrap, [class*=desc]")
            if desc:
                summary = _clean(desc.get_text(" ", strip=True))
            info = block.select_one(".info, .info_group")
            if info:
                published = _to_date(info.get_text(" ", strip=True))
        items.append(
            {"제목": _clean(title), "요약": summary, "발행일": published, "링크": link, "출처": "네이버"}
        )
    return items


def fetch_google_rss(query: str, limit: int = 20) -> List[Dict]:
    """구글 뉴스 RSS (키 불필요, 가장 안정적)."""
    if feedparser is None:
        return []
    url = (
        "https://news.google.com/rss/search?q="
        + quote(query)
        + "&hl=ko&gl=KR&ceid=KR%3Ako"
    )
    try:
        feed = feedparser.parse(url, request_headers=HEADERS)
    except Exception as exc:
        logger.warning("구글 RSS 실패(%s): %s", query, exc)
        return []
    items: List[Dict] = []
    for entry in getattr(feed, "entries", [])[:limit]:
        published = None
        if getattr(entry, "published_parsed", None):
            published = datetime(*entry.published_parsed[:6]).strftime("%Y-%m-%d")
        else:
            published = _to_date(getattr(entry, "published", None))
        items.append(
            {
                "제목": _clean(getattr(entry, "title", "")),
                "요약": _clean(getattr(entry, "summary", "")),
                "발행일": published,
                "링크": getattr(entry, "link", ""),
                "출처": _clean(getattr(getattr(entry, "source", None), "title", "") or "구글뉴스"),
            }
        )
    return items


# ──────────────────────────────────────────────────────────────────────────
# 태깅 / 통합
# ──────────────────────────────────────────────────────────────────────────
def tag_keywords(text: str) -> List[str]:
    blob = str(text or "")
    return [tag for tag, words in ISSUE_KEYWORDS.items() if any(w in blob for w in words)]


def sentiment_score(text: str) -> int:
    """단순 사전 기반 점수. 양수=긍정, 음수=부정."""
    blob = str(text or "")
    return sum(w in blob for w in POSITIVE_WORDS) - sum(w in blob for w in NEGATIVE_WORDS)


def sentiment_label(score: int) -> str:
    if score > 0:
        return "긍정"
    if score < 0:
        return "부정"
    return "중립"


def fetch_news(
    company: str,
    extra_query: str = "",
    days: int = 90,
    limit: int = 30,
    sources: Sequence[str] = ("google", "naver"),
) -> pd.DataFrame:
    """기업 뉴스 통합 수집.

    반환 컬럼: 제목, 요약, 발행일, 링크, 출처, 키워드, 감성점수, 감성
    """
    query = f"{company} {extra_query}".strip()
    collected: List[Dict] = []
    if "naver" in sources:
        collected += fetch_naver_api(query, display=limit)
        if not collected:
            collected += fetch_naver_html(query, limit=limit)
        time.sleep(0.2)
    if "google" in sources:
        collected += fetch_google_rss(query, limit=limit)

    if not collected:
        return pd.DataFrame(columns=["제목", "요약", "발행일", "링크", "출처", "키워드", "감성점수", "감성"])

    df = pd.DataFrame(collected)
    df["제목"] = df["제목"].fillna("").astype(str)
    df = df[df["제목"] != ""]
    df["_key"] = df["제목"].str.replace(r"[^0-9A-Za-z가-힣]", "", regex=True).str[:40]
    df = df.drop_duplicates("_key").drop(columns="_key")

    if days:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        df = df[df["발행일"].isna() | (df["발행일"].astype(str) >= cutoff)]

    blob = df["제목"].fillna("") + " " + df["요약"].fillna("")
    df["키워드"] = blob.apply(lambda t: ", ".join(tag_keywords(t)))
    df["감성점수"] = blob.apply(sentiment_score)
    df["감성"] = df["감성점수"].apply(sentiment_label)
    df = df.sort_values("발행일", ascending=False, na_position="last")
    return df.head(limit).reset_index(drop=True)


def news_around_event(
    company: str, event_date, before: int = 7, after: int = 14, limit: int = 30
) -> pd.DataFrame:
    """공시일 전후 구간의 뉴스만 남긴다."""
    news = fetch_news(company, extra_query="지분 최대주주", days=before + after + 30, limit=limit * 2)
    if news.empty:
        return news
    event = pd.to_datetime(str(event_date), errors="coerce")
    if pd.isna(event):
        return news.head(limit)
    lo = (event - timedelta(days=before)).strftime("%Y-%m-%d")
    hi = (event + timedelta(days=after)).strftime("%Y-%m-%d")
    window = news[news["발행일"].notna() & (news["발행일"] >= lo) & (news["발행일"] <= hi)]
    return (window if not window.empty else news).head(limit).reset_index(drop=True)
