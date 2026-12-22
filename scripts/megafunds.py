import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup
from tw_proxy import create_tw_session

ISSUER_NAME = "兆豐投信"
PCF_URL = "https://www.megafunds.com.tw/MEGA/etf/trade_pcf.aspx"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": PCF_URL,
    "Origin": "https://www.megafunds.com.tw",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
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


def _find_col_index(col_names: list[str], keywords: tuple[str, ...]) -> int | None:
    for idx, name in enumerate(col_names):
        for kw in keywords:
            if kw in name:
                return idx
    return None


def _build_form_data(soup: BeautifulSoup, fund_id: str) -> dict[str, str]:
    form = soup.find("form") or soup
    data: dict[str, str] = {}

    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        itype = str(inp.get("type") or "text").lower()
        if itype in {"hidden", "text", "date"}:
            data[name] = str(inp.get("value") or "")

    data["ctl00$ContentPlaceHolder1$category_id"] = ""
    data["ctl00$ContentPlaceHolder1$fund_id"] = fund_id
    data["ctl00$ContentPlaceHolder1$button1"] = "查 詢"
    return data


def _extract_date_and_aum(soup: BeautifulSoup) -> tuple[str | None, float]:
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines() if ln.strip()]
    data_date: str | None = None
    aum_twd = 0.0

    for idx, ln in enumerate(lines):
        if data_date is None and ("查詢日期" in ln or "資料日期" in ln):
            for cand in lines[idx : idx + 3]:
                m = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", cand)
                if m:
                    data_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                    break

        if aum_twd == 0.0 and "基金淨資產價值" in ln:
            for cand in lines[idx : idx + 3]:
                m = re.search(r"(?:TWD|NTD|NT)?\s*\$?\s*([\d,]+(?:\.\d+)?)", cand)
                if m:
                    val = _parse_float(m.group(1))
                    if val > 1000:
                        aum_twd = val
                        break

    if data_date is None:
        m = re.search(r"(20\d{2})[/-](\d{2})[/-](\d{2})", " ".join(lines))
        if m:
            data_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"

    return data_date, aum_twd


def _parse_page(soup: BeautifulSoup, fallback_name: str) -> dict[str, Any] | None:
    full_text = soup.get_text(" ", strip=True)

    # 抓證券代號（如 00690、00913、00921、00957B、00980T、004xxA）
    m_code = re.search(r"\b(00\d{2,4}[A-Z]?)\b", full_text)
    if not m_code:
        return None
    etf_code = m_code.group(1).upper()

    data_date, aum_twd = _extract_date_and_aum(soup)
    if not data_date:
        return None
    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0

    holdings: dict[str, dict[str, Any]] = {}
    for tb in soup.find_all("table"):
        rows = [
            [c.get_text(" ", strip=True).replace("\xa0", " ") for c in tr.find_all(["th", "td"])]
            for tr in tb.find_all("tr")
        ]
        rows = [r for r in rows if any(cell for cell in r)]
        if len(rows) < 2 or len(rows[0]) < 3:
            continue

        col_names = rows[0]
        idx_code = _find_col_index(col_names, ("代號", "代碼", "ISIN"))
        idx_name = _find_col_index(col_names, ("名稱",))
        idx_qty = _find_col_index(col_names, ("股數", "口數", "面額", "單位數", "數量"))
        idx_weight = _find_col_index(col_names, ("權重", "比例", "比重"))
        idx_amt = _find_col_index(col_names, ("金額", "市值"))
        idx_ym = _find_col_index(col_names, ("契約年月", "到期日", "年月"))

        if idx_code is None or idx_weight is None:
            continue

        is_future = any("期貨" in c for c in col_names)

        for r in rows[1:]:
            if len(r) <= max(idx_code, idx_weight):
                continue
            code = r[idx_code].strip()
            if not code or "合計" in code or "總計" in code or code == "-":
                continue

            name = r[idx_name].strip() if (idx_name is not None and idx_name < len(r)) else code
            shares = _parse_float(r[idx_qty]) if (idx_qty is not None and idx_qty < len(r)) else 0.0
            weight = _parse_float(r[idx_weight])
            raw_amt = _parse_float(r[idx_amt]) if (idx_amt is not None and idx_amt < len(r)) else 0.0

            if is_future and idx_ym is not None and idx_ym < len(r):
                ym = r[idx_ym].strip().replace("/", "")
                if ym:
                    code = f"{code}_{ym}"

            amount = round(aum_twd * (abs(weight) / 100.0), 2) if (aum_twd > 0 and weight != 0) else raw_amt
            holdings[code] = {
                "name": name or code,
                "shares": shares,
                "amount": amount,
                "weight": round(weight, 4),
            }

    if not holdings:
        return None

    etf_name = re.sub(r"ETF基金$", "", fallback_name.strip()).strip()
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
    session, resp = create_tw_session(
        PCF_URL,
        HEADERS,
        validator=lambda r: "__VIEWSTATE" in r.text and "fund_id" in r.text,
        direct_timeout=20,
    )
    session.cookies.update(resp.cookies)
    soup = BeautifulSoup(resp.text, "html.parser")

    fund_select = soup.find("select", attrs={"id": "fund_id"}) or soup.find(
        "select", attrs={"name": "ctl00$ContentPlaceHolder1$fund_id"}
    )
    etf_list: list[tuple[str, str]] = []
    if fund_select:
        for opt in fund_select.find_all("option"):
            fid = str(opt.get("value") or "").strip()
            fname = opt.get_text(" ", strip=True)
            if fid:
                etf_list.append((fid, fname))

    print(f"[{ISSUER_NAME}] 自動掃描到 {len(etf_list)} 檔 ETF")

    results: list[dict[str, Any]] = []
    current_soup = soup

    for idx, (fund_id, fund_name) in enumerate(etf_list):
        try:
            if idx == 0:
                page_soup = current_soup
            else:
                form_data = _build_form_data(current_soup, fund_id)
                r = session.post(PCF_URL, data=form_data, headers=HEADERS, timeout=25)
                r.raise_for_status()
                page_soup = BeautifulSoup(r.text, "html.parser")
                current_soup = page_soup

            item = _parse_page(page_soup, fund_name)
            if item:
                results.append(item)
            else:
                print(f"[{ISSUER_NAME}] 略過 {fund_id} {fund_name}（無持股明細）")
        except Exception as exc:
            print(f"[{ISSUER_NAME}] 抓取失敗 {fund_id} {fund_name}：{exc}")
        time.sleep(0.3)

    return results