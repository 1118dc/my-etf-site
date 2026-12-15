# -*- coding: utf-8 -*-
"""
聯邦投信 (Union Securities Investment Trust) ETF 成分股爬蟲模組
自動從官網 BuyBackList 下拉選單探索全部 ETF，解析 HTML 表格抓取規模與成分股。
"""

import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "聯邦投信"

BUYBACK_URL = "https://www.usitc.com.tw/CustCenter/BuyBackList"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}


def _to_float(val: Any) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^0-9.\-]", "", str(val))
    if not s or s in {"-", "."}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _normalize_date(val: str) -> str:
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", val or "")
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _parse_page(html: str, etf_code: str, etf_name: str) -> dict[str, Any] | None:
    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" "))

    # 1. 資料日期（優先抓「基金淨資產價值」旁的實際淨值／持股資料日）
    data_date = ""
    for pattern in (
        r"日期[：:]\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*基金淨資產價值",
        r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*每基數實際申購總價金",
        r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*現金申購買回清單公告",
    ):
        m = re.search(pattern, text)
        if m:
            data_date = _normalize_date(m.group(1))
            if data_date:
                break

    if not data_date:
        sdate_inp = soup.find("input", {"name": "sDate"})
        if sdate_inp and sdate_inp.get("value"):
            data_date = _normalize_date(sdate_inp.get("value"))

    # 2. 基金淨資產價值（元）
    aum_twd = 0.0
    for tb in soup.find_all("table"):
        rows = [
            [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            for tr in tb.find_all("tr")
        ]
        if not rows:
            continue
        # 橫向表：header=['基金淨資產價值', ...]
        if any("基金淨資產價值" in cell for cell in rows[0]) and len(rows) >= 2:
            for idx, h in enumerate(rows[0]):
                if "基金淨資產價值" in h and idx < len(rows[1]):
                    v = _to_float(rows[1][idx])
                    if v > 0:
                        aum_twd = v
                        break
        # 直向表：['基金淨資產價值(元)', 'NT$ 2,781,655,992']
        if aum_twd <= 0:
            for r in rows:
                if len(r) >= 2 and "基金淨資產價值" in r[0]:
                    v = _to_float(r[1])
                    if v > 0:
                        aum_twd = v
                        break
        if aum_twd > 0:
            break

    aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

    # 3. 解析股票／債券／期貨表格
    holdings: dict[str, dict[str, Any]] = {}
    for tb in soup.find_all("table"):
        trs = tb.find_all("tr")
        if len(trs) < 2:
            continue
        headers = [c.get_text(" ", strip=True) for c in trs[0].find_all(["th", "td"])]
        header_str = " ".join(headers)

        is_holding_table = any(
            k in header_str for k in ("股票代號", "債券代號", "期貨代碼", "證券代號")
        )
        if not is_holding_table:
            continue

        is_future = "期貨" in header_str
        code_idx = next((i for i, h in enumerate(headers) if "代號" in h or "代碼" in h), 0)
        name_idx = next((i for i, h in enumerate(headers) if "名稱" in h), 1)
        qty_idx = next((i for i, h in enumerate(headers) if "股數" in h or "口數" in h or "面額" in h or "張數" in h), 2)
        wt_idx = next((i for i, h in enumerate(headers) if "權重" in h or "比例" in h), 3)
        ym_idx = next((i for i, h in enumerate(headers) if "契約年月" in h), -1)

        for tr in trs[1:]:
            cols = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(cols) <= max(code_idx, name_idx, qty_idx, wt_idx):
                continue

            code = cols[code_idx].strip()
            name = cols[name_idx].strip()
            if not code or code in {"-", "--", "合計", "總計", "無資料", "查無資料"}:
                continue

            if is_future and ym_idx >= 0 and ym_idx < len(cols) and cols[ym_idx].strip():
                ym = cols[ym_idx].strip()
                if ym not in code:
                    code = f"{code}_{ym}"

            shares = _to_float(cols[qty_idx])
            weight = _to_float(cols[wt_idx])
            if shares == 0.0 and weight == 0.0:
                continue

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

    clean_name = re.sub(r"ETF基金$", "ETF", etf_name).strip()
    category = "active" if (etf_code.endswith(("A", "D")) or "主動" in clean_name) else "passive"

    return {
        "etf_code": etf_code,
        "etf_name": clean_name,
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
        resp = session.get(BUYBACK_URL, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        print(f"[{ISSUER_NAME}] 無法開啟申購買回清單頁: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    sel = soup.find("select", {"id": "FundNo"}) or soup.find("select", {"name": "FundNo"})
    if not sel:
        print(f"[{ISSUER_NAME}] 找不到 FundNo 下拉選單")
        return []

    fund_options: list[tuple[str, str]] = []
    for opt in sel.find_all("option"):
        code = (opt.get("value") or "").strip().upper()
        name = opt.get_text(strip=True)
        if code:
            fund_options.append((code, name))

    results: list[dict[str, Any]] = []
    for idx, (code, name) in enumerate(fund_options):
        try:
            html = resp.text if idx == 0 else session.get(
                BUYBACK_URL, params={"FundNo": code}, timeout=30
            ).text
            rec = _parse_page(html, code, name)
            if rec:
                results.append(rec)
                print(
                    f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
                    f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | "
                    f"成分={len(rec['holdings'])} 檔"
                )
            else:
                print(f"  [SKIP] {code} {name} 無有效成分股資料")
        except Exception as e:
            print(f"  [ERR] {code} 抓取失敗: {e}")

        if idx < len(fund_options) - 1:
            time.sleep(0.25)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    if data:
        print("範例前 3 檔成分:", data[0]["etf_code"], list(data[0]["holdings"].items())[:3])