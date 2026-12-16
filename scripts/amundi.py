"""東方匯理投信（Amundi Taiwan）ETF 每日持股自動探索與爬蟲。"""

from __future__ import annotations

import re
from typing import Any

import requests

ISSUER_NAME = "東方匯理投信"
API_URL = "https://www.amundietf.com.tw/mapi/ProductAPI/getProductsData"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.amundietf.com.tw",
    "Referer": "https://www.amundietf.com.tw/zh/individual",
}

CONTEXT = {
    "countryCode": "TWN",
    "countryName": "Taiwan",
    "googleCountryCode": "TW",
    "domainName": "www.amundietf.com.tw",
    "bcp47Code": "zh-TW",
    "languageName": "Chinese",
    "languageCode": "zh",
    "userProfileName": "RETAIL",
    "userProfileSlug": "retail",
}

CHARACTERISTICS = [
    "ISIN",
    "MNEMO",
    "FUND_NAME",
    "PRODUCT_NAME",
    "LEGAL_NAME",
    "MARKETING_NAME",
    "SHARE_NAME",
    "LABEL",
    "LONG_NAME",
    "POSITION_AS_OF_DATE",
    "AUM",
    "FUND_AUM",
]


def _parse_float(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in {"-", "--", "N/A", "null", "None"}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _clean_etf_name(raw_name: str, etf_code: str) -> str:
    name = str(raw_name or "").strip()
    if not name:
        return f"東方匯理 {etf_code}"
    # 移除常見警語括號與冗長尾綴
    name = re.sub(r"[（(][^（）()]*?(?:配息|收益平準金|本金|基金之)[^（）()]*?[）)]", "", name)
    name = re.sub(r"證券投資信託基金$", "", name).strip()
    return name or f"東方匯理 {etf_code}"


def _extract_holding_code(comp: dict[str, Any]) -> str:
    bbg = str(comp.get("bbg") or "").strip().upper()
    isin = str(comp.get("isin") or "").strip().upper()
    name = str(comp.get("name") or "").strip()

    # 若未來有台股 ETF，bbg 常見格式如 "2330 TT" 或 "2330.TW"
    m_tw = re.match(r"^(\d{4,6}[A-Z]?)(?:\s+TT|\.TW|\.TWO)$", bbg)
    if m_tw:
        return m_tw.group(1)

    if isin:
        return isin
    if bbg:
        return bbg.split()[0]
    return name


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER_NAME}] 開始自動探索官網全部 ETF...")
    payload = {
        "context": CONTEXT,
        "productType": "PRODUCT",
        "characteristics": CHARACTERISTICS,
        "composition": {
            "compositionFields": [
                "date",
                "type",
                "bbg",
                "isin",
                "name",
                "weight",
                "quantity",
                "currency",
            ]
        },
    }

    resp = requests.post(API_URL, json=payload, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    products = resp.json().get("products") or []

    results: list[dict[str, Any]] = []
    for prod in products:
        charac = prod.get("characteristics") or {}
        etf_code = str(charac.get("MNEMO") or "").strip().upper()
        if not etf_code:
            continue

        raw_name = next(
            (
                str(charac.get(k)).strip()
                for k in (
                    "MARKETING_NAME",
                    "PRODUCT_NAME",
                    "FUND_NAME",
                    "SHARE_NAME",
                    "LEGAL_NAME",
                    "LONG_NAME",
                    "LABEL",
                )
                if charac.get(k)
            ),
            "",
        )
        etf_name = _clean_etf_name(raw_name, etf_code)

        raw_date = str(charac.get("POSITION_AS_OF_DATE") or "").strip()
        m_date = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", raw_date)
        comp_rows = (prod.get("composition") or {}).get("compositionData") or []
        if not m_date and comp_rows:
            first_date = str((comp_rows[0].get("compositionCharacteristics") or {}).get("date") or "")
            m_date = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", first_date)
        if not m_date:
            continue
        data_date = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"

        aum_twd = _parse_float(charac.get("AUM")) or _parse_float(charac.get("FUND_AUM"))
        aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0

        holdings: dict[str, dict[str, Any]] = {}
        for row in comp_rows:
            c = row.get("compositionCharacteristics") or {}
            ctype = str(c.get("type") or "").strip().upper()
            if ctype in {"CASH", "CURRENCY", "FX", "CASH_EQUIVALENT"}:
                continue

            code = _extract_holding_code(c)
            if not code:
                continue

            name = str(c.get("name") or code).strip()
            shares = _parse_float(c.get("quantity"))

            # Amundi 回傳的 weight 是小數比例（例如 0.02227 = 2.227%），換算成百分比
            raw_weight = _parse_float(
                c.get("weight") if c.get("weight") is not None else row.get("weight")
            )
            weight_pct = round(raw_weight * 100.0, 4)
            amount = round(aum_twd * abs(raw_weight), 2) if aum_twd > 0 else 0.0

            if code in holdings:
                holdings[code]["shares"] += shares
                holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight_pct, 4)
            else:
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": weight_pct,
                }

        if not holdings:
            continue

        category = "active" if ("主動" in etf_name or etf_code.endswith(("A", "D"))) else "passive"
        results.append(
            {
                "etf_code": etf_code,
                "etf_name": etf_name,
                "issuer": ISSUER_NAME,
                "category": category,
                "data_date": data_date,
                "aum_bn": aum_bn,
                "holdings": holdings,
            }
        )
        print(
            f"  [OK] {etf_code} {etf_name} | 日期={data_date} | "
            f"規模={aum_bn:.2f}億 | 成分={len(holdings)} 檔"
        )

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    fetch_all_etfs()