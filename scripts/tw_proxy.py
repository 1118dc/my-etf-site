import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

# 只保留標準 IP:PORT 格式
_IP_PORT_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}$")


def fetch_tw_proxy_candidates(max_candidates=60):
    """從公開免費清單抓取台灣 HTTP/HTTPS Proxy（不含需要額外套件的 SOCKS）。"""
    seen = set()
    candidates = []

    def _add(addr):
        addr = (addr or "").strip()
        if _IP_PORT_RE.match(addr) and addr not in seen:
            seen.add(addr)
            candidates.append(addr)

    # 來源 1：ProxyScrape v4（優先支援 SSL，其次全部 HTTP）
    proxyscrape_urls = [
        "https://api.proxyscrape.com/v4/free-proxy-list/get?request=displayproxies&protocol=http&timeout=5000&country=TW&ssl=yes&anonymity=all",
        "https://api.proxyscrape.com/v4/free-proxy-list/get?request=displayproxies&protocol=http&timeout=5000&country=TW&ssl=all&anonymity=all",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=5000&country=TW&ssl=all&anonymity=all",
    ]
    for url in proxyscrape_urls:
        try:
            r = requests.get(url, timeout=8)
            if r.status_code == 200 and r.text:
                for line in r.text.splitlines():
                    _add(line)
        except Exception:
            pass

    # 來源 2：GeoNode 公開清單（只取 http / https 協定）
    try:
        r = requests.get(
            "https://proxylist.geonode.com/api/proxy-list",
            params={
                "country": "TW",
                "limit": 50,
                "page": 1,
                "sort_by": "lastChecked",
                "sort_type": "desc",
            },
            timeout=8,
        )
        if r.status_code == 200:
            for item in r.json().get("data", []):
                protocols = [p.lower() for p in item.get("protocols", [])]
                if "http" in protocols or "https" in protocols:
                    ip = item.get("ip", "")
                    port = item.get("port", "")
                    _add(f"{ip}:{port}")
    except Exception:
        pass

    return candidates[:max_candidates]


def find_working_tw_proxy(
    test_url,
    headers,
    validator=None,
    timeout=7,
    max_workers=12,
    max_candidates=60,
    verify=True,
):
    """並發測試台灣公開 Proxy，回傳第一個通過驗證的 (proxies_dict, response)。"""
    candidates = fetch_tw_proxy_candidates(max_candidates=max_candidates)
    if not candidates:
        print("[tw_proxy] 公開清單目前沒有取得任何台灣 Proxy 候選名單")
        return None, None

    print(f"[tw_proxy] 取得 {len(candidates)} 個台灣 Proxy 候選，開始並發測試...")
    stop_event = threading.Event()

    def _probe(addr):
        if stop_event.is_set():
            return None
        proxy_url = f"http://{addr}"
        proxies = {"http": proxy_url, "https": proxy_url}
        try:
            resp = requests.get(
                test_url,
                headers=headers,
                proxies=proxies,
                timeout=timeout,
                verify=verify,
            )
            if resp.status_code != 200 or len(resp.content) < 500:
                return None
            if validator and not validator(resp):
                return None
            stop_event.set()
            return addr, proxies, resp
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_probe, addr) for addr in candidates]
        for fut in as_completed(futures):
            result = fut.result()
            if result is not None:
                addr, proxies, resp = result
                for f in futures:
                    f.cancel()
                print(f"[tw_proxy] 成功找到可用台灣 Proxy：{addr}")
                return proxies, resp

    print("[tw_proxy] 本次測試無可用台灣 Proxy")
    return None, None


def create_tw_session(
    test_url,
    headers,
    validator=None,
    direct_timeout=15,
    proxy_timeout=7,
    verify=True,
):
    """
    建立已通過官網驗證的 requests.Session：
    1. 先嘗試直連（本機台灣 IP 零負擔）
    2. 若直連被 403 或失敗，自動切換免費台灣 Proxy 並回傳 (session, first_response)
    """
    session = requests.Session()
    session.headers.update(headers)

    # 1. 先嘗試直連
    direct_err = None
    try:
        resp = session.get(test_url, timeout=direct_timeout, verify=verify)
        if resp.status_code == 200 and (validator is None or validator(resp)):
            return session, resp
        direct_err = f"HTTP {resp.status_code}"
    except Exception as e:
        direct_err = str(e)

    # 2. 直連被擋（例如 GitHub Actions 美國 IP），改走免費台灣 Proxy
    print(f"[tw_proxy] 直連失敗（{direct_err}），改嘗試免費公開台灣 Proxy...")
    proxies, resp = find_working_tw_proxy(
        test_url=test_url,
        headers=headers,
        validator=validator,
        timeout=proxy_timeout,
        verify=verify,
    )
    if proxies and resp is not None:
        session.proxies.update(proxies)
        return session, resp

    raise RuntimeError(f"直連失敗（{direct_err}），且目前無可用免費台灣 Proxy")


if __name__ == "__main__":
    # 簡單自測：直接測試目前公開清單能抓到幾個台灣 Proxy
    cands = fetch_tw_proxy_candidates()
    print(f"抓到 {len(cands)} 個台灣候選 Proxy，前 5 個：{cands[:5]}")