# -*- coding: utf-8 -*-
"""
富蘭克林華美投信 (FT) ETF 持股爬蟲（自動探索全部 ETF）
來源：
  - 全清單：GET https://www.ftft.com.tw/official/api/etf
  - 單檔明細：GET https://www.ftft.com.tw/official/api/etf/shares/{FundID}
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

ISSUER = "富蘭克林華美投信"
LIST_URL = "https://www.ftft.com.tw/official/api/etf"
DETAIL_URL = "https://www.ftft.com.tw/official/api/etf/shares/{fund_id}"
TZ_TW = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.ftft.com.tw/etf/product/",
}


def _parse_num(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^0-9.\-]", "", str(val))
    try:
        return float(s) if s and s not in ("-", ".") else 0.0
    except ValueError:
        return 0.0


def _clean_etf_name(name: str) -> str:
    name = str(name or "").replace("\r", "").replace("\n", "")
    name = re.sub(
        r"[（(][^()（）]*(?:本基金|配息|收益平準金|非投資等級|不保證|非屬環境)[^()（）]*[)）]",
        "",
        name,
    )
    name = re.sub(r"證券投資信託基金$", "", name).strip()
    name = re.sub(r"ETF基金$", "ETF", name).strip()
    return re.sub(r"\s+", " ", name).strip()


def _parse_tw_date(raw: str) -> str:
    """將 UTC ISO 時間（如 2026-12-10T16:00:00Z）轉為台灣日期 YYYY-MM-DD。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "T" in s:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(TZ_TW)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _fetch_single_etf(session: requests.Session, fund_id: str) -> dict[str, Any] | None:
    try:
        resp = session.get(DETAIL_URL.format(fund_id=fund_id), headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return None
        d = resp.json()
    except Exception as e:
        print(f"  [WARN] FundID={fund_id} 讀取失敗: {e}")
        return None

    if not isinstance(d, dict):
        return None

    etf_code = str(d.get("StockCode") or "").strip().upper()
    if not etf_code:
        return None

    etf_name = _clean_etf_name(d.get("FundName") or etf_code)
    data_date = _parse_tw_date(d.get("AssetDate") or "")
    if not data_date:
        return None

    aum_twd = _parse_num(d.get("FundNetAssetValue"))
    holdings: dict[str, dict[str, Any]] = {}

    # 1. 股票／ETF 成分 (Secs / Equities / ETFs)
    for key in ("Secs", "Equities", "ETFs"):
        for item in d.get(key) or []:
            code = str(item.get("SecuritiesCode") or item.get("Code") or "").strip().upper()
            code = re.sub(r"\s+TT$", "", code)
            name = str(item.get("SecuritiesName") or item.get("Name") or code).strip()
            shares = _parse_num(item.get("Shares"))
            amount = _parse_num(item.get("MarketValue"))
            weight = _parse_num(item.get("WeightingPercentage") or item.get("Weighting"))
            if not code or (shares == 0 and amount == 0 and weight == 0):
                continue
            holdings[code] = {
                "name": name or code,
                "shares": shares,
                "amount": round(amount, 2),
                "weight": round(weight, 4),
            }

    # 2. 債券成分 (Bonds)
    for item in d.get("Bonds") or []:
        code = str(item.get("BondCode") or "").strip().upper()
        name = str(item.get("BondName") or code).strip()
        face_val = _parse_num(item.get("ParValue"))
        amount = _parse_num(item.get("MarketValue"))
        weight = _parse_num(item.get("WeightingPercentage") or item.get("Weighting"))
        if not code or (face_val == 0 and amount == 0 and weight == 0):
            continue
        holdings[code] = {
            "name": name or code,
            "shares": face_val,
            "amount": round(amount, 2),
            "weight": round(weight, 4),
        }

    # 3. 期貨成分 (Futs / Futures)
    for key in ("Futs", "Futures"):
        for item in d.get(key) or []:
            fcode = str(item.get("FutCode") or "").strip().upper()
            fname = str(item.get("FutName") or fcode).strip()
            cdate = str(item.get("ContractDate") or "").strip()
            lots = _parse_num(item.get("Lot"))
            weight = _parse_num(item.get("WeightingPercentage") or item.get("Weighting"))
            if not (fcode or fname) or (lots == 0 and weight == 0):
                continue
            cdate_clean = re.sub(r"[^0-9]", "", cdate)
            code = f"FUT_{fcode or fname}_{cdate_clean}".strip("_")
            est_amt = round(aum_twd * weight / 100.0, 2) if (aum_twd > 0 and weight > 0) else 0.0
            holdings[code] = {
                "name": f"{fname} {cdate}".strip(),
                "shares": lots,
                "amount": est_amt,
                "weight": round(weight, 4),
            }

    if not holdings:
        return None

    category = "active" if (etf_code.endswith("A") or "主動" in etf_name) else "passive"

    return {
        "etf_code": etf_code,
        "etf_name": etf_name,
        "issuer": ISSUER,
        "category": category,
        "data_date": data_date,
        "aum_bn": round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0,
        "holdings": holdings,
    }


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER}] 開始自動探索官網全部 ETF...")
    session = requests.Session()
    try:
        resp = session.get(LIST_URL, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        items = resp.json()
    except Exception as e:
        print(f"  [WARN] {ISSUER} 清單抓取失敗: {e}")
        return []

    fund_ids: list[str] = []
    seen_ids: set[str] = set()
    for it in items if isinstance(items, list) else []:
        fid = str(it.get("FundID") or "").strip()
        if fid and fid not in seen_ids:
            seen_ids.add(fid)
            fund_ids.append(fid)

    records: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for fid in fund_ids:
        rec = _fetch_single_etf(session, fid)
        if not rec or rec["etf_code"] in seen_codes:
            continue
        seen_codes.add(rec["etf_code"])
        records.append(rec)
        print(
            f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
            f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | 成分={len(rec['holdings'])} 檔"
        )

    records.sort(key=lambda x: x["etf_code"])
    print(f"[{ISSUER}] 完成，共 {len(records)} 檔 ETF。")
    return records


if __name__ == "__main__":
    data = fetch_all_etfs()
    print("總計:", len(data))