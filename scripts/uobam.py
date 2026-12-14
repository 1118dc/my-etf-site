import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ISSUER_NAME = "大華銀投信"
LIST_URL = "https://www.uobam.com.tw/json/reply/WebSiteStockListRequest"
PCF_URL = "https://www.uobam.com.tw/json/reply/WebSitePcfRequest"
TW_TZ = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.uobam.com.tw/fund/etf/pcf",
}


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace("\xa0", " ").replace(",", "").replace("%", "").strip()
    text = re.sub(r"^(TWD|NTD|NT|USD)\s*\$?\s*", "", text, flags=re.I)
    text = text.replace("$", "").strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _parse_ms_date(raw: Any) -> str | None:
    text = str(raw or "").strip()
    m = re.search(r"/Date\((-?\d+)", text)
    if m:
        ts_ms = int(m.group(1))
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=TW_TZ)
        return dt.strftime("%Y-%m-%d")
    m2 = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", text)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return None


def _clean_etf_name(raw_name: str) -> str:
    name = re.sub(r"[（(]本基金.*?[）)]", "", raw_name).strip()
    name = re.sub(r"\s+", " ", name)
    return name


def _clean_code(raw_code: str) -> str:
    code = raw_code.strip()
    m = re.fullmatch(r"([0-9A-Za-z]+)\s+TT", code, flags=re.I)
    if m:
        return m.group(1).upper()
    return code


def _discover_etfs(session: requests.Session) -> list[tuple[str, str]]:
    """從 WebSiteStockListRequest 自動掃描全部大華銀 ETF。"""
    resp = session.get(LIST_URL, headers=HEADERS, timeout=20, verify=False)
    resp.raise_for_status()
    payload = resp.json()

    items = payload.get("resultP") or payload.get("list") or []
    found: dict[str, str] = {}
    for item in items:
        if item.get("ec001") != 3:
            continue
        res_list = item.get("result") or []
        if not res_list:
            continue
        first = res_list[0]
        fid = str(first.get("fundID") or "").strip()
        name = str(first.get("twName") or item.get("twName") or fid).strip()
        if fid and fid not in found:
            found[fid] = _clean_etf_name(name)

    return list(found.items())


def _fetch_one_etf(
    session: requests.Session,
    fund_id: str,
    fallback_name: str,
) -> dict[str, Any] | None:
    resp = session.get(
        PCF_URL,
        params={"fundID": fund_id, "pcfDate": ""},
        headers=HEADERS,
        timeout=25,
        verify=False,
    )
    resp.raise_for_status()
    data = resp.json()

    etf_code = str(data.get("etf002") or "").strip().upper()
    if not etf_code:
        return None

    data_date = _parse_ms_date(data.get("datadate") or data.get("publish") or data.get("announce"))
    if not data_date:
        return None

    aum_twd = _parse_float(data.get("totalAV"))
    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0

    holdings: dict[str, dict[str, Any]] = {}
    for row in data.get("result") or []:
        kind = str(row.get("kind") or "").strip().lower()
        if kind not in {"stock", "bond", "futures"}:
            continue

        code = _clean_code(str(row.get("code") or ""))
        if not code:
            continue

        dym = str(row.get("dym") or "").strip().replace("/", "")
        if kind == "futures" and dym:
            code = f"{code}_{dym}"

        name = str(row.get("cName") or code).strip()
        shares = _parse_float(row.get("qty"))
        weight = _parse_float(row.get("weight"))
        raw_amt = _parse_float(row.get("amt"))
        amount = raw_amt if raw_amt > 0 else (round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else 0.0)

        holdings[code] = {
            "name": name or code,
            "shares": shares,
            "amount": amount,
            "weight": round(weight, 4),
        }

    if not holdings:
        return None

    etf_name = _clean_etf_name(str(data.get("twName") or fallback_name))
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
    for fund_id, fund_name in etf_list:
        try:
            item = _fetch_one_etf(session, fund_id, fund_name)
            if item:
                results.append(item)
            else:
                print(f"[{ISSUER_NAME}] 略過 {fund_id} {fund_name}（無持股明細）")
        except Exception as exc:
            print(f"[{ISSUER_NAME}] 抓取失敗 {fund_id} {fund_name}：{exc}")
        time.sleep(0.25)

    return results