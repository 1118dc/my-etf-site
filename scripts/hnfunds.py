import re
import time
from typing import Any

import requests

ISSUER_NAME = "華南永昌投信"
API_BASE = "https://www.hnfunds.com.tw/WEB_API/HN_OW_PROD"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept-Language": "zh-TW",
    "Client_Id": "WFPAPIPublicClient",
    "Origin": "https://www.hnfunds.com.tw",
    "Referer": "https://www.hnfunds.com.tw/etf/trading-info/redemption-list/",
}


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


def _clean_name(name: str) -> str:
    cleaned = re.sub(r"[\(（][^\)）]*(?:本基金|配息|收益平準金|高風險|無保證)[^\)）]*[\)）]", "", name or "")
    cleaned = re.sub(r"證券投資信託基金$|ETF基金$", "ETF", cleaned.strip())
    return cleaned.strip()


def _parse_holdings(data: dict[str, Any], aum_twd: float) -> dict[str, dict[str, Any]]:
    holdings: dict[str, dict[str, Any]] = {}

    def _add(code: str, name: str, shares: float, weight_pct: float, amount: float) -> None:
        if not code:
            return
        if code in holdings:
            holdings[code]["shares"] = round(holdings[code]["shares"] + shares, 4)
            holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
            holdings[code]["weight"] = round(holdings[code]["weight"] + weight_pct, 4)
        else:
            holdings[code] = {
                "name": name or code,
                "shares": shares,
                "amount": amount,
                "weight": round(weight_pct, 4),
            }

    # 1. 股票成分
    for row in data.get("StockList") or []:
        code = str(row.get("StockNo") or "").strip()
        name = str(row.get("StockName") or "").strip()
        shares = _to_float(row.get("Share"))
        raw_w = _to_float(row.get("Weight"))
        weight_pct = raw_w * 100.0 if 0 < raw_w <= 1.0 else raw_w
        amount = round(aum_twd * weight_pct / 100.0, 2) if (aum_twd > 0 and weight_pct > 0) else 0.0
        _add(code, name, shares, weight_pct, amount)

    # 2. 債券成分（預留支援未來債券 ETF）
    for row in data.get("Bonds") or []:
        code = str(row.get("BondNo") or row.get("BondID") or row.get("BondCode") or row.get("ISIN") or "").strip()
        name = str(row.get("BondName") or "").strip()
        shares = _to_float(row.get("ParValue") or row.get("FaceValue") or row.get("Share") or row.get("Amt"))
        raw_w = _to_float(row.get("Weight"))
        weight_pct = raw_w * 100.0 if 0 < raw_w <= 1.0 else raw_w
        amount = _to_float(row.get("MarketValue") or row.get("BondAmt"))
        if amount <= 0 and aum_twd > 0 and weight_pct > 0:
            amount = round(aum_twd * weight_pct / 100.0, 2)
        _add(code, name, shares, weight_pct, amount)

    # 3. 期貨成分
    for row in data.get("Futures") or []:
        tx_id = str(row.get("TxID") or "").strip()
        ym = str(row.get("FutureYM") or "").strip()
        tx_name = str(row.get("TxName") or "").strip()
        code = f"{tx_id}_{ym}" if (tx_id and ym) else tx_id
        name = f"{tx_name} ({ym})" if (tx_name and ym) else (tx_name or code)
        lots = _to_float(row.get("Lot"))
        raw_w = _to_float(row.get("Weight"))
        weight_pct = raw_w * 100.0 if 0 < raw_w <= 1.0 else raw_w
        amount = _to_float(row.get("LotAmt"))
        if amount <= 0 and aum_twd > 0 and weight_pct > 0:
            amount = round(aum_twd * weight_pct / 100.0, 2)
        _add(code, name, lots, weight_pct, amount)

    return holdings


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER_NAME}] 開始自動探索官網全部 ETF...")
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        r_auth = session.post(f"{API_BASE}/Auth/SysLogin", json={}, timeout=15)
        r_auth.raise_for_status()
        token = (r_auth.json() or {}).get("access_token") or ""
        if not token:
            print("  [ERR] SysLogin 未取得 access_token")
            return []
        session.headers["Authorization"] = f"Bearer {token}"
    except Exception as e:
        print(f"  [ERR] SysLogin 失敗: {e}")
        return []

    time.sleep(0.35)

    try:
        r_list = session.post(
            f"{API_BASE}/ETF/FundList",
            json={"PageDisplayCount": 999, "PageNo": 1},
            timeout=20,
        )
        r_list.raise_for_status()
        fund_list = ((r_list.json() or {}).get("Data") or {}).get("FundList") or []
    except Exception as e:
        print(f"  [ERR] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []

    for item in fund_list:
        etf_code = str(item.get("ETFID") or "").strip().upper()
        if not etf_code or etf_code == "ALL FUNDS":
            continue

        time.sleep(0.35)
        try:
            rb = session.post(
                f"{API_BASE}/ETF/BuyBack",
                json={"ETFID": etf_code, "DataDate": ""},
                timeout=20,
            )
            rb.raise_for_status()
            bd = (rb.json() or {}).get("Data") or {}
        except Exception as e:
            print(f"  [WARN] {etf_code} 取得 PCF 失敗: {e}")
            continue

        pcf = bd.get("Pcf") or {}
        data_date = (
            _parse_iso_date(pcf.get("BalDate"))
            or _parse_iso_date(pcf.get("PreDataDate"))
            or _parse_iso_date(bd.get("DataDate"))
        )
        aum_twd = _to_float(pcf.get("FundSize"))
        aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0
        holdings = _parse_holdings(bd, aum_twd)

        raw_name = str(item.get("FundName") or bd.get("FundName") or etf_code)
        etf_name = _clean_name(raw_name) or etf_code
        is_active = etf_code.endswith("A") or ("主動" in raw_name)
        category = "active" if is_active else "passive"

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

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    print("總計:", len(data))