# 001. Python and the official MCP SDK, as a terminating gateway

- **Status:** Proposed
- **Date:** 2026-12-09

## Context

The gateway sits between an MCP client (the Claude app) and several MCP servers. It must:

- rename tools so that names from different backends cannot collide;
- filter `tools/list`, `resources/list` and `prompts/list` per client;
- merge resources, prompts and server instructions from several backends;
- enforce scopes before a call reaches a backend.

A byte-level reverse proxy cannot do any of that, because it never parses the JSON-RPC messages. The two planned backends already use Python 3.12+ and the official MCP Python SDK (`mcp>=2.3,<3`), which speaks protocol revisions up to 2026-07-28.

## Decision

- Python 3.12+, the official MCP Python SDK `>=2.3,<3`, managed with uv.
- The gateway **terminates** MCP. It is an MCP server for the client and an MCP client (Streamable HTTP) for each backend. It never forwards raw HTTP between the two sides.
- HTTP handling uses the SDK transports only. There is no hand-written MCP framing.
- Clients may negotiate 2025-11-25 (optional sessions and a GET stream) or 2026-07-28 (no sessions). The gateway accepts both through the SDK, and talks to backends statelessly, one request at a time.
- Runtime dependency: `mcp` only (its HTTP client comes with the SDK). A new runtime dependency needs an ADR.

## Alternatives considered

- **TypeScript SDK.** Mature, but it splits the stack from both backends.
- **An off-the-shelf MCP gateway or a managed proxy.** Faster to start, but it hides the part this project exists to show, and it puts a third party in front of personal data.
- **Byte proxy with path routing.** Simple, but it cannot prefix, filter or scope.

## Consequences

- One language across the gateway and its backends.
- The gateway must follow SDK changes in both roles, server and client. The version pin keeps a major release from breaking it silently.
- Every MCP feature the gateway exposes has to be implemented on purpose. Anything not implemented is simply not offered to the client (see [ARCHITECTURE.md](../../ARCHITECTURE.md), "Not passed through").
