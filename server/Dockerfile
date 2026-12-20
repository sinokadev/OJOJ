FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata poppler-utils \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app/server

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    TZ=Asia/Seoul \
    OJ_DATA_DIR=/data

COPY server/pyproject.toml server/uv.lock ./
RUN uv sync --frozen --no-dev

COPY server/oj ./oj
COPY server/entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh && mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/problems', timeout=2)" || exit 1

ENTRYPOINT ["/app/server/entrypoint.sh"]
CMD ["uv", "run", "--no-sync", "python", "-m", "oj", "serve", "--host", "0.0.0.0", "--port", "8000"]
