# HTTPS Proxy Server for Scraping

A Python proxy server with full HTTPS support, designed for web scraping with free proxy rotation and direct connection fallback.

## 🚀 Features

- **Full HTTPS Support** - Handles both HTTP and HTTPS requests seamlessly
- **Smart Proxy Rotation** - Uses ProxyScrape API with automatic fallback to direct connections
- **Auto-Protocol Detection** - Automatically detects HTTPS for common sites (Google, GitHub, etc.)
- **Status Dashboard** - Web-based monitoring and testing interface
- **Comprehensive Testing** - Built-in test suite for validation
- **Request Logging** - Detailed logging of all proxy attempts and failures
- **User Agent Rotation** - Random user agent selection
- **Error Handling** - Graceful handling of proxy failures with fallback

## 📁 Project Structure

```
ProxyServerForScraping/
├── working_https_proxy.py     # Main HTTPS proxy server
├── simple_status.py           # Status dashboard (http://localhost:8888)
├── quick_https_test.py        # Quick testing script
├── test_https_proxy.py        # Comprehensive test suite
├── HTTPS_GUIDE.md            # Detailed implementation guide
├── README.md                 # This file
└── working_https_proxy.log   # Server logs
```

## 🛠️ Setup

1. Clone the repository
2. Install Python 3.7+
3. Run the HTTPS proxy server:

```bash
python working_https_proxy.py
```

4. (Optional) Start the status dashboard in another terminal:

```bash
python simple_status.py
```

## 🐳 Docker

Build and run without installing anything on the host:

```bash
docker build -t proxyserverhttps:latest .
docker run --rm -p 8080:8080 proxyserverhttps:latest
```

Or with Compose (includes healthcheck, restart policy and a log volume):

```bash
docker compose up -d --build
docker compose logs -f
```

The image is a single stage on `python:3.12-slim`, runs as the unprivileged
`proxy` user (uid 10001), and needs no `pip install` — the server is pure
standard library.

Configuration is via environment, so the same image works everywhere:

| Variable | Default | Purpose |
|---|---|---|
| `PROXY_PORT` | `8080` | Listen port inside the container |
| `PROXY_REQUEST_DELAY` | `0` | Seconds to sleep before each upstream request |
| `PROXY_TIMEOUT` | `30` | Timeout for direct requests |
| `PROXY_CONNECT_TIMEOUT` | `5` | Timeout for the proxy-first attempt |
| `PROXY_FETCH_LIST` | `0` in the image | `1` pulls a free-proxy list at startup |
| `PROXY_LOG` | `/var/log/proxy/working_https_proxy.log` | Logfile path |

`.env` is excluded via `.dockerignore` and never lands in the image.

## 🔁 Proxy pool (free proxies, done properly)

Free proxy lists are mostly dead: in a 150-proxy sample only **~11% could tunnel
HTTPS** at all. Picking one at random per request therefore fails most of the
time and falls back to a direct connection. This server instead:

1. **Discovers** candidates from configurable list sources.
2. **Validates** each one by performing the real operation — `CONNECT` tunnel →
   TLS handshake → HTTP response — concurrently in a *single thread* with a
   selector loop (a thread per proxy breaks on hosts with low thread limits and
   is ~30× slower than it needs to be).
3. **Scores** survivors by latency and failure count; failures are tracked and
   demoted, successes reset the counter.
4. **Retries** across the best few proxies per request (sampled for spread, so
   traffic does not funnel through one endpoint), then falls back to direct.
5. **Refreshes** every `PROXY_REFRESH_MINUTES`, and immediately when the usable
   pool drops below `PROXY_LOW_WATERMARK`.

Inspect it live — the response also carries an `X-Proxy-Route` header telling
you whether a given request went `proxy:<host:port>` or `direct`:

```bash
curl -s http://localhost:8080/_status | jq
```

Measured on a 120-proxy sample: pool of 9–10 usable built in **12 s**, and
**10 of 12** test requests tunnelled through proxies across **4 distinct egress
IPs**, the rest falling back to direct.

| Variable | Default | Purpose |
|---|---|---|
| `PROXY_PORT` | `8080` | Listen port |
| `PROXY_FETCH_LIST` | `1` | `0` disables the pool (direct forwarding only) |
| `PROXY_SOURCES` | ProxyScrape + ShiftyTR lists | Comma-separated list URLs |
| `PROXY_VALIDATE_URL` | `https://api.ipify.org` | Canary used to validate tunnels |
| `PROXY_VALIDATE_TIMEOUT` | `6` | Per-proxy validation timeout (s) |
| `PROXY_VALIDATE_CONCURRENCY` | `80` | Sockets checked at once |
| `PROXY_MAX_CANDIDATES` | `600` | Candidates validated per refresh |
| `PROXY_MAX_POOL` | `200` | Maximum proxies kept |
| `PROXY_ATTEMPTS` | `2` | Proxies tried per request before direct |
| `PROXY_ATTEMPT_BUDGET` | `12` | Total seconds spent trying proxies |
| `PROXY_CONNECT_TIMEOUT` | `6` | Per-proxy request timeout |
| `PROXY_REFRESH_MINUTES` | `10` | Pool refresh interval |
| `PROXY_LOW_WATERMARK` | `5` | Refresh early below this many usable |
| `PROXY_FAIL_LIMIT` | `5` | Consecutive failures before a proxy is benched |
| `PROXY_REQUEST_DELAY` | `0` | Sleep before each upstream request |
| `PROXY_TIMEOUT` | `30` | Timeout for direct requests |
| `PROXY_LOG` | `working_https_proxy.log` | Log file path |

**Caveats worth knowing:** free proxies are borrowed capacity — they die hourly,
add 1–6 s of latency, and the operator of each one can observe and modify your
traffic. Use them for scraping public pages, never for credentials or anything
you would not send over a stranger's network.

## 🌐 Usage

### Basic Usage
The server runs on `http://localhost:8080` by default.

```bash
# HTTPS requests
curl "http://localhost:8080/https://httpbin.org/ip"
curl "http://localhost:8080/https://jsonplaceholder.typicode.com/posts/1"

# HTTP requests  
curl "http://localhost:8080/http://httpbin.org/user-agent"

# Auto-detection (automatically uses HTTPS for known sites)
curl "http://localhost:8080/google.com"
```

### Status Dashboard
Visit `http://localhost:8888` for:
- Real-time proxy server monitoring
- Interactive URL testing
- Request statistics and history
- Proxy pool status

### Testing
Run the test suites:

```bash
# Quick test
python quick_https_test.py

# Comprehensive test
python test_https_proxy.py
```

## ⚙️ Configuration

Key settings in `working_https_proxy.py`:

```python
PORT = 8080              # Server port
REQUEST_DELAY = 1        # Delay between requests (seconds)
TIMEOUT = 30            # Request timeout (seconds)
```

## 🔧 How It Works

1. **Proxy Rotation**: Fetches free proxies from ProxyScrape API
2. **Smart Fallback**: If proxy fails, automatically tries direct connection
3. **HTTPS Handling**: Uses urllib with custom SSL context for HTTPS requests
4. **Auto-Detection**: Recognizes common HTTPS sites and adds protocol automatically
5. **Logging**: Tracks all attempts (proxy → direct connection) for debugging

## 📊 Success Rate

Typical performance:
- **HTTP Requests**: ~90% success rate
- **HTTPS Requests**: ~60-80% success rate (varies by site and proxy availability)
- **Direct Connection Fallback**: ~95% success rate

## 📝 Logging

All requests are logged to `working_https_proxy.log` with details:
- Proxy attempts and results
- Fallback to direct connections
- Error messages and timing
- Success/failure tracking

## 🛡️ Features

- **SSL Certificate Bypass**: Handles sites with certificate issues
- **Header Management**: Proper header forwarding and filtering  
- **Error Resilience**: Continues working even when proxies fail
- **Performance Monitoring**: Built-in status dashboard
- **Testing Suite**: Automated testing for validation

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🤝 Contributing

Contributions are welcome! Please feel free to submit a Pull Request. For major changes, please open an issue first to discuss what you would like to change.

## 📞 Support

If you encounter any issues or have questions:
- Open an issue on GitHub
- Check the [HTTPS_GUIDE.md](HTTPS_GUIDE.md) for detailed implementation information
- Review the test files for usage examples

## 🌟 Acknowledgments

- Thanks to ProxyScrape API for providing free proxy services
- Built with Python's standard library for maximum compatibility
- Inspired by the need for reliable HTTPS proxy solutions in web scraping
