# mcp-gateway image (docs/deploy.md).
# /data/auth holds the authorization database (auth.db). It is created here, owned
# by uid 10001 with mode 700, so a new named volume mounted there inherits that
# ownership and needs no preparation container. The gateway configuration is
# mounted read-only at /etc/mcp-gateway/gateway.toml. No secret is baked in.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

RUN useradd --system --uid 10001 --no-create-home gateway \
    && mkdir -p /data/auth /etc/mcp-gateway \
    && chown gateway /data/auth \
    && chmod 700 /data/auth
USER gateway
ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"

ENTRYPOINT ["mcp-gateway"]
CMD ["--help"]
