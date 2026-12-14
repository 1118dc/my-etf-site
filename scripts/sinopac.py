import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

ISSUER_NAME = "永豐投信"
BASE_PCF_URL = "https://sitc.sinopac.com/SinopacEtfs/Etfs/Pcf"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": BASE_PCF_URL,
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


def _discover_etfs(session: requests.Session) -> list[tuple[str, str]]:
    """從永豐 PCF 頁面自動掃描全部永豐 ETF。"""
    resp = session.get(BASE_PCF_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    found: dict[str, str] = {}
    for opt in soup.find_all("option"):
        code = str(opt.get("value") or "").strip().upper()
        name = opt.get_text(" ", strip=True)
        if re.fullmatch(r"00\d{2,4}[A-Z]?", code) and code not in found:
            found[code] = name or code

    return list(found.items())


def _extract_data_date(full_text: str) -> str | None:
    # 優先抓「基金淨資產價值」或「每受益權單位淨資產價值」前面的實際淨值／持股日
    for pattern in (
        r"(20\d{2})[/-](\d{2})[/-](\d{2})\s*基金淨資產價值",
        r"(20\d{2})[/-](\d{2})[/-](\d{2})\s*每受益權單位淨資產價值",
        r"資料日期[：:\s]*(20\d{2})[/-](\d{2})[/-](\d{2})",
        r"(20\d{2})[/-](\d{2})[/-](\d{2})",
    ):
        m = re.search(pattern, full_text)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _fetch_one_etf(
    session: requests.Session,
    etf_code: str,
    etf_name: str,
) -> dict[str, Any] | None:
    url = f"{BASE_PCF_URL}/{etf_code}"
    resp = session.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    full_text = soup.get_text(" ", strip=True)

    data_date = _extract_data_date(full_text)
    if not data_date:
        return None

    tables = soup.find_all("table")
    parsed_tables: list[list[list[str]]] = []
    aum_twd = 0.0

    for tb in tables:
        rows = [
            [c.get_text(" ", strip=True).replace("\xa0", " ") for c in tr.find_all(["th", "td"])]
            for tr in tb.find_all("tr")
        ]
        rows = [r for r in rows if any(cell for cell in r)]
        if not rows:
            continue
        parsed_tables.append(rows)

        if aum_twd == 0.0:
            for r in rows:
                if len(r) >= 2 and "基金淨資產價值" in r[0]:
                    val = _parse_float(r[1])
                    if val > 1000:
                        aum_twd = val
                        break

    aum_bn = round(aum_twd / 1e8, 2) if aum_twd > 0 else 0.0
    holdings: dict[str, dict[str, Any]] = {}

    for rows in parsed_tables:
        # 略過手機版 2 欄重複小表格，只讀桌面版多欄明細表
        if len(rows) < 2 or len(rows[0]) < 3:
            continue

        col_names = rows[0]
        idx_code = _find_col_index(col_names, ("代碼", "代號", "ISIN"))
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