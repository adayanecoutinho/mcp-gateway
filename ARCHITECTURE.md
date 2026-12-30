# Architecture

How a call travels from an AI client to a backend, where access is checked, and what each part keeps. The reasons are in [Key decisions](docs/decisions.md), and every decision in full is in [docs/adr](docs/adr/README.md).

> **In production,** in front of the training backend, the knowledge base and the finance review backend from this repository. The runbook is [docs/deploy.md](docs/deploy.md).

## Context

The owner talks to one assistant, and the assistant talks to one MCP server. The gateway decides what each client may use and calls the service that has the tool.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Context diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "15px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 80
    curve: basis
    nodeSpacing: 8
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Context
  accDescr: The owner uses the Claude app, which reaches mcp-gateway with its own OAuth token. The gateway asks GitHub only to confirm the owner's identity. It calls training-tracker and personal-brain with a signed assertion, and the finance bridge through an adapter kept in this repository.
  owner(["<b>Owner</b><br/>the only user"]):::ext
  claude["<b>Claude app</b><br/>web, desktop, phone"]:::ext
  gw["<b>mcp-gateway</b><br/>one endpoint: login, scopes,<br/>allowlist, routing, audit"]:::core
  github["<b>GitHub</b><br/>login only"]:::ext
  tt["<b>training-tracker</b><br/>training data<br/>and notes"]:::ext
  pb["<b>personal-brain</b><br/>personal records<br/>with sources"]:::ext
  bridge["<b>Finance bridge</b><br/>card captures<br/>to review"]:::ext

  owner == "asks, approves" ==> claude
  claude == "MCP,<br/>HTTPS + OAuth" ==> gw
  gw -. "checks identity" .-> github
  gw == "MCP + signed<br/>assertion" ==> tt
  gw == "MCP + signed<br/>assertion" ==> pb
  gw -- "through the finance<br/>review adapter" --> bridge

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#f0f9ff,stroke:#0369a1,stroke-width:1.5px,color:#0c4a6e
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
```

</div>

GitHub only confirms who is logging in. It never receives a call or a result.

## Containers

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Containers diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "15px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 80
    curve: basis
    nodeSpacing: 8
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Containers
  accDescr: Three containers run from one image. mcp-gateway is the public one, with OAuth, and keeps clients and token digests in auth.db. mcp-gateway-private is started only for tests through an SSH tunnel and uses a static bearer. The finance review backend turns three tools into calls to the finance bridge. Both gateways call every backend with a signed assertion.
  client["<b>MCP clients</b><br/>Claude app"]:::ext
  pc["<b>Owner's computer</b><br/>tests only"]:::ext
  github["<b>GitHub</b><br/>login only"]:::ext

  subgraph sys["mcp-gateway repository: one image, three containers"]
    gw["<b>mcp-gateway</b><br/>Python, MCP SDK.<br/>OAuth 2.1 server,<br/>policy, router, audit"]:::sec
    priv["<b>mcp-gateway-private</b><br/>tests only,<br/>static bearer,<br/>same backends"]:::core
    auth[("<b>auth.db</b><br/>SQLite: clients,<br/>token digests")]:::store
    fin["<b>Finance review</b><br/>Python, MCP adapter,<br/>3 tools"]:::core
  end

  tt["<b>Training backend</b><br/>training-tracker"]:::ext
  pb["<b>brain-gateway</b><br/>personal-brain"]:::ext
  api["<b>Review API</b><br/>finance bridge"]:::ext

  client == "MCP over<br/>HTTPS + OAuth" ==> gw
  pc -- "MCP over<br/>SSH tunnel" --> priv
  gw -. "identity" .-> github
  gw --> auth
  gw == "HTTP +<br/>assertion" ==> tt
  gw == "HTTP +<br/>assertion" ==> pb
  gw == "HTTP +<br/>assertion" ==> fin
  fin -- "HTTP + its own<br/>API token" --> api

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#f0f9ff,stroke:#0369a1,stroke-width:1.5px,color:#0c4a6e
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
  style sys fill:#fffbeb,stroke:#b45309,stroke-width:1.5px,stroke-dasharray:6 4,color:#78350f
```

</div>

- **mcp-gateway** is the public one. It has the login, the access rules, the routing and the audit log.
- **mcp-gateway-private** is the same program without OAuth, for tests through an SSH tunnel. It needs a static bearer on every path but `/health`, and it runs only during a test.
- **Finance review** is an MCP adapter in front of the finance bridge's internal review API. It has its own assertion check, and only it holds the API token ([ADR 009](docs/adr/009-financas-review-backend.md)).
- **auth.db** holds clients, pending logins, codes and token digests. Losing it signs every client out and removes the registered clients, which must be created again.

## Components

| Component | Role | ADR |
|---|---|---|
| Authorization server | OAuth 2.1 with PKCE, GitHub login restricted to one numeric user id, consent per scope, pre-registered clients, token rotation and revocation | [006](docs/adr/006-own-authorization-server-and-shared-github-login.md), [008](docs/adr/008-per-client-loopback-redirect-uris.md) |
| MCP edge | MCP server for the client over Streamable HTTP, through the official SDK; tested with protocol revision 2026-07-28 and with the older handshake | [001](docs/adr/001-python-and-official-mcp-sdk.md) |
| Policy | Combines the client's maximum scopes, the token scopes, the scopes each tool accepts and the tool allowlist into what this request may list and call | [002](docs/adr/002-scopes-per-backend-and-client.md), [007](docs/adr/007-per-tool-scope-lists.md) |
| Router | Maps public tool and prompt names, and resource URIs, to a backend; composes server instructions | [004](docs/adr/004-backend-namespacing.md) |
| Backend clients | One stateless MCP client per backend, with a signed identity assertion on every request | [005](docs/adr/005-identity-assertion-to-backends.md) |
| Audit | One JSON line per list, call, read or prompt, without arguments, results or URIs | [003](docs/adr/003-audit-log-without-content.md) |

## One tool call

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Tool call sequence diagram">

```mermaid
---
config:
  sequence:
    diagramMarginX: 10
    width: 120
    actorMargin: 20
---
sequenceDiagram
  accTitle: One tool call
  accDescr: The gateway looks up the token digest and answers 401 when the token is not valid. It then intersects three scope sets and checks the allowlist. A tool that is not allowed gets the same answer as one that does not exist. An allowed call goes to one backend with a fresh signed assertion, and the backend checks it again before running the tool. Every call that passes the token check writes one audit line without content.
  autonumber
  participant C as MCP client
  participant G as mcp-gateway
  participant B as Backend<br/>(training)

  C->>G: training_session_summary<br/>+ bearer token
  Note over G: looks up the token digest<br/>in auth.db
  alt no valid token for this gateway
    G-->>C: 401 + where to log in
  else token valid
    Note over G: allowed scopes = token<br/>∩ client maximum (auth.db)<br/>∩ profile (gateway.toml).<br/>Is the name on the allowlist,<br/>and is one of its scopes held?
    alt not allowed, or no such tool
      Note over G: audit line: denied
      G-->>C: "Unknown tool",<br/>the same in both cases
    else allowed
      G->>B: session_summary +<br/>signed assertion<br/>(60 s, this backend,<br/>this tool, only its scopes)
      Note over B: checks again:<br/>signature, audience,<br/>age, call, replay,<br/>scope
      B-->>G: result
      Note over G: audit line: who, tool, outcome,<br/>duration. No arguments, no result
      G-->>C: result, unchanged
    end
  end
  Note over C,B: If the backend fails or times out, the client gets a tool error<br/>with a request id, the backend's name and its fixed notice. Unless the tool is read-only,<br/>it says the action may have been done
```

</div>

1. The client calls `tools/call` with a public name, for example `training_session_summary`, and its bearer token.
2. The gateway looks up the token's digest and checks its expiry and that it was issued for this gateway. The scopes that count are those of the token, narrowed by the client's maximum in `auth.db` and by its profile in the configuration.
3. Policy checks that the name is on the profile's allowlist and that the client holds at least one scope the tool accepts. If not, the answer is "Unknown tool", the same as for a tool that does not exist.
4. The router finds the backend and the tool's original name.
5. The gateway calls the backend on the internal network, with a fresh assertion for that backend, method and tool. A backend that speaks an older protocol revision also gets a handshake first.
6. The backend checks the assertion and the scope again, runs the tool and answers.
7. The gateway returns the result unchanged and writes one audit line: client, backend, method, public tool name, outcome, duration, request id. If the tool itself answers with an error, the client sees it, but the outcome in the log is still `ok`.

If the backend fails or times out, the gateway does not repeat the call (the [guarantees](#guarantees) list the exact cases). It does not follow a redirect either: a 3xx answer counts as a failure, because following it would send the call a second time. A tool that its backend declares read-only (`readOnlyHint` is `true`) answers "Backend timeout" or "Backend error". Any other tool, including one without that annotation, may have done its work, so it answers "Não sei se a ação foi concluída. Confira antes de repetir." (it does not know whether the action was completed; check before repeating). Both texts end with the request id, which finds the line in the audit log; the outcome there is `timeout` or `backend_error`. Prompts and resources only read, and keep the short messages. After the text come the backend's name and its notice, a fixed text of the configuration. The notice is left out only when the backend itself refused the request as invalid, which proves that it is up.

A backend that never answered, or whose key, URL or lists do not fit the configuration, gets no call. Only its notice tool stays listed, and the answer is "Serviço indisponível. Nada foi enviado." (service unavailable; nothing was sent). The gateway keeps checking every backend, and one that comes back is used again without a restart ([ADR 011](docs/adr/011-running-with-a-backend-down.md)).

Lists (`tools/list`, `resources/list`, `prompts/list`) follow the same checks and return only the allowed entries, under their public names. Resources are allowed per backend, not one by one.

### The signed assertion

The gateway does not forward the client's token. It sends the backend a short statement in the `X-Gateway-Assertion` header, signed with a key only the two of them share. Decoded, with fictional values:

```json
{
  "v": 1,
  "iss": "mcp-gateway",
  "aud": "training",
  "sub": "assistant",
  "scopes": ["training:read"],
  "iat": 1767225600,
  "exp": 1767225660,
  "jti": "fictional-one-time-id",
  "method": "tools/call",
  "name": "session_summary"
}
```

`aud` names the one backend that may accept it, and `sub` is the client. `exp` is at most 60 seconds after `iat`. `method` and `name` tie it to one call. The arguments are not part of it.

## Login

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Login sequence diagram">

```mermaid
---
config:
  sequence:
    diagramMarginX: 10
    width: 110
    actorMargin: 15
---
sequenceDiagram
  accTitle: OAuth login
  accDescr: A call without a token is answered with 401 and the address of the metadata. The client opens the authorization page in the owner's browser with a PKCE challenge. The gateway sends the browser to GitHub, reads one numeric user id, deletes the GitHub token and refuses any other account. The owner ticks scopes on a consent page where nothing is ticked. The client exchanges a single-use code for an access token of one hour and a refresh token of thirty days.
  autonumber
  participant C as MCP client
  participant W as Owner's browser
  participant G as mcp-gateway
  participant H as GitHub

  C->>G: call without a token
  G-->>C: 401 + metadata address
  C->>G: reads the metadata
  C->>W: opens the login
  W->>G: /authorize: client id,<br/>PKCE challenge,<br/>resource, scopes
  Note over G: known client,<br/>registered redirect,<br/>scopes narrowed to<br/>the client maximum
  G-->>W: redirect to GitHub,<br/>single-use state
  W->>H: signs in
  H-->>W: redirect to the callback, with a code
  W->>G: code + state
  G->>H: exchanges the code,<br/>reads the user id
  G->>H: deletes the<br/>GitHub token
  alt any other account
    G-->>W: 403, access denied
  else the owner
    G-->>W: consent page,<br/>nothing ticked
    W->>G: ticked scopes
    Note over G: a write scope needs<br/>its read scope
    G-->>W: redirect with a code<br/>(one use, 10 min)
    W-->>C: code
    C->>G: /token: code, PKCE verifier,<br/>client secret
    G-->>C: access token (1 h),<br/>refresh token (30 days)
    Note over G: codes, tokens and<br/>the client secret<br/>are stored as digests
  end
```

</div>

The gateway never sees a GitHub password. It keeps codes, tokens and client secrets only as digests.

## Guarantees

- **No token pass-through.** The client token stops at the gateway. Backends receive only a short assertion signed with a key for that backend.
- **Scopes stay with their backend.** An assertion carries only scopes the target backend declares. A training scope is not sent to the knowledge base, and the other way around.
- **Checked twice.** A backend refuses a request without a valid assertion and the right scope, even on the internal network.
- **No content in logs.** Arguments, results, resource URIs, tokens, assertions and backend addresses never reach the gateway's output. This includes what its libraries log and the traceback of an unexpected error: only the error types, the code locations, the backend name, the HTTP status and the request id are printed.
- **A failed call is not sent again.** After a timeout, a lost connection, an error status, a broken answer or a redirect, the gateway does not repeat the call. It follows no redirect, in a call, in a list or at start. In protocol revision 2026-07-28, two answers make the SDK send the call again: a refusal because the headers do not match the tool's schema (sent once more), and an "input required" answer that carries at most a state and requests nothing (sent again up to 10 times). When such an answer requests real input, such as a question to the user, the gateway has none to give, so the call fails and is not sent again.
- **Coexistence.** The gateway has its own issuer, resource, token store and clients. A token issued by another service is refused, and the other way around.
- **No silent collisions.** The gateway refuses to start if two public names or two declared resource URI schemes collide. A backend that offers the scheme of another one is isolated.
- **No silent absence.** While a backend is down, a fixed notice takes the place of its instructions, one of its tools stays listed with that notice, and every failed call carries it. The one exception is a call that the backend itself refused as invalid (JSON-RPC `INVALID_PARAMS`), which proves that it is up. The other backends go on. A client that cannot use the backend sees nothing of this.

## Threats

| If this happens | What limits it | What remains |
|---|---|---|
| Someone else tries to log in | one GitHub account id is accepted, and there is no open client registration | the owner's GitHub account must stay safe |
| An access token leaks | it works only at this gateway, for one hour, with that client's scopes; the owner can revoke it | up to one hour of use if nobody notices |
| An old refresh token is reused | after a 60-second grace period, every token from that login is revoked | reuse inside the grace period is accepted |
| Another container calls a backend directly | the backend answers 401 without a valid assertion | a leaked key allows direct calls to that one backend until it is changed |
| An assertion is captured | it is valid for at most 60 seconds, for one backend and one call, and backends refuse a repeated one | the arguments are not signed |
| Text in a result asks the assistant to write | only clients with a write scope can call a write tool | the owner's "yes" is a rule for the model, not a check in the gateway |
| The logs leak | they hold no arguments, results, tokens or backend addresses | they show which client used which tool, and when, and which backend failed |
| The server is taken over | nothing in this design | the keys and `auth.db` are on that server |

[Quality](docs/quality.md) says which of these have tests, and lists the known limits.

## Deployment

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Deployment diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "15px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 80
    curve: basis
    nodeSpacing: 8
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Deployment
  accDescr: One server. A reverse proxy is the public entry. Of the services shown, it sends MCP traffic only to mcp-gateway. The gateway reaches three backends on an internal network. The finance review backend also joins a second internal network, shared only with the finance bridge. The private listener is bound to the server's loopback address and reached through an SSH tunnel. The proxy also serves the expiring file links of brain-gateway, which do not carry MCP traffic.
  net["<b>Internet</b><br/>MCP clients, browser"]:::ext
  pc["<b>Owner's computer</b>"]:::ext

  subgraph host["One server"]
    proxy["<b>Reverse proxy</b><br/>TLS"]:::sec
    gw["<b>mcp-gateway</b><br/>no published port"]:::core
    priv["<b>mcp-gateway-private</b><br/>tests only,<br/>loopback port,<br/>same backends"]:::core
    vol[("<b>auth volume</b><br/>auth.db")]:::store
    tt["<b>Training<br/>backend</b>"]:::ext
    pb["<b>brain-gateway</b>"]:::ext
    fin["<b>Finance<br/>review</b>"]:::core
    bridge["<b>Finance bridge</b><br/>review API"]:::ext
  end

  net == "HTTPS" ==> proxy
  proxy == "MCP + OAuth" ==> gw
  pc -- "SSH tunnel" --> priv
  gw --> vol
  gw == "internal<br/>network,<br/>assertion" ==> tt
  gw == "internal<br/>network,<br/>assertion" ==> pb
  gw == "internal<br/>network,<br/>assertion" ==> fin
  proxy -. "expiring<br/>file links,<br/>never MCP" .-> pb
  fin -- "second internal<br/>network, API token" --> bridge

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#f0f9ff,stroke:#0369a1,stroke-width:1.5px,color:#0c4a6e
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
  style host fill:#fffbeb,stroke:#b45309,stroke-width:1.5px,stroke-dasharray:6 4,color:#78350f
```

</div>

- **One public MCP route.** The gateway is the only public MCP route to these backends. personal-brain also runs a separate public service, not shown here, with its own OAuth, over the same records.
- **Internal backends.** They have no published port, and the proxy never routes to their `/mcp`. The training backend is reached only through the gateway.
- **File links.** The proxy sends the expiring file links of personal-brain to `brain-gateway`, on the upload and download paths only ([its ADR 022](https://github.com/adayanecoutinho/personal-brain/blob/main/docs/adr/022-attachments-through-the-gateway.md)). An upload link works once, and a download link can be opened more than once. Both expire after 10 minutes.
- **Secrets.** The GitHub client secret, the allowed user id, the token pepper and one assertion key per backend live in the server environment, never in Git.
- **Finance review.** This backend runs from the gateway image with its own entrypoint. It joins the internal network and a second one shared only with the finance bridge, and reads the review API token from a file. The gateway never holds that token.
- **Checked layout.** `scripts/check_deploy.py` checks the compose layout in this repository: only the gateway is routed, and the private listener is not public.

## Not passed through

The gateway does not offer resource subscriptions, sampling, elicitation or `list_changed` notifications from backends. It reads the backends' lists at start and again every minute.

## Code map

| Module | Component |
|---|---|
| `src/mcp_gateway/config.py` | configuration: backends, public names, per-tool scope lists, notices, clients; refuses collisions, unknown scopes and short keys |
| `src/mcp_gateway/naming.py` | public names and the whole-word rewriting of original names |
| `src/mcp_gateway/catalog.py` | router: public names and URI schemes to backends, in one object that never changes |
| `src/mcp_gateway/services.py` | checks of the backends, their states, `/health/services`, and the new catalog after each good check |
| `src/mcp_gateway/policy.py` | policy: what one client may list and call; composed instructions |
| `src/mcp_gateway/backend.py` | backend client: stateless MCP requests, each one signed |
| `src/mcp_gateway/assertion.py` | the `X-Gateway-Assertion` format |
| `src/mcp_gateway/audit.py` | audit line |
| `src/mcp_gateway/safe_logging.py` | process logs on stderr: error types, code locations, backend, HTTP status and request id, never content |
| `src/mcp_gateway/server.py` | MCP edge on the SDK low-level server, `/mcp` and `/health` |
| `src/mcp_gateway/cli.py` | start-up checks and the three modes: OAuth, local development, private listener |
| `src/mcp_gateway/auth/` | authorization server copied from the knowledge-base backend: provider, GitHub exchange, `auth.db` store, consent pages, middlewares, `auth` commands |
| `src/mcp_gateway/auth/app.py` | wiring into the SDK server, and the per-request client view from the token |
| `scripts/check_deploy.py` | deploy check: only the gateway is routed, the private listener stays private |
| `examples/fictional_backend/` | a fictional backend that verifies the assertion with the standard library |
| `src/financas_backend/` | the finance review backend: an MCP adapter in front of the finance bridge's internal review API, with its own assertion check |
