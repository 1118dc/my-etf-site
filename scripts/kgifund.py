import html as html_lib
import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "凱基投信"
LIST_URL = "https://www.kgifund.com.tw/Fund/RedemptionList"
DETAIL_URL = "https://www.kgifund.com.tw/Fund/RedemptionVC"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": LIST_URL,
}


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").replace("%", "").strip()
    text = re.sub(r"^(TWD|NTD|NT|USD)\s*\$?\s*", "", text, flags=re.I)
    text = text.replace("$", "").strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _discover_etfs(session: requests.Session) -> list[tuple[str, str]]:
    """從申購買回清單頁自動掃描全部凱基 ETF（回傳 [(fund_id, fund_name), ...]）。"""
    resp = session.get(LIST_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    decoded = html_lib.unescape(resp.text)

    found: dict[str, str] = {}

    # 1. 頁內嵌的完整清單 JSON（含股票型、債券型、平衡型）
    for label, fid in re.findall(r'"label"\s*:\s*"([^"]+)"\s*,\s*"fundID"\s*:\s*"(J\d+)"', decoded):
        fid = fid.strip()
        label = label.strip()
        if fid and fid not in found:
            found[fid] = label

    # 2. 備援：下拉選單 <option>
    soup = BeautifulSoup(resp.text, "html.parser")
    for opt in soup.find_all("option"):
        fid = str(opt.get("value", "")).strip()
        label = opt.get_text(strip=True)
        if re.fullmatch(r"J\d+", fid) and fid not in found:
            found[fid] = label

    return list(found.items())


def _extract_aum_twd(soup: BeautifulSoup) -> float:
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        if "基金淨資產價值" in line:
            # 先找同一行，找不到再找下一行
            for candidate in lines[idx : idx + 3]:
                m = re.search(r"(?:TWD|NTD|NT)?\s*\$?\s*([\d,]+(?:\.\d+)?)", candidate)
                if m and any(ch.isdigit() for ch in m.group(1)):
                    val = _parse_float(m.group(1))
                    if val > 1000:
                        return val
    return 0.0


def _fetch_one_etf(session: requests.Session, fund_id: str, fallback_name: str) -> dict[str, Any] | None:
    resp = session.post(DETAIL_URL, data={"fundID": fund_id}, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    full_text = soup.get_text(" ", strip=True)

    # 1. 證券代號（如 00915、00749B、009816、00407A）
    code_match = re.search(r"\b(00\d{2,4}[A-Z]?)\b", full_text)
    if not code_match:
        return None
    etf_code = code_match.group(1).upper()

    # 2. 資料日期
    dd_input = soup.find(id="DataDate")
    raw_date = str(dd_input.get("value", "")).strip() if dd_input else ""
    date_match = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", raw_date or full_text)
    if not date_match:
        return None
    data_date = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"

    # 3. 基金資產規模（台幣元 -> 億元）
    aum_twd = _extract_aum_twd(soup)
    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0

    holdings: dict[str, dict[str, Any]] = {}

    # 4A. 解析 <table>（股票、期貨）
    for tb in soup.find_all("table"):
        rows = [
            [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            for tr in tb.find_all("tr")
        ]
        if len(rows) < 2:
            continue

        header = "".join(rows[0])
        is_stock = ("股票代號" in header) or ("證券代號" in header)
        is_future = "期貨代號" in header
        if not (is_stock or is_future):
            continue

        for r in rows[1:]:
            if len(r) < 4:
                continue
            code = r[0].strip()
            name = r[1].strip()
            if not code or code in {"合計", "總計"}:
                continue

            shares = _parse_float(r[2])
            weight = _parse_float(r[3])

            if is_future and len(r) >= 5 and r[4].strip():
                ym = r[4].strip().replace("/", "")
                code = f"{code}_{ym}"

            amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else 0.0
            holdings[code] = {
                "name": name or code,
                "shares": shares,
                "amount": amount,
                "weight": round(weight, 4),
            }

    # 4B. 解析債券型 <li name="content">
    for li in soup.find_all("li", attrs={"name": "content"}):
        spans = [s.get_text(" ", strip=True) for s in li.find_all("span")]
        if len(spans) < 5:
            continue
        code = spans[0].strip()
        name = spans[1].strip()
        if not code or code in {"合計", "總計"}:
            continue

        shares = _parse_float(spans[2])
        raw_amount = _parse_float(spans[3])
        weight = _parse_float(spans[4])

        # 統一以台幣淨資產 * 持債比例換算台幣市值，避免外幣面額/市值單位不一致
        amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else raw_amount
        holdings[code] = {
            "name": name or code,
            "shares": shares,
            "amount": amount,
            "weight": round(weight, 4),
        }

    if not holdings:
        return None

    etf_name = fallback_name.strip()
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
                print(f"[{ISSUER_NAME}] 略過 {fund_id} {fund_name}（無持股明細或尚未掛牌）")
        except Exception as exc:
            print(f"[{ISSUER_NAME}] 抓取失敗 {fund_id} {fund_name}：{exc}")
        time.sleep(0.3)

    return results