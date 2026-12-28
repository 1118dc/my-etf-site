import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

# 確保不論從 Spyder 或 GitHub Actions 執行，都找得到同資料夾裡的投信模組
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import ezmoney
import capital
import ctbc
import yuanta
import cathay
import fubon
import fhtrust
import kgifund
import nomura
import tsit
import sinopac
import megafunds
import uobam
import fsitc
import ftft
import esunam
import allianz
import hnfunds
import abfunds
import jpmorgan
import blackrock
import usitc
import jkoam
import schroders
import amundi
import twse_nav

PROVIDERS = [
    ezmoney,
    capital,
    ctbc,
    yuanta,
    cathay,
    fubon,
    fhtrust,
    kgifund,
    nomura,
    tsit,
    sinopac,
    megafunds,
    uobam,
    fsitc,
    ftft,
    esunam,
    allianz,
    hnfunds,
    abfunds,
    jpmorgan,
    blackrock,
    usitc,
    jkoam,
    schroders,
    amundi,
]

TW_TZ = timezone(timedelta(hours=8))
TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

BASE_DIR = SCRIPT_DIR.parent
OUTPUT_DIR = BASE_DIR / "public" / "data"
LATEST_PATH = OUTPUT_DIR / "latest.json"
PRICE_CACHE_PATH = OUTPUT_DIR / "prices_cache.json"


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


def fetch_json_with_retry(
    url: str, retries: int = 3, delay_sec: int = 10, timeout: int = 30
) -> list[dict[str, Any]]:
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[重試 {attempt}/{retries}] 抓取失敗 {url}：{exc}")
            if attempt < retries:
                time.sleep(delay_sec)
    raise RuntimeError(f"無法取得盤後股價：{url}")


def fetch_market_prices_safe() -> dict[str, dict[str, Any]]:
    """分別抓取上市(TWSE)與上櫃(TPEx)盤後價量；若單邊官網異常，自動沿用前次真實快取。"""
    prices: dict[str, dict[str, Any]] = {}
    if PRICE_CACHE_PATH.exists():
        try:
            cached = json.loads(PRICE_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                prices.update(cached)
        except Exception as exc:
            print(f"[警告] 讀取股價快取失敗，忽略舊快取：{exc}")

    twse_ok = False
    try:
        for row in fetch_json_with_retry(TWSE_URL):
            code = str(row.get("Code", "")).strip()
            if not code:
                continue
            close = parse_float(row.get("ClosingPrice"))
            vol = parse_float(row.get("TradeVolume"))
            val = parse_float(row.get("TradeValue"))
            vwap = (val / vol) if vol > 0 else close
            prices[code] = {
                "name": str(row.get("Name", "")).strip(),
                "close": round(close, 2),
                "vwap": round(vwap, 2),
            }
        twse_ok = True
    except Exception as exc:
        print(f"[警告] 證交所 TWSE 盤後股價抓取失敗，上市標的沿用快取：{exc}")

    tpex_ok = False
    try:
        for row in fetch_json_with_retry(TPEX_URL):
            code = str(row.get("SecuritiesCompanyCode", "")).strip()
            if not code:
                continue
            close = parse_float(row.get("Close"))
            vol = parse_float(row.get("TradingShares"))
            val = parse_float(row.get("TransactionAmount"))
            vwap = (val / vol) if vol > 0 else close
            prices[code] = {
                "name": str(row.get("CompanyName", "")).strip(),
                "close": round(close, 2),
                "vwap": round(vwap, 2),
            }
        tpex_ok = True
    except Exception as exc:
        print(f"[警告] 櫃買中心 TPEx 盤後股價抓取失敗，上櫃標的沿用快取：{exc}")

    if not prices:
        raise RuntimeError("無法取得任何盤後股價且無快取，終止更新以保留舊檔")

    if twse_ok or tpex_ok:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        PRICE_CACHE_PATH.write_text(
            json.dumps(prices, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    print(
        f"[OK] 已備妥 {len(prices)} 檔台股上市櫃盤後價量"
        f"（TWSE={'即時' if twse_ok else '快取'}, TPEx={'即時' if tpex_ok else '快取'}）"
    )
    return prices


def fetch_nav_safe() -> dict[str, dict[str, Any]]:
    try:
        nav_map = twse_nav.fetch_all_etf_nav()
        print(f"[OK] 已取得 {len(nav_map)} 檔 ETF 證交所淨值與折溢價")
        return nav_map
    except Exception as exc:
        print(f"[警告] 證交所 MIS 淨值抓取失敗，沿用舊檔淨值：{exc}")
        return {}


def build_etf_record(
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
        "etf_code": fetched["etf_code"],
        "etf_name": fetched["etf_name"],
        "issuer": fetched["issuer"],
        "category": fetched["category"],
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


def main(only_issuers: list[str] | None = None) -> None:
    prev_payload = json.loads(LATEST_PATH.read_text(encoding="utf-8")) if LATEST_PATH.exists() else {}
    prev_etf_map = {e["etf_code"]: e for e in prev_payload.get("etfs", [])}

    prices = fetch_market_prices_safe()
    nav_map = fetch_nav_safe()

    # 若指定 only_issuers，僅跑指定投信（支援模組名如 "amundi" 或中文名如 "東方匯理投信"），其餘沿用舊檔
    target_providers = PROVIDERS
    if only_issuers:
        wanted = set(only_issuers)
        target_providers = [
            p for p in PROVIDERS
            if p.__name__ in wanted or getattr(p, "ISSUER_NAME", "") in wanted
        ]
        if not target_providers:
            print(f"[警告] 找不到符合 {only_issuers} 的投信模組，請檢查名稱")
            return

    fetched_map: dict[str, dict[str, Any]] = {}
    for provider in target_providers:
        try:
            for item in provider.fetch_all_etfs():
                fetched_map[item["etf_code"]] = item
        except Exception as exc:
            print(f"[警告] {provider.__name__} 模組執行失敗，沿用該投信舊檔：{exc}")

    all_etf_codes = sorted(set(prev_etf_map.keys()) | set(fetched_map.keys()))
    updated_etfs: list[dict[str, Any]] = []
    any_changed = not bool(prev_payload)

    for etf_code in all_etf_codes:
        prev_rec = prev_etf_map.get(etf_code)
        fetched = fetched_map.get(etf_code)

        if not fetched:
            if not prev_rec:
                continue
            rec = dict(prev_rec)
        elif prev_rec and fetched["data_date"] <= prev_rec.get("data_date", ""):
            print(f"[維持現狀] {etf_code} 資料日仍為 {fetched['data_date']}")
            rec = dict(prev_rec)
        else:
            rec = build_etf_record(fetched, prev_rec, prices)
            any_changed = True
            print(f"[已更新] {etf_code} {fetched['etf_name']} -> {fetched['data_date']}（規模 {fetched['aum_bn']} 億）")

        # 合併證交所 MIS 淨值與折溢價資訊
        new_nav = nav_map.get(etf_code)
        if new_nav:
            if rec.get("nav") != new_nav:
                any_changed = True
            rec["nav"] = new_nav
        elif prev_rec and "nav" in prev_rec:
            rec["nav"] = prev_rec["nav"]

        updated_etfs.append(rec)

    if not any_changed:
        print("[跳過] 所有 ETF 持股與淨值皆無新資料，不覆蓋檔案")
        return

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

    history_dir = OUTPUT_DIR / "history"
    history_dir.mkdir(parents=True, exist_ok=True)

    # 以證交所 MIS 報價日作為「官方最新交易日」（自動避開週末、國定假日與颱風假）
    now_tw = datetime.now(TW_TZ)
    today_str = now_tw.strftime("%Y-%m-%d")
    nav_dates = [
        e["nav"]["nav_date"]
        for e in updated_etfs
        if isinstance(e.get("nav"), dict)
        and isinstance(e["nav"].get("nav_date"), str)
        and len(e["nav"]["nav_date"]) == 10
        and e["nav"]["nav_date"] <= today_str
    ]
    latest_trading_date = max(nav_dates, default=today_str)

    valid_etf_dates = [
        e["data_date"] for e in updated_etfs
        if e.get("data_date") and e["data_date"] <= latest_trading_date
    ]
    latest_date = max(valid_etf_dates, default=latest_trading_date)
    available_dates = sorted(
        {p.stem for p in history_dir.glob("*.json") if p.stem <= latest_trading_date} | {latest_date},
        reverse=True,
    )

    payload = {
        "trade_date": latest_date,
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "available_dates": available_dates,
        "etfs": updated_etfs,
        "stock_to_etf": stock_to_etf,
    }
    if "issuer_health" in prev_payload:
        payload["issuer_health"] = prev_payload["issuer_health"]

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    LATEST_PATH.write_text(text, encoding="utf-8")
    (history_dir / f"{latest_date}.json").write_text(text, encoding="utf-8")
    print(f"[DONE] 已輸出 {len(updated_etfs)} 檔 ETF 真實資料（含淨值與折溢價，交易日 {latest_date}）！")


if __name__ == "__main__":
    main()