import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "台新投信"
BASE_PCF_URL = "https://www.tsit.com.tw/ETF/Home/Pcf"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": BASE_PCF_URL,
}


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").replace("%", "").strip()
    text = re.sub(r"^(TWD|NTD|NT|USD)\s*\$?\s*", "", text, flags=re.I)
    text = text.replace("$", "").strip()
    # 處理會計負號括號，例如 (500,000) -> -500000
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _clean_stock_code(raw_code: str) -> str:
    code = raw_code.strip()
    # 台股代號常帶 " TT"（例如 "2454 TT" -> "2454"）
    m = re.fullmatch(r"([0-9A-Za-z]+)\s+TT", code, flags=re.I)
    if m:
        return m.group(1).upper()
    return code


def _discover_etfs(session: requests.Session) -> list[tuple[str, str]]:
    """從台新 PCF 頁面自動掃描全部台新（含原新光）ETF。"""
    resp = session.get(BASE_PCF_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    found: dict[str, str] = {}
    for li in soup.select("li.li-etf-click"):
        code = str(li.get("title") or "").strip().upper()
        if not code:
            continue
        raw_text = li.get_text(" ", strip=True)
        name = re.sub(r"^\([^)]+\)\s*", "", raw_text)
        name = re.sub(r"[（(]原名[：:].*?[）)]", "", name).strip()
        if code not in found:
            found[code] = name or code

    return list(found.items())


def _fetch_one_etf(
    session: requests.Session,
    etf_code: str,
    etf_name: str,
) -> dict[str, Any] | None:
    url = f"{BASE_PCF_URL}/{etf_code}"
    resp = session.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # 1. 資料日期
    raw_date = ""
    for input_id in ("DATA_DATE", "PUB_DATE", "MAX_DATE"):
        el = soup.find("input", attrs={"id": input_id})
        if el and el.get("value"):
            raw_date = str(el.get("value")).strip()
            break
    m_date = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", raw_date)
    if not m_date:
        return None
    data_date = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"

    # 2. 解析表格：先找基金規模，再找股票 / 債券 / 期貨
    tables = soup.find_all("table")
    parsed_tables: list[list[list[str]]] = []
    aum_twd = 0.0

    for tb in tables:
        rows = [
            [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            for tr in tb.find_all("tr")
        ]
        rows = [r for r in rows if any(cell for cell in r)]
        if not rows:
            continue
        parsed_tables.append(rows)

        for r in rows:
            if len(r) >= 2 and "基金淨資產價值" in r[0]:
                val = _parse_float(r[1])
                if val > 1000:
                    aum_twd = val

    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0
    holdings: dict[str, dict[str, Any]] = {}

    for rows in parsed_tables:
        if len(rows) < 2:
            continue
        header = "".join(rows[0])

        # A. 股票表：['代號', '名稱', '股數', '持股權重']
        if ("代號" in header) and ("股數" in header):
            for r in rows[1:]:
                if len(r) < 4:
                    continue
                if "合計" in r[0] or "總計" in r[0]:
                    continue
                code = _clean_stock_code(r[0])
                name = r[1].strip()
                if not code:
                    continue
                shares = _parse_float(r[2])
                weight = _parse_float(r[3])
                amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else 0.0
                holdings[code] = {
                    "name": name or code,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

        # B. 債券表：['代號', '名稱', '面額', '市值', '權重(%)']
        elif ("代號" in header) and ("面額" in header):
            for r in rows[1:]:
                if len(r) < 5:
                    continue
                if "合計" in r[0] or "總計" in r[0]:
                    continue
                code = r[0].strip()
                name = r[1].strip()
                if not code:
                    continue
                shares = _parse_float(r[2])
                raw_amt = _parse_float(r[3])
                weight = _parse_float(r[4])
                amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else raw_amt
                holdings[code] = {
                    "name": name or code,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

        # C. 期貨表：['期貨代號', '期貨名稱', '契約年月', '口數', '持股權重']
        elif "期貨代號" in header:
            for r in rows[1:]:
                if len(r) < 5:
                    continue
                if "合計" in r[0] or "總計" in r[0]:
                    continue
                code = r[0].strip()
                name = r[1].strip()
                ym = r[2].strip().replace("/", "")
                if not code:
                    continue
                if ym:
                    code = f"{code}_{ym}"
                shares = _parse_float(r[3])
                weight = _parse_float(r[4])
                amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else 0.0
                holdings[code] = {
                    "name": name or code,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 4),
                }

    if not holdings:
        return None

    category = "active" if ("主動" in etf_name or etf_code.endswith("A")) else "passive"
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
    etf_list = _discover_etfs(session)
    print(f"[{ISSUER_NAME}] 自動掃描到 {len(etf_list)} 檔 ETF")

    results: list[dict[str, Any]] = []
    for etf_code, etf_name in etf_list:
        try:
            item = _fetch_one_etf(session, etf_code, etf_name)
            if item:
                results.append(item)
            else:
                print(f"[{ISSUER_NAME}] 略過 {etf_code} {etf_name}（無持股明細）")
        except Exception as exc:
            print(f"[{ISSUER_NAME}] 抓取失敗 {etf_code} {etf_name}：{exc}")
        time.sleep(0.25)

    return results