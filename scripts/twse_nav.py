"""抓取證交所 MIS 全市場 ETF 市價、預估淨值、前日淨值與折溢價幅度。"""

from __future__ import annotations

import re
import time
from typing import Any

import requests

MIS_ALL_ETF_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://mis.twse.com.tw/stock/etf_nav.jsp",
    "Accept": "application/json, text/plain, */*",
}

REGION_MAP = {
    "1": "國內",
    "2": "亞洲",
    "3": "歐美",
    "4": "全球",
}


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in {"-", "--", "N/A", "null", "None"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_date(raw: Any) -> str:
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return str(raw or "").strip()


def fetch_all_etf_nav(timeout: int = 20) -> dict[str, dict[str, Any]]:
    """
    回傳以 ETF 代號為 key 的字典：
    {
        "0050": {
            "market_price": 195.5,
            "est_nav": 195.12,
            "prev_nav": 194.8,
            "premium_discount_pct": 0.19,
            "issued_units": 123456000.0,
            "units_diff": 500000.0,
            "nav_date": "2026-12-16",
            "nav_time": "11:45:00",
            "market_region": "國內",
        },
        ...
    }
    """
    url = f"{MIS_ALL_ETF_URL}?_={int(time.time() * 1000)}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
    except requests.exceptions.SSLError:
        # 證交所偶爾會有中繼憑證問題，失敗時退回忽略驗證重試一次
        resp = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
        resp.raise_for_status()

    resp.encoding = "utf-8"
    payload = resp.json()

    result: dict[str, dict[str, Any]] = {}
    blocks = payload.get("a1") or []

    for block in blocks:
        if not isinstance(block, dict):
            continue
        for item in block.get("msgArray") or []:
            if not isinstance(item, dict):
                continue

            code = str(item.get("a") or "").strip().upper()
            if not code:
                continue

            market_price = _parse_float(item.get("e"))
            est_nav = _parse_float(item.get("f"))
            premium_pct = _parse_float(item.get("g"))
            prev_nav = _parse_float(item.get("h"))
            issued_units = _parse_float(item.get("c"))
            units_diff = _parse_float(item.get("d"))

            # 若官方欄位 g 缺漏但市價與預估淨值皆有效，自動補算折溢價(%)
            if premium_pct is None and market_price and est_nav and est_nav > 0:
                premium_pct = round((market_price - est_nav) / est_nav * 100.0, 2)

            region_code = str(item.get("k") or "").strip()

            result[code] = {
                "market_price": round(market_price, 2) if market_price is not None else None,
                "est_nav": round(est_nav, 2) if est_nav is not None else None,
                "prev_nav": round(prev_nav, 2) if prev_nav is not None else None,
                "premium_discount_pct": round(premium_pct, 2) if premium_pct is not None else None,
                "issued_units": issued_units,
                "units_diff": units_diff,
                "nav_date": _parse_date(item.get("i")),
                "nav_time": str(item.get("j") or "").strip(),
                "market_region": REGION_MAP.get(region_code, ""),
            }

    return result


if __name__ == "__main__":
    nav_map = fetch_all_etf_nav()
    print(f"[證交所 MIS] 共取得 {len(nav_map)} 檔 ETF 淨值與折溢價資料")

    for sample in ("0050", "0056", "00981A"):
        if sample in nav_map:
            print(f"  樣本 {sample}: {nav_map[sample]}")

    valid = [
        (code, info)
        for code, info in nav_map.items()
        if info["premium_discount_pct"] is not None
    ]
    top_premium = sorted(valid, key=lambda x: x[1]["premium_discount_pct"], reverse=True)[:5]
    top_discount = sorted(valid, key=lambda x: x[1]["premium_discount_pct"])[:5]

    print("\n--- 溢價前 5 名 ---")
    for code, info in top_premium:
        print(
            f"  {code:6s} | 市價={info['market_price']} | 預估淨值={info['est_nav']} "
            f"| 折溢價={info['premium_discount_pct']:+.2f}% | {info['market_region']}"
        )

    print("\n--- 折價前 5 名 ---")
    for code, info in top_discount:
        print(
            f"  {code:6s} | 市價={info['market_price']} | 預估淨值={info['est_nav']} "
            f"| 折溢價={info['premium_discount_pct']:+.2f}% | {info['market_region']}"
        )