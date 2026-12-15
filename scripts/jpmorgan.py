# -*- coding: utf-8 -*-
"""
摩根投信 (J.P. Morgan Asset Management) ETF 成分股爬蟲模組
自動從官網 fund-explorer API 探索全部台灣 ETF，並抓取 product-data PCF 成分股與權重。
"""

import re
import time
from typing import Any

import requests

ISSUER_NAME = "摩根投信"

BASE_URL = "https://am.jpmorgan.com"
EXPLORER_API = f"{BASE_URL}/FundsMarketingHandler/fund-explorer"
PRODUCT_DATA_API = f"{BASE_URL}/FundsMarketingHandler/product-data"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": f"{BASE_URL}/tw/zh/asset-management/twetf/funds/inav/",
}

PCF_SECTIONS = (
    "pcfEquityHoldings",
    "pcfBondHoldings",
    "pcfFutureHoldings",
    "pcfOptionsHoldings",
    "pcfOthersHoldings",
)


def _to_float(val: Any) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("%", "").strip()
    if not s or s in {"-", "--", "N/A", "null", "None"}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _normalize_date(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip()
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _clean_code(ticker: Any, isin: Any, sec_id: Any) -> str:
    code = str(ticker or "").strip()
    if code:
        # 僅清理台股可能附帶的 TT/TW 後綴（例如 "2330 TT" -> "2330"）
        m = re.match(r"^(\d{4,6}[A-Za-z]?)\s+(?:TT|TW)$", code, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        return code
    fallback = str(isin or sec_id or "").strip()
    return fallback


def _is_cash_item(item: dict[str, Any]) -> bool:
    sec_type = str(item.get("securityType") or "").lower()
    asset_type = str(item.get("assetType") or "").lower()
    desc = str(item.get("securityDescription") or "").lower()
    if "cash" in sec_type or "cash" in asset_type:
        return True
    if any(k in desc for k in ("現金", "銀行存款", "附買回", "附條件")):
        return True
    return False


def _detect_category(etf_code: str, etf_name: str, item: dict[str, Any]) -> str:
    raw_name = str(item.get("name") or "") + " " + etf_name
    if (
        etf_code.endswith(("A", "D"))
        or "主動" in raw_name
        or "active" in raw_name.lower()
    ):
        return "active"
    return "passive"


def _fetch_etf_list(session: requests.Session) -> list[dict[str, Any]]:
    params = {
        "country": "tw",
        "role": "twetf",
        "language": "zh",
        "fundType": "etf",
    }
    resp = session.get(EXPLORER_API, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("funds") or data.get("fundList") or []
    return []


def _fetch_single_etf(
    session: requests.Session, meta: dict[str, Any]
) -> dict[str, Any] | None:
    etf_code = str(meta.get("ticker") or "").strip().upper()
    isin = str(meta.get("identifier") or "").strip()
    if not etf_code or not isin:
        return None

    etf_name = (
        str(meta.get("shareclassShortName") or "").strip()
        or str(meta.get("displayNameTranslatedName") or "").strip()
        or str(meta.get("name") or "").strip()
        or etf_code
    )
    category = _detect_category(etf_code, etf_name, meta)

    params = {
        "cusip": isin,
        "country": "tw",
        "role": "twetf",
        "language": "zh",
    }
    resp = session.get(PRODUCT_DATA_API, params=params, timeout=30)
    resp.raise_for_status()
    payload = resp.json()
    fund_data = payload.get("fundData") or {}
    holdings_root = fund_data.get("holdings") or {}

    holdings: dict[str, dict[str, Any]] = {}
    data_date = ""

    # 用於反推精準基金規模（TWD）
    pos_mv_sum = 0.0
    pos_wt_sum = 0.0

    for sec_key in PCF_SECTIONS:
        sec_obj = holdings_root.get(sec_key)
        if not isinstance(sec_obj, dict):
            continue

        if not data_date:
            data_date = _normalize_date(sec_obj.get("effectiveDate"))

        rows = sec_obj.get("data") or []
        if not isinstance(rows, list):
            continue

        for row in rows:
            if not isinstance(row, dict) or _is_cash_item(row):
                continue

            if not data_date:
                data_date = _normalize_date(row.get("navDate"))

            code = _clean_code(
                row.get("securityTicker"),
                row.get("securityIsin"),
                row.get("securityId"),
            )
            name = str(row.get("securityDescription") or "").strip() or code
            if not code:
                continue

            shares = _to_float(row.get("shares"))
            mv_base = row.get("marketValueBase")
            amount = _to_float(mv_base if mv_base is not None else row.get("marketValue"))
            weight = _to_float(row.get("marketValuePercent"))

            if shares == 0.0 and amount == 0.0 and weight == 0.0:
                continue

            if amount > 0 and weight > 0:
                pos_mv_sum += amount
                pos_wt_sum += weight

            if code in holdings:
                holdings[code]["shares"] += shares
                holdings[code]["amount"] += amount
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight, 4)
            else:
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

    if not holdings:
        return None

    if not data_date:
        sw = fund_data.get("stringValueWrapper") or {}
        data_date = (
            _normalize_date(sw.get("holdingLatestDate"))
            or _normalize_date(meta.get("navDate"))
            or _normalize_date(meta.get("fundShareclassPriceDate"))
        )

    # 計算基金規模（億元，新台幣）
    aum_twd = 0.0
    aum_obj = fund_data.get("aum") or {}
    total_asset_obj = fund_data.get("totalAsset") or {}
    for candidate in (
        aum_obj.get("netAsset"),
        aum_obj.get("value"),
        total_asset_obj.get("value"),
    ):
        val = _to_float(candidate)
        if val > 0:
            aum_twd = val
            break

    if aum_twd <= 0 and pos_mv_sum > 0 and pos_wt_sum > 0:
        aum_twd = pos_mv_sum / (pos_wt_sum / 100.0)

    aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

    return {
        "etf_code": etf_code,
        "etf_name": etf_name,
        "issuer": ISSUER_NAME,
        "category": category,
        "data_date": data_date,
        "aum_bn": aum_bn,
        "holdings": holdings,
    }


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER_NAME}] 開始自動探索官網全部 ETF...")
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        fund_list = _fetch_etf_list(session)
    except Exception as e:
        print(f"[{ISSUER_NAME}] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []
    for idx, meta in enumerate(fund_list):
        etf_code = str(meta.get("ticker") or "").strip().upper()
        try:
            rec = _fetch_single_etf(session, meta)
            if rec:
                results.append(rec)
                print(
                    f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
                    f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | "
                    f"成分={len(rec['holdings'])} 檔"
                )
            else:
                print(f"  [SKIP] {etf_code} 無成分股資料")
        except Exception as e:
            print(f"  [ERR] {etf_code} 抓取失敗: {e}")

        if idx < len(fund_list) - 1:
            time.sleep(0.25)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    if data:
        sample = data[0]
        top3 = list(sample["holdings"].items())[:3]
        print("範例前 3 檔成分:", sample["etf_code"], top3)