# -*- coding: utf-8 -*-
"""
貝萊德投信 (BlackRock iShares) ETF 成分股爬蟲模組
自動從官網 /tw/ishares 與 /tw/products/products-list 探索全部台灣 ETF，
並抓取各產品頁規模與 tab=all JSON 完整持股。
"""

import json
import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "貝萊德投信"

BASE_URL = "https://www.blackrock.com"
HUB_URL = f"{BASE_URL}/tw/ishares"
PRODUCTS_LIST_URL = f"{BASE_URL}/tw/products/products-list"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Referer": HUB_URL,
}


def _to_float(val: Any) -> float:
    if isinstance(val, dict):
        val = val.get("raw", val.get("display"))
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


def _clean_etf_name(raw_title: str, etf_code: str) -> str:
    name = raw_title.split("|")[0].split(" - ")[0].strip()
    name = re.sub(r"[\(（][^\)）]*(?:配息|收益平準金|本金)[^\)）]*[\)）]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name or etf_code


def _is_cash_row(code: str, name: str, sector: str) -> bool:
    combined = f"{code} {name} {sector}".lower()
    if any(k in combined for k in ("cash collateral", "現金及", "現金", "銀行存款", "usd cash", "twd cash")):
        return True
    if sector.strip().lower() in {"cash", "cash and/or derivatives", "現金"}:
        return True
    if code.strip().upper() in {"TWD", "USD", "EUR", "JPY", "CASH", "XTSLA"} and "cash" in combined:
        return True
    return False


def _discover_product_urls(session: requests.Session) -> list[tuple[str, str]]:
    """從 /tw/ishares 與 /tw/products/products-list 自動抓出全部台灣 ETF 產品頁。"""
    by_id: dict[str, str] = {}

    for list_url, require_etf_slug in ((HUB_URL, False), (PRODUCTS_LIST_URL, True)):
        try:
            resp = session.get(list_url, timeout=30)
            resp.raise_for_status()
        except Exception:
            continue

        matches = re.findall(
            r'(?:https?://www\.blackrock\.com)?(/tw/products/(\d+)/([^"\'\s<>?#]+))',
            resp.text,
        )
        for path, pid, slug in matches:
            slug_clean = slug.strip("/")
            if not slug_clean:
                continue
            if require_etf_slug and "etf" not in slug_clean.lower():
                continue
            if pid not in by_id:
                by_id[pid] = f"{BASE_URL}{path}"

    return list(by_id.items())


def _fetch_single_etf(
    session: requests.Session, pid: str, prod_url: str
) -> dict[str, Any] | None:
    page_url = f"{prod_url}?siteEntryPassthrough=true"
    resp = session.get(page_url, timeout=30)
    resp.raise_for_status()
    html = resp.text

    soup = BeautifulSoup(html, "html.parser")
    raw_title = soup.title.get_text(strip=True) if soup.title else ""
    text = re.sub(r"\s+", " ", soup.get_text(" "))

    # 1. ETF 代號
    m_code = re.search(r"ETF\s*代號\s*([0-9]{4,6}[A-Z]?)", text)
    if not m_code:
        m_code = re.search(r"\|\s*([0-9]{4,6}[A-Z]?)\b", raw_title)
    if not m_code:
        return None
    etf_code = m_code.group(1).strip().upper()
    etf_name = _clean_etf_name(raw_title, etf_code)
    category = "active" if (etf_code.endswith(("A", "D")) or "主動" in etf_name) else "passive"

    # 2. 日期與基金淨資產價值（新台幣元）
    data_date = ""
    aum_twd = 0.0
    m_aum = re.search(
        r"基金淨資產價值\s*截至\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:新台幣|TWD)?\s*([\d,\.]+)",
        text,
    )
    if m_aum:
        data_date = f"{int(m_aum.group(1)):04d}-{int(m_aum.group(2)):02d}-{int(m_aum.group(3)):02d}"
        aum_twd = _to_float(m_aum.group(4))

    if not data_date:
        m_dt = re.search(r"截至\s*(\d{4})年(\d{1,2})月(\d{1,2})日", text)
        if m_dt:
            data_date = f"{int(m_dt.group(1)):04d}-{int(m_dt.group(2)):02d}-{int(m_dt.group(3)):02d}"

    aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

    # 3. 抓取全部持股 JSON API（使用 utf-8-sig 去除 BOM）
    m_ajax = re.search(r'(/tw/products/\d+/fund/\d+\.ajax\?tab=all&fileType=json)', html)
    ajax_path = m_ajax.group(1) if m_ajax else f"/tw/products/{pid}/fund/1480664180144.ajax?tab=all&fileType=json"

    rj = session.get(
        f"{BASE_URL}{ajax_path}",
        headers={"Accept": "application/json, text/javascript, */*; q=0.01", "Referer": page_url},
        timeout=45,
    )
    rj.raise_for_status()
    payload = json.loads(rj.content.decode("utf-8-sig"))
    rows = payload.get("aaData", []) if isinstance(payload, dict) else []

    holdings: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue

        code = str(row[0] or "").strip()
        name = re.sub(r"\s+", " ", str(row[1] or "")).strip()
        sector = str(row[2] or "").strip()
        weight = _to_float(row[3])
        shares = _to_float(row[4])

        if not code or code in {"-", "--"}:
            code = name[:20] if name else ""
        if not code or _is_cash_row(code, name, sector):
            continue
        if shares == 0.0 and weight == 0.0:
            continue

        m_tw = re.match(r"^(\d{4,6}[A-Za-z]?)\s+(?:TT|TW)$", code, re.IGNORECASE)
        if m_tw:
            code = m_tw.group(1).upper()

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
        products = _discover_product_urls(session)
    except Exception as e:
        print(f"[{ISSUER_NAME}] 無法探索 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []
    for idx, (pid, prod_url) in enumerate(products):
        try:
            rec = _fetch_single_etf(session, pid, prod_url)
            if rec:
                results.append(rec)
                print(
                    f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
                    f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | "
                    f"成分={len(rec['holdings'])} 檔"
                )
            else:
                print(f"  [SKIP] 產品 {pid} 無有效成分股資料")
        except Exception as e:
            print(f"  [ERR] 產品 {pid} 抓取失敗: {e}")

        if idx < len(products) - 1:
            time.sleep(0.35)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    if data:
        sample = data[0]
        print("範例前 3 檔成分:", sample["etf_code"], list(sample["holdings"].items())[:3])