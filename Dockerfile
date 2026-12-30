FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    CBGRAM_RUST_CORE=1 \
    CBGRAM_UVLOOP=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg mediainfo ca-certificates curl && \
    ARCH="$(uname -m)" && \
    case "$ARCH" in \
      x86_64|amd64) CF_ARCH=amd64 ;; \
      aarch64|arm64) CF_ARCH=arm64 ;; \
      *) CF_ARCH=amd64 ;; \
    esac && \
    curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}" \
      -o /usr/local/bin/cloudflared && \
    chmod +x /usr/local/bin/cloudflared && \
    cloudflared --version && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip && \
    (python -m pip uninstall -y pyrogram kurigram pyrofork tgcrypto >/dev/null 2>&1 || true) && \
    python -m pip install -r /app/requirements.txt

COPY . /app

RUN mkdir -p /app/app/static && python -m compileall -q /app/app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --loop auto --http auto --backlog 4096 --timeout-keep-alive 120 --no-access-log --proxy-headers --forwarded-allow-ips=*"]
