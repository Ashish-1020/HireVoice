FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dev image (docker-compose.yml) adds pytest/ruff; production image does not.
ARG INSTALL_DEV=false
COPY requirements.txt requirements-dev.txt ./
RUN pip install -r requirements.txt \
 && if [ "$INSTALL_DEV" = "true" ]; then pip install -r requirements-dev.txt; fi

COPY . .

RUN useradd --create-home --uid 10001 hirevoice && chown -R hirevoice /app
USER hirevoice

EXPOSE 8000

# One async worker per container handles many concurrent calls (they are I/O
# bound); scale by running more containers. Prometheus counters are
# per-process, so 1 worker/container keeps every scrape consistent.
# Graceful shutdown waits for live calls (up to the max call duration) so a
# deploy never cuts a candidate off mid-sentence. Migrations run separately
# (compose "migrate" service), never concurrently from each replica.
ENV WEB_CONCURRENCY=1 \
    GRACEFUL_SHUTDOWN_SECONDS=600 \
    FORWARDED_ALLOW_IPS=*

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY} --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS}\" --timeout-graceful-shutdown ${GRACEFUL_SHUTDOWN_SECONDS} --no-server-header"]
