# mcp-gateway

> **Status: under construction.** The gateway runs locally with one backend and **no authentication** (development mode only). OAuth comes in the next step; until then the gateway refuses to start without an explicit development flag.

One remote MCP endpoint in front of several MCP servers, with:

1. **Routing:** each tool call goes to the backend that owns the tool.
2. **Per-client scopes:** a client only reaches the backends and areas it was granted.
3. **Tool allowlists:** a client only sees and calls the tools on its list.
4. **Audit:** who called which tool, when, and the outcome. Never the content.

```text
Claude app (web, desktop, phone)
        |
        |  HTTPS, OAuth 2.1 (token bound to the gateway)
        v
+------------------+
|   mcp-gateway    |  authorization server, scopes, allowlist,
|                  |  public tool names, audit log
+------------------+
   |            |      internal network, Streamable HTTP,
   |            |      one signed identity assertion per backend
   v            v
training     knowledge base
backend      backend (later)
```

## Backends

| Backend | Repository | When |
|---|---|---|
| Training data (read-only) | [training-tracker](https://github.com/adayanecoutinho/training-tracker) | first backend |
| Personal knowledge base | [personal-brain](https://github.com/adayanecoutinho/personal-brain) | after the first backend is proven |

Both backends keep working on their own while the gateway is built. The training backend stays reachable over an SSH tunnel for evaluation and maintenance.

## Run it locally

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
# One fictional key, shared by the gateway and the fictional backend (base64url of at least 32 random bytes).
export GATEWAY_KEY_TRAINING="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Terminal 1: the fictional backend from examples/, which checks every assertion.
EXAMPLE_BACKEND_KEY="$GATEWAY_KEY_TRAINING" uv run python examples/fictional_backend/server.py --port 8101

# Terminal 2: the gateway, local development mode, no authentication, loopback only.
uv run mcp-gateway --config gateway.example.toml --insecure-dev-no-auth --dev-client local-dev
```

The MCP endpoint is `http://127.0.0.1:8080/mcp` and the health check is `http://127.0.0.1:8080/health`. Each request writes one audit line to stdout.

Without `--insecure-dev-no-auth` and `--dev-client`, or with a non-loopback `--host`, the gateway refuses to start. It also refuses on a public-name collision, a resource URI scheme used by two backends, a missing or short backend key, or a configured tool the backend does not offer.

## Tests

```sh
uv run pytest
```

The end-to-end tests start the fictional backend and the gateway as real processes on loopback ports and connect with the MCP SDK client, in both protocol modes. They check the tool allowlist, the assertion the backend verifies, the identical answer for hidden and missing tools, and that no argument, result, resource URI, key or assertion reaches any log.

## Documents

| File | Open when |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | you want the components, the flow of one call and the guarantees |
| [docs/adr/README.md](docs/adr/README.md) | you want to know why a decision was made |
| [gateway.example.toml](gateway.example.toml) | you want to configure backends, public names and client allowlists |
| [examples/fictional_backend](examples/fictional_backend/server.py) | you want to see how a backend verifies the gateway assertion |

## Data

All examples in this repository are fictional. Hosts use `*.example.invalid`. No secret, real host, account id or personal data belongs in Git; deployment values live in the server environment.

## License

[MIT](LICENSE)
