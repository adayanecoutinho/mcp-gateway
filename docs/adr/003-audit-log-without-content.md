# 003. Audit log: who, which tool, when, outcome; never content

- **Status:** Accepted
- **Date:** 2026-12-09
- **Amended:** 2026-12-29, the process logs on stderr (see the last section)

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

## Amendment: the process logs on stderr (2026-12-29)

The audit line never held content, but the rest of the output could. When a backend sent a body that was not valid MCP, the SDK logged the parse error with a piece of that body. A refused redirect was logged with the backend's address, and an unexpected error printed its text.

- **One handler for the whole process.** The SDK, the HTTP client, the ASGI server, Python's warnings and uncaught errors all go through it, on stderr.
- **It prints only what it can vouch for:** time, level, logger, code location, exception types (with the errno name of a system error), the backend name and the request id of the call in progress, and the HTTP status of a failed call. For an error it adds the module, function and line of each step, for the last 30 steps and the first 10 linked errors, and says when it cut something. It never prints a library's message, its arguments, an exception's text or a source line.
- **Every failed backend call writes one line** with the backend, the error type, the HTTP status if there was an answer, and the request id, which is also in the audit line and in the answer the client gets. This line has no code locations: the failure is the backend's. When the gateway's own code raised the error, or the group that holds it, the line is an unexpected error instead, with its code locations, and a refused start says that the error is in the gateway. If the backend also answered with a redirect, both lines are written and a refused start names both. Two limits remain: an error that the gateway causes but the SDK or the HTTP client raises still counts as a failed backend call, and in a group only the first 1,000 errors are checked. The client's answer and the audit line do not make this distinction.
- **A failure to log changes nothing else.** The line is lost and a fixed text says so; the client's answer and the audit line stay the same.
- **The audit line and the login events do not change.** They have their own handlers.
- **Rejected: silencing the loggers that leak.** The list changes with each library version, and an operator would no longer see the failure.
- **Rejected: removing the content from the messages.** Many arrive as finished text, so the fixed part and the content cannot be told apart.
- **Cost.** A message that was useful and harmless is also gone. Its code location says which one it was.

## Amendment: checks of a backend that keeps failing (2026-12-30)

[ADR 011](011-running-with-a-backend-down.md) checks each backend again and again, so one line per failed call would fill the log while a backend is down.

- **Repeated failed checks are quiet.** The first failed check writes its lines as above. When an active backend answered, but with lists that do not fit the configuration, no call failed, so the line is `backend check failed: <reason>`. After it, one line comes out when the state of the backend changes, or the reason: `backend is <state>: <reason>`, with the backend, the request id and the HTTP status. The reason is a text of the gateway, with error types and, for an error in the gateway's own code, the place in it. It never has anything a backend sent.
- **Only checks are quiet.** The failure of a real call has its line, also during a check.
- **A start is no longer refused because of a backend,** so these lines take the place of the refusal text described above.
