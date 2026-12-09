# 003. Audit log: who, which tool, when, outcome; never content

- **Status:** Proposed
- **Date:** 2026-12-09

## Context

A query term can itself be personal information: the name of a medication, a symptom, an exercise linked to an injury. Logs, reverse-proxy access lines and monitoring systems are often kept longer and protected less than the data itself. The gateway sees every call to every backend, so its logs are the most sensitive ones in the system.

## Decision

- **One JSON line per MCP request** to stdout, at WARNING level, so the container keeps it and the server's own request lines never reach the log. Fields:
  - `ts`: UTC, second precision;
  - `event`: `mcp.call`, `mcp.list` or `auth.*`;
  - `client_id`: the gateway's own client id, not the GitHub user;
  - `backend`;
  - `method`: `tools/call`, `resources/read`, `prompts/get` or `*/list`;
  - `tool`: the public tool name, only for `tools/call`;
  - `outcome`: `ok`, `denied`, `backend_error` or `timeout`;
  - `duration_ms`;
  - `request_id`: random, also sent to the backend so its fixed-code errors can be correlated.
- **Never logged:** arguments, results, resource URIs (a note path can be sensitive), prompt arguments, tokens, assertions, authorization codes, `state` values, and IP addresses beyond what the proxy already keeps.
- **Backends do not declare `x-mcp-header`.** In 2026-07-28 that extension mirrors tool arguments into HTTP headers, which proxies log.
- **Automated test.** Fictional calls carrying marker words go through the gateway and a backend. The test asserts that no marker appears in either container's logs or in the proxy access log. It is part of the gate before any public route.

## Alternatives considered

- **Audit rows in a database table.** Queryable, but one more piece of state to secure and back up, for a single user.
- **Log arguments with redaction.** Fragile: a redaction rule always misses a new field.

## Consequences

- "Who called what, and when" is answerable from container logs.
- "What was asked" is not answerable, on purpose. Debugging uses fictional data locally.
