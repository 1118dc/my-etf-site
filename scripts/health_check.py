# -*- coding: utf-8 -*-
"""
投信資料健康檢查與 GitHub Issue 自動提醒模組（工作日防連假誤報版）
功能：
  1. 檢查 public/data/latest.json 中每一家投信的 ETF 檔數與最新資料日期。
  2. 以「工作日（週一～週五）」計算落後天數，避開週末、5 天連假與春節開工誤報。
  3. 將檢查結果寫入 latest.json 的 issuer_health 欄位，供前端網站顯示。
  4. 在 GitHub Actions 環境中，若偵測到投信「0 檔」或「落後 >= 10 個工作日」：
     - 自動開啟 1 張 GitHub Issue（GitHub 會寄 Email 通知你），不重複洗版。
     - 全部恢復正常時自動留言並關閉該 Issue。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

TZ_TW = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent.parent
LATEST_JSON = BASE_DIR / "public" / "data" / "latest.json"

# 依工作日計算（自動跳過週六日）：
# - 落後 <= 2 個工作日：正常（涵蓋週一盤中尚未公告的投信）
# - 落後 3~9 個工作日：僅在網站顯示黃燈延遲，不寄信（避開 5 天以上連假與春節開工誤報）
# - 落後 >= 10 個工作日（約兩週）或 0 檔：紅燈並寄 GitHub Issue Email 提醒
WARN_WORKDAYS = 2
ALERT_WORKDAYS = 10
ISSUE_TITLE = "[ETF 爬蟲異常提醒] 投信資料更新異常或延遲"


def _get_expected_issuers() -> list[str]:
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import update_etf_data  # type: ignore

        return [name for name, _ in getattr(update_etf_data, "PROVIDERS", [])]
    except Exception:
        return []


def _parse_iso_date(s: str) -> date | None:
    try:
        return date.fromisoformat(str(s).strip()[:10])
    except Exception:
        return None


def _count_workdays(start: date, end: date) -> int:
    """計算 start 之後到 end（含）之間共有幾個週一～週五工作日。"""
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:  # 0=Mon .. 4=Fri
            days += 1
        cur += timedelta(days=1)
    return days


def evaluate_health(data: dict[str, Any]) -> dict[str, Any]:
    etfs = data.get("etfs") or []
    expected_issuers = _get_expected_issuers()

    by_issuer: dict[str, list[dict[str, Any]]] = {}
    all_dates: list[date] = []
    for item in etfs:
        issuer = str(item.get("issuer") or "未分類").strip()
        by_issuer.setdefault(issuer, []).append(item)
        d = _parse_iso_date(item.get("data_date", ""))
        if d:
            all_dates.append(d)

    issuer_order: list[str] = []
    for name in expected_issuers + list(by_issuer.keys()):
        if name not in issuer_order:
            issuer_order.append(name)

    now_tw = datetime.now(TZ_TW)
    market_date = max(all_dates) if all_dates else now_tw.date()

    issuer_rows: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    has_warn = False

    for issuer in issuer_order:
        items = by_issuer.get(issuer, [])
        count = len(items)
        dates = [d for d in (_parse_iso_date(x.get("data_date", "")) for x in items) if d]
        latest_d = max(dates) if dates else None

        if count == 0 or latest_d is None:
            row = {
                "issuer": issuer,
                "etf_count": 0,
                "latest_date": "",
                "lag_days": 999,
                "status": "error",
                "note": "未抓到任何 ETF 資料（官網可能改版或連線異常）",
            }
            alerts.append(row)
        else:
            lag_wd = _count_workdays(latest_d, market_date)
            if lag_wd >= ALERT_WORKDAYS:
                row = {
                    "issuer": issuer,
                    "etf_count": count,
                    "latest_date": latest_d.isoformat(),
                    "lag_days": lag_wd,
                    "status": "error",
                    "note": f"已落後 {lag_wd} 個工作日（最新 {latest_d.isoformat()}），請檢查爬蟲",
                }
                alerts.append(row)
            elif lag_wd > WARN_WORKDAYS:
                has_warn = True
                row = {
                    "issuer": issuer,
                    "etf_count": count,
                    "latest_date": latest_d.isoformat(),
                    "lag_days": lag_wd,
                    "status": "warn",
                    "note": f"稍有延遲（落後 {lag_wd} 個工作日）",
                }
            else:
                row = {
                    "issuer": issuer,
                    "etf_count": count,
                    "latest_date": latest_d.isoformat(),
                    "lag_days": lag_wd,
                    "status": "ok",
                    "note": "正常",
                }
        issuer_rows.append(row)

    overall = "error" if alerts else ("warn" if has_warn else "ok")
    return {
        "checked_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "market_date": market_date.isoformat(),
        "overall": overall,
        "alert_count": len(alerts),
        "issuers": issuer_rows,
    }


def _sync_github_issue(health: dict[str, Any]) -> None:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print("[HEALTH] 本機模式（未偵測到 GitHub Actions 環境），略過 Issue 通知。")
        return

    api_url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    existing_num: int | None = None
    try:
        r = requests.get(api_url, headers=headers, params={"state": "open", "per_page": 50}, timeout=20)
        r.raise_for_status()
        for issue in r.json():
            if issue.get("title") == ISSUE_TITLE and "pull_request" not in issue:
                existing_num = int(issue["number"])
                break
    except Exception as e:
        print(f"[WARN] 查詢 GitHub Issues 失敗: {e}")
        return

    alerts = [x for x in health["issuers"] if x["status"] == "error"]

    if alerts:
        lines = [
            f"系統於 **{health['checked_at']}（台灣時間）** 偵測到以下投信資料更新異常（全市場最新日：`{health['market_date']}`）：",
            "",
            "| 投信 | ETF 檔數 | 最新資料日 | 狀態說明 |",
            "|---|---:|---|---|",
        ]
        for a in alerts:
            lines.append(
                f"| {a['issuer']} | {a['etf_count']} | {a['latest_date'] or '無'} | {a['note']} |"
            )
        lines += [
            "",
            "👉 建議到 GitHub Actions 查看最新一次執行紀錄，或直接把異常投信名稱貼給 Gemini 協助檢查官網是否改版。",
            "（等所有投信恢復正常更新後，此提醒單會自動關閉。）",
        ]
        body = "\n".join(lines)

        try:
            if existing_num is None:
                r = requests.post(
                    api_url,
                    headers=headers,
                    json={"title": ISSUE_TITLE, "body": body},
                    timeout=20,
                )
                r.raise_for_status()
                print(f"[ALERT] 已自動建立 GitHub Issue #{r.json().get('number')} 並觸發 Email 通知。")
            else:
                r = requests.patch(
                    f"{api_url}/{existing_num}",
                    headers=headers,
                    json={"body": body},
                    timeout=20,
                )
                r.raise_for_status()
                print(f"[ALERT] 已更新既有的 GitHub Issue #{existing_num}（不重複寄信）。")
        except Exception as e:
            print(f"[WARN] 建立/更新 GitHub Issue 失敗: {e}")

    elif existing_num is not None:
        try:
            requests.post(
                f"{api_url}/{existing_num}/comments",
                headers=headers,
                json={
                    "body": f"✅ 截至 **{health['checked_at']}**，全部 {len(health['issuers'])} 家投信皆已恢復正常更新（全市場最新日 `{health['market_date']}`），自動關閉此提醒單。"
                },
                timeout=20,
            )
            r = requests.patch(
                f"{api_url}/{existing_num}",
                headers=headers,
                json={"state": "closed"},
                timeout=20,
            )
            r.raise_for_status()
            print(f"[OK] 所有投信皆已恢復正常，已自動關閉 GitHub Issue #{existing_num}。")
        except Exception as e:
            print(f"[WARN] 自動關閉 GitHub Issue 失敗: {e}")
    else:
        print("[HEALTH] 全部投信皆正常，無需建立提醒單。")


def main() -> None:
    if not LATEST_JSON.exists():
        print(f"[WARN] 找不到 {LATEST_JSON}，無法執行健康檢查。")
        return

    with open(LATEST_JSON, "r", encoding="utf-8") as f:
        data = json.load(f)

    health = evaluate_health(data)
    data["issuer_health"] = health

    with open(LATEST_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    print(f"=== 投信資料健康報告 ({health['checked_at']}) | 全市場最新日: {health['market_date']} ===")
    for row in health["issuers"]:
        icon = {"ok": "OK", "warn": "WARN", "error": "ERR"}[row["status"]]
        print(
            f"  [{icon:4s}] {row['issuer']:<6s} | {row['etf_count']:>3d} 檔 | "
            f"最新={row['latest_date'] or '無':<10s} | {row['note']}"
        )

    _sync_github_issue(health)


if __name__ == "__main__":
    main()