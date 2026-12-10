# 002. Scopes: per backend, granted per client, checked twice

- **Status:** Proposed
- **Date:** 2026-12-09
- **See also:** [ADR 007](007-per-tool-scope-lists.md) for per-tool any-of lists. This decision's vocabulary, write-needs-read grant, allowlist and double check stay as they are.

## Context

Each backend already has its own scope vocabulary:

- the knowledge-base backend uses `brain:<domain>:read` and `brain:<domain>:write`;
- the training backend reserves `training:read` and `training:write`.

One connector should carry scopes for several backends. A single entry point must not become a single point of failure for access control.

## Decision

- **Vocabulary.** Each backend keeps its scope names exactly as they are. A new backend declares its scopes in the gateway configuration. A scope the gateway does not know is refused at consent.
- **A write scope needs the read scope** of the same area.
- **No default grant.** A token without a scope for a backend sees no tool, resource or prompt of that backend.
- **Per-client maximum and allowlist.** Each pre-registered client has a maximum set of scopes and an explicit tool allowlist (the public-name map of [ADR 004](004-backend-namespacing.md)). A token narrows the client maximum and never widens it.
- **Filtering happens before listing.** `tools/list`, `resources/list` and `prompts/list` show only what the token may call. The 2026-07-28 specification allows a list to vary by authorization.
- **A call outside the allowlist** gets the same "unknown tool" answer as a tool that does not exist, so the answer does not reveal what exists.
- **Defense in depth.** The gateway checks first. Each backend checks again, from the signed identity assertion of [ADR 005](005-identity-assertion-to-backends.md).

## Alternatives considered

- **One flat scope per backend (`training`).** Simpler, but it loses the read/write split that future write tools will need.
- **One scope per tool.** Precise, but the consent page becomes a long list. The per-client allowlist already gives tool-level control.

## Consequences

- The consent page lists backends and areas, not tools.
- Adding a backend means one configuration block in the gateway and, in that backend, the code that checks the assertion.
- A scope bug in the gateway alone does not expose a backend, because the backend checks the scopes again.
