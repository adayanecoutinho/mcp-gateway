# Architecture

> **In production.** Decisions are in [docs/adr](docs/adr/README.md).
>
> - **Implemented:** authorization server, MCP edge, policy, router, backend clients with the signed assertion, audit, `/health`, a local development mode and a private listener guarded by a static bearer.
> - **Deployed:** the gateway ([docs/deploy.md](docs/deploy.md)) in front of the training backend, the knowledge-base backend ([ADR 007](docs/adr/007-per-tool-scope-lists.md)) and the financas backend in this repository ([ADR 009](docs/adr/009-financas-review-backend.md)).

## Components

| Component | Role | ADR |
|---|---|---|
| Authorization server | OAuth 2.1 with PKCE, GitHub login restricted to one numeric user id, consent per scope, pre-registered client, token rotation and revocation | [006](docs/adr/006-own-authorization-server-and-shared-github-login.md) |
| MCP edge | MCP server for the client over Streamable HTTP, through the official SDK; accepts protocol revisions 2025-11-25 and 2026-07-28 | [001](docs/adr/001-python-and-official-mcp-sdk.md) |
| Policy | Resolves the client's maximum scopes, the token scopes, the per-tool any-of lists and the tool allowlist into what this request may see and call | [002](docs/adr/002-scopes-per-backend-and-client.md), [007](docs/adr/007-per-tool-scope-lists.md) |
| Router | Maps public tool and prompt names, and resource URIs, to a backend; composes server instructions | [004](docs/adr/004-backend-namespacing.md) |
| Backend clients | One stateless MCP client per backend, with a signed identity assertion on every request | [005](docs/adr/005-identity-assertion-to-backends.md) |
| Audit | One JSON line per request, without arguments, results or URIs | [003](docs/adr/003-audit-log-without-content.md) |

## Code map

| Module | Component |
|---|---|
| `src/mcp_gateway/config.py` | configuration: backends, public names, per-tool scope lists, clients; refuses collisions, unknown scopes and short keys |
| `src/mcp_gateway/naming.py` | public names and the whole-word rewriting of original names |
| `src/mcp_gateway/catalog.py` | router: public names and URI schemes to backends, read once at start |
| `src/mcp_gateway/policy.py` | policy: what one client may list and call; composed instructions |
| `src/mcp_gateway/backend.py` | backend client: one stateless MCP request per call, each HTTP request signed |
| `src/mcp_gateway/assertion.py` | the `X-Gateway-Assertion` format |
| `src/mcp_gateway/audit.py` | audit line |
| `src/mcp_gateway/server.py` | MCP edge on the SDK low-level server, `/mcp` and `/health` |
| `src/mcp_gateway/cli.py` | start-up checks and the three modes: OAuth, local development, private listener |
| `src/mcp_gateway/auth/` | authorization server copied from the knowledge-base backend: provider, GitHub exchange, `auth.db` store, consent pages, middlewares, `auth` commands |
| `src/mcp_gateway/auth/app.py` | wiring into the SDK server, and the per-request client view from the token |
| `scripts/check_deploy.py` | deploy check: only the gateway is routed, the private listener stays private |
| `examples/fictional_backend/` | a fictional backend that verifies the assertion with the standard library |
| `src/financas_backend/` | the financas backend ([ADR 009](docs/adr/009-financas-review-backend.md)): an MCP adapter in front of the finance bridge's internal review API, with its own assertion check |

## Flow of one tool call

1. The client calls `tools/call` with a public name, for example `training_session_summary`, and its bearer token.
2. The MCP edge validates the token: lookup of the opaque token's digest, expiry and binding to the gateway resource. The token's client points to a configuration profile (`[clients.<name>]`). The effective scopes are the token scopes, narrowed by the client's maximum in `auth.db` and by the profile. (In the development mode, which has no authentication, and in the private listener, which needs a static bearer on every path but `/health`, every request acts as one configured profile.)
3. Policy checks that the public name is on the profile allowlist and that the effective scopes include at least one scope from that tool's any-of list (the backend default when the tool is not listed). If not, the answer is "unknown tool", the same as for a tool that does not exist.
4. The router resolves the public name to the backend and its original tool name.
5. The backend client opens one Streamable HTTP request to the backend on the internal network, with a fresh `X-Gateway-Assertion` for that backend, method and tool.
6. The backend checks the assertion and the scope again, runs the tool and answers.
7. The gateway returns the result unchanged and writes one audit line: client, backend, method, public tool name, outcome, duration, request id.

Listing (`tools/list`, `resources/list`, `prompts/list`) follows steps 1 to 3, then returns only the allowed entries, under their public names.

## Guarantees

- **No token pass-through.** The client token stops at the gateway. Backends receive only a short assertion signed with a key for that backend.
- **Scopes stay with their backend.** That assertion carries only scopes the target backend declares. A training scope is not sent to the brain backend, and a brain scope is not sent to the training backend.
- **Checked twice.** A backend refuses a request without a valid assertion and the right scope, even on the internal network.
- **No content in logs.** Arguments, results, resource URIs, tokens and assertions never reach a log line.
- **Coexistence.** The gateway has its own issuer, resource, token store and client. A token issued by another service is refused, and the other way around.
- **No silent collisions.** The gateway refuses to start if two public names or two resource URI schemes collide.

## Deployment shape

- A second gateway container, the private listener, runs without OAuth on the internal network for tests through the SSH tunnel. It never has a proxy route; `scripts/check_deploy.py` checks that.
- The gateway is the only public MCP route to these backends, on its own subdomain (`gateway.example.invalid` in examples; the real host lives in configuration), on port 443.
- Backends have no published port, and the proxy never routes to their `/mcp`. They share an internal network with the gateway.
- The proxy also sends the expiring file links of personal-brain to its backend, `brain-gateway`, on the upload and download paths only ([its ADR 022](https://github.com/adayanecoutinho/personal-brain/blob/main/docs/adr/022-attachments-through-the-gateway.md)). personal-brain also runs a separate public service, with its own OAuth, over the same records.
- Secrets (GitHub client secret, allowed user id, token pepper, one assertion key per backend) live in the server environment, never in Git.
- The training backend is reached only through the gateway, on the internal network. Its SSH path was removed on 2026-12-17.
- The financas backend runs from the gateway image with its own entrypoint. It joins `mcp-internal` and a network shared only with the finance bridge, and holds the review API token, read from a file. The gateway never holds that token.

## Not passed through

The gateway does not offer resource subscriptions, sampling, elicitation or `list_changed` notifications from backends in the first version. Backend lists are read at gateway start.
