import base64
import csv
import io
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
MEGA_TEST_URL = "https://www.megafunds.com.tw/MEGA/etf/trade_pcf.aspx"
MEGA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": MEGA_TEST_URL,
}

OVPN_CFG = "/tmp/vpngate_tw.ovpn"
OVPN_LOG = "/tmp/vpngate_ovpn.log"
MAX_TRY_SERVERS = 8
COUNTRY_PRIORITY = {"TW": 0, "HK": 1, "SG": 2, "JP": 3, "KR": 4}


def log(msg: str) -> None:
    print(msg, flush=True)


def read_ovpn_log() -> str:
    res = subprocess.run(
        ["sudo", "cat", OVPN_LOG],
        capture_output=True,
        text=True,
        errors="ignore",
        check=False,
    )
    return res.stdout or ""


def resolve_host_ips() -> dict[str, list[str]]:
    resolved: dict[str, list[str]] = {}
    for host in TARGET_HOSTS:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            ips = sorted({info[4][0] for info in infos})
            if ips:
                resolved[host] = ips
        except Exception as exc:
            log(f"[vpngate] 解析 {host} 失敗：{exc}")
    return resolved


def pin_hosts_file(resolved: dict[str, list[str]]) -> None:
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


def fetch_asian_servers() -> list[dict[str, str]]:
    try:
        resp = requests.get(VPNGATE_API, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        log(f"[vpngate] 無法取得 VPN Gate 清單：{exc}")
        return []

    raw_lines = [
        ln for ln in resp.text.splitlines()
        if ln and not ln.startswith("*")
    ]
    if len(raw_lines) < 2:
        log("[vpngate] API 回傳資料為空")
        return []

    raw_lines[0] = raw_lines[0].lstrip("#")
    reader = csv.DictReader(io.StringIO("\n".join(raw_lines)))

    all_rows = list(reader)
    candidates = []
    counts: dict[str, int] = {}
    for row in all_rows:
        cc = (row.get("CountryShort") or "").strip().upper()
        b64 = (row.get("OpenVPN_ConfigData_Base64") or "").strip()
        if cc in COUNTRY_PRIORITY and b64:
            counts[cc] = counts.get(cc, 0) + 1
            candidates.append(row)

    candidates.sort(
        key=lambda r: (
            COUNTRY_PRIORITY.get((r.get("CountryShort") or "").strip().upper(), 99),
            -int(r.get("Score") or 0),
            -int(r.get("Speed") or 0),
        )
    )
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "無"
    log(f"[vpngate] 全球共 {len(all_rows)} 個節點，亞洲候選：{summary}")
    return candidates[:MAX_TRY_SERVERS]


def build_split_ovpn(b64_config: str, route_ips: list[str]) -> str:
    raw = base64.b64decode(b64_config).decode("utf-8", errors="ignore")
    cleaned = []
    for ln in raw.splitlines():
        low = ln.strip().lower()
        if (
            low.startswith("redirect-gateway")
            or low.startswith("block-outside-dns")
            or low.startswith("keepalive")
            or low.startswith("ping")
        ):
            continue
        cleaned.append(ln)

    extra = [
        "",
        "# --- Split tunnel, keepalive & OpenVPN 2.6/2.7 compatibility ---",
        "data-ciphers AES-128-CBC:AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305",
        "data-ciphers-fallback AES-128-CBC",
        "route-nopull",
        "keepalive 10 30",
        "persist-tun",
    ]
    for ip in route_ips:
        extra.append(f"route {ip} 255.255.255.255")

    return "\n".join(cleaned + extra) + "\n"


def stop_openvpn() -> None:
    subprocess.run(["sudo", "pkill", "-f", OVPN_CFG], check=False)
    time.sleep(1)


def connect_and_verify(servers: list[dict[str, str]], route_ips: list[str]) -> bool:
    for idx, srv in enumerate(servers, 1):
        cc = (srv.get("CountryShort") or "").strip().upper()
        ip = srv.get("IP", "unknown")
        host = srv.get("HostName", "")
        log(f"[vpngate] ({idx}/{len(servers)}) 嘗試 [{cc}] {host} ({ip})")

        stop_openvpn()
        subprocess.run(["sudo", "rm", "-f", OVPN_LOG], check=False)

        try:
            ovpn_text = build_split_ovpn(srv["OpenVPN_ConfigData_Base64"], route_ips)
            with open(OVPN_CFG, "w", encoding="utf-8") as f:
                f.write(ovpn_text)
        except Exception as exc:
            log(f"[vpngate] 產生設定檔失敗：{exc}")
            continue

        subprocess.run(
            ["sudo", "openvpn", "--config", OVPN_CFG, "--daemon", "--log", OVPN_LOG],
            check=False,
        )

        connected = False
        for _ in range(12):
            time.sleep(1)
            log_text = read_ovpn_log()
            if "Initialization Sequence Completed" in log_text:
                connected = True
                break
            if "Exiting due to fatal error" in log_text or "AUTH_FAILED" in log_text:
                break

        if not connected:
            log(f"[vpngate] 節點 {ip} 連線失敗，換下一個")
            continue

        try:
            r_c = requests.get(CATHAY_TEST_URL, headers=CATHAY_HEADERS, timeout=12)
            cathay_ok = r_c.status_code == 200 and '"result"' in r_c.text
            if not cathay_ok:
                log(f"[vpngate] [{cc}] 節點 {ip} 已連線，但國泰回傳 HTTP {r_c.status_code}，換下一個")
                continue

            r_m = requests.get(MEGA_TEST_URL, headers=MEGA_HEADERS, timeout=12)
            mega_ok = r_m.status_code == 200 and "__VIEWSTATE" in r_m.text
            log(
                f"[vpngate] 成功！[{cc}] 節點 {ip} 驗證結果："
                f"國泰=OK(200), 兆豐={'OK(200)' if mega_ok else f'HTTP {r_m.status_code}'}"
            )
            return True
        except Exception as exc:
            log(f"[vpngate] [{cc}] 節點 {ip} 測試連線異常：{exc}")

    stop_openvpn()
    return False


def main() -> int:
    resolved = resolve_host_ips()
    route_ips = sorted({ip for ips in resolved.values() for ip in ips})

    if route_ips:
        pin_hosts_file(resolved)
        servers = fetch_asian_servers()
        if servers:
            ok = connect_and_verify(servers, route_ips)
            if not ok:
                log("[vpngate] 本次未找到可通過國泰驗證的節點，改以一般模式執行")
        else:
            log("[vpngate] 清單中暫無可用亞洲節點，改以一般模式執行")

    try:
        proc = subprocess.run([sys.executable, "scripts/update_etf_data.py"])
        return proc.returncode
    finally:
        stop_openvpn()


if __name__ == "__main__":
    sys.exit(main())