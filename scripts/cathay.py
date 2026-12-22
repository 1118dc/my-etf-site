import re
import time
from typing import Any

import requests
from tw_proxy import create_tw_session

LIST_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFList"
ASSETS_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFAssets"
STOCK_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFDetailStockList"
BOND_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFDetailBondList"
FUTURE_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFDetailFutureList"
WEIGHTS_URL = "https://cwapi.cathaysite.com.tw/api/ETF/GetIndexStockWeights"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.cathaysite.com.tw/ETF/purchase",
}


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").replace("%", "").strip()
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


def _is_valid_cathay_json(resp: requests.Response) -> bool:
    return resp.text.lstrip().startswith("{") and '"result"' in resp.text


def discover_etfs(
    session: requests.Session, initial_resp: requests.Response | None = None
) -> list[dict[str, str]]:
    """自動取得國泰投信全部 ETF 清單（未來出新商品會自動納入）。"""
    if initial_resp is not None:
        resp = initial_resp
    else:
        resp = session.get(
            LIST_URL,
            params={"FundType": "", "PerPageCount": 9999, "status": 1},
            timeout=20,
        )
        resp.raise_for_status()
    rows = resp.json().get("result") or []

    seen: set[str] = set()
    etfs: list[dict[str, str]] = []
    for r in rows:
        fund_code = str(r.get("fundCode") or "").strip()
        etf_code = str(r.get("stockCode") or "").strip()
        if not fund_code or not etf_code or etf_code in seen:
            continue
        seen.add(etf_code)
        etf_name = str(
            r.get("stockShortNameFix") or r.get("fundSName") or etf_code
        ).strip()
        etfs.append({
            "fund_code": fund_code,
            "etf_code": etf_code,
            "etf_name": etf_name,
            "etf_type": str(r.get("etfTypeName") or "").strip(),
        })

    print(f"[國泰投信] 自動掃描到 {len(etfs)} 檔 ETF")
    return etfs


def fetch_single_etf(
    session: requests.Session, fund_code: str
) -> dict[str, Any] | None:
    """抓取單檔國泰 ETF 的官方資料日、淨資產規模與股票／債券／期貨明細。"""
    # 1. 取得最新資料日與基金淨資產價值
    r_assets = session.get(
        ASSETS_URL,
        params={"FundCode": fund_code, "status": 1},
        timeout=20,
    )
    r_assets.raise_for_status()
    asset_info = r_assets.json().get("result") or {}
    if not isinstance(asset_info, dict):
        return None

    data_date = normalize_date(asset_info.get("preDate"))
    nav = parse_float(asset_info.get("fundNav"))
    if not data_date or nav <= 0:
        return None

    aum_bn = round(nav / 1e8, 2)
    holdings: dict[str, dict[str, Any]] = {}

    # 2. 優先讀取股票明細
    r_stock = session.get(
        STOCK_URL,
        params={"FundCode": fund_code, "SearchDate": data_date, "status": 1},
        timeout=20,
    )
    if r_stock.ok:
        for row in r_stock.json().get("result") or []:
            code = str(row.get("stockCode") or "").strip()
            shares = parse_float(row.get("volumn") or row.get("volume"))
            weight = parse_float(row.get("weights") or row.get("weight"))
            if not code or (shares == 0 and weight <= 0):
                continue
            name = re.sub(r"\s+", " ", str(row.get("stockName") or code)).strip()
            holdings[code] = {
                "name": name,
                "shares": shares,
                "amount": nav * (weight / 100.0),
                "weight": round(weight, 2),
            }

    # 3. 若無股票明細，讀取債券明細
    if not holdings:
        r_bond = session.get(
            BOND_URL,
            params={"FundCode": fund_code, "SearchDate": data_date, "status": 1},
            timeout=20,
        )
        if r_bond.ok:
            for row in r_bond.json().get("result") or []:
                code = str(row.get("bondNo") or "").strip()
                shares = parse_float(row.get("parValue"))
                weight = parse_float(row.get("ntMkval"))
                if not code or (shares == 0 and weight <= 0):
                    continue
                name = re.sub(r"\s+", " ", str(row.get("bondName") or code)).strip()
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": nav * (weight / 100.0),
                    "weight": round(weight, 2),
                }

    # 4. 若仍無明細（槓桿／反向 ETF），讀取期貨明細
    if not holdings:
        r_fut = session.get(
            FUTURE_URL,
            params={"FundCode": fund_code, "SearchDate": data_date, "status": 1},
            timeout=20,
        )
        if r_fut.ok:
            for row in r_fut.json().get("result") or []:
                ft_no = str(row.get("ftNo") or "").strip()
                ft_date = str(row.get("ftDate") or "").replace("/", "").strip()
                code = f"{ft_no}_{ft_date}".strip("_")
                shares = parse_float(row.get("volumn") or row.get("volume"))
                weight = parse_float(row.get("ntMkval"))
                if not code or (shares == 0 and weight <= 0):
                    continue
                name = re.sub(r"\s+", " ", str(row.get("ftName") or ft_no)).strip()
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": nav * (weight / 100.0),
                    "weight": round(weight, 2),
                }

    # 5. 最後備援：從 GetIndexStockWeights 取得權重清單
    if not holdings:
        r_w = session.get(
            WEIGHTS_URL,
            params={"FundCode": fund_code, "status": 1},
            timeout=20,
        )
        if r_w.ok:
            w_res = r_w.json().get("result") or {}
            for row in (w_res.get("stockWeights") if isinstance(w_res, dict) else []) or []:
                code = str(row.get("stockCode") or "").strip()
                weight = parse_float(row.get("weights") or row.get("weight"))
                if not code or weight <= 0:
                    continue
                name = re.sub(r"\s+", " ", str(row.get("stockName") or code)).strip()
                holdings[code] = {
                    "name": name,
                    "shares": 0.0,
                    "amount": nav * (weight / 100.0),
                    "weight": round(weight, 2),
                }

    if not holdings:
        return None

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳國泰投信所有 ETF 的標準化清單。"""
    session, initial_resp = create_tw_session(
        f"{LIST_URL}?FundType=&PerPageCount=9999&status=1",
        HEADERS,
        validator=_is_valid_cathay_json,
    )

    results: list[dict[str, Any]] = []
    for item in discover_etfs(session, initial_resp=initial_resp):
        fund_code = item["fund_code"]
        etf_code = item["etf_code"]
        etf_name = item["etf_name"]
        etf_type = item["etf_type"]

        try:
            data = fetch_single_etf(session, fund_code)
            time.sleep(0.35)
            if not data:
                continue
            category = (
                "active"
                if (etf_code.endswith(("A", "D")) or "主動" in etf_name or "主動" in etf_type)
                else "passive"
            )
            results.append({
                "etf_code": etf_code,
                "etf_name": etf_name,
                "issuer": "國泰投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[國泰投信] {etf_code} 抓取異常，略過：{exc}")
    return results