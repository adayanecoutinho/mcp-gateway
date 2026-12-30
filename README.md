# mcp-gateway

> **Status: in production.** The gateway runs with its own OAuth 2.1 authorization server (GitHub login restricted to one numeric user id), in front of three backends: training, the knowledge base ([ADR 007](docs/adr/007-per-tool-scope-lists.md)) and the financas backend in this repository ([ADR 009](docs/adr/009-financas-review-backend.md)). [docs/deploy.md](docs/deploy.md) is the runbook for the server.

One login in front of several private MCP servers, with separate access rules for each AI client. Each call goes to the backend that has the tool, a client gets only the tools on its list, every backend checks the caller again, and the audit log never holds the content.

<picture>
  <source media="(max-width: 640px)" srcset="docs/assets/gateway-overview-vertical.svg">
  <img src="docs/assets/gateway-overview.svg" width="720" alt="I ask in the Claude app, on my phone or computer, with one connection and one login. The mcp-gateway checks who is asking, what this app may use and which service has it, then calls training, knowledge base or finance review. It logs who, what and when, never the content, and answers 401 to a call with no token.">
</picture>

The site is [adayanecoutinho.github.io/mcp-gateway](https://adayanecoutinho.github.io/mcp-gateway/). It is built from these files:

| Page | Open when |
|---|---|
| [Overview](docs/overview.md) | you want the problem, the solution and the status |
| [Demo](docs/demo.md) | you want to see it work on your machine, with fictional data |
| [Architecture](ARCHITECTURE.md) | you want the diagrams, one call step by step, the guarantees and the threats |
| [Key decisions](docs/decisions.md) | you want to know why it is built this way, and what it cost |
| [Quality](docs/quality.md) | you want the tests, the known limits and what is not measured |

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
# One fictional key, shared by the gateway and the fictional backend.
export GATEWAY_KEY_TRAINING="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# The fictional backend, in the background. Wait until it is up.
EXAMPLE_BACKEND_KEY="$GATEWAY_KEY_TRAINING" uv run python examples/fictional_backend/server.py --port 8101 &
sleep 5

# The gateway: local development mode, no authentication, loopback only.
uv run mcp-gateway --config examples/gateway.local.toml --insecure-dev-no-auth --dev-client local-dev
```

The MCP endpoint is `http://127.0.0.1:8080/mcp`. The [demo](docs/demo.md) shows what to call and what comes back.

The gateway asks every configured backend for its lists at start, for up to 10 seconds, and then listens, even if one of them is down. A backend that does not answer, or that does not fit the configuration, keeps one tool listed, with a notice that says it is unavailable, and comes back without a restart ([ADR 011](docs/adr/011-running-with-a-backend-down.md)). The gateway refuses to start without a mode, with a non-loopback `--host` in development mode, on a public-name collision, on a resource URI scheme declared by two backends, without a notice for each backend, or with a missing or short backend key.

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

[Quality](docs/quality.md#tests) says what they check.

## Work on the site

The pages above are also built as a site with Starlight ([ADR 010](docs/adr/010-documentation-site.md)). Edit the Markdown files, not the copies in `site/`. It needs Node.js 24.

```sh
cd site
npm ci
npm run dev
```

`npm run build` checks every internal link. After a change to a number in the Overview or in Quality, run `uv run python scripts/check_overview_numbers.py`.

## Reference

| File | Open when |
|---|---|
| [docs/adr/README.md](docs/adr/README.md) | you want a decision in full |
| [gateway.example.toml](gateway.example.toml) | you want to configure backends, public names and client allowlists |
| [examples/fictional_backend](examples/fictional_backend/server.py) | you want to see how a backend verifies the gateway assertion |
| [docs/deploy.md](docs/deploy.md) | you deploy the gateway |
| [docker-compose.example.yml](docker-compose.example.yml) | you want the container layout |

## Data

All examples in this repository are fictional. Hosts use `*.example.invalid`. No secret, real host, account id or personal data belongs in Git; deployment values live in the server environment.

## License

[MIT](LICENSE)
