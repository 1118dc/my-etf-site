import io
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.fhtrust.com.tw"
SEED_URL = "https://www.fhtrust.com.tw/ETF/etf_detail/ETF21"
DETAIL_URL_TMPL = "https://www.fhtrust.com.tw/ETF/etf_detail/{fund_id}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": SEED_URL,
}
XLSX_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = re.sub(r"[^0-9.\-]", "", str(value))
    if not text or text in {"-", "."}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def read_xlsx_rows(content: bytes) -> list[list[str]]:
    """使用 Python 內建 zipfile 讀取 .xlsx 第一張工作表，免裝額外套件。"""
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("s:si", XLSX_NS):
                shared.append("".join(t.text or "" for t in si.findall(".//s:t", XLSX_NS)))

        sheets = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))
        if not sheets:
            return []
        sroot = ET.fromstring(z.read(sheets[0]))

        rows: list[list[str]] = []
        for row in sroot.findall(".//s:sheetData/s:row", XLSX_NS):
            vals: list[str] = []
            for c in row.findall("s:c", XLSX_NS):
                cell_type = c.get("t")
                v = c.find("s:v", XLSX_NS)
                if cell_type == "inlineStr":
                    vals.append("".join(x.text or "" for x in c.findall(".//s:t", XLSX_NS)).strip())
                elif v is None or v.text is None:
                    vals.append("")
                elif cell_type == "s":
                    idx = int(v.text)
                    vals.append(shared[idx].strip() if 0 <= idx < len(shared) else "")
                else:
                    vals.append(v.text.strip())
            if any(vals):
                rows.append(vals)
        return rows


def discover_etfs(session: requests.Session) -> list[dict[str, str]]:
    """自動掃描復華投信全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = session.get(SEED_URL, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen: set[str] = set()
    etfs: list[dict[str, str]] = []
    for opt in soup.find_all("option"):
        fund_id = str(opt.get("value") or "").strip()
        label = opt.get_text(" ", strip=True)
        if not fund_id.startswith("ETF") or "_" not in label:
            continue
        etf_code, etf_name = [p.strip() for p in label.split("_", 1)]
        if not etf_code or etf_code in seen:
            continue
        seen.add(etf_code)
        etfs.append({
            "fund_id": fund_id,
            "etf_code": etf_code,
            "etf_name": etf_name or etf_code,
        })

    print(f"[復華投信] 自動掃描到 {len(etfs)} 檔 ETF")
    return etfs


def fetch_single_etf(session: requests.Session, fund_id: str) -> dict[str, Any] | None:
    """從復華 ETF 內頁取得最新 Excel 下載連結並解析完整持股（支援股票／債券／期貨）。"""
    r_page = session.get(DETAIL_URL_TMPL.format(fund_id=fund_id), timeout=20)
    r_page.raise_for_status()

    m_excel = re.search(r"/api/assetsExcel/[A-Za-z0-9]+/\d{8}", r_page.text)
    if not m_excel:
        return None

    excel_path = m_excel.group(0)
    date_digits = excel_path.rsplit("/", 1)[-1]
    data_date = f"{date_digits[:4]}-{date_digits[4:6]}-{date_digits[6:8]}"

    r_xls = session.get(f"{BASE_URL}{excel_path}", timeout=20)
    r_xls.raise_for_status()
    rows = read_xlsx_rows(r_xls.content)
    if not rows:
        return None

    nav = 0.0
    stock_holdings: dict[str, dict[str, Any]] = {}
    bond_holdings: dict[str, dict[str, Any]] = {}
    future_holdings: dict[str, dict[str, Any]] = {}
    mode: str | None = None
    col_map: dict[str, int] = {}

    for i, row in enumerate(rows):
        first = row[0].strip() if row else ""
        joined = " ".join(row)

        if "日期" in first:
            m_d = re.search(r"(\d{4}[/-]\d{2}[/-]\d{2})", joined)
            if m_d:
                data_date = m_d.group(1).replace("/", "-")
            continue

        if "基金資產淨值" in first:
            if len(row) >= 2 and parse_float(row[1]) > 0:
                nav = parse_float(row[1])
            elif i + 1 < len(rows) and parse_float(rows[i + 1][0]) > 0:
                nav = parse_float(rows[i + 1][0])
            continue

        # 動態偵測表頭（同時支援「代號」與「證券代碼」，以及 5 欄股票 / 7 欄債券）
        if ("代號" in first or "代碼" in first) and ("權重" in joined or "比例" in joined):
            if "期貨" in first or "期貨" in joined:
                mode = "future"
            elif "債券" in joined or "面額" in joined:
                mode = "bond"
            else:
                mode = "stock"

            def _find_idx(kws: tuple[str, ...], fallback: int) -> int:
                for idx, cell in enumerate(row):
                    if any(k in cell for k in kws):
                        return idx
                return fallback

            col_map = {
                "code": 0,
                "name": _find_idx(("名稱",), 1),
                "qty": _find_idx(("股數", "口數", "面額", "張數", "數量"), 2),
                "amt": _find_idx(("市值", "金額"), 3),
                "wt": _find_idx(("權重", "比例", "比重"), len(row) - 1),
            }
            continue

        if any(k in first for k in ("項目", "其他", "現金", "保證金")):
            mode = None
            continue

        if mode is None or any(k in first for k in ("合計", "小計", "總計")):
            continue

        need_len = max(col_map.values()) + 1
        if len(row) < need_len:
            continue

        code = row[col_map["code"]].strip()
        name = row[col_map["name"]].strip() or code
        shares = parse_float(row[col_map["qty"]])
        amount = parse_float(row[col_map["amt"]])
        weight = parse_float(row[col_map["wt"]])
        if not code or (shares == 0 and weight == 0):
            continue

        target = (
            future_holdings
            if mode == "future"
            else (bond_holdings if mode == "bond" else stock_holdings)
        )
        target[code] = {
            "name": name,
            "shares": shares,
            "amount": amount,
            "weight": round(weight, 4),
        }

    holdings = stock_holdings or bond_holdings or future_holdings
    if not holdings:
        return None

    if nav <= 0:
        valid = [h for h in holdings.values() if h["amount"] > 0 and h["weight"] > 0]
        if valid:
            top = max(valid, key=lambda x: x["weight"])
            nav = top["amount"] / (top["weight"] / 100.0)

    aum_bn = round(nav / 1e8, 2) if nav > 0 else 0.0
    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳復華投信所有 ETF 的標準化清單。"""
    session = requests.Session()
    session.headers.update(HEADERS)

    results: list[dict[str, Any]] = []
    for item in discover_etfs(session):
        fund_id = item["fund_id"]
        etf_code = item["etf_code"]
        etf_name = item["etf_name"]
        try:
            data = fetch_single_etf(session, fund_id)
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
                "issuer": "復華投信",
                "category": category,
                "data_date": data["data_date"],
                "aum_bn": data["aum_bn"],
                "holdings": data["holdings"],
            })
        except Exception as exc:
            print(f"[復華投信] {etf_code} 抓取異常，略過：{exc}")
    return results