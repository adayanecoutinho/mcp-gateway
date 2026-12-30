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

The main groups:

| Area | Tests | What they check |
|---|---|---|
| [Loopback redirects](../tests/test_loopback.py) | 112 | accepted and refused redirect addresses, and the login on each loopback host |
| [Finance review backend](../tests/test_financas.py) | 83 | the review API contract, fixed error messages, read and write scopes |
| [Units](../tests/test_units.py) | 71 | public names, scope rules, the signed assertion, start-up refusals |
| [OAuth](../tests/test_oauth.py) | 62 | login, consent, token rotation, revocation, rate limit |
| [Deploy layout](../tests/test_deploy.py) | 45 | only the gateway is routed, and no secret is in the example files |
| [End to end](../tests/test_e2e.py) | 15 | a real client, gateway and backend, as separate processes |
| [Backend failures](../tests/test_tool_errors.py) | 15 | timeouts and errors reach the client without internal detail |

- **The assertion check has two copies,** one in the example backend and one in the finance backend. The same unit tests run on both, and [more tests](../tests/test_financas_identity.py) send requests through the finance backend's own check: a repeated, expired or future assertion, another tool, another key, and the current and previous keys.
- **Two protocol generations.** The main client tests run twice, once with the 2026-07-28 revision and once with the older handshake.
- **GitHub is faked** in the OAuth tests. Everything else in the login is the real code.
- **The backends are fictional.** The real training and knowledge-base servers are tested in their own repositories.

## Quality scenarios

| Attribute | Stimulus | Response | Measure |
|---|---|---|---|
| Isolation | A client calls a tool it may not use | The answer is the same as for a tool that does not exist | same code and message for 3 names, in both protocol generations, in CI |
| Privacy | Marker words are sent through tool and prompt calls | None reaches the output of the gateway or the backend | 0 markers found, in CI |
| Failures without content | A backend answers a call, a read, a list or the start with a broken body that holds marker words, or with a redirect | The gateway logs the backend, the error type and the request id, not the body or the address | 0 markers found, in CI |
| No repeated write | A backend does the work and answers with a redirect | The gateway does not follow it, and says the action may have been done | one request sent, in both protocol generations, in CI |
| Defence in depth | A request reaches the backend without the assertion | Refused with 401, before any tool runs | `identity.missing`, in CI |
| Token theft | A used refresh token comes back after the 60-second grace period | Every token from that login is revoked | in CI |
| Fault handling | A backend times out or cannot be reached | The assistant gets a tool error with a request id and no internal detail; unless the tool is read-only, it says the action may have been done and to check before repeating | in CI |
| Safe start | The configuration has a name collision, a missing key or no mode | The gateway stops before it opens a port | exit code 2, in CI |

## Operations

| Fact | Value | Source |
|---|---|---|
| Backends in production | 3 | checked on the server, December 2026 |
| Copy of the login database | daily, with an off-site copy | checked on the server, December 2026 |
| Restore of that copy | rehearsed | December 2026 |
| External check of the gateway's public health | every 5 minutes, with an alert by email | tested with an outage and a recovery, confirmed on 23 December 2026 |
| Alert when the gateway's daily backup stops running | by email | tested, confirmed on 23 December 2026 |

The external check does not detect a backend that is down behind the gateway, or a fault in the login.

These facts come from checks and tests of the running service. They cannot be verified from this repository.

## Security and privacy

- **Login.** OAuth 2.1 with PKCE. One numeric GitHub account id may log in, and clients are created on the server. There is no open registration.
- **Tokens.** Bound to the gateway's own address and stored only as digests. Access tokens last one hour, and refresh tokens last 30 days and are replaced at each use.
- **Backends.** Each request carries a signed assertion that is valid for at most 60 seconds, with one key per backend ([ADR 005](adr/005-identity-assertion-to-backends.md)).
- **Logs.** No argument, result, resource address, backend address or token, also when a library logs an error or the gateway fails ([ADR 003](adr/003-audit-log-without-content.md)). Login events carry only a name and an outcome.
- **Login endpoints.** 60 requests per minute. A flood that knows the client id but not its secret cannot use up the owner's limit.
- **Repository.** Examples and tests use fictional data and hosts.

The components and guarantees are in [Architecture](../ARCHITECTURE.md#guarantees).

## Known limits

- **Only tools and prompts have a list per client.** A client that holds a backend's default scope can read all of that backend's resources and instructions. Instructions and tool descriptions may name tools the client cannot call.
- **A client that kept old instructions may miss the notice.** While a backend is down, its notice is in the instructions, in the tool list and in every failed call, except one that the backend itself refused as invalid (JSON-RPC `INVALID_PARAMS`), which proves that it is up. A client that reads none of them again does not see it ([ADR 011](adr/011-running-with-a-backend-down.md)). A new tool still needs a line in the configuration and a restart.
- **A backend URL that redirects isolates that backend.** The gateway follows no redirect, so the configured URL must be the one that answers, with or without the slash at the end ([how to check](deploy.md#7-step-5-private-test-through-the-ssh-tunnel-infra)).
- **An error's text is not in the logs.** They have its type and, except for a failed backend call, the code it went through. The text can hold content, so the detail must be reproduced with fictional data.
- **`/health` covers only the gateway.** It answers `ok` even when a backend is down. `/health/services` covers the backends with one answer for all of them, so a second outage during the first raises no new alert.
- **The rate limit covers the login endpoints, not tool calls.** It lives in memory and resets on restart.
- **A tool's own error is audited as `ok`.** The gateway records `backend_error` or `timeout` only when the backend fails to answer properly. When a tool answers "not found", the client sees the error, but the log does not. The same happens when the finance review tools answer that they do not know whether a confirm or a discard was recorded, so the audit log is not an alarm for that case ([ADR 009](adr/009-financas-review-backend.md)).
- **The "check before repeating" warning can be a false alarm.** The gateway cannot tell a backend it never reached from one that failed after doing the work, so it warns in both cases. A tool without the read-only annotation counts as a write, even if it only reads.
- **The "yes" before a write is a rule for the model.** The tool descriptions ask for the owner's explicit approval. The scopes limit which client can call a write tool, but the gateway does not check that the owner said yes ([ADR 009](adr/009-financas-review-backend.md)).
- **The OAuth code is a copy.** A security fix must be applied here and in the knowledge base ([ADR 006](adr/006-own-authorization-server-and-shared-github-login.md)).
- **The gateway is not the only way to the personal records.** personal-brain also runs [a separate public service](https://github.com/adayanecoutinho/personal-brain/blob/main/ARCHITECTURE.md), with its own login, over the same records.
- **One user and one server, by design.**

## Not measured

- Latency added by the gateway, and behaviour under load.
- Availability as a percentage.
- Memory use and infrastructure cost.
- Test coverage percentage.
- Python style or types: CI has no Python linter or type checker.
- Resistance to attack: no independent penetration test, and no prompt injection test against real clients.
- The proxy's access log: the marker-word test covers the gateway and the backend, not the proxy in front of them.
