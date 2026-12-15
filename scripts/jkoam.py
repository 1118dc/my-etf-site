# -*- coding: utf-8 -*-
"""
街口投信 (JKO Asset Management) ETF 成分股爬蟲模組
自動透過 /webapi/api/Fund/GetFundSelectList 探索全部 IsETF=True 基金，
並抓取 GetFundConstituent 規模、日期與股票/債券/期貨投資比例明細。
"""

import re
import time
from typing import Any

import requests

ISSUER_NAME = "街口投信"

API_BASE = "https://www.jkoam.com/webapi/api"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Referer": "https://www.jkoam.com/etf/etf-info/34?tab=6",
}

ETF_CODE_RE = re.compile(r"\b(00\d{3,4}[A-Z]?)\b")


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
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(val))
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _find_etf_code_in_obj(obj: Any) -> str:
    """從 API 回傳物件中遞迴搜尋台灣 ETF 證券代號（如 00715L, 00763U, 009xxB）。"""
    if isinstance(obj, dict):
        # 優先檢查常見代號欄位名
        for k in (
            "SecuritiesCode",
            "SecurityCode",
            "StockCode",
            "ETFCode",
            "EtfCode",
            "Ticker",
            "TradeCode",
            "ExchangeCode",
            "Code",
        ):
            v = obj.get(k)
            if v:
                m = ETF_CODE_RE.search(str(v).strip().upper())
                if m:
                    return m.group(1)
        for v in obj.values():
            found = _find_etf_code_in_obj(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_etf_code_in_obj(item)
            if found:
                return found
    elif isinstance(obj, str):
        m = ETF_CODE_RE.search(obj.strip().upper())
        if m:
            return m.group(1)
    return ""


def _resolve_etf_code(session: requests.Session, fund_no: str, meta: dict[str, Any]) -> str:
    code = _find_etf_code_in_obj(meta)
    if code:
        return code

    for endpoint in ("/Fund/GetFundDetailTopArea", "/Fund/GetFundDetailPage", "/Fund/GetFundDetail"):
        try:
            r = session.post(f"{API_BASE}{endpoint}", json={"FundNo": fund_no}, timeout=20)
            if r.status_code == 200:
                entries = (r.json() or {}).get("Entries")
                code = _find_etf_code_in_obj(entries)
                if code:
                    return code
        except Exception:
            continue
    return ""


def _fetch_single_etf(
    session: requests.Session, meta: dict[str, Any]
) -> dict[str, Any] | None:
    fund_no = str(meta.get("FundNo") or "").strip()
    if not fund_no:
        return None

    etf_code = _resolve_etf_code(session, fund_no, meta)
    if not etf_code:
        print(f"  [WARN] FundNo={fund_no} ({meta.get('FundShortName')}) 找不到證券代號，略過")
        return None

    etf_name = (
        str(meta.get("FundShortName") or "").strip()
        or str(meta.get("FundFullName") or "").strip()
        or etf_code
    )
    category = "active" if (etf_code.endswith(("A", "D")) or "主動" in etf_name) else "passive"

    rc = session.post(
        f"{API_BASE}/Fund/GetFundConstituent",
        json={"FundNo": fund_no, "Date": None},
        timeout=30,
    )
    rc.raise_for_status()
    fc = ((rc.json() or {}).get("Entries") or {}).get("FundConstituentData") or {}
    if not fc:
        return None

    data_date = _normalize_date(fc.get("Date"))

    # 基金規模（元）
    aum_twd = 0.0
    item1 = fc.get("Item1") or []
    if isinstance(item1, list) and item1:
        aum_twd = _to_float(item1[0].get("Fund_Size"))
    aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

    # 動態解析 Tables（股票 / 債券 / 期貨 / ETF）
    holdings: dict[str, dict[str, Any]] = {}
    for tb in fc.get("Tables") or []:
        if not isinstance(tb, dict):
            continue
        title = str(tb.get("TableTitle") or "")
        if any(skip in title for skip in ("特性", "現金", "附買回", "附條件", "保證金")):
            continue

        cols = tb.get("Columns") or []
        col_names = [str(c.get("ColumnsName") or "") for c in cols]
        col_keys = [str(c.get("ColumnsKey") or "") for c in cols]

        def _find_idx(name_kws: tuple[str, ...], key_kws: tuple[str, ...]) -> int:
            for idx, (cn, ck) in enumerate(zip(col_names, col_keys)):
                if any(k in cn for k in name_kws) or any(k.lower() in ck.lower() for k in key_kws):
                    return idx
            return -1

        code_idx = _find_idx(("代號", "代碼"), ("_Code", "Code"))
        name_idx = _find_idx(("名稱",), ("_Name", "Name"))
        qty_idx = _find_idx(("股數", "口數", "票面值", "面額", "張數", "單位"), ("_Unit", "Share", "Qty"))
        wt_idx = _find_idx(("比例", "權重", "比重"), ("Percentage", "Weight", "Rate"))

        if code_idx < 0 or wt_idx < 0:
            continue

        for row in tb.get("RowDetails") or []:
            if not isinstance(row, list):
                continue
            max_need = max(i for i in (code_idx, name_idx, qty_idx, wt_idx) if i >= 0)
            if len(row) <= max_need:
                continue

            code = str(row[code_idx] or "").strip()
            name = str(row[name_idx] or "").strip() if name_idx >= 0 else code
            if not code or code in {"-", "--", "合計", "總計", "小計"}:
                continue

            shares = _to_float(row[qty_idx]) if qty_idx >= 0 else 0.0
            weight = _to_float(row[wt_idx])
            if shares == 0.0 and weight == 0.0:
                continue

            amount = round(aum_twd * weight / 100.0, 2) if aum_twd > 0 else 0.0

            if code in holdings:
                holdings[code]["shares"] += shares
                holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight, 4)
            else:
                holdings[code] = {
                    "name": name or code,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

    if not holdings:
        return None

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
        r = session.post(f"{API_BASE}/Fund/GetFundSelectList", json={}, timeout=30)
        r.raise_for_status()
        entries = (r.json() or {}).get("Entries") or []
    except Exception as e:
        print(f"[{ISSUER_NAME}] 無法取得 ETF 清單: {e}")
        return []

    etf_items = [x for x in entries if isinstance(x, dict) and x.get("IsETF")]
    results: list[dict[str, Any]] = []

    for idx, meta in enumerate(etf_items):
        fno = meta.get("FundNo")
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
                print(f"  [SKIP] FundNo={fno} ({meta.get('FundShortName')}) 無成分股資料")
        except Exception as e:
            print(f"  [ERR] FundNo={fno} 抓取失敗: {e}")

        if idx < len(etf_items) - 1:
            time.sleep(0.25)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    if data:
        print("範例前 3 檔成分:", data[0]["etf_code"], list(data[0]["holdings"].items())[:3])