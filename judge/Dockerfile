FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -r -s /usr/sbin/nologin judge-runner

WORKDIR /app/judge

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul \
    OJ_API_URL=http://server:8000/api/v4 \
    OJ_RESTAPI_SECRET=/data/restapi.secret

COPY judge/judgedaemon ./judgedaemon

# Pre-compile runguard at build time
RUN python3 -c "from pathlib import Path; from judgedaemon.sandbox import build_runguard; build_runguard(Path('/app/judge/.cache'))"

CMD ["python3", "-m", "judgedaemon", "--run-user", "judge-runner"]
