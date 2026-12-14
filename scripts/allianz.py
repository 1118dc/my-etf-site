import re
import time
from typing import Any
from urllib.parse import unquote

import requests

ISSUER_NAME = "安聯投信"
API_BASE = "https://etf.allianzgi.com.tw/webapi/api"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Origin": "https://etf.allianzgi.com.tw",
    "Referer": "https://etf.allianzgi.com.tw/list-trade",
}

HOLDING_TABLE_KEYWORDS = ("股票", "債券", "期貨", "基金", "ETF")
SKIP_TABLE_KEYWORDS = ("附買回", "附條件", "持債特性", "現金")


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
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(val).strip())
    if not m:
        return ""
    dt = m.group(1)
    return "" if dt.startswith("1900") else dt


def _find_col(cols: list[str], keywords: tuple[str, ...]) -> int | None:
    for idx, name in enumerate(cols):
        if any(k in name for k in keywords):
            return idx
    return None


def _parse_holdings(
    tables: list[dict[str, Any]], aum_twd: float
) -> dict[str, dict[str, Any]]:
    holdings: dict[str, dict[str, Any]] = {}

    for tb in tables or []:
        title = str(tb.get("TableTitle") or "").strip()
        if any(k in title for k in SKIP_TABLE_KEYWORDS):
            continue
        if not any(k in title for k in HOLDING_TABLE_KEYWORDS):
            continue

        cols = [str(c.get("Name") or "").strip() for c in (tb.get("Columns") or [])]
        idx_code = _find_col(cols, ("代號",))
        idx_name = _find_col(cols, ("名稱",))
        idx_qty = _find_col(cols, ("股數", "面額", "口數", "單位數", "數量"))
        idx_weight = _find_col(cols, ("權重", "比例"))
        idx_ym = _find_col(cols, ("契約", "年月", "到期"))

        if idx_code is None or idx_qty is None:
            continue

        is_future = "期貨" in title
        for row in tb.get("Rows") or []:
            if not isinstance(row, list) or len(row) <= max(idx_code, idx_qty):
                continue

            raw_code = str(row[idx_code] or "").strip()
            raw_name = (
                str(row[idx_name] or "").strip()
                if (idx_name is not None and idx_name < len(row))
                else ""
            )
            if not raw_code and not raw_name:
                continue

            shares = _to_float(row[idx_qty])
            weight = (
                _to_float(row[idx_weight])
                if (idx_weight is not None and idx_weight < len(row))
                else 0.0
            )

            if is_future and idx_ym is not None and idx_ym < len(row) and str(row[idx_ym] or "").strip():
                ym = str(row[idx_ym]).strip()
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
        rt = session.get(f"{API_BASE}/AntiForgery/GetAntiForgeryToken", timeout=15)
        rt.raise_for_status()
        token = unquote(session.cookies.get("X-XSRF-TOKEN") or "")
        if token:
            session.headers["X-XSRF-TOKEN"] = token
    except Exception as e:
        print(f"  [ERR] 無法取得 AntiForgeryToken: {e}")
        return []

    try:
        r = session.post(
            f"{API_BASE}/Category/GetFundDropdownOptions",
            json={"TypeID": -1, "IsAddAllOption": False},
            timeout=20,
        )
        r.raise_for_status()
        entries = (r.json() or {}).get("Entries") or []
    except Exception as e:
        print(f"  [ERR] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []

    for item in entries:
        fund_no = str(item.get("FundNo") or "").strip()
        etf_code = str(item.get("SecuritiesCode") or "").strip().upper()
        if not fund_no or not etf_code:
            continue

        etf_name = str(item.get("FundShortName") or item.get("FundFullName") or etf_code).strip()
        is_active = etf_code.endswith("A") or ("主動" in etf_name) or ("主動" in str(item.get("FundFullName") or ""))
        category = "active" if is_active else "passive"

        try:
            tr = session.post(
                f"{API_BASE}/Fund/GetFundTradeInfo",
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