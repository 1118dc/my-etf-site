import re
import time
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://websys.fsit.com.tw/FubonETF/Trade/"
SEED_URL = "https://websys.fsit.com.tw/FubonETF/Trade/Pcf.aspx?stkId=006208&lan=TW"
PCF_URL_TMPL = "https://websys.fsit.com.tw/FubonETF/Trade/Pcf.aspx?stkId={etf_code}&lan=TW"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": SEED_URL,
}


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").replace("%", "").replace("NT$", "").strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def clean_etf_name(raw_name: str, fallback: str) -> str:
    name = re.sub(r"\(.*?\)|（.*?）", "", raw_name or "").strip()
    for suffix in ("ETF證券投資信託基金", "證券投資信託基金", "ETF基金", "基金"):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    if not name:
        return fallback
    if not name.startswith(("富邦", "主動")):
        name = f"富邦{name}"
    return name


def discover_etfs(session: requests.Session) -> list[dict[str, str]]:
    """自動從富邦 PCF 頁面掃描全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = session.get(SEED_URL, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen: set[str] = set()
    etfs: list[dict[str, str]] = []

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if "Pcf.aspx" not in href or "stkId=" not in href or "lan=EN" in href:
            continue
        text = a.get_text(" ", strip=True)
        if not text or text in {"En", "中文"}:
            continue
        m = re.search(r"stkId=([A-Za-z0-9]+)", href)
        if not m:
            continue
        code = m.group(1).strip()
        if code in seen:
            continue
        seen.add(code)
        etfs.append({
            "etf_code": code,
            "etf_name": clean_etf_name(text, code),
        })

    if "006208" not in seen:
        etfs.insert(0, {"etf_code": "006208", "etf_name": "富邦台50"})

    print(f"[富邦投信] 自動掃描到 {len(etfs)} 檔 ETF")
    return etfs


def fetch_single_etf(session: requests.Session, etf_code: str) -> dict[str, Any] | None:
    """先由 PCF 頁取得最新基金資產連結與日期，再解析 Assets.aspx 的表格。"""
    r_pcf = session.get(PCF_URL_TMPL.format(etf_code=etf_code), timeout=20)
    r_pcf.raise_for_status()
    pcf_soup = BeautifulSoup(r_pcf.text, "html.parser")

    assets_href = ""
    for a in pcf_soup.find_all("a", href=True):
        href = str(a["href"])
        if "Assets.aspx" in href and f"stkId={etf_code}" in href:
            assets_href = urljoin(BASE_URL, href)
            break

    if not assets_href:
        return None

    m_date = re.search(r"ddate=(\d{4}[/-]\d{2}[/-]\d{2})", assets_href)
    data_date = m_date.group(1).replace("/", "-") if m_date else ""

    r_assets = session.get(assets_href, timeout=20)
    r_assets.raise_for_status()
    soup = BeautifulSoup(r_assets.text, "html.parser")

    page_text = soup.get_text(" ", strip=True)
    if not data_date:
        m_page_date = re.search(r"(\d{4}[/-]\d{2}[/-]\d{2})", page_text)
        if m_page_date:
            data_date = m_page_date.group(1).replace("/", "-")
    if not data_date:
        return None

    stock_holdings: dict[str, dict[str, Any]] = {}
    bond_holdings: dict[str, dict[str, Any]] = {}
    future_holdings: dict[str, dict[str, Any]] = {}

    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if len(trs) < 2:
            continue
        headers = [c.get_text(" ", strip=True) for c in trs[0].find_all(["th", "td"])]
        header_str = " ".join(headers)
        if "權重" not in header_str or len(headers) < 4:
            continue

        is_future = "期貨" in header_str
        is_bond = "債券" in header_str
        target = future_holdings if is_future else (bond_holdings if is_bond else stock_holdings)

        for tr in trs[1:]:
            cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cols) < 5:
                continue
            code = cols[0].strip()
            if not code or "合計" in code or "小計" in code:
                continue
            name = cols[1].strip() or code
            shares = parse_float(cols[2])
            amount = parse_float(cols[3])
            weight = parse_float(cols[4])
            if shares == 0 and weight <= 0:
                continue
            target[code] = {
                "name": name,
                "shares": shares,
                "amount": amount,
                "weight": round(weight, 2),
            }

    holdings = stock_holdings or bond_holdings or future_holdings
    if not holdings:
        return None

    nav = 0.0
    valid = [h for h in holdings.values() if h["amount"] > 0 and h["weight"] > 0]
    if valid:
        top = max(valid, key=lambda x: x["weight"])
        nav = top["amount"] / (top["weight"] / 100.0)
    aum_bn = round(nav / 1e8, 2) if nav > 0 else 0.0

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳富邦投信所有 ETF 的標準化清單。"""
    session = requests.Session()
    session.headers.update(HEADERS)

    results: list[dict[str, Any]] = []
    for item in discover_etfs(session):
        etf_code = item["etf_code"]
        etf_name = item["etf_name"]
        try:
            data = fetch_single_etf(session, etf_code)
            time.sleep(0.35)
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
                "issuer": "富邦投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[富邦投信] {etf_code} 抓取異常，略過：{exc}")
    return results