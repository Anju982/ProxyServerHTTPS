# syntax=docker/dockerfile:1

FROM python:3.12-slim

# The proxy is pure standard library, so there is nothing to pip install.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PROXY_PORT=8080 \
    PROXY_REQUEST_DELAY=0 \
    PROXY_TIMEOUT=30 \
    PROXY_CONNECT_TIMEOUT=5 \
    PROXY_FETCH_LIST=0 \
    PROXY_LOG=/var/log/proxy/working_https_proxy.log

WORKDIR /app

# Run unprivileged; the server needs nothing but a high port and outbound TCP.
RUN groupadd --system --gid 10001 proxy \
    && useradd --system --uid 10001 --gid proxy --no-create-home proxy \
    && mkdir -p /var/log/proxy \
    && chown -R proxy:proxy /var/log/proxy

COPY working_https_proxy.py ./

RUN chown -R proxy:proxy /app

USER proxy

EXPOSE 8080

# "/" answers 400 by design, so probe with a raw TCP connect instead.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import socket,sys; s=socket.socket(); s.settimeout(2); sys.exit(0 if s.connect_ex(('127.0.0.1', int(__import__('os').environ.get('PROXY_PORT','8080')))) == 0 else 1)"

ENTRYPOINT ["python", "working_https_proxy.py"]
