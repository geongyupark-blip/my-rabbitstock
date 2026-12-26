#!/usr/bin/env python3
"""
scripts/score_playbook.py
20-post 까꿍토끼 (stock_moonrabbit) 분석 결론 기반 스코어링 엔진 (SEC 12개월 실제 공시 검사 강화판).

입력:
  - data/latest.json              (Reg SHO, FINRA, SEC Atom 피드)
  - data/htb_latest.json          (IBKR HTB, 대차이자, 가용잔고, 일별 시세, 환율)
  - data/accumulation_latest.json (10일 거래량 합계 대비 배수, OBV 기울기, 다크풀 프록시)

출력:
  - data/playbook_scores.json
    * track_a: 숏스퀴즈 / 품절주 스퀴즈 (0~100점)
    * track_b: 무희석 품절주 유동성 스퀴즈 (0~100점)
    * warnings: EFFECT / 424B5 / 424B3 / S-3 / S-1 / ATM / 전환사채 / 워런트 / $1 미달 / DEF 14A / 병합(RS) 경고 피드

핵심 안전 원칙:
  1. SEC EDGAR submissions 조회가 실제로 성공한 종목(sec_checked=True)만 희석 공백 점수를 부여합니다.
  2. 조회 실패 또는 미검사 종목(sec_checked=False)은 절대 기본 점수(12/20, 18/30)를 주지 않고 0점 처리합니다.
  3. 검증되지 않은 실제 유통주식수(float_shares)·잠재 오버행(overhang_shares)은 절대 임의 생성하지 않고 null로 기록합니다.
  4. ETF / ETN / SPAC / Warrant 등은 트랙 A/B 랭킹에서 자동 제외합니다.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = Path("data")
LATEST_FILE = DATA_DIR / "latest.json"
HTB_FILE = DATA_DIR / "htb_latest.json"
ACCUM_FILE = DATA_DIR / "accumulation_latest.json"
OUT_FILE = DATA_DIR / "playbook_scores.json"

KST = dt.timezone(dt.timedelta(hours=9))
SEC_UA = (
    os.getenv("SEC_USER_AGENT", "").strip()
    or "my-rabbitstock-playbook/1.0 (geongyupark-blip@users.noreply.github.com)"
)
ENABLE_SEC_DEEP_CHECK = os.getenv("ENABLE_SEC_DEEP_CHECK", "true").lower() == "true"
SEC_MAX_CANDIDATES = int(os.getenv("SEC_MAX_CANDIDATES", "30"))
SEC_LOOKBACK_DAYS = int(os.getenv("SEC_LOOKBACK_DAYS", "365"))

EXCLUDED_NAME_RE = re.compile(
    r"\b(ETF|ETN|PROSHARES|DIREXION|ISHARES|VANGUARD|INVESCO|WISDOMTREE|"
    r"GLOBAL X|SPAC|ACQUISITION CORP|CAPITAL CORP|MERGER CORP|WARRANT|RIGHTS|"
    r"TRUST|BOND|TREASURY|INDEX FUND|LEVERAGED|INVERSE|ULTRA)\b",
    re.IGNORECASE,
)

EXCLUDED_TICKER_RE = re.compile(r"(\.WS|\.WT|\.U|\.R|-WT|-WS|-UN|-RI)$", re.IGNORECASE)

# 폼 코드 + 텍스트 키워드 기반 위험/희석 규칙
WARNING_RULES: List[Tuple[str, str, str, int, re.Pattern[str]]] = [
    ("EFFECT", "EFFECT 효력발생", "high", -18, re.compile(r"\bEFFECT\b", re.IGNORECASE)),
    ("424B5", "424B5/424B 추가발행·재매도", "high", -16, re.compile(r"\b424B[1-5]?\b", re.IGNORECASE)),
    ("S-3", "S-3 셸프등록", "high", -12, re.compile(r"\bS-3(?:/A|ASR)?\b|shelf\s+registration", re.IGNORECASE)),
    ("S-1", "S-1 등록신고서", "high", -12, re.compile(r"\bS-1(?:/A)?\b", re.IGNORECASE)),
    ("ATM", "ATM 유상증자", "high", -14, re.compile(r"\bATM\b|at-the-market|equity\s+distribution\s+agreement|sales\s+agreement|\boffering\b", re.IGNORECASE)),
    ("CONVERTIBLE", "전환사채(CB)·우선주 리스크", "high", -12, re.compile(r"convertible|series\s+[a-z]\b|promissory\s+note|debenture", re.IGNORECASE)),
    ("WARRANT", "워런트 오버행·재매도", "medium", -10, re.compile(r"warrant|pre-funded|resale", re.IGNORECASE)),
    ("DEFICIENCY", "$1 미달 상폐주의", "high", -8, re.compile(r"deficiency|minimum\s+bid\s+price|30\s+business\s+days|5550\(a\)\(2\)|delisting", re.IGNORECASE)),
    ("DEF14A", "DEF 14A/PRE 14A 주총", "medium", -6, re.compile(r"\b(?:DEF|PRE)\s*14A\b|special\s+meeting\s+of\s+stockholders|shareholder\s+meeting", re.IGNORECASE)),
    ("RS_FILING", "병합(RS) 공시", "medium", -6, re.compile(r"reverse\s+stock\s+split|reverse\s+split|\b1-for-\d+", re.IGNORECASE)),
]

# 8-K 아이템 번호 기반 힌트 (SEC submissions JSON items 필드)
ITEM_8K_HINTS = {
    "1.01": "중요계약(1.01)",
    "2.02": "실적발표(2.02)",
    "3.01": "상폐/규정미달 통지(3.01)",
    "3.02": "미등록 주식발행/전환(3.02)",
    "3.03": "주주권리변경/병합 가능(3.03)",
    "5.03": "정관변경/병합(5.03)",
    "5.07": "주총투표결과(5.07)",
}

VACUUM_RULES: List[Tuple[str, str, int, re.Pattern[str]]] = [
    ("PAR_VALUE", "액면가 제약", 4, re.compile(r"par\s+value", re.IGNORECASE)),
    ("LOCKUP", "보호예수/락업", 4, re.compile(r"lock-?up|restricted\s+period", re.IGNORECASE)),
    ("ATM_BLACKOUT", "ATM 중단/블랙아웃", 5, re.compile(r"blackout|terminat(?:ed|ion).{0,25}(?:atm|sales agreement|equity distribution)|no\s+intention\s+to\s+sell", re.IGNORECASE)),
    ("WITHDRAWAL", "공모 철회(RW)", 6, re.compile(r"\bRW\b|withdraw(?:al|n)\s+of\s+registration", re.IGNORECASE)),
]

CATALYST_RULES: List[Tuple[str, str, int, re.Pattern[str]]] = [
    ("EARNINGS", "실적 발표", 6, re.compile(r"earnings|financial\s+results|quarterly\s+results|fiscal\s+year|2\.02", re.IGNORECASE)),
    ("CONTRACT", "계약/파트너십", 8, re.compile(r"contract|agreement|partnership|collaboration|license|award|order|1\.01", re.IGNORECASE)),
    ("MERGER", "M&A/합병", 8, re.compile(r"merger|acquisition|definitive\s+agreement|strategic\s+alternative", re.IGNORECASE)),
    ("FDA", "FDA/임상", 8, re.compile(r"\bFDA\b|clinical\s+trial|phase\s+[123]|approval|clearance", re.IGNORECASE)),
    ("RS_CATALYST", "병합 모멘텀", 4, re.compile(r"reverse\s+stock\s+split|reverse\s+split", re.IGNORECASE)),
]


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        if isinstance(val, str):
            val = val.replace(",", "").replace("%", "").replace("$", "").strip()
        return float(val)
    except Exception:
        return None


def is_excluded(ticker: str, name: str = "", extra_flag: bool = False) -> bool:
    if extra_flag:
        return True
    t = (ticker or "").upper().strip()
    if not t or len(t) > 6:
        return True
    if EXCLUDED_TICKER_RE.search(t):
        return True
    if name and EXCLUDED_NAME_RE.search(name):
        return True
    if len(t) == 5 and t[-1] in ("W", "R", "U"):
        return True
    return False


def sec_edgar_search_url(ticker: str) -> str:
    return f"https://www.sec.gov/edgar/search/#/q={urllib.parse.quote(ticker)}"


def http_get_json(url: str, timeout: int = 12) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": SEC_UA,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except Exception:
        return None


def fetch_cik_map() -> Dict[str, int]:
    """SEC 공식 company_tickers.json 으로 티커 -> CIK 매핑 테이블을 1회 조회."""
    data = http_get_json("https://www.sec.gov/files/company_tickers.json", timeout=15)
    if not isinstance(data, dict):
        return {}
    mapping: Dict[str, int] = {}
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        t = str(entry.get("ticker") or "").upper().strip()
        cik = entry.get("cik_str")
        if t and cik is not None:
            try:
                mapping[t] = int(cik)
            except Exception:
                continue
    return mapping


def fetch_sec_submissions_12m(
    ticker: str, cik: int, cutoff_date: str
) -> Tuple[bool, List[Dict[str, str]]]:
    """
    https://data.sec.gov/submissions/CIK{cik:010d}.json 을 조회해 최근 12개월 공시 추출.
    반환: (조회 성공 여부, 최근 공시 리스트)
    """
    url = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
    data = http_get_json(url, timeout=15)
    if not isinstance(data, dict):
        return False, []

    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accs = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []
    descs = recent.get("primaryDocDescription") or []
    items_list = recent.get("items") or []

    if not isinstance(forms, list) or not isinstance(dates, list):
        return False, []

    results: List[Dict[str, str]] = []
    n = min(len(forms), len(dates))
    for i in range(n):
        fdate = str(dates[i] or "")[:10]
        if fdate < cutoff_date:
            # submissions.recent는 최신순 정렬
            continue
        form = str(forms[i] or "").strip().upper()
        acc_raw = str(accs[i] or "") if i < len(accs) else ""
        acc_nodash = acc_raw.replace("-", "")
        doc = str(docs[i] or "") if i < len(docs) else ""
        desc = str(descs[i] or "").strip() if i < len(descs) else ""
        raw_items = items_list[i] if i < len(items_list) else []
        if isinstance(raw_items, list):
            item_codes = [str(x).strip() for x in raw_items if str(x).strip()]
        else:
            item_codes = [str(raw_items).strip()] if str(raw_items).strip() else []

        item_labels = [ITEM_8K_HINTS.get(c, c) for c in item_codes]
        title_parts = [form]
        if desc and desc.upper() != form:
            title_parts.append(desc)
        if item_labels:
            title_parts.append(" · ".join(item_labels))
        title = " | ".join(title_parts)

        if acc_nodash and doc:
            filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{doc}"
        elif acc_nodash:
            filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{acc_raw}-index.htm"
        else:
            filing_url = sec_edgar_search_url(ticker)

        results.append({
            "feed": "submissions",
            "form": form,
            "date": fdate,
            "desc": desc or (" · ".join(item_labels) if item_labels else form),
            "title": title,
            "items": ",".join(item_codes),
            "url": filing_url,
        })

    return True, results


def compute_upper_wick_warning(daily_prices: List[Dict[str, Any]]) -> bool:
    if not daily_prices:
        return False
    last = daily_prices[0]
    o = safe_float(last.get("open"))
    h = safe_float(last.get("high"))
    l = safe_float(last.get("low"))
    c = safe_float(last.get("close") or last.get("close_usd"))
    chg = safe_float(last.get("change_pct") if last.get("change_pct") is not None else last.get("chg_pct"))
    if None in (o, h, l, c) or h <= l:
        return False
    rng = h - l
    upper_wick = h - max(o, c)
    return rng > 0 and (upper_wick / rng) >= 0.55 and (chg is not None and chg >= 10)


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> int:
    return int(round(max(lo, min(hi, v))))


def grade_for(score: int) -> str:
    if score >= 75:
        return "A"
    if score >= 58:
        return "B"
    if score >= 40:
        return "C"
    return "D"


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = dt.datetime.now(dt.timezone.utc)
    now_kst = now_utc.astimezone(KST)
    today_kst = now_kst.strftime("%Y-%m-%d")
    cutoff_date = (now_utc - dt.timedelta(days=SEC_LOOKBACK_DAYS)).strftime("%Y-%m-%d")

    latest = load_json(LATEST_FILE) or {}
    htb = load_json(HTB_FILE) or {}
    accum = load_json(ACCUM_FILE) or {}

    sources_loaded = {
        "latest": bool(latest),
        "htb": bool(htb),
        "accumulation": bool(accum),
    }

    usd_krw = safe_float(htb.get("usd_krw")) or safe_float(latest.get("usd_krw")) or 1400.0

    universe: Dict[str, Dict[str, Any]] = {}

    def ensure(ticker: str) -> Dict[str, Any]:
        t = ticker.upper().strip()
        if t not in universe:
            universe[t] = {
                "ticker": t,
                "name": t,
                "regsho_days": 0,
                "regsho_status": None,
                "ctb": None,
                "available": None,
                "rebate": None,
                "price_usd": None,
                "change_pct": None,
                "volume": None,
                "dollar_vol": None,
                "short_pct": None,
                "short_vol_pct": None,
                "dtc": None,
                "float_shares": None,
                "overhang_shares": None,
                "vol_vs_10d_sum": None,
                "obv_slope_20d": None,
                "dp_pct": None,
                "dp_zscore": None,
                "accum_score": None,
                "accum_tags": [],
                "is_etf_flag": False,
                "daily_prices": [],
                "filings": [],
                "sec_checked": False,
                "sec_checked_date": None,
                "sec_recent_filings": [],
            }
        return universe[t]

    # latest.json -> regsho & finra_short & SEC Atom feeds
    for row in latest.get("regsho", []) or []:
        t = str(row.get("ticker") or row.get("symbol") or "").upper().strip()
        if not t:
            continue
        item = ensure(t)
        item["name"] = row.get("name") or item["name"]
        item["regsho_days"] = int(safe_float(row.get("days")) or 0)
        item["regsho_status"] = row.get("status")
        fs = safe_float(row.get("float_shares"))
        oh = safe_float(row.get("overhang_shares"))
        if fs is not None:
            item["float_shares"] = int(fs)
        if oh is not None:
            item["overhang_shares"] = int(oh)

    finra_map = latest.get("finra_short") or {}
    if isinstance(finra_map, dict):
        for t, val in finra_map.items():
            t = t.upper().strip()
            if t in universe:
                if isinstance(val, dict):
                    universe[t]["short_vol_pct"] = safe_float(val.get("short_pct") or val.get("sv_pct"))
                else:
                    universe[t]["short_vol_pct"] = safe_float(val)

    feeds = latest.get("feeds") or {}
    for feed_key in ("news_sec", "sc13", "form4", "f13"):
        for f in feeds.get(feed_key, []) or []:
            t = str(f.get("ticker") or "").upper().strip()
            if not t:
                continue
            item = ensure(t)
            if f.get("company") and item["name"] == t:
                item["name"] = f["company"]
            item["filings"].append({
                "feed": feed_key,
                "form": str(f.get("form") or f.get("category") or feed_key).upper(),
                "title": str(f.get("title") or f.get("summary") or f.get("tag") or "").strip(),
                "desc": str(f.get("summary") or f.get("title") or "").strip(),
                "date": str(f.get("date") or f.get("filed_at") or "")[:10],
                "url": str(f.get("url") or sec_edgar_search_url(t)),
            })

    # htb_latest.json
    for row in htb.get("items", []) or []:
        t = str(row.get("ticker") or row.get("symbol") or "").upper().strip()
        if not t:
            continue
        item = ensure(t)
        item["name"] = row.get("name_ko") or row.get("name") or item["name"]
        item["ctb"] = safe_float(
            row.get("ctb_pct") if row.get("ctb_pct") is not None
            else row.get("ctb") if row.get("ctb") is not None
            else row.get("fee_rate")
        )
        av = safe_float(row.get("available"))
        item["available"] = int(av) if av is not None else item["available"]
        item["rebate"] = safe_float(row.get("rebate_pct") if row.get("rebate_pct") is not None else row.get("rebate"))
        item["price_usd"] = safe_float(row.get("price_usd") if row.get("price_usd") is not None else row.get("price")) or item["price_usd"]
        item["change_pct"] = safe_float(row.get("change_pct")) if row.get("change_pct") is not None else item["change_pct"]
        vol = safe_float(row.get("volume"))
        item["volume"] = int(vol) if vol is not None else item["volume"]
        item["short_pct"] = safe_float(row.get("short_interest_pct") if row.get("short_interest_pct") is not None else row.get("short_pct"))
        item["short_vol_pct"] = safe_float(row.get("short_volume_pct") if row.get("short_volume_pct") is not None else row.get("short_vol_pct"))
        item["dtc"] = safe_float(row.get("dtc")) if row.get("dtc") is not None else item["dtc"]
        if isinstance(row.get("daily_prices"), list) and row["daily_prices"]:
            item["daily_prices"] = row["daily_prices"]
        if item["price_usd"] is not None and item["volume"] is not None and item["dollar_vol"] is None:
            item["dollar_vol"] = item["price_usd"] * item["volume"]

    # accumulation_latest.json
    for row in accum.get("items", []) or []:
        t = str(row.get("ticker") or row.get("symbol") or "").upper().strip()
        if not t:
            continue
        item = ensure(t)
        item["name"] = row.get("name") or item["name"]
        item["vol_vs_10d_sum"] = safe_float(row.get("vol_vs_10d_sum"))
        item["obv_slope_20d"] = safe_float(row.get("obv_slope_20d"))
        item["dp_pct"] = safe_float(row.get("dp_pct"))
        item["dp_zscore"] = safe_float(row.get("dp_zscore"))
        item["accum_score"] = safe_float(row.get("score"))
        item["dollar_vol"] = safe_float(row.get("dollar_vol")) or item["dollar_vol"]
        item["price_usd"] = safe_float(row.get("price")) or item["price_usd"]
        item["change_pct"] = safe_float(row.get("change_pct")) if row.get("change_pct") is not None else item["change_pct"]
        item["is_etf_flag"] = bool(row.get("is_etf")) or item["is_etf_flag"]
        tags = row.get("tags") or []
        if isinstance(tags, list):
            item["accum_tags"] = [str(x) for x in tags]

    # 2) SEC EDGAR 최근 12개월 submissions 실제 조회 (기본 ON)
    sec_checked_count = 0
    if ENABLE_SEC_DEEP_CHECK:
        cik_map = fetch_cik_map()
        if cik_map:
            candidates = sorted(
                [x for x in universe.values() if not is_excluded(x["ticker"], x["name"], x["is_etf_flag"])],
                key=lambda x: (x["regsho_days"] > 0, x["regsho_days"], (x["ctb"] or 0)),
                reverse=True,
            )[:SEC_MAX_CANDIDATES]

            for item in candidates:
                cik = cik_map.get(item["ticker"])
                if not cik:
                    continue
                ok, recent_list = fetch_sec_submissions_12m(item["ticker"], cik, cutoff_date)
                time.sleep(0.15)
                if ok:
                    item["sec_checked"] = True
                    item["sec_checked_date"] = today_kst
                    item["sec_recent_filings"] = recent_list[:20]
                    item["filings"].extend(recent_list)
                    sec_checked_count += 1
        else:
            print("[score_playbook] WARN: company_tickers.json 조회 실패 — sec_checked=False 유지 (0점 처리)")

    # 3) 종목별 트랙 A / 트랙 B / 위험·분배 경고 스코어링
    scored_items: List[Dict[str, Any]] = []
    warnings_feed: List[Dict[str, Any]] = []
    excluded_count = 0

    for item in universe.values():
        t = item["ticker"]
        if is_excluded(t, item["name"], item["is_etf_flag"]):
            excluded_count += 1
            continue

        # 공시 중복 제거
        seen_keys = set()
        dedup_filings: List[Dict[str, str]] = []
        for f in item["filings"]:
            key = (f.get("form"), f.get("date"), f.get("url"))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            dedup_filings.append(f)

        item_warnings: List[Dict[str, Any]] = []
        seen_warn_codes = set()
        vacuum_signals: List[str] = []
        catalyst_signals: List[str] = []
        warn_penalty = 0
        vacuum_bonus = 0
        catalyst_bonus = 0

        for f in dedup_filings:
            form_u = f.get("form", "").upper()
            haystack = f"{form_u} {f.get('title', '')} {f.get('desc', '')} {f.get('items', '')}"

            # 8-K 아이템 번호 기반 즉시 경고
            item_codes = [c.strip() for c in str(f.get("items") or "").split(",") if c.strip()]
            if form_u.startswith("8-K"):
                if "3.01" in item_codes and "DEFICIENCY" not in seen_warn_codes:
                    seen_warn_codes.add("DEFICIENCY")
                    warn_penalty -= 8
                    w_obj = {
                        "ticker": t, "name": item["name"], "code": "DEFICIENCY",
                        "label": "$1 미달/상폐 통지(8-K 3.01)", "severity": "high", "penalty": -8,
                        "date": f.get("date") or "", "form": form_u,
                        "url": f.get("url") or sec_edgar_search_url(t),
                        "title": (f.get("title") or "8-K Item 3.01")[:140],
                    }
                    item_warnings.append(w_obj)
                    warnings_feed.append(w_obj)
                if "3.02" in item_codes and "CONVERTIBLE" not in seen_warn_codes:
                    seen_warn_codes.add("CONVERTIBLE")
                    warn_penalty -= 12
                    w_obj = {
                        "ticker": t, "name": item["name"], "code": "CONVERTIBLE",
                        "label": "미등록 주식발행/전환(8-K 3.02)", "severity": "high", "penalty": -12,
                        "date": f.get("date") or "", "form": form_u,
                        "url": f.get("url") or sec_edgar_search_url(t),
                        "title": (f.get("title") or "8-K Item 3.02")[:140],
                    }
                    item_warnings.append(w_obj)
                    warnings_feed.append(w_obj)
                if ("3.03" in item_codes or "5.03" in item_codes) and "RS_FILING" not in seen_warn_codes:
                    seen_warn_codes.add("RS_FILING")
                    warn_penalty -= 6
                    w_obj = {
                        "ticker": t, "name": item["name"], "code": "RS_FILING",
                        "label": "정관·권리변경/병합 가능(8-K)", "severity": "medium", "penalty": -6,
                        "date": f.get("date") or "", "form": form_u,
                        "url": f.get("url") or sec_edgar_search_url(t),
                        "title": (f.get("title") or "8-K Item 3.03/5.03")[:140],
                    }
                    item_warnings.append(w_obj)
                    warnings_feed.append(w_obj)

            for code, label, sev, pen, rx in WARNING_RULES:
                if code not in seen_warn_codes and rx.search(haystack):
                    seen_warn_codes.add(code)
                    warn_penalty += pen
                    w_obj = {
                        "ticker": t, "name": item["name"], "code": code,
                        "label": label, "severity": sev, "penalty": pen,
                        "date": f.get("date") or "", "form": form_u,
                        "url": f.get("url") or sec_edgar_search_url(t),
                        "title": (f.get("title") or label)[:140],
                    }
                    item_warnings.append(w_obj)
                    warnings_feed.append(w_obj)

            for code, label, bon, rx in VACUUM_RULES:
                if label not in vacuum_signals and rx.search(haystack):
                    vacuum_signals.append(label)
                    vacuum_bonus += bon

            for code, label, bon, rx in CATALYST_RULES:
                if label not in catalyst_signals and rx.search(haystack):
                    catalyst_signals.append(label)
                    catalyst_bonus += bon

        accum_tags = item["accum_tags"]
        if any("희석" in tg for tg in accum_tags) and "ACCUM_DILUTION" not in seen_warn_codes:
            seen_warn_codes.add("ACCUM_DILUTION")
            warn_penalty -= 10
            w_obj = {
                "ticker": t, "name": item["name"], "code": "ACCUM_DILUTION",
                "label": "희석경고(스캐너)", "severity": "high", "penalty": -10,
                "date": today_kst, "form": "SCAN",
                "url": sec_edgar_search_url(t),
                "title": "매집 스캐너 희석경고 태그 감지",
            }
            item_warnings.append(w_obj)
            warnings_feed.append(w_obj)

        upper_wick_warn = compute_upper_wick_warning(item["daily_prices"]) or any(
            "설거지" in tg for tg in accum_tags
        )
        if upper_wick_warn and "DISTRIBUTION" not in seen_warn_codes:
            seen_warn_codes.add("DISTRIBUTION")
            warn_penalty -= 8
            w_obj = {
                "ticker": t, "name": item["name"], "code": "DISTRIBUTION",
                "label": "장대 윗꼬리·분배 주의", "severity": "medium", "penalty": -8,
                "date": (item["daily_prices"][0].get("date") if item["daily_prices"] else today_kst),
                "form": "PRICE", "url": sec_edgar_search_url(t),
                "title": "급등 후 긴 윗꼬리/대량거래 또는 설거지 태그 감지",
            }
            item_warnings.append(w_obj)
            warnings_feed.append(w_obj)

        # ---- Track A: 숏스퀴즈 / 품절주 스퀴즈 (0~100) ----
        days = item["regsho_days"]
        if days >= 30:
            a_regsho = 25
        elif days >= 16:
            a_regsho = 21
        elif days >= 10:
            a_regsho = 15
        elif days >= 5:
            a_regsho = 10
        elif days >= 1:
            a_regsho = 5
        else:
            a_regsho = 0

        ctb = item["ctb"]
        avail = item["available"]
        a_htb = 0
        if ctb is not None:
            if ctb >= 500:
                a_htb += 15
            elif ctb >= 200:
                a_htb += 12
            elif ctb >= 100:
                a_htb += 9
            elif ctb >= 50:
                a_htb += 6
            elif ctb >= 20:
                a_htb += 3
        if avail is not None:
            if avail == 0:
                a_htb += 10
            elif avail <= 10000:
                a_htb += 8
            elif avail <= 50000:
                a_htb += 5
            elif avail <= 200000:
                a_htb += 2

        fs = item["float_shares"]
        if fs is not None:
            if fs <= 1_000_000:
                a_float, b_float = 10, 20
            elif fs <= 3_000_000:
                a_float, b_float = 9, 17
            elif fs <= 6_500_000:
                a_float, b_float = 7, 14
            elif fs <= 15_000_000:
                a_float, b_float = 3, 6
            else:
                a_float, b_float = 0, 1
        else:
            a_float, b_float = 0, 0

        # ★ 엄격 원칙: SEC 실제 조회 성공(sec_checked=True)일 때만 희석 공백 점수 부여!
        if item["sec_checked"]:
            a_vacuum = max(0, min(20, 12 + vacuum_bonus + max(-12, warn_penalty)))
            b_vacuum = max(0, min(30, 18 + vacuum_bonus + max(-18, warn_penalty)))
        else:
            a_vacuum = 0
            b_vacuum = 0

        v10 = item["vol_vs_10d_sum"]
        obv = item["obv_slope_20d"]
        a_cat, b_cat = 0, 0
        if v10 is not None:
            if v10 >= 1.0:
                a_cat += 8
                b_cat += 18
            elif v10 >= 0.7:
                a_cat += 5
                b_cat += 12
            elif v10 >= 0.35:
                a_cat += 2
                b_cat += 6
        if catalyst_bonus > 0:
            a_cat += min(8, catalyst_bonus)
            b_cat += min(12, catalyst_bonus)
        if obv is not None and obv > 0:
            a_cat += 4
            b_cat += 5
        a_cat = min(20, a_cat)
        b_cat = min(35, b_cat)

        b_sqz = 0
        if days >= 1:
            b_sqz += 5
        if ctb is not None and ctb >= 50:
            b_sqz += 5
        if avail is not None and avail <= 50000:
            b_sqz += 5

        extra_pen = min(0, warn_penalty + (8 if warn_penalty < -8 else 0))
        track_a_score = clamp(a_regsho + a_htb + a_float + a_vacuum + a_cat + extra_pen)
        track_b_score = clamp(b_vacuum + b_cat + b_float + b_sqz + (warn_penalty * 0.5))

        has_high_warn = any(w["severity"] == "high" for w in item_warnings)

        # 모달 표시용 최근 공시 요약 (위험 폼 우선 정렬 후 최신순)
        display_filings = sorted(
            item["sec_recent_filings"] or dedup_filings,
            key=lambda x: x.get("date", ""),
            reverse=True,
        )[:12]

        scored_items.append({
            "ticker": t,
            "name": item["name"],
            "sec_checked": item["sec_checked"],
            "sec_checked_date": item["sec_checked_date"],
            "sec_recent_filings": display_filings,
            "track_a_score": track_a_score,
            "track_a_grade": grade_for(track_a_score),
            "track_b_score": track_b_score,
            "track_b_grade": grade_for(track_b_score),
            "breakdown_a": {
                "regsho_ftd": a_regsho,
                "htb_squeeze": a_htb,
                "float_tightness": a_float,
                "dilution_vacuum": a_vacuum,
                "catalyst_trigger": a_cat,
                "risk_penalty": extra_pen,
            },
            "breakdown_b": {
                "dilution_vacuum": b_vacuum,
                "catalyst_volume": b_cat,
                "float_tightness": b_float,
                "squeeze_bonus": b_sqz,
                "risk_penalty": int(round(warn_penalty * 0.5)),
            },
            "regsho_days": days,
            "ctb": ctb,
            "available": avail,
            "rebate": item["rebate"],
            "price_usd": item["price_usd"],
            "change_pct": item["change_pct"],
            "volume": item["volume"],
            "dollar_vol": item["dollar_vol"],
            "short_pct": item["short_pct"],
            "short_vol_pct": item["short_vol_pct"],
            "dtc": item["dtc"],
            "float_shares": item["float_shares"],
            "overhang_shares": item["overhang_shares"],
            "vol_vs_10d_sum": v10,
            "obv_slope_20d": obv,
            "dp_pct": item["dp_pct"],
            "dp_zscore": item["dp_zscore"],
            "accum_tags": accum_tags,
            "vacuum_signals": vacuum_signals,
            "catalyst_signals": catalyst_signals,
            "warnings": item_warnings,
            "has_high_warning": has_high_warn,
            "sec_url": display_filings[0]["url"] if display_filings else sec_edgar_search_url(t),
            "filings": display_filings[:8],
            "daily_prices": item["daily_prices"][:16],
        })

    track_a = sorted(scored_items, key=lambda x: (x["track_a_score"], x["regsho_days"], x["ctb"] or 0), reverse=True)
    track_b = sorted(
        [x for x in scored_items if not x["has_high_warning"] or x["track_b_score"] >= 50],
        key=lambda x: (x["track_b_score"], x["vol_vs_10d_sum"] or 0, x["breakdown_b"]["dilution_vacuum"]),
        reverse=True,
    )
    warnings_feed.sort(key=lambda w: (0 if w["severity"] == "high" else 1, w["date"]), reverse=False)

    payload = {
        "schema_version": "playbook_v2_sec_strict",
        "updated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "usd_krw": usd_krw,
        "sources_loaded": sources_loaded,
        "sec_deep_check": ENABLE_SEC_DEEP_CHECK,
        "sec_checked_count": sec_checked_count,
        "summary": {
            "total_candidates": len(scored_items),
            "excluded_count": excluded_count,
            "sec_checked_count": sec_checked_count,
            "track_a_top_count": sum(1 for x in track_a if x["track_a_score"] >= 60),
            "track_b_top_count": sum(1 for x in track_b if x["track_b_score"] >= 55),
            "warnings_count": len(warnings_feed),
        },
        "track_a": track_a[:80],
        "track_b": track_b[:80],
        "warnings": warnings_feed[:150],
    }

    OUT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[score_playbook] 완료: 후보 {len(scored_items)}개 (제외 {excluded_count}개) | "
        f"SEC 12개월 실검사 {sec_checked_count}개 | "
        f"트랙A {len(payload['track_a'])} | 트랙B {len(payload['track_b'])} | "
        f"경고 {len(payload['warnings'])}"
    )


if __name__ == "__main__":
    main()
