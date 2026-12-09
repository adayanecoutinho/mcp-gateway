# 005. Identity to the backend: a short HMAC assertion per backend, never the client token

- **Status:** Proposed
- **Date:** 2026-12-09

## Context

- A backend must not trust a caller only because it is on the internal network.
- The MCP specification forbids passing the client's token through to another service. Revision 2025-11-25 says the server "MUST NOT pass through the token"; revision 2026-07-28 says it "MUST NOT accept or transit any other tokens".
- The training backend allows only the standard library, `psycopg` and `mcp` as dependencies. A JWT library would arrive there only as a transitive dependency of the SDK.

## Decision

- On each request to a backend, the gateway sends the header `X-Gateway-Assertion` with `base64url(payload).base64url(HMAC-SHA256(key_backend, payload))`.
- The payload is compact JSON with these fields:
  - `v`: format version;
  - `iss`: `mcp-gateway`;
  - `aud`: the backend name;
  - `sub`: the gateway client id;
  - `scopes`: only the scopes for that backend;
  - `iat` and `exp`: 60 seconds of validity at most;
  - `jti`: random;
  - `method`, plus `name` for calls (the tool, resource or prompt), so an assertion cannot be replayed for another call.
- **One key per backend.** A leaked training key cannot forge identity for another backend. Keys live only in the environment and have at least 32 random bytes. Rotation accepts two keys during a change.
- **The backend checks** the signature in constant time, `aud`, `exp` (with at most 30 seconds of clock skew), `method` and `name` against the request, and the scopes. A failure returns 401 or 403 with a fixed code (`identity.missing`, `identity.expired`, `identity.bad_signature`, `identity.wrong_audience`). The backend keeps a short `jti` cache to refuse replays inside the window.
- The client's OAuth token stops at the gateway.
- **Direct access stays.** The training backend keeps its stdio transport over the SSH tunnel for evaluation and maintenance. That path does not go through the gateway and does not need an assertion. The internal HTTP transport always needs one.

## Alternatives considered

- **JWT with EdDSA (asymmetric keys).** A backend could not forge assertions, but the training backend would need a crypto library as a direct dependency.
- **mTLS between containers.** Strong, but certificate management on a small VPS for two containers is heavy.
- **Trust the internal network.** Rejected by the training backend's own design.
- **Forward the client token.** Forbidden by the specification.

## Consequences

- Each backend gets about 60 lines of standard-library verification code, with tests.
- With a shared symmetric key, a compromised backend could mint assertions for itself, not for other backends. That is acceptable with one key per backend.
- The SSH tunnel remains a second way into the training backend. It is limited to the owner's machine and is not reachable from the internet.
