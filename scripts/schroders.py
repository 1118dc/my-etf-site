# -*- coding: utf-8 -*-
"""
施羅德投信 (Schroders Taiwan) ETF 成分股爬蟲模組
自動從官網 Global Fund Centre getShareClassList 探索全部台灣 ETF，
再透過 getEtfPcfAndFundHoldings 抓取基金規模、資料日期與完整持股明細。
"""

import html as html_lib
import json
import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "施羅德投信"

API_BASE = "https://fev2-vite.schdr.eu-central-1.isgdigital.com/api/v1"
SSR_BASE = "https://body.nextjs.schdr.eu-central-1.isgdigital.com"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.schroders.com/",
}


def _strip_html(val: Any) -> str:
    if val is None:
        return ""
    s = html_lib.unescape(str(val))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _to_float(val: Any) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = _strip_html(val)
    s = re.sub(r"[^0-9.\-]", "", s)
    if not s or s in {"-", "."}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _normalize_date(val: Any) -> str:
    s = _strip_html(val)
    if not s:
        return ""
    # 歐式 DD.MM.YYYY（如 14.12.2026）
    m_eu = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", s)
    if m_eu:
        return f"{int(m_eu.group(3)):04d}-{int(m_eu.group(2)):02d}-{int(m_eu.group(1)):02d}"
    # YYYY-MM-DD / YYYY/MM/DD
    m_iso = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", s)
    if m_iso:
        return f"{int(m_iso.group(1)):04d}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    # 美式 MM/DD/YYYY
    m_us = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", s)
    if m_us:
        return f"{int(m_us.group(3)):04d}-{int(m_us.group(1)):02d}-{int(m_us.group(2)):02d}"
    return ""


def _clean_etf_name(raw_name: str, etf_code: str) -> str:
    name = _strip_html(raw_name)
    name = re.sub(r"[\(（][^\)）]*(?:配息|收益平準金|本金)[^\)）]*[\)）]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name or etf_code


def _clean_stock_code(raw_code: str) -> str:
    code = _strip_html(raw_code).strip()
    if not code:
        return ""
    # 清理台股 .TW / .TWO 或 TT / TW 後綴（例如 "6223.TWO" -> "6223"）
    m_tw = re.match(r"^(\d{4,6}[A-Za-z]?)(?:\.(?:TW|TWO)|\s+(?:TT|TW))$", code, re.IGNORECASE)
    if m_tw:
        return m_tw.group(1).upper()
    return code


def _fetch_isin(session: requests.Session, external_id: str) -> str:
    """從 SSR 詳情頁的 vike_pageContext 取出基金 ISIN（如 TW00000419A3）。"""
    u = f"{SSR_BASE}/zh-tw/tw/etf/fund/{external_id}/"
    params = {
        "language": "zh-tw",
        "location": "tw",
        "channel": "etf",
        "clientId": "schdr",
        "clientVersion": "v1",
        "externalId": external_id,
        "r": f"/fund/{external_id}/",
    }
    resp = session.get(u, params=params, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    sc = soup.find("script", {"id": "vike_pageContext"})
    if sc and sc.string:
        ctx = json.loads(sc.string)
        sc_obj = ((ctx.get("data") or {}).get("body") or {}).get("shareClass") or {}
        isin = str(sc_obj.get("isin") or "").strip()
        if isin:
            return isin
    m = re.search(r'"isin"\s*:\s*"(TW[0-9A-Z]{10})"', resp.text)
    return m.group(1) if m else ""


def _fetch_single_etf(
    session: requests.Session, item: dict[str, Any]
) -> dict[str, Any] | None:
    external_id = str(item.get("id") or "").strip()
    vals = item.get("values") or {}
    etf_code = (
        str(vals.get("tradingSymbol") or vals.get("identifier") or "").strip().upper()
    )
    if not external_id or not etf_code:
        return None

    etf_name = _clean_etf_name(
        vals.get("nameRaw") or item.get("name") or etf_code,
        etf_code,
    )
    category = "active" if (etf_code.endswith(("A", "D")) or "主動" in etf_name) else "passive"

    isin = _fetch_isin(session, external_id)
    if not isin:
        print(f"  [WARN] {etf_code} ({external_id}) 找不到 ISIN，略過")
        return None

    r = session.get(
        f"{API_BASE}/getEtfPcfAndFundHoldings",
        params={
            "isin": isin,
            "externalId": external_id,
            "location": "tw",
            "channel": "etf",
            "language": "zh-tw",
        },
        timeout=30,
    )
    r.raise_for_status()
    payload = r.json()
    if isinstance(payload, dict) and payload.get("isErr"):
        return None

    sec = (payload.get("body") or payload).get("fxPcfSubscriptionRedemptionSection") or {}
    if not isinstance(sec, dict):
        return None

    # 1. 基金規模（元）與資料日期
    aum_twd = 0.0
    data_date = ""
    sub_red = sec.get("subscriptionRedemption") or {}
    for it in sub_red.get("items") or []:
        if not isinstance(it, dict):
            continue
        attr = str(it.get("attribute") or "")
        label = _strip_html(it.get("label"))
        if attr == "netAssets" or "淨資產價值" in label:
            v = _to_float(it.get("value"))
            if v > 0:
                aum_twd = v
            dt = _normalize_date(it.get("asOfDate"))
            if dt:
                data_date = dt
            break

    if not data_date:
        data_date = (
            _normalize_date(vals.get("priceEndDateRaw"))
            or _normalize_date(vals.get("priceEndDate"))
            or _normalize_date(sub_red.get("heading"))
        )

    aum_bn = round(aum_twd / 1e8, 4) if aum_twd > 0 else 0.0

    # 2. 解析持股明細 groups
    holdings: dict[str, dict[str, Any]] = {}
    groups = (sec.get("holdings") or {}).get("groups") or []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        title = _strip_html(grp.get("title"))
        if any(skip in title for skip in ("現金", "保證金", "附買回", "附條件", "特性")):
            continue

        cols = [_strip_html(c) for c in (grp.get("columns") or [])]

        def _find_col(kws: tuple[str, ...], default_idx: int) -> int:
            for idx, c in enumerate(cols):
                if any(k in c for k in kws):
                    return idx
            return default_idx if default_idx < len(cols) else -1

        code_idx = _find_col(("代號", "代碼"), 0)
        name_idx = _find_col(("名稱",), 1)
        qty_idx = _find_col(("股數", "口數", "面額", "張數", "數量"), 2)
        amt_idx = _find_col(("金額", "市值"), 3)
        wt_idx = _find_col(("權重", "比例", "比重"), 4)

        if code_idx < 0:
            continue

        for row in grp.get("rows") or []:
            if not isinstance(row, list) or len(row) <= code_idx:
                continue

            code = _clean_stock_code(row[code_idx])
            name = _strip_html(row[name_idx]) if 0 <= name_idx < len(row) else code
            if not code or code in {"-", "--", "合計", "總計"}:
                continue

            shares = _to_float(row[qty_idx]) if 0 <= qty_idx < len(row) else 0.0
            amount = _to_float(row[amt_idx]) if 0 <= amt_idx < len(row) else 0.0
            weight = _to_float(row[wt_idx]) if 0 <= wt_idx < len(row) else 0.0

            if amount == 0.0 and aum_twd > 0 and weight != 0.0:
                amount = round(aum_twd * weight / 100.0, 2)

            if shares == 0.0 and amount == 0.0 and weight == 0.0:
                continue

            if code in holdings:
                holdings[code]["shares"] += shares
                holdings[code]["amount"] = round(holdings[code]["amount"] + amount, 2)
                holdings[code]["weight"] = round(holdings[code]["weight"] + weight, 4)
            else:
                holdings[code] = {
                    "name": name or code,
                    "shares": shares,
                    "amount": round(amount, 2),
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
        r = session.get(
            f"{API_BASE}/getShareClassList",
            params={
                "location": "tw",
                "channel": "etf",
                "language": "zh-tw",
                "pageIndex": "0",
                "pageSize": "50",
            },
            timeout=30,
        )
        r.raise_for_status()
        items = (r.json() or {}).get("items") or []
    except Exception as e:
        print(f"[{ISSUER_NAME}] 無法取得 ETF 清單: {e}")
        return []

    results: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        code_hint = ((item.get("values") or {}).get("identifier") or item.get("id"))
        try:
            rec = _fetch_single_etf(session, item)
            if rec:
                results.append(rec)
                print(
                    f"  [OK] {rec['etf_code']} {rec['etf_name']} | "
                    f"日期={rec['data_date']} | 規模={rec['aum_bn']:.2f}億 | "
                    f"成分={len(rec['holdings'])} 檔"
                )
            else:
                print(f"  [SKIP] {code_hint} 無有效成分股資料")
        except Exception as e:
            print(f"  [ERR] {code_hint} 抓取失敗: {e}")

        if idx < len(items) - 1:
            time.sleep(0.3)

    print(f"[{ISSUER_NAME}] 完成，共 {len(results)} 檔 ETF。")
    return results


if __name__ == "__main__":
    data = fetch_all_etfs()
    if data:
        print("範例前 3 檔成分:", data[0]["etf_code"], list(data[0]["holdings"].items())[:3])