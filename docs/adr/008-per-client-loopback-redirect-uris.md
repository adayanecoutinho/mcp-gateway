# 008. Per-client loopback redirect URIs for local agents

- **Status:** Proposed
- **Date:** 2026-12-12

## Context

[ADR 006](006-own-authorization-server-and-shared-github-login.md) has no dynamic client registration. Every client is created on the server, and its only redirect URI is Claude's published callback. That suits claude.ai, but a local agent (a coding assistant in a terminal or an editor) receives the code on a loopback listener it opens itself, such as `http://127.0.0.1:<port>/callback`, often on a random port. RFC 8252 §7.3 asks an authorization server to accept any port on a loopback redirect URI for such native clients.

A client with narrow scopes, such as one limited to a study area, should be usable from those agents. Its secret is already stored by its owner, so enabling this must not rotate it.

## Decision

- **Off by default, per client.** A client row gains `allow_loopback` and `loopback_path`. Nothing is global. A client without the flag, including the Claude client, keeps the exact match on its registered URI.
- **The rule.** For a flagged client, a redirect URI that is not exactly a registered one is accepted only if the raw string is `http://` + host + optional port + path, where the host is exactly `127.0.0.1`, `localhost` or `[::1]`, the port is 1 to 65535 without leading zeros (or absent; 80 only as absent, so the stored value equals the raw one), and the path equals the client's loopback path. No userinfo, query, fragment, percent-encoding, trailing dot or other spelling of the address.
- **Checked on the raw value.** The SDK parses `redirect_uri` into a URL that rewrites `127.1`, `0x7f.0.0.1`, `LOCALHOST` and `/x/../callback` into accepted forms. A middleware in front of `/authorize` (query or form) and `/token` applies the rule to the value as sent, for requests that name a flagged client. Such a request must carry one `client_id` and at most one `redirect_uri`; anything else gets 400 `invalid_request`, never a redirect. The client record applies the same rule again to the parsed value.
- **Binding unchanged.** The code stays bound to the authorize `redirect_uri`, and the token step must send the same one. PKCE, resource, scope narrowing and audience checks are untouched.
- **Consent page.** Its `form-action` origin accepts http on the three loopback hosts, so the browser follows the redirect to `127.0.0.1` and `[::1]` as it already did for `localhost`.
- **Operator command.** `mcp-gateway auth set-redirects --client-id <id> --allow-loopback --loopback-path /callback` enables it, and `--no-loopback` disables it. `create-client` takes the same two options. The command prints `ok` and never a secret. Existing rows load with the flag off.

## Alternatives considered

- **Register every port.** Agents pick a random port, so the list would never be complete.
- **Dynamic client registration.** Rejected in ADR 006: anyone could create a client.
- **Validate the parsed URL only.** It would accept the spellings the parser rewrites, and the rule would depend on the parser's version.
- **Enable loopback for every client.** A token for a wide client could then be issued to any local process that wins the login race. Per-client keeps the exposure to clients whose scopes are already narrow.

## Consequences

- Any local process on the user's machine can receive a code for a flagged client. PKCE and the client secret still guard the exchange, so the flag belongs on clients whose scopes are limited.
- `POST /authorize` now reads at most 16 KiB of body, as `/token` already did. Browsers use `GET`.
- A flagged client refuses a non-exact spelling of its registered URI. Claude sends the exact one.
