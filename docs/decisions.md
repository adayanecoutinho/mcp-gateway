# Key decisions

Five decisions shaped the gateway. Each one links to its architecture decision record (ADR), which has the full reasoning. The [ADR index](adr/README.md) lists all of them.

## 1. The gateway speaks MCP on both sides

[ADR 001](adr/001-python-and-official-mcp-sdk.md), [ADR 004](adr/004-backend-namespacing.md)

- **Context.** Several MCP servers had to look like one. That means renaming tools so they cannot collide, and showing each client only what it may use. A proxy that only forwards bytes never reads the messages, so it can do neither.
- **Decision.** The gateway is an MCP server for the client and an MCP client for each backend, built on the official Python SDK. It never forwards raw HTTP from one side to the other. Public tool names carry a backend prefix, and the gateway rewrites them in descriptions and instructions, because a backend's text says "call `cycle_state`" while the client only knows `training_cycle_state`.
- **Alternatives.** A path-routing proxy: simple, but it cannot rename, filter or check scopes. An off-the-shelf or managed gateway: faster to start, but it puts a third party in front of personal data. The TypeScript SDK: mature, but the first two backends are in Python.
- **Trade-off.** Every MCP feature has to be implemented on purpose. Subscriptions, sampling and elicitation are not offered.
- **Consequence.** The gateway follows the SDK in both roles, and a protocol change can touch both. When calls ignored the protocol version agreed with an older backend, the fix was in the gateway's client side.

## 2. Calling a tool you may not use is like calling one that does not exist

[ADR 002](adr/002-scopes-per-backend-and-client.md), [ADR 007](adr/007-per-tool-scope-lists.md)

- **Context.** One connection now leads to several private systems. A single entry point must not become a single place where access control can fail.
- **Decision.** Three limits apply at once: what the token was granted, the client's maximum and the client's profile. On top of them, each client has an explicit list of tools. The gateway filters the list before it answers, and a call to a hidden tool gets the same "unknown tool" answer as a wrong name. A write scope is refused without its read scope.
- **Alternatives.** One scope per backend: simpler, but it loses the split between read and write. One scope per tool: precise, but the consent page becomes a long list. Letting a write scope count as read: convenient, but the rule would be hidden in the code.
- **Trade-off.** A new tool needs a line in the configuration for the backend and one for each client. The gateway reads the configuration at start, so it also needs a restart.
- **Consequence.** The first version had one scope for a whole backend. The knowledge base has separate health and training scopes, so ADR 007 added a list of accepted scopes per tool, without changing the training configuration.

## 3. The client's token stops at the gateway

[ADR 005](adr/005-identity-assertion-to-backends.md)

- **Context.** A backend should not trust a caller just because it is on the internal network. The MCP specification forbids passing the client's token on to another service.
- **Decision.** The gateway signs a short assertion for every request to a backend, with HMAC-SHA256 and one key per backend. It names the backend, the client, its scopes for that backend, the method and the tool. It is valid for 60 seconds at most, and a backend accepts it once.
- **Alternatives.** Trust the internal network: any process on it could then read the data. Asymmetric signatures: a backend could not forge an assertion, but the training backend would need a cryptography library. Mutual TLS: strong, but heavy to manage for a few containers on one server.
- **Trade-off.** Every backend has to implement the check, and each key exists in two places. With a shared key, a compromised backend could forge assertions for itself, though not for the others.
- **Consequence.** Each backend checks identity and scope again. A leaked training key does not open the knowledge base.

## 4. Its own login service, with the GitHub app that already existed

[ADR 006](adr/006-own-authorization-server-and-shared-github-login.md), [ADR 008](adr/008-per-client-loopback-redirect-uris.md)

- **Context.** The Claude app needs OAuth, with tokens bound to the server it calls. The knowledge base already had an authorization server that did this, and its connection had to keep working.
- **Decision.** The gateway runs its own authorization server, adapted from that one, with its own database and keys. GitHub only confirms one numeric account id. Both services share one GitHub OAuth App, and the gateway always sends its own callback address, because GitHub would otherwise use the other service's.
- **Alternatives.** A new OAuth App: fully independent, but one more to manage. A shared package for the OAuth code: no duplication, but the knowledge base would have to change and be tested again before the gateway could exist.
- **Trade-off.** Rotating the GitHub secret affects both services at once, and a security fix in the copied code must be applied in two repositories.
- **Consequence.** A token from one service is refused by the other, and the gateway was built without touching a service in use. Owning the server also made room for local agents, which listen on a random port of the user's machine: that redirect is off by default and enabled per client.

## 5. The audit log never holds content

[ADR 003](adr/003-audit-log-without-content.md)

- **Context.** A search term can be personal information by itself, such as the name of a medication. The gateway sees every call to every backend, so its logs would be the most sensitive in the system.
- **Decision.** Each list or call writes one JSON line: when, which client, which backend and tool, the outcome and the duration. Arguments, results, resource addresses and tokens are never passed to the audit code.
- **Alternatives.** Log the arguments and redact them: a redaction rule misses the next new field. A database table: easier to query, but one more store to protect and back up for one user.
- **Trade-off.** "What was asked?" cannot be answered, even when it would help to debug. Debugging uses fictional data on a local machine.
- **Consequence.** Tests send marker words through real calls and fail if one appears in the output of the gateway or the backend.

## Other decisions worth knowing

| Decision | Why | ADR |
|---|---|---|
| The finance review is a small MCP server, not code inside the gateway | A plain HTTP API joins the pattern, the gateway never holds its credential, and "every backend checks the assertion" has no exception | [009](adr/009-financas-review-backend.md) |
