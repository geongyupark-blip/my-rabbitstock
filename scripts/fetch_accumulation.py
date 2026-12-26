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
    """data/finra_history.json에 최근 20거래일 FINRA Short Volume 비율 누적 저장."""
    hist: Dict[str, List[Dict[str, Any]]] = {}
    if FINRA_HIST_FILE.exists():
        try:
            hist = json.loads(FINRA_HIST_FILE.read_text(encoding="utf-8"))
        except Exception:
            hist = {}

    today = dt.date.today()
    for d in range(5):
        yyyymmdd = (today - dt.timedelta(days=d)).strftime("%Y%m%d")
        date_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
        url = f"{FINRA_BASE}CNMSshvol{yyyymmdd}.txt"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": SEC_USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
            if "ShortVolume" not in raw:
                continue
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
                sh = float(parts[2] or 0)
                tot = float(parts[4] or 0)
                if tot <= 0:
                    continue
                ratio = round((sh / tot) * 100, 2)
                arr = hist.setdefault(sym, [])
                if not any(x.get("date") == date_str for x in arr):
                    arr.append({"date": date_str, "short_ratio": ratio, "total_vol": int(tot)})
                    arr.sort(key=lambda x: x["date"])
                    if len(arr) > 20:
                        hist[sym] = arr[-20:]
        except Exception:
            continue

    FINRA_HIST_FILE.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")
    return hist


def calc_dp_metrics(series: List[Dict[str, Any]]) -> Dict[str, Any]:
    """20일 평균 비중, 5d vs 20d Z-Score 계산."""
    if not series:
        return {"dp_recent": 0.0, "dp_avg20": 0.0, "dp_zscore": 0.0}
    vals = [float(x["short_ratio"]) for x in series if x.get("short_ratio") is not None]
    recent = vals[-1]
    avg20 = sum(vals) / len(vals)
    recent5 = vals[-5:] if len(vals) >= 5 else vals
    avg5 = sum(recent5) / len(recent5)
    std20 = statistics.pstdev(vals) if len(vals) >= 2 else 0.0
    zscore = (avg5 - avg20) / std20 if std20 > 1e-6 else 0.0
    return {
        "dp_recent": round(recent, 2),
        "dp_avg20": round(avg20, 2),
        "dp_zscore": round(zscore, 2),
    }


def score_candidate(m: Dict[str, Any]) -> Dict[str, Any]:
    """4요소 종합 점수(0~100) + 등급 + 상태 태그 산출."""
    # 1) 다크풀 프록시 (0~30점)
    dp_score = 0
    if m["dp_recent"] >= 55:
        dp_score += 10
    elif m["dp_recent"] >= 45:
        dp_score += 6
    if m["dp_zscore"] > 1.0:
        dp_score += 12
    elif m["dp_zscore"] > 0.5:
        dp_score += 8
    elif m["dp_zscore"] > 0:
        dp_score += 4
    if m["hidden_accum"]:
        dp_score += 8
    dp_score = min(30, dp_score)

    # 2) 구조 / 바닥 위치 (0~20점)
    pos = m["range_pos_pct"]
    struct_score = 16 if pos <= 35 else 11 if pos <= 55 else 6 if pos <= 75 else 2
    if m["dollar_vol_ratio"] >= 1.5:
        struct_score = min(20, struct_score + 4)

    # 3) 거래량 확인 (0~30점)
    vol_score = 0
    vs10 = m["vol_vs_10d_sum"]
    if vs10 >= 1.5:
        vol_score += 18
    elif vs10 >= 1.0:
        vol_score += 14
    elif vs10 >= 0.5:
        vol_score += 8
    elif vs10 >= 0.25:
        vol_score += 4
    if m["obv_trend"] == "상승 다이버전스":
        vol_score += 12
    elif m["obv_trend"] == "유지":
        vol_score += 6
    vol_score = min(30, vol_score)

    # 4) 수급 / 공시 가감점 (0~20 기본, 희석 감점)
    flow_score = 8
    if m["regsho_days"] >= 14:
        flow_score += 8
    elif m["regsho_days"] >= 5:
        flow_score += 5
    elif m["regsho_days"] >= 1:
        flow_score += 2
    if m["has_insider_buy"]:
        flow_score += 6
    if m["has_13d"]:
        flow_score += 6
    flow_score = min(24, flow_score)

    dilution_penalty = 20 if m["has_dilution"] else 0
    total = max(0, min(100, dp_score + struct_score + vol_score + flow_score - dilution_penalty))

    grade = "A" if total >= 75 else "B" if total >= 58 else "주의" if total >= 42 else "중립"

    tags: List[str] = []
    if m["has_dilution"]:
        tags.append("희석경고")
    if m["hidden_accum"]:
        tags.append("은닉매집")
    if m["dp_zscore"] > 0.5 and m["dp_recent"] >= 45:
        tags.append("DP동반")
    if m["price_chg_1d"] >= 10 and vs10 >= 1.0 and pos >= 75:
        tags.append("설거지")
    elif m["price_chg_1d"] <= -3 and m["obv_trend"] == "상승 다이버전스":
        tags.append("개미털기")
    elif total >= 75:
        tags.append("매집")
    elif total >= 58:
        tags.append("매집의심")

    return {
        **m,
        "scores": {
            "flow": max(0, flow_score - dilution_penalty),
            "dp": dp_score,
            "struct": struct_score,
            "vol": vol_score,
        },
        "total_score": total,
        "grade": grade,
        "tags": tags,
    }


def collect_candidates() -> Dict[str, Dict[str, Any]]:
    """data/latest.json 및 data/htb_latest.json에서 스캔 대상 티커 집합 구성."""
    cands: Dict[str, Dict[str, Any]] = {}
    regsho_days: Dict[str, int] = {}
    sec_feeds: Dict[str, List[Dict[str, Any]]] = {}

    if LATEST_FILE.exists():
        data = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        for r in data.get("regsho", []):
            sym = r["ticker"].upper()
            name = r.get("name", sym)
            if r.get("is_etf") or NOISE_NAME_RE.search(name):
                continue
            regsho_days[sym] = int(r.get("days", 1))
            cands[sym] = {"ticker": sym, "name": name, "regsho_days": regsho_days[sym]}
        sec_feeds = data.get("feeds", {}) or {}

    if HTB_FILE.exists():
        hdata = json.loads(HTB_FILE.read_text(encoding="utf-8"))
        for r in hdata.get("items", [])[:35]:
            sym = r["ticker"].upper()
            name = r.get("name", sym)
            if NOISE_NAME_RE.search(name):
                continue
            cands.setdefault(sym, {"ticker": sym, "name": name, "regsho_days": regsho_days.get(sym, 0)})

    # 공시 플래그 매핑
    form4_p = {x.get("ticker", "").upper() for x in sec_feeds.get("form4", []) if x.get("tx_code") == "P"}
    sc13d = {x.get("ticker", "").upper() for x in sec_feeds.get("sc13", []) if "13D" in str(x.get("form", ""))}
    dilution = {x.get("ticker", "").upper() for x in sec_feeds.get("news_sec", []) if x.get("category") == "희석주의"}

    for sym, info in cands.items():
        info["has_insider_buy"] = sym in form4_p
        info["has_13d"] = sym in sc13d
        info["has_dilution"] = sym in dilution
    return cands


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    candidates = collect_candidates()
    target_syms = list(candidates.keys())[:MAX_CANDIDATES]
    finra_hist = update_finra_history(set(target_syms))

    results: List[Dict[str, Any]] = []
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        print("[INFO] yfinance 미설치 — data/accumulation_latest.json 스킵")
        return

    if target_syms:
        df = yf.download(target_syms, period="3mo", interval="1d", progress=False, auto_adjust=True, group_by="ticker")
    else:
        df = None

    for sym in target_syms:
        info = candidates[sym]
        try:
            sub = df[sym][["Close", "High", "Low", "Volume"]].dropna() if len(target_syms) > 1 else df[["Close", "High", "Low", "Volume"]].dropna()
            if len(sub) < 12:
                continue
            closes = [float(x) for x in sub["Close"].tolist()]
            highs = [float(x) for x in sub["High"].tolist()]
            lows = [float(x) for x in sub["Low"].tolist()]
            vols = [float(x) for x in sub["Volume"].tolist()]

            last_c, prev_c = closes[-1], closes[-2]
            last_vol = vols[-1]
            dollar_vol_today = last_c * last_vol
            if dollar_vol_today < MIN_DOLLAR_VOL:
                continue

            prev10_sum = sum(vols[-11:-1])
            vol_vs_10d_sum = round(last_vol / prev10_sum, 2) if prev10_sum > 0 else 0.0
            price_chg_1d = round(((last_c / prev_c) - 1) * 100, 2) if prev_c > 0 else 0.0
            c20 = closes[-21] if len(closes) >= 21 else closes[0]
            price_chg_20d = round(((last_c / c20) - 1) * 100, 2) if c20 > 0 else 0.0

            dvols = [c * v for c, v in zip(closes, vols)]
            dv5 = sum(dvols[-5:]) / min(5, len(dvols))
            dv20 = sum(dvols[-20:]) / min(20, len(dvols))
            dollar_vol_ratio = round(dv5 / dv20, 2) if dv20 > 0 else 1.0

            hi_w, lo_w = max(highs[-60:]), min(lows[-60:])
            range_pos_pct = round(((last_c - lo_w) / (hi_w - lo_w)) * 100, 1) if hi_w > lo_w else 50.0

            # OBV 20일 기울기
            obv = [0.0]
            for i in range(1, len(closes)):
                delta = vols[i] if closes[i] > closes[i - 1] else (-vols[i] if closes[i] < closes[i - 1] else 0.0)
                obv.append(obv[-1] + delta)
            obv_diff = obv[-1] - (obv[-20] if len(obv) >= 20 else obv[0])
            obv_trend = "상승 다이버전스" if obv_diff > 0 and price_chg_20d <= 5 else ("유지" if obv_diff >= 0 else "하락")

            dp = calc_dp_metrics(finra_hist.get(sym, []))
            hidden_accum = (price_chg_20d <= 3.0) and (dp["dp_zscore"] > 0.5)

            scored = score_candidate({
                "ticker": sym,
                "name": info["name"],
                "price": round(last_c, 2),
                "price_chg_1d": price_chg_1d,
                "price_chg_20d": price_chg_20d,
                "dollar_vol_today": round(dollar_vol_today),
                "dollar_vol_ratio": dollar_vol_ratio,
                "vol_vs_10d_sum": vol_vs_10d_sum,
                "range_pos_pct": range_pos_pct,
                "obv_trend": obv_trend,
                "dp_recent": dp["dp_recent"],
                "dp_avg20": dp["dp_avg20"],
                "dp_zscore": dp["dp_zscore"],
                "hidden_accum": hidden_accum,
                "regsho_days": info["regsho_days"],
                "has_insider_buy": info["has_insider_buy"],
                "has_13d": info["has_13d"],
                "has_dilution": info["has_dilution"],
            })
            results.append(scored)
        except Exception:
            continue

    results.sort(key=lambda x: (-x["total_score"], -x["vol_vs_10d_sum"]))
    updated_kst = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    ACCUM_OUT_FILE.write_text(
        json.dumps({"updated_at_kst": updated_kst, "min_dollar_vol": MIN_DOLLAR_VOL, "items": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[OK] {ACCUM_OUT_FILE} 저장 완료 ({len(results)}종목)")


if __name__ == "__main__":
    main()
