import re
import time
from typing import Any

import requests

ISSUER_NAME = "玉山投信"
API_BASE = "https://www.esunam.com/ETFAPI"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Origin": "https://www.esunam.com",
    "Referer": "https://www.esunam.com/ETF/etf-pcf",
}

HOLDING_TABLE_KEYWORDS = ("股票", "債券", "期貨", "基金", "ETF")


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


def _parse_iso_date(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if not m:
        return ""
    dt = m.group(1)
    return "" if dt.startswith("1900") else dt


def _extract_etf_code(detail: dict[str, Any]) -> str:
    code = str(detail.get("CSecuritiesCode") or "").strip().upper()
    if code:
        return code
    bbg = str(detail.get("CBloomberCode") or "").strip().upper()
    m = re.search(r"\b(00\d{3,4}[A-Z]?)\b", bbg)
    return m.group(1) if m else ""


def _parse_holdings(
    tables: list[dict[str, Any]], aum_twd: float
) -> dict[str, dict[str, Any]]:
    holdings: dict[str, dict[str, Any]] = {}

    for tb in tables or []:
        title = str(tb.get("TableTitle") or "").strip()
        if not any(k in title for k in HOLDING_TABLE_KEYWORDS):
            continue

        is_future = "期貨" in title
        rows = tb.get("Rows") or []
        for row in rows:
            if not isinstance(row, list) or len(row) < 4:
                continue

            raw_code = str(row[0] or "").strip()
            raw_name = str(row[1] or "").strip()
            if not raw_code and not raw_name:
                continue

            shares = _to_float(row[2])
            weight = _to_float(row[3])

            if is_future and len(row) >= 5 and str(row[4] or "").strip():
                ym = str(row[4]).strip()
                code = f"{raw_code}_{ym}"
                name = f"{raw_name} ({ym})" if raw_name else code
            else:
                code = raw_code or raw_name
                name = raw_name or raw_code

            amount = round(aum_twd * weight / 100.0, 2) if (aum_twd > 0 and weight > 0) else 0.0

            if code in holdings:
                holdings[code]["shares"] = round(holdings[code]["shares"] + shares, 4)
                holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight, 4)
            else:
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": weight,
                }

    return holdings


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER_NAME}] 開始自動探索官網全部 ETF...")
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        r = session.post(f"{API_BASE}/GetETFFundSelectList", json={"TypeID": -1}, timeout=20)
        r.raise_for_status()
        entries = (r.json() or {}).get("Entries") or []
    except Exception as e:
        print(f"  [ERR] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []

    for item in entries:
        fund_no = str(item.get("FundNo") or "").strip()
        if not fund_no:
            continue

        try:
            dr = session.post(f"{API_BASE}/GetETFFundDetail", json={"FundNo": fund_no}, timeout=20)
            dr.raise_for_status()
            detail = (dr.json() or {}).get("Entries") or {}
        except Exception as e:
            print(f"  [WARN] FundNo={fund_no} 取得基本資料失敗: {e}")
            continue

        etf_code = _extract_etf_code(detail)
        if not etf_code:
            continue

        etf_name = (
            str(detail.get("CShortName") or item.get("FundShortName") or detail.get("CFullName") or etf_code)
            .strip()
        )
        is_active = bool(detail.get("CIsActiveEtf")) or etf_code.endswith("A") or ("主動" in etf_name)
        category = "active" if is_active else "passive"

        try:
            tr = session.post(
                f"{API_BASE}/GetFundTradeInfo",
                json={"FundNo": fund_no, "Date": None},
                timeout=20,
            )
            tr.raise_for_status()
            trade = (tr.json() or {}).get("Entries") or {}
        except Exception as e:
            print(f"  [WARN] {etf_code} 取得 PCF 失敗: {e}")
            continue

        data_date = _parse_iso_date(trade.get("CNavDt")) or _parse_iso_date(trade.get("CPcfdate"))
        aum_twd = _to_float(trade.get("CAnceTotalAv"))
        aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0
        holdings = _parse_holdings(trade.get("DynamicTableData") or [], aum_twd)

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
        time.sleep(0.15)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    print("總計:", len(data))