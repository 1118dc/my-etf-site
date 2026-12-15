import re
import time
from typing import Any

import requests

ISSUER_NAME = "聯博投信"
API_BASE = "https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Origin": "https://www.abfunds.com.tw",
    "Referer": "https://www.abfunds.com.tw/",
}

SKIP_CATEGORY_KEYWORDS = ("cash", "repo", "rp", "currency", "fx")


def _to_float(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("%", "").strip()
    if not s or s in ("-", "--", "N/A"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _parse_date(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m2:
        return f"{m2.group(3)}-{int(m2.group(1)):02d}-{int(m2.group(2)):02d}"
    return ""


def _normalize_code(raw_code: str, raw_name: str) -> str:
    code = (raw_code or "").strip().upper()
    if not code:
        return (raw_name or "").strip()
    # 若台股代號帶 Bloomberg 後綴（如 "2330 TT" / "2330 TW"），還原為純代號以對接盤後股價
    m = re.match(r"^(\d{4,6}[A-Z]?)\s+(?:TT|TW)$", code)
    if m:
        return m.group(1)
    return code


def _parse_holdings(
    sections: list[dict[str, Any]], aum_twd: float
) -> tuple[dict[str, dict[str, Any]], str]:
    holdings: dict[str, dict[str, Any]] = {}
    fallback_date = ""

    for sec in sections or []:
        cat = str(sec.get("holdingCategory") or "").lower()
        if any(k in cat for k in SKIP_CATEGORY_KEYWORDS):
            continue

        if not fallback_date:
            fallback_date = _parse_date(sec.get("asOfDate"))

        for row in sec.get("holdings") or []:
            raw_code = str(row.get("holdingCode") or "").strip()
            raw_name = str(row.get("holding") or "").strip()
            code = _normalize_code(raw_code, raw_name)
            if not code:
                continue

            name = raw_name or code
            shares = _to_float(row.get("holdingShares"))
            weight = _to_float(row.get("holdingPerc"))
            amount = round(aum_twd * weight / 100.0, 2) if (aum_twd > 0 and weight != 0.0) else 0.0

            if code in holdings:
                holdings[code]["shares"] = round(holdings[code]["shares"] + shares, 4)
                holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight, 4)
            else:
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

    return holdings, fallback_date


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER_NAME}] 開始自動探索官網全部 ETF...")
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        r = session.get(f"{API_BASE}/etf", timeout=20)
        r.raise_for_status()
        etfs = (r.json() or {}).get("etfs") or []
    except Exception as e:
        print(f"  [ERR] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []

    for item in etfs:
        info = item.get("fundInfo") or {}
        isin = str(info.get("isin") or "").strip()
        etf_code = str(info.get("fundNumber") or "").strip().upper()
        if not isin or not etf_code:
            continue

        etf_name = str(info.get("fundShortName") or info.get("fundName") or etf_code).strip()
        fund_type = str(info.get("fundType") or "").lower()
        is_active = (
            "active" in fund_type
            or etf_code.endswith(("A", "D"))
            or ("主動" in etf_name)
            or ("主動" in str(info.get("fundName") or ""))
        )
        category = "active" if is_active else "passive"

        # 1. 取 /basket（含規模 AUM 與基準日）
        aum_twd = 0.0
        data_date = ""
        try:
            rb = session.get(f"{API_BASE}/{isin}/basket", timeout=20)
            rb.raise_for_status()
            basket = rb.json() or {}
            aum_twd = _to_float(basket.get("aum"))
            data_date = _parse_date(basket.get("asOfDate")) or _parse_date(basket.get("navAsOfDate"))
        except Exception as e:
            print(f"  [WARN] {etf_code} 取得 basket 失敗: {e}")

        # 2. 取 /holdings（完整成分明細）
        try:
            rh = session.get(f"{API_BASE}/{isin}/holdings", timeout=25)
            rh.raise_for_status()
            hd = rh.json() or {}
        except Exception as e:
            print(f"  [WARN] {etf_code} 取得 holdings 失敗: {e}")
            continue

        holdings, hd_date = _parse_holdings(hd.get("domesticHoldings") or [], aum_twd)
        data_date = data_date or hd_date
        aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

        if not data_date or not holdings:
            print(f"  [SKIP] {etf_code} {etf_name} 無有效日期或成分資料")
            continue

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
            f"  [OK] {etf_code} {etf_name} | 日期={data_date} | 規模={aum_bn:.2f}億 | 成分={len(holdings)} 檔"
        )
        time.sleep(0.2)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    print("總計:", len(data))