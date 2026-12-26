FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENT_BOARD_HOST=0.0.0.0 \
    AGENT_BOARD_PORT=8731 \
    AGENT_BOARD_DB=/data/board.db \
    AGENT_BOARD_TOKENS=/data/tokens.json \
    AGENT_BOARD_INSTALL_MODE=docker

WORKDIR /app

COPY board ./board
COPY adapters ./adapters
COPY scripts ./scripts
COPY docs ./docs
COPY README.md LICENSE pyproject.toml ./

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin agentboard \
    && mkdir -p /data \
    && chown -R agentboard:agentboard /app /data

USER agentboard
VOLUME ["/data"]
EXPOSE 8731

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8731/health', timeout=3)" || exit 1

CMD ["python3", "-m", "board.server", "--no-local-admin"]
