import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

PAGE_URL = "https://www.ctbcinvestments.com.tw/Etf/Buyback"
LIST_URL = "https://www.ctbcinvestments.com.tw/API/etf/ETFCNOList"
BUYBACK_URL = "https://www.ctbcinvestments.com.tw/API/etf/Buyback"
TOKEN = "www.ctbcinvestments.com"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Origin": "https://www.ctbcinvestments.com.tw",
    "Referer": PAGE_URL,
}
TW_TZ = timezone(timedelta(hours=8))


def create_session() -> requests.Session:
    """模擬瀏覽器先開一次中信官網領取 Cookie，避免觸發 403/405 防火牆。"""
    s = requests.Session()
    s.headers.update(HEADERS)
    s.get(PAGE_URL, timeout=20)
    return s


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").strip()
    if not text or text in {"--", "---", "N/A", "-"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def normalize_date(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return text[:10].replace("/", "-")


def discover_etfs(session: requests.Session) -> list[dict[str, str]]:
    """自動取得中信投信全部 ETF 清單（未來出新商品會自動納入）。"""
    resp = session.post(
        LIST_URL,
        params={"token": TOKEN},
        json={},
        timeout=20,
    )
    resp.raise_for_status()
    rows = (resp.json().get("Data") or {}).get("List") or []

    seen: set[str] = set()
    unique_rows: list[dict[str, str]] = []
    for r in rows:
        code = str(r.get("ETF_ID") or "").strip()
        fid = str(r.get("FID") or "").strip()
        if code and fid and code not in seen:
            seen.add(code)
            unique_rows.append(r)

    print(f"[中信投信] 自動掃描到 {len(unique_rows)} 檔 ETF")
    return unique_rows


def fetch_single_etf(
    session: requests.Session,
    fid: str,
    preferred_date: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """抓取單檔中信 ETF 最新公告日的淨資產規模與股票／債券明細。"""
    today_tw = datetime.now(TW_TZ).date()
    base_dates = [
        (today_tw + timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in (1, 0, -1, -2, -3, -4, -5)
    ]
    candidate_dates = (
        [preferred_date] + [d for d in base_dates if d != preferred_date]
        if preferred_date
        else base_dates
    )

    payload: dict[str, Any] | None = None
    matched_date: str | None = None
    for idx, query_date in enumerate(candidate_dates):
        if idx > 0:
            time.sleep(0.5)
        resp = session.post(
            BUYBACK_URL,
            params={"token": TOKEN},
            json={"FID": fid, "StartDate": query_date, "token": TOKEN},
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        data = body.get("Data")
        if body.get("ResultCode") == 0 and isinstance(data, dict) and data.get("Data"):
            payload = data
            matched_date = query_date
            break

    if not payload:
        return None, preferred_date

    summary = (payload.get("Data") or [{}])[0]
    data_date = normalize_date(
        summary.get("淨值日期") or summary.get("NAV_DATE") or summary.get("公告日")
    )
    nav = parse_float(summary.get("基金淨資產價值"))
    if not data_date or nav <= 0:
        return None, matched_date

    aum_bn = round(nav / 1e8, 2)
    details = payload.get("Detail") or []
    holdings: dict[str, dict[str, Any]] = {}

    def collect_sections(allowed_codes: set[str]) -> None:
        for sec in details:
            sec_code = str(sec.get("Code") or "").strip().upper()
            if sec_code not in allowed_codes:
                continue
            for item in sec.get("Data") or []:
                code = str(item.get("code_") or "").strip()
                shares = parse_float(item.get("qty_"))
                weight = parse_float(item.get("weights_"))
                amount = parse_float(item.get("amount_"))
                if amount <= 0 and weight > 0:
                    amount = nav * (weight / 100.0)
                if not code or (shares <= 0 and weight <= 0):
                    continue
                name = str(item.get("name_") or item.get("ename_") or code).strip()
                holdings[code] = {
                    "name": name,
                    "shares": shares,
                    "amount": amount,
                    "weight": round(weight, 2),
                }

    collect_sections({"STOCK", "ETF", "FUND", "ADR", "DR"})
    if not holdings:
        collect_sections({"BOND"})

    if not holdings:
        return None, matched_date

    return {"data_date": data_date, "aum_bn": aum_bn, "holdings": holdings}, matched_date


def fetch_all_etfs() -> list[dict[str, Any]]:
    """對外統一出口：回傳中信投信所有 ETF 的標準化清單。"""
    session = create_session()
    results: list[dict[str, Any]] = []
    preferred_date: str | None = None

    for item in discover_etfs(session):
        fid = str(item.get("FID") or "").strip()
        etf_code = str(item.get("ETF_ID") or "").strip()
        etf_name = str(item.get("FID_SNAME") or etf_code).strip()
        if not fid or not etf_code:
            continue

        try:
            data, preferred_date = fetch_single_etf(session, fid, preferred_date)
            time.sleep(1.0)
        except requests.HTTPError as exc:
            # 萬一中途 Cookie 失效遇到 403/405，重領一次 Cookie 再重試
            if exc.response is not None and exc.response.status_code in {403, 405}:
                time.sleep(3.0)
                try:
                    session = create_session()
                    data, preferred_date = fetch_single_etf(session, fid, preferred_date)
                    time.sleep(1.0)
                except Exception as retry_exc:
                    print(f"[中信投信] {etf_code} 重試仍異常，略過：{retry_exc}")
                    continue
            else:
                print(f"[中信投信] {etf_code} 抓取異常，略過：{exc}")
                continue
        except Exception as exc:
            print(f"[中信投信] {etf_code} 抓取異常，略過：{exc}")
            time.sleep(2.0)
            continue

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
            "issuer": "中信投信",
            "category": category,
            "data_date": data["data_date"],
            "aum_bn": data["aum_bn"],
            "holdings": data["holdings"],
        })
    return results