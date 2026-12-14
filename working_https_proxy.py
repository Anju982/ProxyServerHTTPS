#!/usr/bin/env python3
"""
Working HTTPS Proxy Server
Simple implementation that properly handles both HTTP and HTTPS requests.

MIT License
Copyright (c) 2025 Anju982

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

import concurrent.futures
import http.server
import json
import logging
import os
import random
import selectors
import socket
import socketserver
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration (environment-overridable so tests and deployments agree)
# --------------------------------------------------------------------------
PORT = int(os.environ.get("PROXY_PORT", "8080"))
REQUEST_DELAY = float(os.environ.get("PROXY_REQUEST_DELAY", "0"))
TIMEOUT = int(os.environ.get("PROXY_TIMEOUT", "30"))

# Proxy pool behaviour
FETCH_PROXIES = os.environ.get("PROXY_FETCH_LIST", "1") not in ("0", "false", "False")
PROXY_SOURCES = os.environ.get(
    "PROXY_SOURCES",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=displayproxies"
    "&protocol=http&timeout=10000&country=all&ssl=all&anonymity=all,"
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt"
).split(",")
VALIDATE_URL = os.environ.get("PROXY_VALIDATE_URL", "https://api.ipify.org")
VALIDATE_TIMEOUT = int(os.environ.get("PROXY_VALIDATE_TIMEOUT", "6"))
VALIDATE_CONCURRENCY = int(os.environ.get("PROXY_VALIDATE_CONCURRENCY", "80"))
MAX_CANDIDATES = int(os.environ.get("PROXY_MAX_CANDIDATES", "600"))
MAX_POOL = int(os.environ.get("PROXY_MAX_POOL", "200"))
ATTEMPTS = int(os.environ.get("PROXY_ATTEMPTS", "2"))          # proxies tried per request
ATTEMPT_BUDGET = float(os.environ.get("PROXY_ATTEMPT_BUDGET", "12"))  # seconds total
CONNECT_TIMEOUT = int(os.environ.get("PROXY_CONNECT_TIMEOUT", "6"))
REFRESH_MINUTES = float(os.environ.get("PROXY_REFRESH_MINUTES", "10"))
FAIL_LIMIT = int(os.environ.get("PROXY_FAIL_LIMIT", "5"))
LOW_WATERMARK = int(os.environ.get("PROXY_LOW_WATERMARK", "5"))  # refresh early when smaller

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
]

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
}
DONT_FORWARD = HOP_BY_HOP | {"server", "date", "content-length", "content-encoding"}

logging.basicConfig(
    filename=os.environ.get("PROXY_LOG", "working_https_proxy.log"),
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)


# --------------------------------------------------------------------------
# Proxy pool: discovery, validation, health scoring
# --------------------------------------------------------------------------
class ProxyEntry:
    __slots__ = ("url", "latency", "fails", "successes", "last_ok")

    def __init__(self, url: str, latency: float):
        self.url = url
        self.latency = latency
        self.fails = 0
        self.successes = 0
        self.last_ok = time.time()

    def score(self) -> float:
        """Lower is better: penalise failures, prefer fast responders."""
        return self.latency + self.fails * 2.0 - min(self.successes, 5) * 0.1

    def as_dict(self) -> dict:
        return {"url": self.url, "latency": round(self.latency, 2), "fails": self.fails,
                "successes": self.successes, "age_s": round(time.time() - self.last_ok)}


class ProxyPool:
    """Thread-safe pool of validated proxies with health tracking."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: List[ProxyEntry] = []
        self.validated_at = 0.0
        self.discovered = 0
        self.alive = 0

    def replace(self, entries: List[ProxyEntry]):
        with self._lock:
            self._entries = entries
            self.validated_at = time.time()

    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def candidates(self, n: int) -> List[str]:
        """Pick n proxies: sampled from the best-scoring few, for spread.

        Always taking the single best proxy funnels all traffic through one
        endpoint (no rotation, and it burns out first). Sampling from the top
        few keeps quality while spreading load.
        """
        with self._lock:
            if not self._entries:
                return []
            alive = sorted((e for e in self._entries if e.fails < FAIL_LIMIT),
                           key=ProxyEntry.score)
            source = alive or sorted(self._entries, key=ProxyEntry.score)
            head = source[:max(n * 3, 6)]
            picked = random.sample(head, min(n, len(head)))
            return [e.url for e in picked]

    def usable(self) -> int:
        with self._lock:
            return sum(1 for e in self._entries if e.fails < FAIL_LIMIT)

    def record(self, url: str, ok: bool, latency: float = 0.0):
        with self._lock:
            for e in self._entries:
                if e.url == url:
                    if ok:
                        e.successes += 1
                        e.fails = 0
                        e.last_ok = time.time()
                        # exponential moving average keeps latency honest
                        e.latency = 0.7 * e.latency + 0.3 * latency if e.latency else latency
                    else:
                        e.fails += 1
                    break

    def stats(self) -> dict:
        with self._lock:
            return {
                "discovered": self.discovered,
                "pool_size": len(self._entries),
                "usable": sum(1 for e in self._entries if e.fails < FAIL_LIMIT),
                "validated_age_s": round(time.time() - self.validated_at) if self.validated_at else None,
                "sample": [e.as_dict() for e in sorted(self._entries, key=ProxyEntry.score)[:5]],
            }


POOL = ProxyPool()
STATS = {"requests": 0, "via_proxy": 0, "direct_fallback": 0, "proxy_failures": 0}


def fetch_proxy_list(url: str, timeout: int = 20) -> List[str]:
    """Download one proxy list and return 'host:port' strings."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": random.choice(USER_AGENTS)})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as e:
        logging.warning(f"proxy list failed {url[:60]}: {e}")
        return []

    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # accept "host:port" and also "http://host:port"
        line = line.replace("http://", "").replace("https://", "").strip("/")
        if ":" in line and not any(c in line for c in " <>"):
            out.append(line)
    return out


def validate_batch(urls: List[str], concurrency: int = 80, timeout: float = 6.0,
                   target_host: str = "api.ipify.org", target_port: int = 443) -> dict:
    """Validate many proxies concurrently using one thread and a selector loop.

    Each check performs the real thing we need: CONNECT tunnel -> TLS handshake
    -> HTTP response. Returns {host:port: latency_seconds} for the survivors.

    A thread per proxy is the obvious implementation and the wrong one: on hosts
    with a low thread/RLIMIT budget ThreadPoolExecutor raises "can't start new
    thread", and the fallback (sequential) takes minutes per hundred proxies.
    """
    CONNECTING, SENT, HANDSHAKE, GET_SENT = range(4)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    sel = selectors.DefaultSelector()
    results: dict = {}
    pending = list(urls)
    live: dict = {}
    connect_req = (f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
                   f"Host: {target_host}:{target_port}\r\n"
                   f"Proxy-Connection: keep-alive\r\n\r\n").encode()
    get_req = (f"GET / HTTP/1.1\r\nHost: {target_host}\r\n"
               f"Connection: close\r\nUser-Agent: proxy-check\r\n\r\n").encode()

    def close(sock):
        live.pop(sock, None)
        try:
            sel.unregister(sock)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

    def start(hostport):
        host, _, port = hostport.rpartition(":")
        if not host or not port.isdigit():
            return
        sock = None
        try:
            sock = socket.socket()
            sock.setblocking(False)
            sock.connect_ex((host, int(port)))
        except Exception:
            if sock:
                sock.close()
            return
        st = {"hp": hostport, "state": CONNECTING, "buf": b"",
              "started": time.time(), "deadline": time.time() + timeout}
        live[sock] = st
        sel.register(sock, selectors.EVENT_WRITE, st)

    while pending or live:
        while pending and len(live) < concurrency:
            start(pending.pop())

        left = min((s["deadline"] for s in live.values()), default=time.time()) - time.time()
        for key, _ in sel.select(timeout=max(0.0, min(left, 0.5))):
            sock, st = key.fileobj, key.data
            try:
                if st["state"] == CONNECTING:
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                        close(sock)
                        continue
                    sock.sendall(connect_req)
                    st["state"] = SENT
                    sel.modify(sock, selectors.EVENT_READ, st)

                elif st["state"] == SENT:
                    chunk = sock.recv(4096)
                    if not chunk:
                        close(sock)
                        continue
                    st["buf"] += chunk
                    if b"\r\n\r\n" in st["buf"]:
                        status = st["buf"].split(b"\r\n", 1)[0]
                        if b" 200 " not in status:
                            close(sock)
                            continue
                        st["tls"] = ctx.wrap_socket(sock, server_hostname=target_host,
                                                    do_handshake_on_connect=False)
                        st["state"] = HANDSHAKE
                        sel.modify(st["tls"], selectors.EVENT_READ | selectors.EVENT_WRITE, st)
                    elif len(st["buf"]) > 8192:
                        close(sock)

                elif st["state"] == HANDSHAKE:
                    try:
                        st["tls"].do_handshake()
                    except ssl.SSLWantReadError:
                        sel.modify(st["tls"], selectors.EVENT_READ, st)
                        continue
                    except ssl.SSLWantWriteError:
                        sel.modify(st["tls"], selectors.EVENT_WRITE, st)
                        continue
                    st["tls"].sendall(get_req)
                    st["state"] = GET_SENT
                    sel.modify(st["tls"], selectors.EVENT_READ, st)

                elif st["state"] == GET_SENT:
                    data = st["tls"].recv(2048)
                    if not data:
                        close(sock)
                        continue
                    if b"HTTP/1." in data[:16]:
                        results[st["hp"]] = round(time.time() - st["started"], 3)
                        close(sock)
            except Exception:
                close(sock)

        now = time.time()
        for s in [s for s, st in live.items() if now > st["deadline"]]:
            close(s)

    sel.close()
    return results


def tcp_open(hostport: str, timeout: float = 1.5) -> bool:
    """Cheap pre-check: does the proxy port accept a TCP connection at all?

    Most free proxies are dead at the socket level, so this rejects them in
    ~1.5 s instead of spending the full validation timeout on each.
    """
    host, _, port = hostport.rpartition(":")
    if not host or not port.isdigit():
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def validate_proxy(url: str, timeout: int = VALIDATE_TIMEOUT) -> Optional[float]:
    """Return latency in seconds if the proxy can complete an HTTPS request."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": f"http://{url}", "https": f"http://{url}"})
    )
    started = time.time()
    try:
        req = urllib.request.Request(VALIDATE_URL, headers={
            "User-Agent": random.choice(USER_AGENTS), "Accept-Encoding": "identity"})
        with opener.open(req, timeout=timeout) as r:
            if r.status == 200:
                r.read(2048)
                return round(time.time() - started, 3)
    except Exception:
        return None
    return None


def refresh_pool() -> int:
    """Discover + validate in the background. Returns pool size."""
    urls: List[str] = []
    for src in PROXY_SOURCES:
        urls.extend(fetch_proxy_list(src.strip()))
    urls = list(dict.fromkeys(urls))  # dedupe, keep order
    random.shuffle(urls)
    urls = urls[:MAX_CANDIDATES]
    POOL.discovered = len(urls)

    if not urls:
        logging.warning("no proxy candidates discovered")
        POOL.replace([])
        return 0

    workers = max(1, min(VALIDATE_CONCURRENCY, len(urls)))
    logging.info(f"validating {len(urls)} proxies (concurrency {workers})")
    survivors = validate_batch(urls, concurrency=workers, timeout=VALIDATE_TIMEOUT)
    entries = [ProxyEntry(hp, lat) for hp, lat in survivors.items()]

    entries.sort(key=ProxyEntry.score)
    POOL.replace(entries[:MAX_POOL])
    POOL.alive = len(entries)
    logging.info(f"pool refreshed: {POOL.discovered} discovered, {len(entries)} usable")
    return len(entries)


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
class _MethodRequest(urllib.request.Request):
    """Request with an explicit method (urllib defaults to POST when data is set)."""

    def __init__(self, *args, method: str = "GET", **kwargs):
        self._method = method
        super().__init__(*args, **kwargs)

    def get_method(self) -> str:
        return self._method


class WorkingHTTPSHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WorkingHTTPSProxy/1.2"

    # -- helpers ----------------------------------------------------------
    def normalize_url(self, path: str) -> str:
        if path.startswith("/"):
            path = path[1:]
        if not path.startswith(("http://", "https://")):
            if any(site in path.lower() for site in ("google", "github", "facebook", "twitter")):
                path = "https://" + path
            else:
                path = "http://" + path
        return path

    def _request_headers(self, body: Optional[bytes]) -> dict:
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if "Content-Type" in self.headers:
            headers["Content-Type"] = self.headers["Content-Type"]
        if body is not None:
            headers["Content-Length"] = str(len(body))
        return headers

    def _fetch(self, url: str, method: str, body: Optional[bytes],
               proxy: Optional[str] = None, timeout: Optional[int] = None
               ) -> Tuple[int, list, bytes]:
        request = _MethodRequest(url, data=body, headers=self._request_headers(body), method=method)
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": f"http://{proxy}", "https": f"http://{proxy}"})
            )
            tmo = timeout or CONNECT_TIMEOUT
        else:
            opener = urllib.request.build_opener()
            tmo = timeout or TIMEOUT
        with opener.open(request, timeout=tmo) as response:
            return response.status, response.getheaders(), response.read()

    def _send(self, status: int, upstream_headers: list, body: bytes, head_only: bool = False):
        self.send_response(status)
        for key, value in upstream_headers:
            if key.lower() in DONT_FORWARD:
                continue
            try:
                self.send_header(key, value)
            except (UnicodeEncodeError, ValueError):
                logging.warning(f"Dropping unencodable header: {key}")
        self.send_header("Content-Length", str(len(body)))
        # Lets callers see how the request was served.
        self.send_header("X-Proxy-Route", self._route)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_json(self, payload: dict, status: int = 200):
        body = json.dumps(payload, indent=1).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- core -------------------------------------------------------------
    def proxy_request(self, method: str, head_only: bool = False):
        if self.path in ("/", ""):
            self.send_error(400, "No URL provided. Use format: http://localhost:%d/target-url" % PORT)
            return
        if self.path == "/_status":
            self._send_json({"stats": STATS, "pool": POOL.stats()})
            return

        url = self.normalize_url(self.path)
        body = None
        if method in ("POST", "PUT", "PATCH"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(length) if length > 0 else b""

        if REQUEST_DELAY:
            time.sleep(REQUEST_DELAY)

        upstream_method = "HEAD" if head_only else method
        STATS["requests"] += 1
        started = time.time()
        notes = []

        # Try the best few proxies, then fall back to a direct request.
        for proxy in POOL.candidates(ATTEMPTS) if FETCH_PROXIES else []:
            if time.time() - started > ATTEMPT_BUDGET:
                notes.append("budget exhausted")
                break
            try:
                t0 = time.time()
                status, headers, payload = self._fetch(url, upstream_method, body, proxy)
                POOL.record(proxy, True, time.time() - t0)
                STATS["via_proxy"] += 1
                self._route = f"proxy:{proxy}"
                self._send(status, headers, payload, head_only)
                logging.info(f"{method} {url} via {proxy} {status}")
                return
            except Exception as e:
                POOL.record(proxy, False)
                STATS["proxy_failures"] += 1
                notes.append(f"{proxy}: {str(e)[:40]}")

        self._route = "direct"
        try:
            status, headers, payload = self._fetch(url, upstream_method, body)
            STATS["direct_fallback"] += 1
            self._send(status, headers, payload, head_only)
            notes.append("direct ok")
        except urllib.error.HTTPError as e:
            try:
                payload = e.read() or b""
            except Exception:
                payload = b""
            STATS["direct_fallback"] += 1
            self._send(e.code, list(e.headers.items()) if e.headers else [], payload, head_only)
            notes.append(f"direct HTTP {e.code}")
        except Exception as e:
            notes.append(f"direct failed: {str(e)[:60]}")
            self.send_error(502, "All connection attempts failed")

        logging.info(f"{method} {url} - " + " | ".join(notes))

    # -- HTTP verbs -------------------------------------------------------
    _route = "direct"

    def do_GET(self):
        self._safe(self.proxy_request, "GET")

    def do_HEAD(self):
        self._safe(self.proxy_request, "GET", head_only=True)

    def do_POST(self):
        self._safe(self.proxy_request, "POST")

    def do_PUT(self):
        self._safe(self.proxy_request, "PUT")

    def do_DELETE(self):
        self._safe(self.proxy_request, "DELETE")

    def _safe(self, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (BrokenPipeError, ConnectionResetError):
            logging.info(f"client disconnected: {self.path}")
        except Exception as e:
            logging.error(f"Error handling {self.command} {self.path}: {e}")
            try:
                self.send_error(500, str(e))
            except Exception:
                pass

    def log_message(self, format, *args):
        logging.info(f"{self.address_string()} - {format % args}")


class ThreadedProxyServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def initialize_proxies():
    if not FETCH_PROXIES:
        print("⚠️  Proxy pool disabled (PROXY_FETCH_LIST=0) - direct connections only")
        return

    def _build():
        print("📥 Discovering and validating free proxies (serving meanwhile, direct)...")
        try:
            n = refresh_pool()
        except Exception as e:
            print(f"⚠️  Pool build failed: {e}")
            return
        if n:
            print(f"✅ {n} working proxies (from {POOL.discovered} candidates)")
            print(f"🔁 Pool refreshes every {REFRESH_MINUTES:g} min")
        else:
            print("⚠️  No proxies passed validation - using direct connections")
        while True:
            time.sleep(60)
            try:
                age = time.time() - POOL.validated_at
                if POOL.usable() < LOW_WATERMARK and age > 90:
                    print(f"♻️  Pool low ({POOL.usable()} usable) - refreshing early")
                    refresh_pool()
                elif age > REFRESH_MINUTES * 60:
                    refresh_pool()
            except Exception as e:
                logging.error(f"pool refresh failed: {e}")

    # Bind first, build the pool in the background: a cold start must not block
    # the first request for minutes while 600 proxies are validated.
    threading.Thread(target=_build, daemon=True).start()


def run_server():
    try:
        print("🚀 Starting Working HTTPS Proxy Server...")
        initialize_proxies()

        with ThreadedProxyServer(("", PORT), WorkingHTTPSHandler) as httpd:
            print(f"🌐 Server running on http://localhost:{PORT}")
            print(f"   curl 'http://localhost:{PORT}/https://httpbin.org/ip'")
            print(f"   curl 'http://localhost:{PORT}/google.com'   # auto-HTTPS")
            print(f"   curl 'http://localhost:{PORT}/_status'       # pool + counters")
            print("⏹️  Press Ctrl+C to stop")
            httpd.serve_forever()

    except KeyboardInterrupt:
        print("\n⏹️  Server stopped by user")
    except OSError as e:
        if getattr(e, "errno", None) == 98:
            print(f"❌ Port {PORT} is already in use - another instance is running.")
            print(f"   Stop it, or use another port: PROXY_PORT=8090 python {os.path.basename(__file__)}")
        else:
            print(f"❌ Server error: {e}")
    except Exception as e:
        print(f"❌ Server error: {e}")


if __name__ == "__main__":
    run_server()
