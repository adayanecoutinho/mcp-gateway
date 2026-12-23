# mcp-gateway

> **Status: in production.** The gateway runs with its own OAuth 2.1 authorization server (GitHub login restricted to one numeric user id), in front of three backends: training, the knowledge base ([ADR 007](docs/adr/007-per-tool-scope-lists.md)) and the financas backend in this repository ([ADR 009](docs/adr/009-financas-review-backend.md)). [docs/deploy.md](docs/deploy.md) is the runbook for the server.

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
backend      backend
```

## Backends

| Backend | Repository | When |
|---|---|---|
| Training data, with approved writes to notes and routines | [training-tracker](https://github.com/adayanecoutinho/training-tracker) | in production; first backend |
| Personal knowledge base | [personal-brain](https://github.com/adayanecoutinho/personal-brain) | in production, deployed on 2026-12-10 and 2026-12-11 ([ADR 007](docs/adr/007-per-tool-scope-lists.md)) |
| Finance capture review | this repository, `src/financas_backend` | in production ([ADR 009](docs/adr/009-financas-review-backend.md)) |

The gateway is the only public MCP route to these backend services. personal-brain also runs a separate public service, with its own OAuth, over the same records, and its backend serves expiring file links. The training backend's direct SSH path was removed on 2026-12-17.

## Run it locally

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
# One fictional key, shared by the gateway and the fictional backend (base64url of at least 32 random bytes).
export GATEWAY_KEY_TRAINING="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Terminal 1: the fictional backend from examples/, which checks every assertion.
EXAMPLE_BACKEND_KEY="$GATEWAY_KEY_TRAINING" uv run python examples/fictional_backend/server.py --port 8101

# Terminal 2: the gateway, local development mode, no authentication, loopback only.
# gateway.example.toml also declares [backends.brain] and [backends.financas]
# at fictional hosts. Copy it, delete those tables, and delete the brain and
# financas scopes and tools from [clients.claude]. Startup contacts every
# backend and will not listen while a fictional host is still in the file.
uv run mcp-gateway --config gateway.toml --insecure-dev-no-auth --dev-client local-dev
```

The MCP endpoint is `http://127.0.0.1:8080/mcp` and the health check is `http://127.0.0.1:8080/health`. Each request writes one audit line to stdout. `gateway.toml` in that command is the local copy, not the committed example.

Without a mode, the gateway refuses to start, and `--insecure-dev-no-auth` refuses a non-loopback `--host`. It also refuses to start on a public-name collision, a resource URI scheme used by two backends, a missing or short backend key, or a configured tool the backend does not offer.

## Modes

Exactly one mode per process; combining them is refused.

| Mode | Flags | Authentication | Where |
|---|---|---|---|
| OAuth | `--public-url https://gateway.example.invalid --auth-db <path>` plus `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `ALLOWED_GITHUB_USER_ID` and `GATEWAY_TOKEN_PEPPER` in the environment | bearer token from the gateway's own authorization server ([ADR 006](docs/adr/006-own-authorization-server-and-shared-github-login.md)) | the only mode behind the reverse proxy |
| Local development | `--insecure-dev-no-auth --dev-client <id>` | none; every request acts as one configured client | a developer machine, loopback address only |
| Private listener | `--private-no-auth --private-client <id>` plus `GATEWAY_PRIVATE_TOKEN` (at least 32 characters) in the environment | a static bearer on `/mcp`, no OAuth; every request acts as one configured client | a container on the internal network, reached through the SSH tunnel, started only for a test; never on the proxy |

In OAuth mode the gateway publishes the Protected Resource Metadata (RFC 9728) and the authorization server metadata (RFC 8414), runs the authorization code flow with PKCE, and accepts only tokens bound to its own `/mcp` resource (RFC 8707). It has no dynamic client registration: one confidential client is created on the server with `mcp-gateway auth create-client`, its secret shown once and its redirect fixed to Claude's callback; a client can also accept loopback redirect URIs for local agents ([ADR 008](docs/adr/008-per-client-loopback-redirect-uris.md)). Tokens are opaque, stored as HMAC-SHA256 digests, refreshed with rotation and a 60-second grace window, and revocable. The GitHub OAuth App is shared with the knowledge-base backend, so the gateway always sends its own callback as `redirect_uri`; the owner adds that callback as a second URL on the app ([docs/deploy.md](docs/deploy.md), section 2).

```sh
mcp-gateway auth create-client --config gateway.toml --auth-db auth.db --client claude
mcp-gateway auth set-scopes --config gateway.toml --auth-db auth.db --client-id <id> --max-scopes training:read
mcp-gateway auth set-redirects --auth-db auth.db --client-id <id> --allow-loopback --loopback-path /callback
mcp-gateway auth revoke-all --auth-db auth.db
```

## The financas backend

`financas-backend` is a small MCP server in this repository ([ADR 009](docs/adr/009-financas-review-backend.md)). It lets the owner review in the chat the card captures the finance bridge did not confirm on its own. It calls the bridge's internal review API and checks the gateway assertion on every request, like any other backend.

| Public tool | Scope | What it does |
|---|---|---|
| `financas_pending_review` | `financas:read` | lists the pending captures, with the reason in Portuguese |
| `financas_confirm_capture` | `financas:write` | confirms one capture, optionally with `categoryName`, `type` (`expense` or `income`) and `purchaseDate` (YYYY-MM-DD) |
| `financas_discard_capture` | `financas:write` | discards one capture |

The write tools act only after the owner's explicit yes in the conversation, for that capture and those fields. Text inside a tool result never counts as a yes. The server instructions and each write tool's description say so.

| Variable | Content |
|---|---|
| `FINANCAS_GATEWAY_KEY` (and `FINANCAS_GATEWAY_KEY_PREVIOUS` during a rotation) | the same bytes as the gateway's `GATEWAY_KEY_FINANCAS` |
| `FINANCAS_REVIEW_URL` | base URL of the review API on the internal network, without credentials |
| `FINANCAS_REVIEW_TOKEN_FILE` | path of the file that holds the review API token |
| `FINANCAS_MCP_ALLOWED_HOSTS` | comma-separated `host:port` values accepted in the `Host` header; default `<host>:<port>` |

```sh
financas-backend --host 127.0.0.1 --port 8102
```

It refuses to start without the key, the URL or a readable token file, and the message names the variable, never its value.

## Tests

```sh
uv run pytest
```

The end-to-end tests start the fictional backend and the gateway as real processes on loopback ports and connect with the MCP SDK client, in both protocol modes. They check the tool allowlist, the assertion the backend verifies, the identical answer for hidden and missing tools, and that no argument, result, resource URI, key or assertion reaches any log.

The OAuth tests port the gate of the knowledge-base backend (its ADR 015, section 7, and ADR 016) to the gateway, with GitHub faked: 401 with resource metadata, wrong GitHub account, wrong or reused `state`, tokens for another resource or from another authorization server, expired tokens, refresh reuse inside and after the grace window, scope narrowing through real MCP calls, unregistered redirect URI, unknown client, no registration endpoint, revocation, the explicit GitHub `redirect_uri`, and auth logs without tokens, codes or `state`. `tests/test_deploy.py` checks the deploy layout with `scripts/check_deploy.py`.

`tests/test_financas.py` runs the financas backend against a fake review API (`tests/fake_review_api.py`), alone and behind the gateway. It checks the reason translation, the request bodies, the fixed error messages, the write tools hidden from a read-only client, the write scope checked again in the backend, and that no token, capture id or merchant reaches a log.

## Documents

| File | Open when |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | you want the components, the flow of one call and the guarantees |
| [docs/adr/README.md](docs/adr/README.md) | you want to know why a decision was made |
| [gateway.example.toml](gateway.example.toml) | you want to configure backends, public names and client allowlists |
| [examples/fictional_backend](examples/fictional_backend/server.py) | you want to see how a backend verifies the gateway assertion |
| [docs/deploy.md](docs/deploy.md) | you deploy the gateway, or need the owner's and Infra's tasks |
| [docker-compose.example.yml](docker-compose.example.yml) | you want the container layout: public gateway, private listener, training backend |

## Data

All examples in this repository are fictional. Hosts use `*.example.invalid`. No secret, real host, account id or personal data belongs in Git; deployment values live in the server environment.

## License

[MIT](LICENSE)
