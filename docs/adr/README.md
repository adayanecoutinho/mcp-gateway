# Architecture Decision Records

Each ADR records one decision: the context, what was decided, the alternatives considered and the consequences. ADRs are immutable once accepted; a change of direction is a new ADR that supersedes the old one.

| # | Decision | Status |
|---|---|---|
| [001](001-python-and-official-mcp-sdk.md) | Python and the official MCP SDK, as a terminating gateway | Accepted |
| [002](002-scopes-per-backend-and-client.md) | Scopes per backend, granted per client, checked twice | Accepted |
| [003](003-audit-log-without-content.md) | Audit log: who, which tool, when, outcome; never content | Accepted |
| [004](004-backend-namespacing.md) | Backend namespacing: public names, routed resources, merged instructions | Accepted, changed by 011 |
| [005](005-identity-assertion-to-backends.md) | Identity to the backend: a short HMAC assertion, never the client token | Accepted, amended |
| [006](006-own-authorization-server-and-shared-github-login.md) | Own authorization server, reusing an existing GitHub OAuth App for login | Accepted, amended |
| [007](007-per-tool-scope-lists.md) | Per-tool any-of scope lists, so one backend can require different scopes | Accepted |
| [008](008-per-client-loopback-redirect-uris.md) | Per-client loopback redirect URIs for local agents (RFC 8252 §7.3) | Accepted |
| [009](009-financas-review-backend.md) | Financas backend: an MCP adapter in front of the bridge's review API | Accepted |
| [010](010-documentation-site.md) | A documentation site with Starlight on GitHub Pages | Accepted |
| [011](011-running-with-a-backend-down.md) | The gateway runs with a backend down, and says so | Accepted |
