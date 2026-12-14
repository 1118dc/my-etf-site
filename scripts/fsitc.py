# -*- coding: utf-8 -*-
"""
第一金投信 (FSITC) ETF 持股爬蟲（純官方 JSON API 版）
來源：
  - 規模：POST https://www.fsitc.com.tw/WebAPI.aspx/Get_BuySellA
  - 明細：POST https://www.fsitc.com.tw/WebAPI.aspx/Get_hd
"""

from __future__ import annotations

import json
import re
from typing import Any

import requests

ISSUER = "第一金投信"
API_BASE = "https://www.fsitc.com.tw/WebAPI.aspx"

# 第一金投信官網 ETF 清單 (fundid -> (股票代號, 簡稱))
KNOWN_ETFS: dict[str, tuple[str, str]] = {
    "D90": ("00728", "第一金工業30"),
    "101": ("00834B", "第一金金融債10+"),
    "167": ("00910", "第一金太空衛星"),
    "177": ("00981B", "第一金優選非投債"),
    "182": ("00994A", "主動第一金台股優"),
    "183": ("00408A", "主動第一金台股優股息"),
    "192": ("009838", "第一金全球加密科技"),
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json; charset=utf-8",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://www.fsitc.com.tw",
}


def _parse_num(val: Any) -> float:
    if val is None:
        return 0.0
    s = re.sub(r"[^0-9.\-]", "", str(val))
    try:
        return float(s) if s and s not in ("-", ".") else 0.0
    except ValueError:
        return 0.0


def _normalize_date(raw: str) -> str:
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(raw or ""))
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _post_api(session: requests.Session, endpoint: str, fund_id: str) -> list[dict[str, Any]]:
    headers = {**HEADERS, "Referer": f"https://www.fsitc.com.tw/FundDetail.aspx?ID={fund_id}"}
    resp = session.post(
        f"{API_BASE}/{endpoint}",
        json={"pStrFundID": fund_id, "pStrDate": ""},
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_d = payload.get("d", "")
    if not raw_d:
        return []
    data = json.loads(raw_d) if isinstance(raw_d, str) else raw_d
    return data if isinstance(data, list) else []


def _fetch_single_etf(
    session: requests.Session, fund_id: str, etf_code: str, etf_name: str
) -> dict[str, Any] | None:
    # 1. 抓規模 (Get_BuySellA)
    aum_twd = 0.0
    fallback_date = ""
    try:
        rows_a = _post_api(session, "Get_BuySellA", fund_id)
        for row in rows_a:
            if not fallback_date and row.get("sdate"):
                fallback_date = _normalize_date(row.get("sdate", ""))
            if "基金淨資產價值" in str(row.get("A", "")):
                aum_twd = _parse_num(row.get("B"))
    except Exception as e:
        print(f"  [WARN] {etf_code} Get_BuySellA 失敗: {e}")

    # 2. 抓持股／持債／期貨明細 (Get_hd)
    try:
        rows_hd = _post_api(session, "Get_hd", fund_id)
    except Exception as e:
        print(f"  [WARN] {etf_code} Get_hd 失敗: {e}")
        return None

    if not rows_hd:
        return None

    data_date = ""
    holdings: dict[str, dict[str, Any]] = {}

    for row in rows_hd:
        if not data_date and row.get("sdate"):
            data_date = _normalize_date(row.get("sdate", ""))

        grp = str(row.get("group", "")).strip()
        a = str(row.get("A", "")).strip()
        b = str(row.get("B", "")).strip()
        c = str(row.get("C", "")).strip()
        d = str(row.get("D", "")).strip()
        e = str(row.get("E", "")).strip()

        # group 4 = 現金/存款、group 5 = 資產類別權重彙總 -> 略過
        if grp in ("4", "5") or not a:
            continue

        # group 1 = 股票：A=代號, B=名稱, C=權重(%), D=股數
        if grp == "1":
            code = re.sub(r"\s+TT$", "", a.upper())
            weight = _parse_num(c)
            shares = _parse_num(d)
            if not code or (shares == 0 and weight == 0):
                continue
            est_amt = round(aum_twd * weight / 100.0, 2) if (aum_twd > 0 and weight > 0) else 0.0
            holdings[code] = {
                "name": b or code,
                "shares": shares,
                "amount": est_amt,
                "weight": round(weight, 4),
            }

        # group 6 = 債券：A=債券代碼, B=債券名稱, C=面額, D=市值, E=權重(%)
        elif grp == "6":
            code = a.upper()
            face_val = _parse_num(c)
            mkt_val = _parse_num(d)
            weight = _parse_num(e)
            if not code or (face_val == 0 and mkt_val == 0 and weight == 0):
                continue
            holdings[code] = {
                "name": b or code,
                "shares": face_val,
                "amount": mkt_val,
                "weight": round(weight, 4),
            }

        # group 2 / 3 = 期貨：A=期貨名稱, B=權重(%), C=口數, D=契約年月
        elif grp in ("2", "3"):
            weight = _parse_num(b)
            contracts = _parse_num(c)
            if contracts == 0 and weight == 0:
                continue
            code = f"FUT_{a}_{d}".strip("_")
            est_amt = round(aum_twd * weight / 100.0, 2) if (aum_twd > 0 and weight > 0) else 0.0
            holdings[code] = {
                "name": f"{a} {d}".strip(),
                "shares": contracts,
                "amount": est_amt,
                "weight": round(weight, 4),
            }

    if not holdings:
        return None

    data_date = data_date or fallback_date
    if not data_date:
        return None

    category = "active" if (etf_code.endswith("A") or "主動" in etf_name) else "passive"

    return {
        "etf_code": etf_code,
        "etf_name": etf_name,
        "issuer": ISSUER,
        "category": category,
        "data_date": data_date,
        "aum_bn": round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0,
        "holdings": holdings,
    }


def fetch_all_etfs() -> list[dict[str, Any]]:
    print(f"[{ISSUER}] 開始透過官方 WebAPI 抓取 ETF 持股...")
    session = requests.Session()
    records: list[dict[str, Any]] = []

    for fund_id, (etf_code, etf_name) in KNOWN_ETFS.items():
        rec = _fetch_single_etf(session, fund_id, etf_code, etf_name)
        if not rec:
            print(f"  [SKIP] {etf_code} {etf_name} (ID={fund_id}) 目前無明細資料")
            continue
        records.append(rec)
        print(
            f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
            f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | 成分={len(rec['holdings'])} 檔"
        )

    records.sort(key=lambda x: x["etf_code"])
    print(f"[{ISSUER}] 完成，共 {len(records)} 檔 ETF。")
    return records


if __name__ == "__main__":
    data = fetch_all_etfs()
    print("總計:", len(data))
    for item in data:
        first_k = next(iter(item["holdings"]))
        print(f"  範例 {item['etf_code']} -> {first_k}: {item['holdings'][first_k]}")