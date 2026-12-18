# NEON Tickets server image (NEON-108). Zero dependencies: Python standard library + SQLite.
#   docker run -d --name neon -p 127.0.0.1:6366:6366 -v neon-data:/data ghcr.io/ekonis-src/neon-tickets
# See docs/DOCUMENTATION.md#docker for the details (token, backups, upgrades, remote access).
FROM python:3.12-slim

LABEL org.opencontainers.image.title="NEON Tickets" \
      org.opencontainers.image.description="AI-native, zero-dependency ticket service" \
      org.opencontainers.image.source="https://github.com/eKonis-src/NEON-Tickets" \
      org.opencontainers.image.licenses="Apache-2.0"

RUN groupadd --system --gid 6366 neon \
 && useradd --system --uid 6366 --gid neon --home-dir /data --shell /usr/sbin/nologin neon \
 && mkdir -p /opt/neon /data \
 && chown neon:neon /data

WORKDIR /opt/neon
COPY LICENSE README.md CHANGELOG.md pyproject.toml ./
COPY neon ./neon
COPY skills ./skills
COPY docs ./docs
COPY bin ./bin
COPY deploy/docker/entrypoint.sh /usr/local/bin/neon-entrypoint
COPY deploy/docker/neon-cli.sh /usr/local/bin/neon
RUN chmod 0755 /usr/local/bin/neon-entrypoint /usr/local/bin/neon \
 && ln -s neon /usr/local/bin/neon-token \
 && python3 -m compileall -q neon

# Inside the container NEON listens on all interfaces so a published port can reach it. Publish it
# on 127.0.0.1 only (as above) and put Caddy or Tailscale HTTPS in front for remote access.
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/neon \
    NEON_HOST=0.0.0.0 \
    NEON_PORT=6366 \
    NEON_ALLOW_INSECURE_HTTP=1 \
    NEON_DB=/data/neon.db \
    NEON_BACKUP_DIR=/data/backups \
    NEON_BACKUP_INTERVAL_HOURS=6

USER neon
VOLUME ["/data"]
EXPOSE 6366
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:6366/healthz', timeout=4).status == 200 else 1)"

ENTRYPOINT ["neon-entrypoint"]
CMD ["server"]
