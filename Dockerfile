# OpsWatch needs only a Python interpreter and certificate roots. The minimal
# runtime omits a shell, package manager, installer, compiler, and OS utilities.
FROM cgr.dev/chainguard/python:latest@sha256:69437de912cc3b5d36a2480b8fb0c3f658f151d8bc1978d19a6412be3a4983d5

WORKDIR /app

COPY --chown=65532:65532 opswatch/ ./opswatch/
COPY --chown=65532:65532 datasets/ ./datasets/
COPY --chown=65532:65532 config.example.json ./config.example.json
# Ship a small, self-contained config as the default so the container shows a
# live dashboard the moment it starts. Mount your own over /app/config.json
# (see docker-compose.yml) to run your real jobs and monitors.
COPY --chown=65532:65532 config.docker.json ./config.json
COPY --chown=65532:65532 container-data/ /data/

# Bind the dashboard so it is reachable from outside the container, and keep the
# database and runtime files on a mounted volume so they survive restarts.
# Override any of these at run time.
ENV OPSWATCH_DASHBOARD_HOST=0.0.0.0 \
    OPSWATCH_DASHBOARD_PORT=8765 \
    OPSWATCH_STORE_PATH=/data/opswatch.db \
    OPSWATCH_STATE_DIR=/data \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8765

USER 65532:65532

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD ["/usr/bin/python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=2).read()==b'ok' else 1)"]

ENTRYPOINT ["/usr/bin/python"]
CMD ["-m", "opswatch", "--config", "/app/config.json"]
