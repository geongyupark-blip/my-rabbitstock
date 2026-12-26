#!/usr/bin/env python3
"""
scripts/fetch_htb_fast.py
IBKR 공개 FTP(ftp2.interactivebrokers.com / shortstock)에서 usa.txt를 빠르게 내려받아
대차이자율(CTB Fee Rate) 상위 150개 HTB(빌리기 어려운 종목) 리스트를 data/htb_latest.json에 저장합니다.
- 선택적으로 yfinance 배치 조회(period="1mo")를 통해 최근 14거래일 일별 시세(종가, 등락률, 거래량, 거래대금) 및
  USD/KRW 환율(KRW=X)을 병합합니다.
"""
from __future__ import annotations

import datetime as dt
import ftplib
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, List

DATA_DIR = Path("data")
HTB_LATEST_FILE = DATA_DIR / "htb_latest.json"
DAILY_LATEST_FILE = DATA_DIR / "latest.json"

IBKR_HOST = "ftp2.interactivebrokers.com"
IBKR_USER = "shortstock"
IBKR_PASS = ""
IBKR_FILE = "usa.txt"

TOP_N = int(os.environ.get("HTB_TOP_N", "150"))
ENABLE_YF_DAILY = os.environ.get("ENABLE_YF_DAILY", "true").lower() == "true"
YF_DAILY_LIMIT = int(os.environ.get("YF_DAILY_LIMIT", "50"))
ENABLE_YF_ENRICH = os.environ.get("ENABLE_YF_ENRICH", "false").lower() == "true"
KST = dt.timezone(dt.timedelta(hours=9))


def fetch_ibkr_usa_txt() -> str:
    buf = io.BytesIO()
    with ftplib.FTP(IBKR_HOST, timeout=25) as ftp:
        ftp.login(IBKR_USER, IBKR_PASS)
        ftp.retrbinary(f"RETR {IBKR_FILE}", buf.write)
    return buf.getvalue().decode("utf-8", errors="ignore")


def parse_ibkr_shortstock(raw_text: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        if len(parts) < 8:
            continue
        ticker = parts[0].strip().upper()
        name = parts[2].strip() or ticker
        rebate_s = parts[5].strip()
        fee_s = parts[6].strip()
        avail_s = parts[7].strip()
        if not ticker or fee_s in ("", "NA", "N/A"):
            continue
        try:
            fee_rate = float(fee_s)
        except ValueError:
            continue
        if fee_rate <= 0:
            continue
        try:
            rebate_rate = float(rebate_s) if rebate_s not in ("", "NA", "N/A") else None
        except ValueError:
            rebate_rate = None
        if avail_s.startswith(">"):
            avail = int(avail_s[1:].replace(",", "") or 0)
        else:
            try:
                avail = int(float(avail_s.replace(",", "") or 0))
            except ValueError:
                avail = 0
        items.append({
            "ticker": ticker,
            "name": name,
            "ctb_pct": round(fee_rate, 2),
            "rebate_pct": round(rebate_rate, 2) if rebate_rate is not None else None,
            "rebate_estimated": rebate_rate is None,
            "available": avail,
            "short_interest_pct": None,
            "short_volume_pct": None,
            "dtc": None,
            "daily_history": [],
        })
    items.sort(key=lambda x: (-x["ctb_pct"], x["available"], x["ticker"]))
    return items[:TOP_N]


def load_cached_finra_short_vol() -> Dict[str, float]:
    if not DAILY_LATEST_FILE.exists():
        return {}
    try:
        data = json.loads(DAILY_LATEST_FILE.read_text(encoding="utf-8"))
        sv_map = data.get("finra_short_volume", {}) or {}
        return {
            sym.upper(): float(v["short_ratio_pct"])
            for sym, v in sv_map.items()
            if isinstance(v, dict) and v.get("short_ratio_pct") is not None
        }
    except Exception:
        return {}


def enrich_daily_history_yfinance(items: List[Dict[str, Any]]) -> float:
    """yfinance 배치 다운로드로 최근 14거래일 일별 시세 및 USD/KRW 환율(KRW=X) 수집."""
    fx_rate = 1380.0
    if not ENABLE_YF_DAILY or not items:
        return fx_rate
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        print("[INFO] yfinance 미설치 — 일별 시세 수집 건너뜀")
        return fx_rate

    target_syms = [r["ticker"] for r in items[:YF_DAILY_LIMIT]]
    all_syms = list(dict.fromkeys(["KRW=X"] + target_syms))
    try:
        df = yf.download(all_syms, period="1mo", interval="1d", progress=False, auto_adjust=False, group_by="ticker")
    except Exception as exc:
        print(f"[WARN] yfinance 배치 다운로드 실패: {exc}")
        return fx_rate

    # FX 환율 추출
    try:
        fx_close = df["KRW=X"]["Close"].dropna()
        if len(fx_close) > 0:
            fx_rate = round(float(fx_close.iloc[-1]), 2)
    except Exception:
        pass

    count = 0
    for row in items[:YF_DAILY_LIMIT]:
        sym = row["ticker"]
        try:
            sub = df[sym][["Close", "Volume"]].dropna()
            if len(sub) < 1:
                continue
            closes = sub["Close"].tolist()
            vols = sub["Volume"].tolist()
            dates = [d.strftime("%m.%d") for d in sub.index]
            history_rows: List[Dict[str, Any]] = []
            for i in range(len(sub)):
                c = float(closes[i])
                v = int(vols[i])
                prev_c = float(closes[i - 1]) if i > 0 else c
                chg_pct = ((c / prev_c) - 1) * 100 if prev_c > 0 and i > 0 else 0.0
                val_usd = c * v
                history_rows.append({
                    "date": dates[i],
                    "close_usd": round(c, 4),
                    "close_krw": round(c * fx_rate),
                    "chg_pct": round(chg_pct, 2),
                    "vol": v,
                    "val_usd": round(val_usd, 2),
                    "val_krw": round(val_usd * fx_rate),
                })
            # 최신 날짜가 위로 오도록 역순 저장 (최근 14거래일)
            row["daily_history"] = list(reversed(history_rows[-14:]))
            if row["daily_history"]:
                row["price"] = f"${row['daily_history'][0]['close_usd']:.2f}"
            count += 1
        except Exception:
            continue
    print(f"[OK] yfinance 2주 일별 시세 병합: {count}종목 (USD/KRW={fx_rate})")
    return fx_rate


def maybe_enrich_yfinance(items: List[Dict[str, Any]], limit: int = 25) -> None:
    if not ENABLE_YF_ENRICH:
        return
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        return
    for row in items[:limit]:
        try:
            info = yf.Ticker(row["ticker"]).info or {}
            si = info.get("shortPercentOfFloat")
            sr = info.get("shortRatio")
            if si is not None:
                row["short_interest_pct"] = round(float(si) * 100, 2)
            if sr is not None:
                row["dtc"] = round(float(sr), 2)
        except Exception:
            continue


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    raw = fetch_ibkr_usa_txt()
    items = parse_ibkr_shortstock(raw)

    finra_sv = load_cached_finra_short_vol()
    for row in items:
        if row["ticker"] in finra_sv:
            row["short_volume_pct"] = finra_sv[row["ticker"]]

    fx_rate = enrich_daily_history_yfinance(items)
    maybe_enrich_yfinance(items)

    updated_kst = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    payload = {
        "updated_at_kst": updated_kst,
        "source": "IBKR public shortstock FTP (usa.txt)",
        "fx_usd_krw": fx_rate,
        "total": len(items),
        "items": items,
    }
    HTB_LATEST_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {HTB_LATEST_FILE} 저장 완료 (상위 {len(items)}종목, {updated_kst})")


if __name__ == "__main__":
    main()
