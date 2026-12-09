import html
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
import requests

TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
EZMONEY_BASE = "https://www.ezmoney.com.tw/ETF/Fund/Info?fundCode={fund_code}"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "public" / "data"
LATEST_PATH = OUTPUT_DIR / "latest.json"


def parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).replace(",", "").strip()
    if not text or text in {"--", "---", "N/A", "X"}:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def fetch_json_with_retry(url: str, retries: int = 3, delay_sec: int = 10) -> list[dict[str, Any]]:
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[重試 {attempt}/{retries}] 抓取失敗 {url}：{exc}")
            if attempt < retries:
                time.sleep(delay_sec)
    raise RuntimeError(f"無法取得盤後股價，終止更新以保留舊檔：{url}")


def fetch_market_prices_strict() -> dict[str, dict[str, Any]]:
    """抓取台股上市（TWSE）與上櫃（TPEx）盤後收盤價與 VWAP 均價。"""
    prices: dict[str, dict[str, Any]] = {}

    for row in fetch_json_with_retry(TWSE_URL):
        code = str(row.get("Code", "")).strip()
        if not code:
            continue
        close = parse_float(row.get("ClosingPrice"))
        vol = parse_float(row.get("TradeVolume"))
        val = parse_float(row.get("TradeValue"))
        vwap = (val / vol) if vol > 0 else close
        prices[code] = {"name": str(row.get("Name", "")).strip(), "close": round(close, 2), "vwap": round(vwap, 2)}

    for row in fetch_json_with_retry(TPEX_URL):
        code = str(row.get("SecuritiesCompanyCode", "")).strip()
        if not code:
            continue
        close = parse_float(row.get("Close"))
        vol = parse_float(row.get("TradingShares"))
        val = parse_float(row.get("TransactionAmount"))
        vwap = (val / vol) if vol > 0 else close
        prices[code] = {"name": str(row.get("CompanyName", "")).strip(), "close": round(close, 2), "vwap": round(vwap, 2)}

    print(f"[OK] 已取得 {len(prices)} 檔台股上市櫃盤後價量")
    return prices


def discover_ezmoney_etfs() -> dict[str, dict[str, str]]:
    """自動掃描統一投信官網全部 ETF（未來推出新商品會自動納入）。"""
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

    print(f"[OK] 自動掃描到統一投信共 {len(found)} 檔 ETF")
    return found


def fetch_ezmoney_etf(fund_code: str) -> dict[str, Any] | None:
    """抓取單檔統一 ETF 的真實資料日、資產規模與成分股／債券明細。"""
    resp = requests.get(EZMONEY_BASE.format(fund_code=fund_code), headers=HEADERS, timeout=20)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    clean_text = html.unescape(resp.text)
    matches = re.findall(r'\{[^{}]*"TranDate"[^{}]*"DetailCode"[^{}]*\}', clean_text)
    all_items = [json.loads(m) for m in matches]
    if not all_items:
        return None

    # 股票型優先抓 AssetCode == "ST"；若是債券型則改抓有權重且非現金/期貨的部位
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


def build_etf_record(
    etf_code: str,
    meta: dict[str, str],
    fetched: dict[str, Any],
    prev_record: dict[str, Any] | None,
    prices: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    prev_map = {
    h["code"]: h.get("curr_shares", h.get("curr_lots", 0.0) * 1000)
    for h in (prev_record or {}).get("holdings", [])
}
    is_first_day = not bool(prev_map)
    curr_map = fetched["holdings"]
    all_codes = sorted(set(prev_map.keys()) | set(curr_map.keys()))

    holdings_detail: list[dict[str, Any]] = []
    buy_bn, sell_bn = 0.0, 0.0
    counts = {"NEW": 0, "BUY": 0, "SELL": 0, "EXIT": 0}

    for code in all_codes:
        curr_info = curr_map.get(code)
        curr_shares = curr_info["shares"] if curr_info else 0.0
        prev_shares = curr_shares if is_first_day else prev_map.get(code, 0.0)
        diff_shares = curr_shares - prev_shares

        if is_first_day or diff_shares == 0:
            action = "HOLD"
        elif prev_shares == 0 and curr_shares > 0:
            action = "NEW"
        elif prev_shares > 0 and curr_shares == 0:
            action = "EXIT"
        elif diff_shares > 0:
            action = "BUY"
        else:
            action = "SELL"

        if action in counts:
            counts[action] += 1

        # 單價：台股優先用證交所 VWAP，海外股／債券用官網 Amount ÷ Share 換算台幣單價
        tw_price = prices.get(code)
        if tw_price and tw_price["vwap"] > 0:
            unit_price = tw_price["vwap"]
            stock_name = tw_price["name"]
        elif curr_info and curr_shares > 0:
            unit_price = curr_info["amount"] / curr_shares
            stock_name = curr_info["name"]
        else:
            unit_price = 0.0
            stock_name = curr_info["name"] if curr_info else code

        est_trade_bn = round(diff_shares * unit_price / 1e8, 2)
        market_value_bn = round((curr_info["amount"] if curr_info else 0.0) / 1e8, 2)

        if est_trade_bn > 0:
            buy_bn += est_trade_bn
        elif est_trade_bn < 0:
            sell_bn += abs(est_trade_bn)

        holdings_detail.append({
            "code": code,
            "name": stock_name,
            "curr_shares": curr_shares,
            "curr_lots": round(curr_shares / 1000, 2),
            "diff_lots": round(diff_shares / 1000, 2),
            "weight": curr_info["weight"] if curr_info else 0.0,
            "action": action,
            "est_trade_bn": est_trade_bn,
            "market_value_bn": market_value_bn,
        })

    holdings_detail.sort(key=lambda x: x["market_value_bn"], reverse=True)
    return {
        "etf_code": etf_code,
        "etf_name": meta["name"],
        "category": meta["category"],
        "data_date": fetched["data_date"],
        "aum_bn": fetched["aum_bn"],
        "summary": {
            "net_trade_bn": round(buy_bn - sell_bn, 2),
            "buy_bn": round(buy_bn, 2),
            "sell_bn": round(sell_bn, 2),
            "counts": counts,
        },
        "holdings": holdings_detail,
    }


def main() -> None:
    prev_payload = json.loads(LATEST_PATH.read_text(encoding="utf-8")) if LATEST_PATH.exists() else {}
    prev_etf_map = {e["etf_code"]: e for e in prev_payload.get("etfs", [])}

    discovered = discover_ezmoney_etfs()
    prices = fetch_market_prices_strict()

    updated_etfs: list[dict[str, Any]] = []
    any_changed = not bool(prev_payload)

    for etf_code, meta in sorted(discovered.items()):
        prev_rec = prev_etf_map.get(etf_code)
        try:
            fetched = fetch_ezmoney_etf(meta["fund_code"])
            time.sleep(1)
        except Exception as exc:
            print(f"[保留前日] {etf_code} 抓取異常（{exc}）")
            if prev_rec:
                updated_etfs.append(prev_rec)
            continue

        if not fetched:
            if prev_rec:
                updated_etfs.append(prev_rec)
            continue

        # 只有出現比舊紀錄更新的日期（或新上市 ETF）才重新計算，否則沿用前日真實紀錄
        if prev_rec and fetched["data_date"] <= prev_rec.get("data_date", ""):
            print(f"[維持現狀] {etf_code} 資料日仍為 {fetched['data_date']}")
            updated_etfs.append(prev_rec)
        else:
            rec = build_etf_record(etf_code, meta, fetched, prev_rec, prices)
            updated_etfs.append(rec)
            any_changed = True
            print(f"[已更新] {etf_code} {meta['name']} -> {fetched['data_date']}（規模 {fetched['aum_bn']} 億）")

    if not any_changed:
        print("[跳過] 所有 ETF 皆無新資料，不覆蓋檔案")
        return

    # 依資產規模由大到小排列，並重建股票反查索引
    updated_etfs.sort(key=lambda x: x["aum_bn"], reverse=True)
    stock_to_etf: dict[str, list[dict[str, Any]]] = {}
    for etf in updated_etfs:
        for h in etf["holdings"]:
            if h["curr_shares"] > 0:
                stock_to_etf.setdefault(h["code"], []).append({
                    "etf_code": etf["etf_code"],
                    "etf_name": etf["etf_name"],
                    "lots": h["curr_lots"],
                    "diff_lots": h["diff_lots"],
                    "market_value_bn": h["market_value_bn"],
                })

    latest_date = max((e["data_date"] for e in updated_etfs), default=datetime.now().strftime("%Y-%m-%d"))
    payload = {
        "trade_date": latest_date,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "etfs": updated_etfs,
        "stock_to_etf": stock_to_etf,
    }

    history_dir = OUTPUT_DIR / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)

    LATEST_PATH.write_text(text, encoding="utf-8")
    (history_dir / f"{latest_date}.json").write_text(text, encoding="utf-8")
    print(f"[DONE] 已輸出 {len(updated_etfs)} 檔統一 ETF 真實資料！")


if __name__ == "__main__":
    main()
