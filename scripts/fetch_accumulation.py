#!/usr/bin/env python3
"""
scripts/fetch_accumulation.py
래빗스탁 스타일 매집 스캐너 & 매집 트리거 4요소 종합 점수 엔진 (0~100점).
- 20거래일 롤링 FINRA 장외 공매도 비중(data/finra_history.json) 유지
- 잡음 제거: ETF/ETN/SPAC/Warrant 제외 + 최소 거래대금($500K 기본) 필터
- 핵심 조건: 당일 거래량 > 직전 10거래일 거래량 합계, 주가 안정권, 은닉 매집 다이버전스
- 결과 저장: data/accumulation_latest.json
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import statistics
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

DATA_DIR = Path("data")
LATEST_FILE = DATA_DIR / "latest.json"
HTB_FILE = DATA_DIR / "htb_latest.json"
FINRA_HIST_FILE = DATA_DIR / "finra_history.json"
ACCUM_OUT_FILE = DATA_DIR / "accumulation_latest.json"

FINRA_BASE = "https://cdn.finra.org/equity/regsho/daily/"
SEC_USER_AGENT = os.environ.get(
    "SEC_USER_AGENT", "MyRabbitStockHub/1.0 (contact: replace-with-your-email@example.com)"
)
MIN_DOLLAR_VOL = float(os.environ.get("ACCUM_MIN_DOLLAR_VOL", "500000"))
MAX_CANDIDATES = int(os.environ.get("ACCUM_MAX_CANDIDATES", "60"))
KST = dt.timezone(dt.timedelta(hours=9))

NOISE_NAME_RE = re.compile(
    r"\b(ETF|ETN|Ultra|ProShares|Direxion|Leverage[d]?|Inverse|SPAC|Acquisition Corp|Warrant|Rights|Units?)\b",
    re.IGNORECASE,
)


def update_finra_history(target_tickers: set[str]) -> Dict[str, List[Dict[str, Any]]]:
    """data/finra
