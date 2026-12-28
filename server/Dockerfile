FROM python:3.13-slim AS gitmeta
COPY .git /tmp/git
RUN python3 -c 'import pathlib; g = pathlib.Path("/tmp/git"); h = g / "HEAD"; s = h.read_text().strip() if h.is_file() else ""; c = ""; \
    c = s[:7] if (s and not s.startswith("ref:")) else ""; \
    ref = s.split(":", 1)[1].strip() if s.startswith("ref:") else ""; \
    rp = g / ref if ref else None; \
    c = rp.read_text().strip()[:7] if (not c and rp and rp.is_file()) else c; \
    pr = g / "packed-refs"; \
    lines = pr.read_text().splitlines() if (not c and ref and pr.is_file()) else []; \
    c = next((l.split()[0][:7] for l in lines if l and not l.startswith(("#", "^")) and len(l.split()) == 2 and l.split()[1] == ref), c); \
    pathlib.Path("/tmp/git_commit").write_text(c)'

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

COPY --from=gitmeta /tmp/git_commit ./.git_commit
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
