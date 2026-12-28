FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 ojoj \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin ojoj

WORKDIR /app/server

ARG OJ_GIT_COMMIT=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul \
    OJ_DATA_DIR=/data \
    OJ_GIT_COMMIT=${OJ_GIT_COMMIT}

COPY server/pyproject.toml ./
RUN python3 -c "import subprocess, sys, tomllib; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *deps])"

COPY server/oj ./oj
COPY server/entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh \
    && mkdir -p /data \
    && chown -R ojoj:ojoj /app/server /data

USER ojoj

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/problems', timeout=2)" || exit 1

ENTRYPOINT ["/app/server/entrypoint.sh"]
CMD ["python3", "-m", "oj", "serve", "--host", "0.0.0.0", "--port", "8000"]
