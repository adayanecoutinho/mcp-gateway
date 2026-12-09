# 006. Own authorization server, reusing the knowledge-base backend's GitHub OAuth App for login

- **Status:** Proposed
- **Date:** 2026-12-09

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
- **Pre-registered client only.** No dynamic client registration endpoint and no Client ID Metadata Document. The client's redirect is fixed to Claude's callback.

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
