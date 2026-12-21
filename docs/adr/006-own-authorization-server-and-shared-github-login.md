# 006. Own authorization server, reusing the knowledge-base backend's GitHub OAuth App for login

- **Status:** Accepted, amended
- **Date:** 2026-12-09
- **Amended:** 2026-12-09, implementation details (see the last section)

## Context

The Claude app connects to remote MCP servers that follow the MCP authorization specification. The server must be an OAuth 2.1 resource server, publish Protected Resource Metadata (RFC 9728), and accept tokens bound to itself (RFC 8707). The knowledge-base backend already does this with an embedded authorization server and a GitHub login restricted to one numeric user id. Its connector must keep working while the gateway is built.

The owner decided (2026-12-09) to reuse that backend's GitHub OAuth App for the gateway login instead of creating a new one. That only works if the same OAuth App accepts a callback on another host without changing the existing callback.

**What GitHub documents (checked on 2026-12-09):**

- "You can enter up to 10 callback URLs. To add additional callback URLs, click **Add callback URL**." ([Creating an OAuth app](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/creating-an-oauth-app); added to the docs on 2026-08-14, `github/docs` commit `74d2d50`.)
- "The `redirect_uri` parameter is optional. If left out, GitHub will redirect users to the first callback URL configured in the OAuth app settings." ([Authorizing OAuth apps, Redirect URLs](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps#redirect-urls))
- "When wildcard matching is disabled, the redirect URL must exactly match the callback URL." Wildcard matching only allows subdomains and subdirectories of a callback URL, and the docs warn that it "can expose your app to security risks". OAuth Apps created before 2026-08-03 with a single callback have wildcard matching enabled.

## Decision

- **Own authorization server.** The gateway runs its own embedded authorization server, with code copied and adapted from the knowledge-base backend. It has its own issuer, its own `resource` (`https://gateway.example.invalid/mcp` in examples), its own `auth.db`, its own token pepper and its own pre-registered client. Tokens are bound to the gateway resource, so a token from one service is refused by the other.
- **Subdomain in configuration only.** The gateway runs on its own subdomain, next to the knowledge-base backend's domain. The real host lives in deployment configuration. This repository uses only `gateway.example.invalid`.
- **Shared GitHub OAuth App.** The gateway callback (`https://gateway.example.invalid/oauth/github/callback` in examples) is added as a **second** callback URL on the existing OAuth App. The existing callback stays first and unchanged.
- **Explicit `redirect_uri`.** The gateway always sends its own callback as `redirect_uri`, both in the authorization request and in the code exchange. Without it, GitHub would use the first callback, which belongs to the other service. The knowledge-base backend already sends its callback explicitly.
- **Wildcard matching off** for the new callback. It would not help anyway: the gateway host is a sibling of the other host, not a subdomain of it.
- **Same identity rule.** Only one numeric GitHub user id is allowed. The login name is not checked. The GitHub token is used once to read the id and is never stored.
- **Pre-registered client only.** No dynamic client registration endpoint and no Client ID Metadata Document. The client's redirect is fixed to Claude's callback. [ADR 008](008-per-client-loopback-redirect-uris.md) later allowed a per-client loopback redirect for local agents.

## Alternatives considered

- **A new OAuth App for the gateway.** Fully independent: disabling or rotating one does not touch the other. It was the original proposal; the owner preferred one app to manage.
- **A GitHub App.** It also accepts up to 10 callback URLs and has finer permissions, but it adds installation and permission concepts that a login-only flow does not need.
- **Extract the OAuth code into a shared package now.** The knowledge-base backend would have to change and be revalidated just for the gateway to exist.

## Consequences

- Both services hold the same GitHub client secret. Rotating it, or revoking the OAuth App, affects both at once. Rotation is a coordinated change.
- The GitHub authorization screen shows the existing app's name for both services.
- Adding the second callback URL is a change in the OAuth App settings. The owner makes it, before the first end-to-end login test.
- The owner should check whether wildcard matching is enabled on the existing callback and disable it if nothing needs it.
- Security fixes in the copied OAuth code must be applied in both repositories until the knowledge-base backend moves behind the gateway and its own OAuth is removed in a later ADR.

## Amendment: details fixed by the implementation

The authorization server in `src/mcp_gateway/auth/` filled gaps this ADR left open:

- **Client and profile.** The OAuth client id is random and lives in `auth.db`; the tool allowlist lives in the gateway configuration. `mcp-gateway auth create-client --client <name>` links the client to the `[clients.<name>]` profile. Its maximum scopes must fit inside the profile. On each request, the effective scopes are the token scopes ∩ the client's maximum in `auth.db` ∩ the profile, so lowering a maximum also narrows tokens already issued.
- **Names in logs and assertions.** The audit line and the backend assertion carry the profile name, never the OAuth client id. Auth events carry only an event name and an outcome.
- **Own pepper name.** The pepper is `GATEWAY_TOKEN_PEPPER`, at least 32 characters, so it cannot be mistaken for the knowledge-base backend's pepper. The GitHub variables keep that backend's names, because their values are the same.
- **Consent.** The page lists backends and their scopes from the configuration, all unticked. A write scope without its read scope is refused at consent, not only on the command line. When the authorization request has no `scope` parameter, the page offers the client's maximum. When it names known scopes beyond that maximum, the server grants the intersection (RFC 6749 §3.3) and the page lists only those scopes; an unknown scope, or a request with an empty intersection, is refused with `invalid_scope`.
- **Resource metadata** is published at `/.well-known/oauth-protected-resource/mcp` and also at the root path.
- **Private listener.** A third start mode, `--private-no-auth --private-client <name>`, runs without OAuth for tests through the SSH tunnel, like the knowledge-base backend's private container. It may bind a non-loopback address, which the development mode never does, so the two are separate flags. After review it is no longer open: it needs a static bearer from `GATEWAY_PRIVATE_TOKEN` (at least 32 characters, compared in constant time) on every path but `/health`, so a mistake in the layout does not expose the backends anonymously. It refuses to start without that token, together with any OAuth flag or OAuth secret in its environment (`GITHUB_CLIENT_SECRET`, `GATEWAY_TOKEN_PEPPER`), or with the development mode. The deploy check (`scripts/check_deploy.py`) applies its rules to any service that runs the flag, whatever its name: no proxy labels (including suffixed ones such as `caddy_0`), no proxy network, no host networking, ports on the server's loopback only, the token present and no OAuth secret. With `--inspect` it reads `docker inspect` output, to catch labels or networks a platform adds outside the compose file.
- **Client authentication.** The SDK's metadata advertises `client_secret_post` and `client_secret_basic`. Claude's connector documentation does not say which one it sends for a pre-registered secret, so both are accepted at `/token` and `/revoke`; a request that uses both, or names two different client ids, is refused with `invalid_client`.
- **Rate limit.** `/token` and `/revoke` are limited per client only when the request carries that client's right secret; every other request shares one bucket, so a flood that knows the client id (it is not a secret) cannot exhaust the owner's refresh. Other auth routes are limited per address, the real one behind the proxy when `--forwarded-allow-ips` names the proxy network.
- **Code reuse.** A second use of an authorization code revokes the token family the first use issued (RFC 6749 §4.1.2). The GitHub token is deleted at GitHub right after the user id is read.
- **Per-token instructions.** The server instructions are composed for the current token's profile and scopes, so a backend the token cannot see is not described to it.
