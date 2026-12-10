import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

LIST_URL = (
    "https://etfapi.yuantaetfs.com/ectranslation/api/trans"
    "?APIType=ETFBackstage&CompanyName=YUANTAFUNDS"
    "&PageName=%2Fproduct%2Fdetail%2F0050%2Fratio"
    "&DeviceId=27e39798-ceb2-452b-b918-84e9541c4a03"
    "&FuncId=ETFTag%2FGetProductInformation"
    "&AppName=ETF&Device=4&Platform=ETF"
)
RATIO_URL_TMPL = "https://www.yuantaetfs.com/product/detail/{etf_code}/ratio"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.yuantaetfs.com/",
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


def clean_etf_name(raw_name: str, fallback: str) -> str:
    name = re.sub(r"\(.*?\)|（.*?）", "", raw_name or "").strip()
    for suffix in ("證券投資信託基金", "期貨信託基金", "基金"):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    return name or fallback


def discover_etfs() -> list[dict[str, str]]:
    """自動取得元大投信全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = requests.get(LIST_URL, headers=HEADERS, timeout=20)
    if resp.status_code == 405:
        resp = requests.post(LIST_URL, json={}, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    seen: set[str] = set()
    etfs: list[dict[str, str]] = []
    for group in resp.json().get("Data") or []:
        for item in group.get("ProductInformationList") or []:
            code = str(item.get("STK_CD") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            etfs.append({
                "etf_code": code,
                "etf_name": clean_etf_name(str(item.get("FUND_NAME") or ""), code),
            })

    print(f"[元大投信] 自動掃描到 {len(etfs)} 檔 ETF")
    return etfs


def fetch_single_etf(etf_code: str) -> dict[str, Any] | None:
    """抓取單檔元大 ETF 持股比重頁的資料日、淨資產規模與持股明細。"""
    url = RATIO_URL_TMPL.format(etf_code=etf_code)
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    page_text = soup.get_text(" ", strip=True)

    # 1. 解析交易日期
    m_date = re.search(r"交易日期\s*[:：]\s*(\d{4}[/-]\d{2}[/-]\d{2})", page_text)
    if not m_date:
        return None
    data_date = m_date.group(1).replace("/", "-")

    # 2. 解析基金資產總淨值（若該欄未直接顯示，改以每單位淨值 × 發行單位數反推）
    nav = 0.0
    m_nav = re.search(r"基金資產總淨值[^\d]{0,30}([\d,]+(?:\.\d+)?)", page_text)
    if m_nav:
        nav = parse_float(m_nav.group(1))
    if nav <= 0:
        m_unit_nav = re.search(r"基金每單位淨值[^\d]{0,30}([\d,]+(?:\.\d+)?)", page_text)
        m_units = re.search(r"基金在外流通單位數[^\d]{0,30}([\d,]+(?:\.\d+)?)", page_text)
        if m_unit_nav and m_units:
            nav = parse_float(m_unit_nav.group(1)) * parse_float(m_units.group(1))
    if nav <= 0:
        return None

    aum_bn = round(nav / 1e8, 2)

    # 3. 解析表格列（同時相容股票、債券、期貨型 ETF）
    normal_holdings: dict[str, dict[str, Any]] = {}
    future_holdings: dict[str, dict[str, Any]] = {}

    for tr in soup.select("div.tr"):
        row_data: dict[str, str] = {}
        for td in tr.select("div.td"):
            spans = td.find_all("span")
            if len(spans) >= 2:
                label = spans[0].get_text(strip=True)
                val = spans[-1].get_text(strip=True)
                if label:
                    row_data[label] = val

        code = row_data.get("商品代碼", "").strip()
        if not code:
            continue
        shares = parse_float(row_data.get("商品數量"))
        weight = parse_float(row_data.get("商品權重"))
        if shares <= 0 and weight <= 0:
            continue

        entry = {
            "name": row_data.get("商品名稱", "").strip() or code,
            "shares": shares,
            "amount": nav * (weight / 100.0),
            "weight": round(weight, 2),
        }

        if "商品年月" in row_data:
            fut_key = f"{code}_{row_data['商品年月']}".strip("_")
            future_holdings[fut_key] = entry
        else:
            normal_holdings[code] = entry

    holdings = normal_holdings or future_holdings
    if not holdings:
        return None

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳元大投信所有 ETF 的標準化清單。"""
    results: list[dict[str, Any]] = []
    for item in discover_etfs():
        etf_code = item["etf_code"]
        etf_name = item["etf_name"]
        try:
            data = fetch_single_etf(etf_code)
            time.sleep(0.4)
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
                "issuer": "元大投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[元大投信] {etf_code} 抓取異常，略過：{exc}")
    return results