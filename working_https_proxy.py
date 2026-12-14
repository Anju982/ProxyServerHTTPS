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

import http.server
import logging
import os
import random
import socketserver
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration (environment-overridable so tests and deployments agree)
# --------------------------------------------------------------------------
PORT = int(os.environ.get("PROXY_PORT", "8080"))
REQUEST_DELAY = float(os.environ.get("PROXY_REQUEST_DELAY", "0"))
TIMEOUT = int(os.environ.get("PROXY_TIMEOUT", "30"))
PROXY_CONNECT_TIMEOUT = int(os.environ.get("PROXY_CONNECT_TIMEOUT", "5"))
FETCH_PROXIES = os.environ.get("PROXY_FETCH_LIST", "1") not in ("0", "false", "False")
MAX_PROXIES = int(os.environ.get("PROXY_MAX", "10"))

# Simple proxy pool (can be expanded)
PROXY_POOL: List[str] = []

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
]

# Headers we must not echo to the client: hop-by-hop ones, plus those the
# server generates itself (duplicating Server/Date breaks some clients).
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
}
DONT_FORWARD = HOP_BY_HOP | {"server", "date", "content-length", "content-encoding"}

# Setup logging
logging.basicConfig(
    filename=os.environ.get("PROXY_LOG", "working_https_proxy.log"),
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)


def fetch_proxies() -> List[str]:
    """Fetch a few working proxies."""
    if not FETCH_PROXIES:
        return []
    try:
        api_url = ("https://api.proxyscrape.com/v4/free-proxy-list/get?"
                   "request=displayproxies&protocol=http&timeout=10000"
                   "&country=all&ssl=all&anonymity=all&skip=0&limit=20")
        with urllib.request.urlopen(api_url, timeout=15) as response:
            content = response.read().decode("utf-8", "replace").strip()

        proxies = []
        for line in content.split("\n")[:MAX_PROXIES]:
            line = line.strip()
            if line and ":" in line:
                proxies.append(f"http://{line}")
        return proxies
    except Exception as e:
        logging.error(f"Failed to fetch proxies: {e}")
        return []


class _MethodRequest(urllib.request.Request):
    """Request with an explicit method (urllib defaults to POST when data is set)."""

    def __init__(self, *args, method: str = "GET", **kwargs):
        self._method = method
        super().__init__(*args, **kwargs)

    def get_method(self) -> str:
        return self._method


class WorkingHTTPSHandler(http.server.BaseHTTPRequestHandler):
    """Simple HTTP/HTTPS proxy handler that actually works."""

    protocol_version = "HTTP/1.1"
    server_version = "WorkingHTTPSProxy/1.1"

    # -- helpers ----------------------------------------------------------
    def create_ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    def get_proxy(self) -> Optional[str]:
        return random.choice(PROXY_POOL) if PROXY_POOL else None

    def normalize_url(self, path: str) -> str:
        """Turn '/https://site/x' into a real URL."""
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
            "Accept-Encoding": "identity",  # keep upstream uncompressed
            "Connection": "close",
        }
        if "Content-Type" in self.headers:
            headers["Content-Type"] = self.headers["Content-Type"]
        if body is not None:
            headers["Content-Length"] = str(len(body))
        return headers

    def _fetch(self, url: str, method: str, body: Optional[bytes],
               proxy: Optional[str] = None) -> Tuple[int, list, bytes]:
        request = _MethodRequest(url, data=body, headers=self._request_headers(body), method=method)

        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            timeout = PROXY_CONNECT_TIMEOUT
        else:
            opener = urllib.request.build_opener()
            timeout = TIMEOUT

        with opener.open(request, timeout=timeout) as response:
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
        # Always declare an exact length so HTTP/1.1 clients can reuse the socket.
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    # -- core -------------------------------------------------------------
    def proxy_request(self, method: str, head_only: bool = False):
        if self.path in ("/", ""):
            self.send_error(400, "No URL provided. Use format: http://localhost:%d/target-url" % PORT)
            return

        url = self.normalize_url(self.path)

        body = None
        if method in ("POST", "PUT", "PATCH"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(length) if length > 0 else b""

        if REQUEST_DELAY:
            time.sleep(REQUEST_DELAY)

        upstream_method = "HEAD" if head_only else method
        attempts = []

        proxy = self.get_proxy()
        if proxy:
            try:
                status, headers, payload = self._fetch(url, upstream_method, body, proxy)
                self._send(status, headers, payload, head_only)
                logging.info(f"{method} {url} - proxy {proxy} ok")
                return
            except Exception as e:
                attempts.append(f"proxy failed: {e}")

        try:
            status, headers, payload = self._fetch(url, upstream_method, body)
            self._send(status, headers, payload, head_only)
            attempts.append("direct ok")
        except urllib.error.HTTPError as e:
            # Upstream answered with an error status: relay it rather than masking it.
            try:
                payload = e.read() or b""
            except Exception:
                payload = b""
            self._send(e.code, list(e.headers.items()) if e.headers else [], payload, head_only)
            attempts.append(f"direct HTTP {e.code}")
        except Exception as e:
            attempts.append(f"direct failed: {e}")
            self.send_error(502, "All connection attempts failed")

        logging.info(f"{method} {url} - " + (" | ".join(attempts) or "no attempt"))

    # -- HTTP verbs -------------------------------------------------------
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
    """Threaded server that can rebind immediately after a restart.

    The plain socketserver.TCPServer used before had allow_reuse_address=False
    and served one request at a time, so a restart failed with
    'Address already in use' while old sockets sat in TIME_WAIT, and one slow
    client request blocked every other client.
    """

    allow_reuse_address = True
    daemon_threads = True


def initialize_proxies():
    global PROXY_POOL
    print("📥 Fetching proxy pool...")
    proxies = fetch_proxies()
    if proxies:
        PROXY_POOL = proxies
        print(f"✅ Loaded {len(PROXY_POOL)} proxies")
    else:
        print("⚠️  No proxies loaded - using direct connections only")


def run_server():
    try:
        print("🚀 Starting Working HTTPS Proxy Server...")
        initialize_proxies()

        with ThreadedProxyServer(("", PORT), WorkingHTTPSHandler) as httpd:
            print(f"🌐 Server running on http://localhost:{PORT}")
            print("📝 Usage examples:")
            print(f"   curl 'http://localhost:{PORT}/https://httpbin.org/ip'")
            print(f"   curl 'http://localhost:{PORT}/http://httpbin.org/user-agent'")
            print(f"   curl 'http://localhost:{PORT}/google.com'  # Auto-detects HTTPS")
            print()
            print("📊 Status dashboard available at: http://localhost:8888")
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
