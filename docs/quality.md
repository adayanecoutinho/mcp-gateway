# Quality

What is tested, what protects the data, and what is not measured. "In CI" means on every pull request and every push to `main`.

## Tests

| Check | Result | Source |
|---|---|---|
| Automated tests | 403 passed | [CI run](https://github.com/adayanecoutinho/mcp-gateway/actions/runs/50897447151) on commit `be9c128`, 21 December 2026 |
| Secret scan, full history | 21 commits scanned, no leaks found | same run |
| Markdown lint | 13 files, 0 issues | same run |
| Container image | builds, and runs as an unprivileged user | same run |

The tests run on Python 3.12 with the locked dependencies. On Windows, one of them is skipped because it checks POSIX file permissions.

| Area | Tests | What they check |
|---|---|---|
| [Loopback redirects](../tests/test_loopback.py) | 112 | accepted and refused redirect addresses, and the login on each loopback host |
| [Finance review backend](../tests/test_financas.py) | 83 | the review API contract, fixed error messages, read and write scopes |
| [Units](../tests/test_units.py) | 71 | public names, scope rules, the signed assertion, start-up refusals |
| [OAuth](../tests/test_oauth.py) | 62 | login, consent, token rotation, revocation, rate limit |
| [Deploy layout](../tests/test_deploy.py) | 45 | only the gateway is routed, and no secret is in the example files |
| [End to end](../tests/test_e2e.py) | 15 | a real client, gateway and backend, as separate processes |
| [Backend failures](../tests/test_tool_errors.py) | 15 | timeouts and errors reach the client without internal detail |

- **Two protocol generations.** The main client tests run twice, once with the 2026-07-28 revision and once with the older handshake.
- **GitHub is faked** in the OAuth tests. Everything else in the login is the real code.
- **The backends are fictional.** The real training and knowledge-base servers are tested in their own repositories.

## Quality scenarios

| Attribute | Stimulus | Response | Measure |
|---|---|---|---|
| Isolation | A client calls a tool it may not use | The answer is the same as for a tool that does not exist | same code and message for 3 names, in both protocol generations, in CI |
| Privacy | Marker words are sent through tool and prompt calls | None reaches the output of the gateway or the backend | 0 of 2 words found, in CI |
| Defence in depth | A request reaches the backend without the assertion | Refused with 401, before any tool runs | `identity.missing`, in CI |
| Token theft | A used refresh token comes back after the 60-second grace period | Every token from that login is revoked | in CI |
| Fault handling | A backend times out or cannot be reached | The assistant gets a tool error with a request id and no internal detail | in CI |
| Safe start | The configuration has a name collision, a missing key or no mode | The gateway stops before it opens a port | exit code 2, in CI |

## Security and privacy

- **Login.** OAuth 2.1 with PKCE. One numeric GitHub account id may log in, and clients are created on the server. There is no open registration.
- **Tokens.** Bound to the gateway's own address and stored only as digests. Access tokens last one hour, and refresh tokens last 30 days and are replaced at each use.
- **Backends.** Each request carries a signed assertion that is valid for at most 60 seconds, with one key per backend ([ADR 005](adr/005-identity-assertion-to-backends.md)).
- **Logs.** No argument, result, resource address or token ([ADR 003](adr/003-audit-log-without-content.md)). Login events carry only a name and an outcome.
- **Login endpoints.** 60 requests per minute. A flood that knows the client id but not its secret cannot use up the owner's limit.
- **Repository.** Examples and tests use fictional data and hosts.

The components and guarantees are in [Architecture](../ARCHITECTURE.md#guarantees).

## Known limits

- **One entry point.** If the gateway is down, everything behind it is unreachable through this path.
- **Only tools and prompts have a list per client.** A client that holds a backend's default scope can read all of that backend's resources and instructions. Instructions and tool descriptions may name tools the client cannot call.
- **All backends must be up at start.** The gateway reads their tools once and refuses to start if one does not answer. A new tool needs a restart.
- **`/health` checks only the gateway.** It answers `ok` even when a backend is down.
- **The rate limit covers the login endpoints, not tool calls.** It lives in memory and resets on restart.
- **A tool's own error is audited as `ok`.** The gateway records `backend_error` or `timeout` only when the backend fails to answer properly. When a tool answers "not found", the client sees the error, but the log does not.
- **Confirming a finance entry relies on the model.** It is told to act only after the owner's explicit yes. The scope limits which client can call the tool, but nothing in the server proves that the owner said yes ([ADR 009](adr/009-financas-review-backend.md)).
- **The OAuth code is a copy.** A security fix must be applied here and in the knowledge base ([ADR 006](adr/006-own-authorization-server-and-shared-github-login.md)).
- **The gateway is not the only way into the knowledge base.** That project [keeps its own public service](https://github.com/adayanecoutinho/personal-brain/blob/main/ARCHITECTURE.md), with its own login.
- **One user, by design.**

## Not measured

- Latency added by the gateway, and behaviour under load.
- Uptime.
- Memory use and infrastructure cost.
- Test coverage percentage.
- Python style or types: CI has no Python linter or type checker.
- Resistance to prompt injection against real clients.
- The proxy's access log: the marker-word test covers the gateway and the backend, not the proxy in front of them.
