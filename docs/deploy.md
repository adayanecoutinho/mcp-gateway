# Deploy runbook

How the gateway goes to the server: step 5 (private deploy, tested through the SSH tunnel) and step 6 (the public route). Hosts in this file are fictional (`gateway.example.invalid`); the real host lives in the server configuration. Secrets are named here, never written: their values live only in the server environment.

Decisions behind it: [ADR 006](adr/006-own-authorization-server-and-shared-github-login.md) (OAuth and the shared GitHub OAuth App), [ADR 005](adr/005-identity-assertion-to-backends.md) (the assertion to the backend), [ADR 003](adr/003-audit-log-without-content.md) (logs).

## 1. Who does what

| Who | Task | When |
|---|---|---|
| Owner | Add the gateway callback as a **second** callback URL on the existing GitHub OAuth App (section 2) | before the first end-to-end login, step 6 |
| Owner | Choose the gateway subdomain | before step 5 |
| Infra | Containers, volume, networks, environment, deploy check, healthchecks (sections 3 to 8) | step 5 |
| Infra | Proxy route with TLS on port 443 for `mcp-gateway` only | step 6, after the security review |
| Owner | Create the Claude client on the server and add the connector in claude.ai | step 7 |

## 2. GitHub OAuth App (owner)

The gateway reuses the knowledge-base backend's OAuth App (ADR 006).

1. Open the OAuth App settings in GitHub. **Do not change the first callback URL**: it belongs to the knowledge-base backend, and GitHub falls back to it when a request has no `redirect_uri`.
2. Click **Add callback URL** and enter `https://<gateway host>/oauth/github/callback`. GitHub accepts up to 10 callback URLs.
3. Leave wildcard matching **off** for the new callback. Check whether it is on for the existing one, and turn it off if nothing needs it.
4. Nothing else changes: same client id and secret, same allowed numeric user id.

The gateway always sends its own callback as `redirect_uri`, in the authorization request and in the code exchange. The tests check both.

## 3. Image and containers (Infra)

Build the image from this repository: `docker build -t mcp-gateway:<version> .`. Use [docker-compose.example.yml](../docker-compose.example.yml) as the template. Four services:

| Service | Command | Networks | Ports | Proxy labels |
|---|---|---|---|---|
| `mcp-gateway` | OAuth mode: `--public-url https://<gateway host> --auth-db /data/auth/auth.db --forwarded-allow-ips <proxy subnet>` | `proxy`, `mcp-internal` | none | yes, step 6 only |
| `mcp-gateway-private` | `--private-no-auth --private-client claude`, profile `private` | `mcp-internal` | `127.0.0.1:18080:8080` (server loopback) | never |
| `treino-mcp-http` | `treino mcp --http` (training backend, its ADR 0012) | `mcp-internal` | none | never |
| `financas-mcp-http` | entrypoint `financas-backend`, `--host 0.0.0.0 --port 8000` (same image, [ADR 009](adr/009-financas-review-backend.md)) | `mcp-internal`, `financas-review` | none | never |

- Both gateway services read the same configuration file, mounted read-only at `/etc/mcp-gateway/gateway.toml`. Start from [gateway.example.toml](../gateway.example.toml) and set the training URL to `http://treino-mcp-http:8000/mcp`. A second backend is the same kind of internal URL; see section 11.
- The OAuth service `mcp-gateway` must be defined in the compose file from step 5 on, even if it is not started. `check_deploy.py` reports `missing service` otherwise. Another name needs `--public-service`.
- The image runs as uid 10001 (`gateway`), never as root. Both gateway services also run with a read-only root file system (`tmpfs` on `/tmp`), `cap_drop: [ALL]` and `no-new-privileges`.
- `mcp-gateway-private` is in the compose profile `private`, with `restart: "no"`: a plain `docker compose up -d` never starts it (section 7).
- `mcp-gateway` needs outbound HTTPS to `github.com` and `api.github.com` for the login. The backends need no route to the internet from the gateway.
- `--insecure-dev-no-auth` is for a developer machine only. It binds a loopback address and never runs on the server; the deploy check fails if any service uses it.

## 4. The `auth.db` volume (Infra)

- A named volume mounted at `/data/auth` on `mcp-gateway` only. The image creates that directory owned by uid 10001 with mode 700, so a **new** named volume inherits both. An existing directory or bind mount must be set by hand: `chown 10001 <dir> && chmod 700 <dir>`.
- `auth.db` holds client secret digests and token digests, never a token or secret in plaintext. Keyed by `GATEWAY_TOKEN_PEPPER`.
- Back it up with the other volumes and test a restore once. It also holds the registered clients. Losing it signs every client out and removes those clients: each one must be created again, and its new id and secret entered in the connector. No backend data is lost.
- Kill switch: `mcp-gateway auth revoke-all --auth-db /data/auth/auth.db` signs every client out at once and keeps the clients. Deleting `auth.db` or rotating `GATEWAY_TOKEN_PEPPER` does the same, but the clients must then be created again. `revoke-all` prints how many live tokens it revoked; on a path with no database it fails and changes nothing, so a typo cannot pass for success.
- A database created by an earlier version is migrated in place on start (additive columns only).
- `auth.db` is created with mode 600. Expired logins, codes and tokens are deleted on each new authorization.

## 5. Environment (Infra)

Names only. Values go into the platform's secret store, or an env file owned by root with mode 600 referenced by `env_file`, never committed and never written in the compose file.

| Variable | Service | Content |
|---|---|---|
| `GITHUB_CLIENT_ID` | `mcp-gateway` | client id of the shared OAuth App |
| `GITHUB_CLIENT_SECRET` | `mcp-gateway` | client secret of the shared OAuth App (same value as the knowledge-base backend) |
| `ALLOWED_GITHUB_USER_ID` | `mcp-gateway` | the one numeric GitHub user id allowed to sign in |
| `GATEWAY_TOKEN_PEPPER` | `mcp-gateway`; also in the shell that runs `mcp-gateway auth create-client` | at least 32 random characters, own to the gateway; never the knowledge-base backend's pepper |
| `GATEWAY_PRIVATE_TOKEN` | `mcp-gateway-private` only | the static bearer of the private listener: at least 32 random characters; the tunnel client sends `Authorization: Bearer <it>` |
| `PROXY_SUBNET` | `mcp-gateway` (compose interpolation into `--forwarded-allow-ips`) | the `proxy` network's subnet, from `docker network inspect proxy` (section 6); not a secret |
| `GATEWAY_KEY_TRAINING` | both gateway services | assertion key for the training backend: base64url of at least 32 random bytes |
| `GATEWAY_KEY_BRAIN` | both gateway services, when the brain backend is configured (section 11) | assertion key for the brain backend: base64url of at least 32 random bytes, a different key |
| `TREINO_GATEWAY_HMAC_KEY` | `treino-mcp-http` | the same value as `GATEWAY_KEY_TRAINING` |
| `TREINO_MCP_HTTP_HOST`, `TREINO_MCP_HTTP_PORT`, `TREINO_MCP_ALLOWED_HOSTS` | `treino-mcp-http` | `0.0.0.0`, `8000`, `treino-mcp-http:8000` |
| `GATEWAY_KEY_FINANCAS` | both gateway services | assertion key for the financas backend: base64url of at least 32 random bytes, a different key |
| `FINANCAS_GATEWAY_KEY` | `financas-mcp-http` | the same value as `GATEWAY_KEY_FINANCAS` |
| `FINANCAS_REVIEW_URL` | `financas-mcp-http` | base URL of the bridge's internal review API, without credentials |
| `FINANCAS_REVIEW_TOKEN_FILE` | `financas-mcp-http` | path of the token file inside the container; default in the example `/run/secrets/financas_review_token` |
| `FINANCAS_REVIEW_TOKEN_HOST_FILE` | compose interpolation of the `financas_review_token` secret | path of the token file on the server: readable by uid 10001, mode 400, never committed |
| `FINANCAS_MCP_ALLOWED_HOSTS` | `financas-mcp-http` | `financas-mcp-http:8000` |

The gateway refuses to start when an OAuth setting is missing or malformed, and names the setting, never its value. The private listener refuses to start without `GATEWAY_PRIVATE_TOKEN`, or with `GITHUB_CLIENT_SECRET` or `GATEWAY_TOKEN_PEPPER` in its environment. A key is generated with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Each further backend adds its own key variable and its scopes to `scopes_supported`; section 11 is the brain backend.

## 6. Networks (Infra)

- `mcp-internal`: shared by the two gateway services and the backends. The training backend joins only this network (plus whatever it needs for its own database, as in its deploy docs).
- `proxy`: the reverse proxy's network. Only `mcp-gateway` joins it.
- No backend publishes a port. `mcp-gateway` publishes none either: the proxy reaches it on `proxy`.
- No service uses `network_mode: host`.
- `--forwarded-allow-ips` on `mcp-gateway` must be the **real** subnet of the `proxy` network, read on the server with `docker network inspect proxy --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'`. The compose example takes it from `PROXY_SUBNET` and has no default on purpose: Docker numbers networks in creation order, so a guessed value such as `172.18.0.0/16` may be `mcp-internal`'s, which would let the backends forge client addresses, or nobody's, which would make every anonymous request share one bucket again. `X-Forwarded-For` is trusted only from that subnet; without the flag the header is ignored.

## 7. Step 5: private test through the SSH tunnel (Infra)

1. Deploy with **no proxy labels** on any service.
2. Run the deploy check for this stage: `python scripts/check_deploy.py --stage private-only docker-compose.yml` (or pipe `docker compose config --format json` into `python scripts/check_deploy.py --stage private-only -`, which needs no PyYAML). If the platform names the proxy network otherwise, add `--proxy-network <name>` (repeatable; default `proxy` and `coolify`). The OAuth service `mcp-gateway` must be defined in that compose file from step 5 on, even if it is not started, because the check reports `missing service` otherwise. Another name needs `--public-service`.
3. Start the private listener only for the test: `docker compose --profile private up -d mcp-gateway-private`. Then check what really runs, including labels and networks the platform adds: `docker inspect $(docker ps -q) > inspect.json && python scripts/check_deploy.py --inspect --stage private-only inspect.json` (it reads variable names, never values).
4. From the owner's machine: `ssh -L 18080:127.0.0.1:18080 <server>`, then point an MCP client at `http://127.0.0.1:18080/mcp` with the header `Authorization: Bearer <GATEWAY_PRIVATE_TOKEN>`. When a tunnel from the owner's machine is not used, run the same checks on the server itself, with `curl` or an MCP client against `http://127.0.0.1:18080/mcp` and that bearer header. Without it every path but `/health` answers 401. Every request acts as the `claude` profile. This exercises the configuration, the routing, the assertion to the real training backend and the audit log.
5. Check that no backend URL redirects, **before** the new image replaces `mcp-gateway`. The gateway follows no redirect. A URL that worked only because the backend redirected it, such as `/mcp/` for a backend that serves `/mcp` (or the other way around), now isolates that backend. Versions before this change followed it without a word, so a running gateway proves nothing.
   - Start the private listener of step 3 from the new image, with the same `gateway.toml` as the public service. It signs its requests as the public one does and reads every backend at start.
   - Ask `GET /health/services` with the bearer header. `200` means that every backend answered with what the configuration expects, so no configured URL redirects those requests. `/health` proves nothing about the backends.
   - On `503`, look for `backend is <state>: <reason>` in the log. With `its configured URL answers with a redirect`, add or remove the slash at the end of that backend's `url` and start it again. The line does not show the destination.
   - A wrong path gives `the check failed with <type>`, usually with `status=404`. A wrong key gives `it refused the gateway's key or scopes` with `status=401`.
   - Two lines in the log are not about the URL or the backend: a reason with `the error is in the gateway`, and `ERROR mcp_gateway unexpected gateway error`. The second one can come alone and without the name of a backend, when no list can be put together while the gateway runs. Both show the place in the code. With a `503`, either of them means that the new image must not be published, or must be replaced by the previous one if it already is (section 13, "To go back"), even when `/health` answers `200`. An error while the lists are put together does not refuse the start: it looks like a backend that is down.
   - The `200` of `/health/services`, with every backend up, is mandatory on the private listener before every new image is published, and again on `mcp-gateway` after it.
   - An unsigned `curl` is not enough: a backend that checks the assertion first answers 401 on both forms and hides the redirect.
6. Stop it after the test: `docker compose --profile private stop mcp-gateway-private`.
7. Check the logs with fictional calls: one JSON audit line per request, with no argument, result, resource URI, token or assertion (ADR 003).
8. The OAuth login cannot run end to end yet, because GitHub must reach the public callback. `mcp-gateway` can still start in OAuth mode without labels: its `/health` answers, and `POST /mcp` without a token answers 401.

## 8. Step 6: opening the route (Infra, after the owner approves)

1. Gate: a security review by a reviewer other than the author, with no open high finding, and the owner's approval.
2. DNS for the gateway subdomain to the existing reverse proxy, TLS on port 443.
3. Add the proxy labels to `mcp-gateway` only. The route must not redirect to another host: the `resource` is exactly `https://<gateway host>/mcp`.
4. Run `python scripts/check_deploy.py --stage public docker-compose.yml`, then the same with `--inspect` on `docker inspect` output: only `mcp-gateway` has proxy labels, it runs in OAuth mode with `/data/auth` mounted, and any service running `--private-no-auth` stays off the proxy with a loopback-only port and its token.
5. If a firewall restricts sources in front of the proxy, allow Anthropic's published IP ranges: Claude connects from Anthropic's cloud, also from the phone app.
6. Healthchecks: the image checks `GET /health` every 30 seconds. Add an external check of `https://<gateway host>/health`, which answers only `{"status": "ok"}`, and a second one of `https://<gateway host>/health/services`, which answers 503 while a backend is down (section 13). Never use the second one for the container. Docker does not restart an unhealthy container by itself, but the reverse proxy can take its route away, and one backend that is down would then put all of them out of reach. For `treino-mcp-http`, a `POST /mcp` without the assertion answering 401 shows it is up.
7. Smoke test from outside: `POST https://<gateway host>/mcp` without a token answers 401 with `WWW-Authenticate` pointing to `/.well-known/oauth-protected-resource/mcp`.

## 9. Step 7: the Claude client (owner)

Inside the `mcp-gateway` container, with `GATEWAY_TOKEN_PEPPER` in the environment:

```sh
mcp-gateway auth create-client --config /etc/mcp-gateway/gateway.toml \
  --auth-db /data/auth/auth.db --client claude
```

- It prints `client_id` and `client_secret` once. The secret is stored only as a digest; store it in a password manager now.
- `--client` names the `[clients.<name>]` profile whose scopes and tool allowlist apply. `--max-scopes` can narrow the scopes further.
- The redirect URI is fixed to `https://claude.ai/api/mcp/auth_callback`. A client may also accept loopback redirect URIs for local agents (section 12).
- Claude may authenticate at `/token` with `client_secret_post` or `client_secret_basic`; its documentation does not say which, so the gateway accepts both. `offline_access` is not advertised, on purpose: the gateway always issues a refresh token, and if the scope were in `scopes_supported`, Claude would request it and `/authorize` would refuse it with `invalid_scope`, because it is in no client's maximum.
- A request for scopes the gateway knows, but wider than the client's maximum, is narrowed to that maximum, so the consent page and the issued token carry only the granted scopes.
- A deployment whose clients do not hold every scope of the vocabulary may list only the granted scopes in the backend vocabulary as a workaround on versions before this change. From this version on the full vocabulary, including write, can be announced again, because a wider request is narrowed.
- In claude.ai on the web, add a custom connector with the URL `https://<gateway host>/mcp` and, in the advanced settings, the client id and secret. Then use it from the phone app.
- Change the maximum later with `mcp-gateway auth set-scopes --config ... --auth-db ... --client-id <id> --max-scopes training:read`. It applies to tokens already issued.

## 10. Operations

- **Rate limit:** 60 requests per minute. On `/token` and `/revoke` the bucket is the client's own only when the request carries its right secret; all other requests share one bucket, so a flood cannot block Claude's refresh. On `/authorize`, the GitHub callback and the consent page the bucket is the client address, read from `X-Forwarded-For` only when the peer is in `--forwarded-allow-ips`. `--forwarded-allow-ips` should be as narrow as the platform allows (ideally only the proxy's address), because any container on a trusted network can choose its own rate-limit bucket on `/authorize`. `/token` and `/revoke` take only urlencoded bodies up to 16 KiB.
- **Logs:** audit lines on stdout (ADR 003); auth events on stderr as `<UTC time> <event> <result>`, for example `auth.login.denied denied`. Startup writes `gateway.start ok` to stderr and no config values. uvicorn's lines below warning stay hidden and it writes no request log. Other log lines on stderr start with `<UTC time> <LEVEL> <logger>`, then the code location or a fixed text of the gateway, then `backend=<name> request=<id> status=<HTTP status> error=<type>` where they apply. They never have a library's message (ADR 003). A failed backend call is `WARNING mcp_gateway backend call failed`, without code locations; `status=401` points to a wrong key, and no `status` means that the last JSON-RPC request with an `id` got no answer. A stream that breaks after a 200 still shows `status=200`, even if resuming it fails. An error raised in the gateway's own code is an `ERROR` line followed by indented code locations; one that the gateway causes but the SDK raises still looks like a failed backend call. The request id is the one in the audit line and in the client's error. A backend that changes state writes `WARNING mcp_gateway backend is <state>: <reason>`; the states are `active`, `down`, `not answering yet` and `isolated`. The first failed check of an active backend writes `backend call failed`, or `backend check failed: <reason>` when the backend answered with lists that do not fit the configuration. While it keeps failing, its checks write nothing more until the state or the reason changes. A refused start prints `mcp-gateway: <reason>`, and the modes without OAuth print a warning at start.
- **Rotating the GitHub client secret** affects the gateway and the knowledge-base backend at once (shared OAuth App): change both environments in the same window.
- **Security fixes in the copied OAuth code** (`src/mcp_gateway/auth/`) must also go to the knowledge-base backend, until it moves behind the gateway and drops its own OAuth.
- `POST /authorize` also takes at most 16 KiB of body ([ADR 008](adr/008-per-client-loopback-redirect-uris.md)).

## 11. Adding the brain backend

The gateway already accepts more than one `[backends.<name>]` table. The knowledge-base backend is `brain`, next to `training`. The example block is in [gateway.example.toml](../gateway.example.toml). Decisions: [ADR 007](adr/007-per-tool-scope-lists.md) (which scopes allow which tool), [ADR 005](adr/005-identity-assertion-to-backends.md) (one key and one audience per backend), [ADR 002](adr/002-scopes-per-backend-and-client.md) (a write scope still needs its read scope).

1. **Network.** The brain container joins `mcp-internal` only, same as `treino-mcp-http`. No published port, no proxy labels, no proxy network. The gateway calls `POST /mcp` on that network (stateless, JSON responses). The URL in the example, `http://brain.internal.example.invalid:8000/mcp`, is fictional; on the server it is the internal service name and port.
2. **Assertion key.** Set `GATEWAY_KEY_BRAIN` on both gateway services (`mcp-gateway` and `mcp-gateway-private`). The value is base64url of at least 32 random bytes, generated the same way as `GATEWAY_KEY_TRAINING`, and it is a different key. The brain process gets the same bytes in the environment variable it uses for the gateway HMAC. The name on the gateway side is `key_env` in the backend table. The value is never written in the compose file. A training key cannot sign a brain assertion: the audience is the table name `brain`.
3. **Scopes in the file.** `[backends.brain]` lists `brain:training:read`, `brain:health:read`, `brain:training:write` and `brain:health:write`. The example exposes the read tools, with the original names `search`, `read_entry` and `open_items`. With prefix `brain`, the public names are `brain_search`, `brain_read_entry` and `brain_open_items` (the prefix is not added a second time when a name already starts with `brain_`). `[backends.brain.tool_scopes]`, when used, is keyed by those original names. The client allowlist uses the public names.
4. **`scopes_supported` grows.** The authorization server advertises every scope declared by every backend. After the brain table is loaded, Claude requests the new scopes along with the training ones, because it asks for the whole list.
5. **The pre-registered client.** Put the brain read scopes on `[clients.claude]` and the public names of the read tools on its allowlist, then restart so the process reads the file. Then raise the stored maximum, or narrowing leaves the brain out:

```sh
mcp-gateway auth set-scopes --config /etc/mcp-gateway/gateway.toml \
  --auth-db /data/auth/auth.db --client-id <id> \
  --max-scopes training:read,brain:training:read,brain:health:read
```

`set-scopes` refuses a scope the profile does not list, so the profile is edited first. Until this command runs, a request for every announced scope is narrowed to the old maximum (`training:read` on a client created before the brain existed) and the token carries nothing the brain will accept. The new maximum also applies to tokens already issued. The backend also has write tools ([its ADR 021](https://github.com/adayanecoutinho/personal-brain/blob/main/docs/adr/021-gateway-backend-mode.md)). To expose them, add their names to `tools`, their lists to `[backends.brain.tool_scopes]`, and the write scopes and public names to the client, together. A write scope still needs the matching read scope.

## 12. Loopback redirect URIs for local agents (owner)

Local agents (coding assistants in a terminal or an editor) receive the code on a loopback listener such as `http://127.0.0.1:<port>/callback`, often on a random port. A client can accept those redirect URIs ([ADR 008](adr/008-per-client-loopback-redirect-uris.md), RFC 8252 §7.3). It is off by default and enabled per client, never globally.

Enable it on an existing client, inside the `mcp-gateway` container. The secret is not rotated and the command prints only `ok`:

```sh
mcp-gateway auth set-redirects --auth-db /data/auth/auth.db \
  --client-id <id> --allow-loopback --loopback-path /callback
```

- `create-client` takes the same `--allow-loopback --loopback-path <path>` options.
- `--no-loopback` turns it off again: only Claude's callback is accepted.
- Accepted, beyond the registered URI: `http://127.0.0.1[:port]<path>`, `http://localhost[:port]<path>` and `http://[::1][:port]<path>`, with any port from 1 to 65535 (port 80 only written as no port), and `<path>` exactly the loopback path. Everything else is refused with 400: https, another host, another spelling of the address (`127.1`, `LOCALHOST`, `localhost.`), userinfo, another path, a query or a fragment.
- The token request must send the same `redirect_uri` as the authorize request.
- Enable it only on clients whose scopes are limited, such as a client that holds only the read and write scopes of one area. Any process on the user's machine can listen on a loopback port; PKCE and the client secret still guard the exchange.
- The agent is configured with the gateway URL `https://<gateway host>/mcp`, the client id and the secret, and a callback on the path given here.

## 13. Adding the financas backend

The financas backend lets the owner review in the chat the captures the finance bridge did not confirm on its own ([ADR 009](adr/009-financas-review-backend.md)). It runs from the gateway image with the entrypoint `financas-backend`. The example block is `[backends.financas]` in [gateway.example.toml](../gateway.example.toml), and the service is `financas-mcp-http` in [docker-compose.example.yml](../docker-compose.example.yml).

1. **Network.** `financas-mcp-http` joins `mcp-internal`, so the gateway reaches it, and `financas-review`, an internal network shared only with the bridge's review API. No published port, no proxy labels, no proxy network. The gateway services do not join `financas-review`. In the gateway file the URL is `http://financas-mcp-http:8000/mcp`.
2. **Assertion key.** Set `GATEWAY_KEY_FINANCAS` on both gateway services, and the same value as `FINANCAS_GATEWAY_KEY` on `financas-mcp-http`. Generate it the same way as `GATEWAY_KEY_TRAINING`; it is a different key. The audience is the table name, `financas`.
3. **Review API token.** Put the token the bridge issued for its review API in a file on the server, readable by uid 10001 with mode 400. Point `FINANCAS_REVIEW_TOKEN_HOST_FILE` at it; compose mounts it as the `financas_review_token` secret. `FINANCAS_REVIEW_URL` is the bridge's internal address on `financas-review`. The backend refuses to start without a readable token file and never prints the token.
4. **Scopes and tools.** `[backends.financas]` declares `financas:read` and `financas:write`. `pending_review` uses the default `financas:read`; `confirm_capture` and `discard_capture` need `financas:write`. The public names are `financas_pending_review`, `financas_confirm_capture` and `financas_discard_capture`. The backend checks the write scope again from the assertion.
5. **The pre-registered client.** Add both financas scopes and the three public names to `[clients.claude]`, restart, then raise the stored maximum, or narrowing leaves financas out:

```sh
mcp-gateway auth set-scopes --config /etc/mcp-gateway/gateway.toml \
  --auth-db /data/auth/auth.db --client-id <id> \
  --max-scopes training:read,financas:read,financas:write
```

Add the brain scopes to that list when the brain is configured too. A client without `financas:write` sees only `financas_pending_review`; the write tools get the same answer as a tool that does not exist.

**Check.** Through the private listener (section 7), call `financas_pending_review`. The answer lists the pending captures, or says that none are waiting. A `POST /mcp` to `financas-mcp-http` without the assertion answers 401; the compose example uses that as the service's healthcheck, because the image's own healthcheck is the gateway's `/health` on port 8080. The write tools act only after the owner's explicit yes in the conversation, for that capture and those fields. If a write tool answers that it does not know whether the action was recorded, wait three minutes and check the pending list and the finance app before repeating it.

## 13. A backend that is down

The gateway starts and runs while a backend is down ([ADR 011](adr/011-running-with-a-backend-down.md)). Each backend needs two things in `gateway.toml`, as in [gateway.example.toml](../gateway.example.toml):

- `resource_schemes`: the URI schemes of its resources, without `://`, or `[]`.
- `[backends.<name>.unavailable]`: `tool`, the original name of a read tool without required arguments, and `notice`, the text that clients see.

Rules for them:

- **Order.** Put the backend with the most important notice first. Notices follow the order of the backends in the file, and some clients cut long instructions.
- **Text.** The notice goes with every failed call, also when a single read failed, so it says "unavailable or did not answer". It names the tool by its public name, says that nothing may be assumed from the absence, asks the model to call the tool the next time the subject comes up, and never invites it to repeat a write.
- **Profiles.** Every client that can use anything of the backend needs the notice tool on its list, and a scope for it.
- **Size.** All notices together must fit in `instructions_limit`, or the gateway refuses to start.

To move to the first version with these checks:

1. Add the lines above to `gateway.toml` **before** the new image. The version before it ignores them. The new one refuses to start without them, with exit code 2 and the name of the missing line.
2. Start the private listener from the new image (section 7). Its `/health/services` must answer `200`, with every backend up, before you continue. If a backend was already down, wait for it. A `503` with `the error is in the gateway` or `ERROR mcp_gateway unexpected gateway error` in the log stops the change: keep the previous image, even if `/health` answers `200`.
3. Check in the backends' logs, or with a timer around the start, how long a complete read of the lists takes. It must stay well below the 10-second limit; above 5 seconds, stop and review the limit first.
4. Replace `mcp-gateway`, and check `/health/services` again. It must answer `200` here too. On a `503` with either of those two lines in the log, go back to the previous image as described below, even if `/health` answers `200`.
5. Point an external check at `/health/services`. While it answers `503` because of one backend, the outage of another one raises no new alert, so do not leave it that way.

To go back, first turn off the external check of `/health/services`: the previous version answers 404 there. Then start the previous image. The new lines can stay.
