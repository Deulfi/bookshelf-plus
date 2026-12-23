FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BOOKSHELF_DATA_DIR=/data \
    BOOKSHELF_PORT=8080 \
    # One malloc arena for all request threads: saves about 5 MB once pages were opened.
    MALLOC_ARENA_MAX=1 \
    # Trust X-Forwarded-* headers so URLs are correct behind a reverse proxy.
    BOOKSHELF_FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7

WORKDIR /app

COPY pyproject.toml README.md ./
COPY bookshelf ./bookshelf
RUN pip install . \
    && useradd --system --uid 1000 --home-dir /data bookshelf \
    && mkdir -p /data \
    && chown bookshelf:bookshelf /data \
    # Keep the bytecode of everything the server imports: Python's base image and /app have none,
    # and compiling it again at every start took about a third of the start.
    && PYTHONDONTWRITEBYTECODE= python -c "import uvicorn, bookshelf.main"

USER bookshelf
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${BOOKSHELF_PORT:-8080}/healthcheck', timeout=4)"

CMD ["python", "-m", "bookshelf", "serve"]
