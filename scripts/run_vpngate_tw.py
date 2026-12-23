import base64
import csv
import io
import os
import socket
import subprocess
import sys
import time
import requests

VPNGATE_API = "https://www.vpngate.net/api/iphone/"
TARGET_HOSTS = [
    "cwapi.cathaysite.com.tw",
    "www.megafunds.com.tw",
]
CATHAY_TEST_URL = (
    "https://cwapi.cathaysite.com.tw/api/ETF/GetETFList"
    "?FundType=&PerPageCount=9999&status=1"
)
CATHAY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.cathaysite.com.tw/ETF/purchase",
}

OVPN_CFG = "/tmp/vpngate_tw.ovpn"
OVPN_LOG = "/tmp/vpngate_ovpn.log"
MAX_TRY_SERVERS = 8


def resolve_host_ips() -> dict[str, list[str]]:
    """先解析目標網域的 IPv4，用來設定分流路由與固定解析結果。"""
    resolved: dict[str, list[str]] = {}
    for host in TARGET_HOSTS:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            ips = sorted({info[4][0] for info in infos})
            if ips:
                resolved[host] = ips
        except Exception as exc:
            print(f"[vpngate] 解析 {host} 失敗：{exc}")
    return resolved


def pin_hosts_file(resolved: dict[str, list[str]]) -> None:
    """將目標網域固定對應到已加入路由的 IP，避免 Akamai DNS 切換到未分流的節點。"""
    lines = [f"{ips[0]} {host}" for host, ips in resolved.items() if ips]
    if not lines:
        return
    block = "\n# vpngate-tw-pin\n" + "\n".join(lines) + "\n"
    subprocess.run(
        ["sudo", "tee", "-a", "/etc/hosts"],
        input=block.encode("utf-8"),
        stdout=subprocess.DEVNULL,
        check=False,
    )


def fetch_tw_servers() -> list[dict[str, str]]:
    """從日本筑波大學 VPN Gate 官方公開 API 抓取台灣 OpenVPN 節點清單。"""
    try:
        resp = requests.get(VPNGATE_API, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        print(f"[vpngate] 無法取得 VPN Gate 清單：{exc}")
        return []

    raw_lines = [
        ln for ln in resp.text.splitlines()
        if ln and not ln.startswith("*")
    ]
    if len(raw_lines) < 2:
        return []

    # 去掉表頭開頭的 '#'
    raw_lines[0] = raw_lines[0].lstrip("#")
    reader = csv.DictReader(io.StringIO("\n".join(raw_lines)))

    tw_list = []
    for row in reader:
        if (row.get("CountryShort") or "").strip().upper() == "TW":
            b64 = (row.get("OpenVPN_ConfigData_Base64") or "").strip()
            if b64:
                tw_list.append(row)

    tw_list.sort(
        key=lambda r: (int(r.get("Score") or 0), int(r.get("Speed") or 0)),
        reverse=True,
    )
    print(f"[vpngate] 取得 {len(tw_list)} 個台灣 OpenVPN 節點")
    return tw_list[:MAX_TRY_SERVERS]


def build_split_ovpn(b64_config: str, route_ips: list[str]) -> str:
    """解碼 .ovpn 並加上 OpenVPN 2.6 相容參數與僅導向國泰／兆豐的分流路由。"""
    raw = base64.b64decode(b64_config).decode("utf-8", errors="ignore")
    cleaned = []
    for ln in raw.splitlines():
        low = ln.strip().lower()
        # 移除預設全流量導向，避免影響 GitHub Actions 本身連線
        if low.startswith("redirect-gateway") or low.startswith("block-outside-dns"):
            continue
        cleaned.append(ln)

    extra = [
        "",
        "# --- Split tunnel & OpenVPN 2.6 compatibility ---",
        "data-ciphers AES-128-CBC:AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305",
        "data-ciphers-fallback AES-128-CBC",
        "route-nopull",
        "connect-retry-max 1",
    ]
    for ip in route_ips:
        extra.append(f"route {ip} 255.255.255.255")

    return "\n".join(cleaned + extra) + "\n"


def stop_openvpn() -> None:
    subprocess.run(["sudo", "pkill", "-f", OVPN_CFG], check=False)
    time.sleep(1)


def connect_and_verify(servers: list[dict[str, str]], route_ips: list[str]) -> bool:
    """依序嘗試台灣節點，連上後立刻實測國泰 API 是否回傳 200 JSON。"""
    for idx, srv in enumerate(servers, 1):
        ip = srv.get("IP", "unknown")
        host = srv.get("HostName", "")
        print(f"[vpngate] ({idx}/{len(servers)}) 嘗試台灣節點：{host} ({ip})")

        stop_openvpn()
        if os.path.exists(OVPN_LOG):
            os.remove(OVPN_LOG)

        try:
            ovpn_text = build_split_ovpn(srv["OpenVPN_ConfigData_Base64"], route_ips)
            with open(OVPN_CFG, "w", encoding="utf-8") as f:
                f.write(ovpn_text)
        except Exception as exc:
            print(f"[vpngate] 產生設定檔失敗：{exc}")
            continue

        subprocess.run(
            ["sudo", "openvpn", "--config", OVPN_CFG, "--daemon", "--log", OVPN_LOG],
            check=False,
        )

        # 等待 OpenVPN 握手完成（最多 12 秒）
        connected = False
        for _ in range(12):
            time.sleep(1)
            if not os.path.exists(OVPN_LOG):
                continue
            log_text = open(OVPN_LOG, encoding="utf-8", errors="ignore").read()
            if "Initialization Sequence Completed" in log_text:
                connected = True
                break
            if "Exiting due to fatal error" in log_text or "AUTH_FAILED" in log_text:
                break

        if not connected:
            print(f"[vpngate] 節點 {ip} 連線逾時或失敗，換下一個")
            continue

        # 實測透過此台灣節點存取國泰 API
        try:
            r = requests.get(CATHAY_TEST_URL, headers=CATHAY_HEADERS, timeout=12)
            if r.status_code == 200 and '"result"' in r.text:
                print(f"[vpngate] 成功！台灣節點 {ip} 通過國泰驗證（HTTP 200）")
                return True
            print(f"[vpngate] 節點 {ip} 已連線但國泰仍回傳 HTTP {r.status_code}，換下一個")
        except Exception as exc:
            print(f"[vpngate] 節點 {ip} 測試國泰時連線異常：{exc}")

    stop_openvpn()
    return False


def main() -> int:
    resolved = resolve_host_ips()
    route_ips = sorted({ip for ips in resolved.values() for ip in ips})

    if route_ips:
        pin_hosts_file(resolved)
        servers = fetch_tw_servers()
        if servers:
            ok = connect_and_verify(servers, route_ips)
            if not ok:
                print("[vpngate] 本次未找到可通過國泰驗證的台灣節點，改以一般模式執行其餘投信")
        else:
            print("[vpngate] 清單中暫無台灣節點，改以一般模式執行")

    try:
        proc = subprocess.run([sys.executable, "scripts/update_etf_data.py"])
        return proc.returncode
    finally:
        stop_openvpn()


if __name__ == "__main__":
    sys.exit(main())