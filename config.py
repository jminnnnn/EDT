# -*- coding: utf-8 -*-
"""전역 설정 및 환경변수 로딩.

.env 파일(같은 폴더)이 있으면 자동으로 읽어 os.environ 에 넣는다.
python-dotenv 의존성을 피하기 위해 직접 파싱한다.
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TMP_DIR = BASE_DIR / ".tmp_docs"          # 공시 원문 임시 저장 (프로그램 종료 후 지워도 무방)
TMP_DIR.mkdir(exist_ok=True)


def _load_dotenv() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        if val:
            os.environ.setdefault(key.strip(), val)


_load_dotenv()

# ── API 키 ────────────────────────────────────────────────────────────────
DART_API_KEY = os.getenv("DART_API_KEY", "").strip()
NAVER_CLIENT_ID = os.getenv("NAVER_CLIENT_ID", "").strip()
NAVER_CLIENT_SECRET = os.getenv("NAVER_CLIENT_SECRET", "").strip()

# ── 분석 기본값 ───────────────────────────────────────────────────────────
MARKET_CAP_LIMIT = 1_000_000_000_000      # 시가총액 1조 원
DEFAULT_LOOKBACK_DAYS = 90                # 기본 조회 기간(일)
MIN_BUY_AMOUNT = 0                        # 최소 취득 금액 필터 기본값(원)

# ── 네트워크 ─────────────────────────────────────────────────────────────
DART_DELAY = 0.25          # OpenDART 연속 호출 간 지연(초). 분당 1,000회 초과 시 IP 차단
DART_MAX_RETRY = 4         # Rate limit / 일시적 오류 재시도 횟수
DART_BACKOFF = 2.0         # 재시도 대기 기본 초 (지수 백오프)
HTTP_TIMEOUT = 15
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# ── 공시 유형 코드 (DART pblntf_ty) ─────────────────────────────────────
# A=정기공시 B=주요사항보고 C=발행공시 D=지분공시 E=기타공시 F=외부감사
# G=펀드공시 H=자산유동화 I=거래소공시 J=공정위공시
PBLNTF_TY_OWNERSHIP = "D"                 # 지분공시 (대량보유·임원주요주주)
PBLNTF_TY_MAJOR_MATTER = "B"              # 주요사항보고 (유상증자·CB/BW·자사주 결정 등)
REPORT_NM_MAJOR = "주식등의대량보유상황보고서"
REPORT_NM_ELESTOCK = "임원ㆍ주요주주특정증권등소유상황보고서"

# 정기보고서 코드
REPRT_CODE = {"1분기": "11013", "반기": "11012", "3분기": "11014", "사업보고서": "11011"}
