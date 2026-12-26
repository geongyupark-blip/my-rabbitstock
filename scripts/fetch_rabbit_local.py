#!/usr/bin/env python3
"""
scripts/fetch_rabbit_local.py
GitHub Actions에서 평일 1회 자동 실행되는 무료 데이터 수집 파이프라인 (Feed-First).
1) Nasdaq Trader Reg SHO Threshold List + 연속등재일 추적
2) FINRA Daily Off-Exchange Short Volume 비중 계산
3) SEC EDGAR 시장 전체 Atom/RSS 최신 공시 피드 수집:
   - feeds.form4    (Form 4 + 선택적 XML 매수(P)/매도(S) 파싱)
   - feeds.sc13     (SC 13D / SC 13D/A / SC 13G / SC 13G/A)
   - feeds.f13      (13F-HR 기관 보유)
   - feeds.news_sec (8-K / 6-K / S-1 / 424B2 / 424B4 / 424B5)
4) yfinance (선택) 일간 무버 & SPY 대비 상대강도(RS)
5) data/latest.json & data/history.json 저장 + 선택적 텔레그램 요약 알림
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = Path("data")
LATEST_FILE = DATA_DIR / "latest.json"
HISTORY_FILE = DATA_DIR / "history.json"

REGSHO_BASE = "https://www.nasdaqtrader.com/dynamic/symdir/regsho/"
FINRA_BASE = "https://cdn.finra.org/equity/regsho/daily/"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_ATOM_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}&count=40&output=atom"

SEC_USER_AGENT = os.environ.get(
    "SEC_USER_AGENT", "MyRabbitStockHub/1.0 (contact: replace-with-your-email@example.com)"
)
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MAX_FORM4_XML_PARSE = int(os.environ.get("MAX_FORM4_XML_PARSE", "10"))
MAX_YF_TICKERS = int(os.environ.get("MAX_YF_TICKERS", "20"))

KST = dt.timezone(dt.timedelta(hours=9))
ETF_KEYWORDS = re.compile(
    r"\b(ETF|ETN|Ultra|ProShares|Direxion|Leverage[d]?|Inverse|2x|3x|-2x|-3x|Daily\s+Bull|Daily\s+Bear)\b",
    re.IGNORECASE,
)


def http_get_text(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": SEC_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def http_get_json(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 20) -> Any:
    return json.loads(http_get_text(url, headers=headers, timeout=timeout))


def load_sec_cik_map() -> Dict[str, Dict[str, str]]:
    """CIK(10자리) -> {ticker, name} 매핑 로드."""
    try:
        raw = http_get_json(SEC_TICKERS_URL, headers={"User-Agent": SEC_USER_AGENT})
        mapping: Dict[str, Dict[str, str]] = {}
        for item in raw.values():
            cik10 = str(item["cik_str"]).zfill(10)
            mapping[cik10] = {
                "ticker": str(item["ticker"]).upper(),
                "name": str(item.get("title", "")).strip(),
            }
        print(f"[OK] SEC CIK 매핑 로드: {len(mapping)}개")
        return mapping
    except Exception as exc:
        print(f"[WARN] SEC company_tickers.json 로드 실패: {exc}")
        return {}


def parse_atom_entries(form_type: str, cik_map: Dict[str, Dict[str, str]]) -> List[Dict[str, Any]]:
    """SEC EDGAR Atom/RSS 시장 전체 최신 공시 파싱."""
    url = SEC_ATOM_URL.format(form=urllib.parse.quote(form_type))
    entries: List[Dict[str, Any]] = []
    try:
        xml_text = http_get_text(url, headers={"User-Agent": SEC_USER_AGENT})
        root = ET.fromstring(xml_text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("atom:entry", ns):
            title = (entry.findtext("atom:title", "", ns) or "").strip()
            updated = (entry.findtext("atom:updated", "", ns) or "").strip()
            link_el = entry.find("atom:link", ns)
            link = link_el.attrib.get("href", "") if link_el is not None else ""
            cik_match = re.search(r"\((\d{10})\)", title)
            cik10 = cik_match.group(1) if cik_match else ""
            info = cik_map.get(cik10, {})
            name_match = re.sub(r"^[^-]+-\s*", "", title)
            name_match = re.sub(r"\s*\(\d{10}\).*$", "", name_match).strip()
            ticker = info.get("ticker", "") or (f"CIK{int(cik10)}" if cik10 else "")
            company = info.get("name", "") or name_match or title
            entries.append({
                "form": form_type,
                "ticker": ticker,
                "cik": cik10,
                "company": company,
                "date": updated[:10],
                "time": updated[11:16] if len(updated) >= 16 else "",
                "url": link,
                "title": title,
            })
        time.sleep(0.25)
    except Exception as exc:
        print(f"[WARN] SEC Atom({form_type}) 파싱 실패: {exc}")
        time.sleep(0.25)
    return entries


def enrich_form4_xml(index_url: str) -> Dict[str, Any]:
    """Form 4 index 페이지에서 XML을 찾아 P(매수)/S(매도) 및 수량/단가 간이 추출."""
    meta: Dict[str, Any] = {"tx_code": "", "shares": 0, "price": 0.0, "value": 0.0}
    if not index_url:
        return meta
    try:
        idx_html = http_get_text(index_url, headers={"User-Agent": SEC_USER_AGENT}, timeout=15)
        m = re.search(r'href="([^"]+\.xml)"', idx_html, re.IGNORECASE)
        if not m:
            return meta
        xml_href = m.group(1)
        if xml_href.startswith("/"):
            xml_url = "https://www.sec.gov" + xml_href
        elif xml_href.startswith("http"):
            xml_url = xml_href
        else:
            xml_url = index_url.rsplit("/", 1)[0] + "/" + xml_href
        if "xsl" in xml_url.lower():
            return meta
        time.sleep(0.2)
        xml_raw = http_get_text(xml_url, headers={"User-Agent": SEC_USER_AGENT}, timeout=15)
        root = ET.fromstring(xml_raw)
        tx = root.find(".//nonDerivativeTransaction")
        if tx is None:
            return meta
        code = (tx.findtext(".//transactionCoding/transactionCode") or "").strip().upper()
        shares_s = (tx.findtext(".//transactionAmounts/transactionShares/value") or "0").strip()
        price_s = (tx.findtext(".//transactionAmounts/transactionPricePerShare/value") or "0").strip()
        shares = int(float(shares_s)) if shares_s else 0
        price = float(price_s) if price_s else 0.0
        meta["tx_code"] = code
        meta["shares"] = shares
        meta["price"] = round(price, 4)
        meta["value"] = round(shares * price, 2)
    except Exception:
        pass
    return meta


def collect_market_feeds(cik_map: Dict[str, Dict[str, str]]) -> Dict[str, List[Dict[str, Any]]]:
    """시장 전체 SEC EDGAR 최신 공시 4종 피드 수집."""
    form4 = parse_atom_entries("4", cik_map)
    for row in form4[:MAX_FORM4_XML_PARSE]:
        row.update(enrich_form4_xml(row["url"]))

    sc13: List[Dict[str, Any]] = []
    for f in ["SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A"]:
        for row in parse_atom_entries(f, cik_map)[:15]:
            row["category"] = "13D 행동주의" if "13D" in f else "13G 단순투자"
            sc13.append(row)
    sc13.sort(key=lambda x: (x["date"], x["time"]), reverse=True)

    f13 = parse_atom_entries("13F-HR", cik_map)[:30]
    for row in f13:
        row["category"] = "13F 기관보유"

    news_sec: List[Dict[str, Any]] = []
    for f in ["8-K", "6-K", "S-1", "424B5", "424B4", "424B2"]:
        cat = "희석주의" if f in {"S-1", "424B5", "424B4", "424B2"} else "중요공시"
        for row in parse_atom_entries(f, cik_map)[:12]:
            row["category"] = cat
            news_sec.append(row)
    news_sec.sort(key=lambda x: (x["date"], x["time"]), reverse=True)

    print(f"[OK] 시장 피드 수집: Form4={len(form4)}, SC13={len(sc13)}, 13F={len(f13)}, NewsSEC={len(news_sec)}")
    return {
        "form4": form4[:35],
        "sc13": sc13[:35],
        "f13": f13[:30],
        "news_sec": news_sec[:40],
    }


def fetch_latest_nasdaq_regsho() -> Tuple[str, Dict[str, str]]:
    candidates: List[str] = []
    try:
        listing = http_get_text(REGSHO_BASE)
        candidates = sorted(set(re.findall(r"nasdaqth\d{8}\.txt", listing)), reverse=True)
    except Exception as exc:
        print(f"[WARN] Reg SHO 디렉터리 조회 실패: {exc}")
    if not candidates:
        today = dt.date.today()
        candidates = [f"nasdaqth{(today - dt.timedelta(days=d)).strftime('%Y%m%d')}.txt" for d in range(10)]
    for fname in candidates[:10]:
        try:
            raw = http_get_text(REGSHO_BASE + fname)
            if "|" not in raw:
                continue
            stocks: Dict[str, str] = {}
            for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("Symbol|") or line.startswith("File Creation Time"):
                    continue
                parts = line.split("|")
                ticker = parts[0].strip().upper()
                name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else ticker
                if re.fullmatch(r"[A-Z.\-]{1,8}", ticker):
                    stocks[ticker] = name
            if stocks:
                yyyymmdd = re.search(r"(\d{8})", fname).group(1)  # type: ignore[union-attr]
                return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}", stocks
        except Exception:
            continue
    raise RuntimeError("최근 Nasdaq Reg SHO 파일을 가져오지 못했습니다.")


def fetch_finra_short_volume(target_tickers: set[str]) -> Tuple[str, Dict[str, Dict[str, Any]]]:
    today = dt.date.today()
    for d in range(7):
        yyyymmdd = (today - dt.timedelta(days=d)).strftime("%Y%m%d")
        try:
            raw = http_get_text(f"{FINRA_BASE}CNMSshvol{yyyymmdd}.txt", timeout=25)
            if "ShortVolume" not in raw:
                continue
            result: Dict[str, Dict[str, Any]] = {}
            for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("Date|"):
                    continue
                parts = line.split("|")
                if len(parts) < 5:
                    continue
                sym = parts[1].strip().upper()
                if sym not in target_tickers:
                    continue
                sh = int(float(parts[2] or 0))
                ex = int(float(parts[3] or 0))
                tot = int(float(parts[4] or 0))
                if tot > 0:
                    result[sym] = {
                        "date": f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}",
                        "short_vol": sh,
                        "exempt_vol": ex,
                        "total_vol": tot,
                        "short_ratio_pct": round((sh / tot) * 100, 2),
                    }
            return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}", result
        except Exception:
            continue
    return "", {}


def fetch_market_metrics(tickers: List[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, float]]]:
    movers: List[Dict[str, Any]] = []
    rs_map: Dict[str, Dict[str, float]] = {}
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        return movers, rs_map
    syms = list(dict.fromkeys(["SPY"] + tickers[:MAX_YF_TICKERS]))
    try:
        df = yf.download(syms, period="4mo", interval="1d", progress=False, auto_adjust=True, group_by="ticker")
    except Exception:
        return movers, rs_map

    def get_returns(symbol: str) -> Optional[Tuple[float, float, float]]:
        try:
            s = df[symbol]["Close"].dropna() if len(syms) > 1 else df["Close"].dropna()
            if len(s) < 2:
                return None
            last, prev = float(s.iloc[-1]), float(s.iloc[-2])
            d1 = ((last / prev) - 1) * 100
            m1 = ((last / float(s.iloc[-22])) - 1) * 100 if len(s) >= 22 else d1
            m3 = ((last / float(s.iloc[-63])) - 1) * 100 if len(s) >= 63 else m1
            return round(d1, 2), round(m1, 2), round(m3, 2)
        except Exception:
            return None

    spy = get_returns("SPY")
    for sym in tickers[:MAX_YF_TICKERS]:
        r = get_returns(sym)
        if not r:
            continue
        d1, m1, m3 = r
        movers.append({"ticker": sym, "pct": d1, "m1": m1, "m3": m3})
        if spy:
            rs_map[sym] = {
                "t1": m1, "t3": m3, "b1": spy[1], "b3": spy[2],
                "alpha_1m": round(m1 - spy[1], 2), "alpha_3m": round(m3 - spy[2], 2),
            }
    movers.sort(key=lambda x: abs(x["pct"]), reverse=True)
    return movers, rs_map


def send_telegram(text: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"
    }).encode("utf-8")
    urllib.request.urlopen(urllib.request.Request(url, data=data, method="POST"), timeout=15).read()


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    as_of_date, today_map = fetch_latest_nasdaq_regsho()

    history = json.loads(HISTORY_FILE.read_text(encoding="utf-8")) if HISTORY_FILE.exists() else {"last_date": "", "stocks": {}}
    prev_stocks = history.get("stocks", {})
    same_day = history.get("last_date") == as_of_date

    next_hist: Dict[str, Any] = {}
    regsho_list: List[Dict[str, Any]] = []
    added, removed = [], []

    for sym, name in today_map.items():
        if sym in prev_stocks:
            pd = int(prev_stocks[sym].get("days", 1))
            days = pd if same_day else pd + 1
            status = str(prev_stocks[sym].get("status", "continuing")) if same_day else "continuing"
        else:
            days, status = 1, "new"
            added.append(sym)
        is_etf = bool(ETF_KEYWORDS.search(name))
        next_hist[sym] = {"name": name, "days": days, "status": status, "is_etf": is_etf}
        regsho_list.append({"ticker": sym, "name": name, "days": days, "status": status, "is_etf": is_etf})

    for sym in prev_stocks:
        if sym not in today_map:
            removed.append(sym)

    regsho_list.sort(key=lambda x: (-x["days"], x["ticker"]))
    top_tickers = [x["ticker"] for x in regsho_list]

    finra_date, finra_map = fetch_finra_short_volume(set(top_tickers))
    for item in regsho_list:
        if item["ticker"] in finra_map:
            item["short_ratio_pct"] = finra_map[item["ticker"]]["short_ratio_pct"]

    cik_map = load_sec_cik_map()
    feeds = collect_market_feeds(cik_map)
    movers, rs_vs_spy = fetch_market_metrics(top_tickers)
    updated_kst = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    latest = {
        "as_of_date": as_of_date,
        "updated_at_kst": updated_kst,
        "finra_date": finra_date,
        "summary": {
            "total": len(regsho_list),
            "high_risk": sum(1 for x in regsho_list if x["days"] >= 14),
            "risk": sum(1 for x in regsho_list if 5 <= x["days"] <= 13),
            "new_count": len(added),
            "removed_count": len(removed),
        },
        "regsho": regsho_list,
        "added": added,
        "removed": removed,
        "finra_short_volume": finra_map,
        "feeds": feeds,
        "movers": movers,
        "rs_vs_spy": rs_vs_spy,
    }

    HISTORY_FILE.write_text(json.dumps({"last_date": as_of_date, "stocks": next_hist}, ensure_ascii=False, indent=2), encoding="utf-8")
    LATEST_FILE.write_text(json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] data/latest.json 저장 완료 ({len(regsho_list)}종목, {updated_kst})")

    high_items = [x for x in regsho_list if x["days"] >= 14]
    lines = [
        f"<b>📊 마이 래빗스탁 리포트 ({as_of_date})</b>",
        f"Reg SHO: <b>{len(regsho_list)}</b> (고위험 {len(high_items)} · 신규 {len(added)})",
        f"최신 공시: Form4 {len(feeds['form4'])} · 13D/G {len(feeds['sc13'])} · 13F {len(feeds['f13'])} · 뉴스/희석 {len(feeds['news_sec'])}",
    ]
    send_telegram("\n".join(lines))


if __name__ == "__main__":
    main()
