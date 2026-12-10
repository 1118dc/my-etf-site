import html
import json
import re
import time
from typing import Any

from bs4 import BeautifulSoup
import requests

EZMONEY_BASE = "https://www.ezmoney.com.tw/ETF/Fund/Info?fundCode={fund_code}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def discover_etfs() -> dict[str, dict[str, str]]:
    """自動掃描統一投信官網全部 ETF（未來出新商品會自動納入）。"""
    resp = requests.get(EZMONEY_BASE.format(fund_code="49YTW"), headers=HEADERS, timeout=20)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    found: dict[str, dict[str, str]] = {}

    for a in soup.find_all("a", href=True):
        fc_match = re.search(r"fundCode=([A-Za-z0-9]+)", a["href"])
        if not fc_match:
            continue
        text = a.get_text(strip=True)
        m = re.match(r"^(00\d{2,4}[A-Z]?)\s+(.+)$", text)
        if not m:
            continue

        etf_code, etf_name = m.group(1), m.group(2).strip()
        category = "active" if (etf_code.endswith("A") or "主動" in etf_name) else "passive"
        found[etf_code] = {
            "name": etf_name,
            "fund_code": fc_match.group(1),
            "category": category,
        }

    print(f"[統一投信] 自動掃描到 {len(found)} 檔 ETF")
    return found


def fetch_single_etf(fund_code: str) -> dict[str, Any] | None:
    resp = requests.get(EZMONEY_BASE.format(fund_code=fund_code), headers=HEADERS, timeout=20)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    clean_text = html.unescape(resp.text)
    matches = re.findall(r'\{[^{}]*"TranDate"[^{}]*"DetailCode"[^{}]*\}', clean_text)
    all_items = [json.loads(m) for m in matches]
    if not all_items:
        return None

    items = [x for x in all_items if x.get("AssetCode") == "ST" and float(x.get("Share", 0)) > 0]
    if not items:
        items = [
            x for x in all_items
            if float(x.get("Share", 0)) > 0
            and float(x.get("NavRate", 0)) > 0
            and not str(x.get("DetailCode", "")).startswith(("C_", "M_", "RP_", "RDI_"))
        ]
    if not items:
        return None

    data_date = items[0]["TranDate"][:10]
    items.sort(key=lambda x: float(x.get("NavRate", 0)), reverse=True)

    top = items[0]
    nav_rate = float(top.get("NavRate", 0))
    aum_bn = round((float(top.get("Amount", 0)) / (nav_rate / 100)) / 1e8, 2) if nav_rate > 0 else 0.0

    holdings: dict[str, dict[str, Any]] = {}
    for x in items:
        code = str(x["DetailCode"]).strip()
        if not code:
            continue
        holdings[code] = {
            "name": str(x.get("DetailName", code)).strip(),
            "shares": float(x.get("Share", 0)),
            "amount": float(x.get("Amount", 0)),
            "weight": round(float(x.get("NavRate", 0)), 2),
        }

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳統一投信所有 ETF 的標準化清單。"""
    results: list[dict[str, Any]] = []
    for etf_code, meta in sorted(discover_etfs().items()):
        try:
            data = fetch_single_etf(meta["fund_code"])
            time.sleep(1)
            if not data:
                continue
            results.append({
                "etf_code": etf_code,
                "etf_name": meta["name"],
                "issuer": "統一投信",
                "category": meta["category"],
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[統一投信] {etf_code} 抓取異常，略過：{exc}")
    return results