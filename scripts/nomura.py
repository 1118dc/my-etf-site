import re
import time
from typing import Any

import requests

ISSUER_NAME = "野村投信"
LIST_URL = "https://www.nomurafunds.com.tw/API/ETFAPI/api/Fund/GetFundList"
ASSETS_URL = "https://www.nomurafunds.com.tw/API/ETFAPI/api/Fund/GetFundAssets"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Content-Type": "application/json",
    "Referer": "https://www.nomurafunds.com.tw/ETFWEB/pcf",
}


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").replace("%", "").strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _find_col_index(col_names: list[str], keywords: tuple[str, ...]) -> int | None:
    for idx, name in enumerate(col_names):
        for kw in keywords:
            if kw in name:
                return idx
    return None


def _fetch_one_etf(
    session: requests.Session,
    fund_id: str,
    etf_code: str,
    etf_name: str,
) -> dict[str, Any] | None:
    resp = session.post(
        ASSETS_URL,
        json={"FundID": fund_id, "SearchDate": None},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()

    data = (payload.get("Entries") or {}).get("Data") or {}
    asset = data.get("FundAsset") or {}

    raw_date = str(asset.get("NavDate") or "").strip()
    m_date = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", raw_date)
    if not m_date:
        return None
    data_date = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"

    aum_twd = _parse_float(asset.get("Aum"))
    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0

    holdings: dict[str, dict[str, Any]] = {}
    for tbl in data.get("Table") or []:
        title = str(tbl.get("TableTitle") or "")
        col_names = [str(c.get("Name") or "").strip() for c in (tbl.get("Columns") or [])]
        rows = tbl.get("Rows") or []
        if not col_names or not rows:
            continue

        idx_code = _find_col_index(col_names, ("代號", "代碼", "ISIN"))
        idx_name = _find_col_index(col_names, ("名稱",))
        idx_qty = _find_col_index(col_names, ("股數", "口數", "面額", "單位數", "數量"))
        idx_weight = _find_col_index(col_names, ("權重", "比例", "比重"))
        idx_amt = _find_col_index(col_names, ("金額", "市值"))
        idx_ym = _find_col_index(col_names, ("契約年月", "到期日", "年月"))

        if idx_code is None or idx_weight is None:
            continue

        is_future = "期貨" in title or any("期貨" in c for c in col_names)

        for row in rows:
            if not isinstance(row, list) or len(row) <= max(idx_code, idx_weight):
                continue

            code = str(row[idx_code] or "").strip()
            if not code or code in {"合計", "總計", "-"}:
                continue

            name = str(row[idx_name] or "").strip() if (idx_name is not None and idx_name < len(row)) else code
            shares = _parse_float(row[idx_qty]) if (idx_qty is not None and idx_qty < len(row)) else 0.0
            weight = _parse_float(row[idx_weight])
            raw_amt = _parse_float(row[idx_amt]) if (idx_amt is not None and idx_amt < len(row)) else 0.0

            if is_future and idx_ym is not None and idx_ym < len(row):
                ym = str(row[idx_ym] or "").strip().replace("/", "")
                if ym:
                    code = f"{code}_{ym}"

            amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else raw_amt
            holdings[code] = {
                "name": name or code,
                "shares": shares,
                "amount": amount,
                "weight": round(weight, 4),
            }

    if not holdings:
        return None

    category = "active" if ("主動" in etf_name or etf_code.endswith(("A", "D"))) else "passive"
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
    session = requests.Session()
    resp = session.post(LIST_URL, json={"PageIndex": 1, "PageSize": 100}, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    entries = resp.json().get("Entries") or []
    print(f"[{ISSUER_NAME}] 自動掃描到 {len(entries)} 檔 ETF")

    results: list[dict[str, Any]] = []
    for entry in entries:
        fund_id = str(entry.get("CNo") or entry.get("CStockNo") or "").strip()
        etf_code = str(entry.get("CStockNo") or fund_id).strip().upper()
        etf_name = str(entry.get("CShortName") or etf_code).strip()
        if not fund_id or not etf_code:
            continue

        try:
            item = _fetch_one_etf(session, fund_id, etf_code, etf_name)
            if item:
                results.append(item)
            else:
                print(f"[{ISSUER_NAME}] 略過 {etf_code} {etf_name}（無持股明細）")
        except Exception as exc:
            print(f"[{ISSUER_NAME}] 抓取失敗 {etf_code} {etf_name}：{exc}")
        time.sleep(0.25)

    return results