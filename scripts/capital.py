import time
from typing import Any

import requests

ITEMS_URL = "https://www.capitalfund.com.tw/CFWeb/api/etf/items"
BUYBACK_URL = "https://www.capitalfund.com.tw/CFWeb/api/etf/buyback"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.capitalfund.com.tw/etf/transaction/buyback",
}


def discover_etfs() -> list[dict[str, str]]:
    """自動取得群益投信全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = requests.post(ITEMS_URL, headers=HEADERS, json={}, timeout=20)
    resp.raise_for_status()
    rows = resp.json().get("data") or []
    print(f"[群益投信] 自動掃描到 {len(rows)} 檔 ETF")
    return rows


def fetch_single_etf(fund_no: str) -> dict[str, Any] | None:
    """抓取單檔群益 ETF 的官方資料日、淨資產規模與股票／債券／期貨明細。"""
    resp = requests.post(
        BUYBACK_URL,
        headers=HEADERS,
        json={"fundId": str(fund_no), "date": None},
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json().get("data") or {}
    pcf = payload.get("pcf") or {}

    data_date = str(pcf.get("date2") or pcf.get("date1") or "").strip()[:10]
    nav = float(pcf.get("nav") or 0.0)
    if not data_date or nav <= 0:
        return None

    aum_bn = round(nav / 1e8, 2)
    holdings: dict[str, dict[str, Any]] = {}

    # 1. 優先讀取股票明細（stocks）
    for s in payload.get("stocks") or []:
        code = str(s.get("stocNo") or "").strip()
        shares = float(s.get("share") or 0.0)
        weight = float(s.get("weight") or s.get("weightRound") or 0.0)
        if not code or (shares == 0 and weight == 0):
            continue
        holdings[code] = {
            "name": str(s.get("stocName") or code).strip(),
            "shares": shares,
            "amount": nav * (weight / 100.0),
            "weight": round(weight, 2),
        }

    # 2. 若為債券型 ETF（無 stocks），改讀 bonds
    if not holdings:
        for b in payload.get("bonds") or []:
            code = str(b.get("bondNo") or b.get("stocNo") or b.get("isin") or b.get("code") or "").strip()
            shares = float(b.get("share") or b.get("parValue") or b.get("amount") or 0.0)
            weight = float(b.get("weight") or b.get("weightRound") or 0.0)
            if not code or (shares == 0 and weight == 0):
                continue
            holdings[code] = {
                "name": str(b.get("bondName") or b.get("stocName") or b.get("name") or code).strip(),
                "shares": shares,
                "amount": nav * (weight / 100.0),
                "weight": round(weight, 2),
            }

    # 3. 讀取期貨明細（futures，如 00685L 正2 / 00686R 反1）
    for f in payload.get("futures") or []:
        code = str(f.get("txEname") or f.get("txDesc") or "").strip()
        lot = float(f.get("lot") or f.get("lotRound") or 0.0)
        weight = float(f.get("weight") or f.get("weightRound") or 0.0)
        if not code or (lot == 0 and weight == 0):
            continue
        holdings[code] = {
            "name": str(f.get("txDesc") or code).strip(),
            "shares": lot,
            "amount": nav * (weight / 100.0),
            "weight": round(weight, 2),
        }

    if not holdings:
        return None

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳群益投信所有 ETF 的標準化清單。"""
    results: list[dict[str, Any]] = []
    for item in discover_etfs():
        fund_no = str(item.get("fundNo") or "").strip()
        etf_code = str(item.get("stockNo") or "").strip()
        etf_name = str(item.get("shortName") or etf_code).strip()
        if not fund_no or not etf_code:
            continue

        try:
            data = fetch_single_etf(fund_no)
            time.sleep(0.6)
            if not data:
                continue
            category = "active" if (etf_code.endswith("A") or "主動" in etf_name) else "passive"
            results.append({
                "etf_code": etf_code,
                "etf_name": etf_name,
                "issuer": "群益投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[群益投信] {etf_code} 抓取異常，略過：{exc}")
    return results