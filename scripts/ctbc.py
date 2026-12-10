import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

LIST_URL = "https://www.ctbcinvestments.com.tw/API/etf/ETFCNOList"
BUYBACK_URL = "https://www.ctbcinvestments.com.tw/API/etf/Buyback"
TOKEN = "www.ctbcinvestments.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.ctbcinvestments.com.tw/Etf/Buyback",
}
TW_TZ = timezone(timedelta(hours=8))


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def normalize_date(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return text[:10].replace("/", "-")


def discover_etfs() -> list[dict[str, str]]:
    """自動取得中信投信全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = requests.post(
        LIST_URL,
        params={"token": TOKEN},
        json={},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    rows = (resp.json().get("Data") or {}).get("List") or []

    seen: set[str] = set()
    unique_rows: list[dict[str, str]] = []
    for r in rows:
        code = str(r.get("ETF_ID") or "").strip()
        fid = str(r.get("FID") or "").strip()
        if code and fid and code not in seen:
            seen.add(code)
            unique_rows.append(r)

    print(f"[中信投信] 自動掃描到 {len(unique_rows)} 檔 ETF")
    return unique_rows


def fetch_single_etf(fid: str) -> dict[str, Any] | None:
    """抓取單檔中信 ETF 最新公告日的淨資產規模與股票／債券明細。"""
    today_tw = datetime.now(TW_TZ).date()
    # 依序嘗試明天（傍晚已公告次日申購清單）、今天，以及往回最多 5 天（假日／連假）
    candidate_dates = [
        (today_tw + timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in (1, 0, -1, -2, -3, -4, -5)
    ]

    payload: dict[str, Any] | None = None
    for query_date in candidate_dates:
        resp = requests.post(
            BUYBACK_URL,
            params={"token": TOKEN},
            json={"FID": fid, "StartDate": query_date, "token": TOKEN},
            headers=HEADERS,
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        data = body.get("Data")
        if body.get("ResultCode") == 0 and isinstance(data, dict) and data.get("Data"):
            payload = data
            break

    if not payload:
        return None

    summary = (payload.get("Data") or [{}])[0]
    data_date = normalize_date(
        summary.get("淨值日期") or summary.get("NAV_DATE") or summary.get("公告日")
    )
    nav = parse_float(summary.get("基金淨資產價值"))
    if not data_date or nav <= 0:
        return None

    aum_bn = round(nav / 1e8, 2)
    details = payload.get("Detail") or []
    holdings: dict[str, dict[str, Any]] = {}

    def collect_sections(allowed_codes: set[str]) -> None:
        for sec in details:
            sec_code = str(sec.get("Code") or "").strip().upper()
            if sec_code not in allowed_codes:
                continue
            for item in sec.get("Data") or []:
                code = str(item.get("code_") or "").strip()
                shares = parse_float(item.get("qty_"))
                weight = parse_float(item.get("weights_"))
                amount = parse_float(item.get("amount_"))
                if amount <= 0 and weight > 0:
                    amount = nav * (weight / 100.0)
                if not code or (shares <= 0 and weight <= 0):
                    continue
                name = str(item.get("name_") or item.get("ename_") or code).strip()
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 2),
                }

    # 1. 優先讀取股票／ETF 持股
    collect_sections({"STOCK", "ETF", "FUND", "ADR", "DR"})

    # 2. 若為債券型 ETF（無股票明細），改讀債券明細
    if not holdings:
        collect_sections({"BOND"})

    if not holdings:
        return None

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳中信投信所有 ETF 的標準化清單。"""
    results: list[dict[str, Any]] = []
    for item in discover_etfs():
        fid = str(item.get("FID") or "").strip()
        etf_code = str(item.get("ETF_ID") or "").strip()
        etf_name = str(item.get("FID_SNAME") or etf_code).strip()
        if not fid or not etf_code:
            continue

        try:
            data = fetch_single_etf(fid)
            time.sleep(0.3)
            if not data:
                continue
            category = (
                "active"
                if (etf_code.endswith(("A", "D")) or "主動" in etf_name)
                else "passive"
            )
            results.append({
                "etf_code": etf_code,
                "etf_name": etf_name,
                "issuer": "中信投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[中信投信] {etf_code} 抓取異常，略過：{exc}")
    return results