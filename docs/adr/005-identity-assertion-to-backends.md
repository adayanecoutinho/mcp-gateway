# 005. Identity to the backend: a short HMAC assertion per backend, never the client token

- **Status:** Accepted
- **Date:** 2026-12-09
- **Amended:** 2026-12-09, details fixed together with the training backend; 2026-12-17, direct access removed (see the last sections)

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
- **One key per backend.** A leaked training key cannot forge identity for another backend. Keys live only in the environment, as base64url (padding optional) of at least 32 random bytes. Rotation accepts two keys during a change.
- **The backend checks** the signature in constant time, `aud`, `exp` (with at most 30 seconds of clock skew), `method` and `name` against the request, and the scopes. A failure returns 401 or 403 with a fixed code (`identity.missing`, `identity.expired`, `identity.bad_signature`, `identity.wrong_audience`, plus the three codes in the amendment). The backend keeps a short `jti` cache to refuse replays inside the window.
- The client's OAuth token stops at the gateway.
- **Direct access stays.** The training backend keeps its stdio transport over the SSH tunnel for evaluation and maintenance. That path does not go through the gateway and does not need an assertion. The internal HTTP transport always needs one. *Removed on 2026-12-17; see the amendment on direct access.*

## Alternatives considered

- **JWT with EdDSA (asymmetric keys).** A backend could not forge assertions, but the training backend would need a crypto library as a direct dependency.
- **mTLS between containers.** Strong, but certificate management on a small VPS for two containers is heavy.
- **Trust the internal network.** Rejected by the training backend's own design.
- **Forward the client token.** Forbidden by the specification.

## Consequences

- Each backend gets about 60 lines of standard-library verification code, with tests.
- With a shared symmetric key, a compromised backend could mint assertions for itself, not for other backends. That is acceptable with one key per backend.
- The SSH tunnel remains a second way into the training backend. It is limited to the owner's machine and is not reachable from the internet. *No longer true since 2026-12-17; see the amendment on direct access.*

## Amendment: details fixed with the training backend

The training backend's ADR 0012 implements the check and filled gaps this ADR left open. Both sides follow these rules:

- **Key encoding.** The environment value is base64url, padding optional. The key is the decoded bytes, at least 32 of them. A value that does not decode, or decodes to fewer bytes, stops the service at start, with a message that never contains the value.
- **Payload bytes.** Compact JSON (no spaces) with the fields in this order: `v`, `iss`, `aud`, `sub`, `scopes`, `iat`, `exp`, `jti`, `method`, `name`. The HMAC covers the exact payload bytes that are encoded. Both parts of the header are base64url without padding.
- **`name`.** For `tools/call` and `prompts/get` it is `params.name`; for `resources/read` it is `params.uri`. Other methods, including `server/discover` and `tools/list`, carry no `name`.
- **One assertion per HTTP request.** Each request, including a retry, gets a fresh `jti`. Sending the same assertion twice is a replay.
- **Call binding.** `method` and `name` must match the JSON-RPC body, and also the `Mcp-Method` and `Mcp-Name` headers when the request carries them.
- **Three more fixed codes:** `identity.wrong_call` (401, method or name differ), `identity.replayed` (401, `jti` already seen inside its window) and `identity.insufficient_scope` (403, the backend scope is missing). The backend checks in this order: missing, bad signature, audience, lifetime, call, replay, scope.
- **Correlation.** The gateway request id travels in `X-Request-Id`.
- **Test vector.** The training backend's ADR 0012 publishes a fictional key, payload and signature. The gateway tests sign the same payload and must produce the same signature.

## Amendment: direct access removed (2026-12-17)

- The training backend's SSH path for evaluation and maintenance was removed on 2026-12-17. The gateway is now the only way into the training backend, and every request to it carries an assertion.
- Evaluation goes through the gateway with its own OAuth client. That client is limited to reading training data.
