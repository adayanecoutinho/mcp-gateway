# 007. Per-tool any-of scope lists

- **Status:** Proposed
- **Date:** 2026-12-10

## Context

[ADR 002](002-scopes-per-backend-and-client.md) gives each backend its own scope vocabulary and checks that vocabulary twice: at the gateway, and again in the backend from the assertion of [ADR 005](005-identity-assertion-to-backends.md). The first implementation stored one `tool_scope` per backend and required it for every tool of that backend.

The knowledge-base backend does not have one read scope. It uses `brain:training:read`, `brain:health:read`, `brain:training:write` and `brain:health:write`. A search and a health-only client are both legitimate callers. Write tools need a write scope. Which scope allows which tool is not one value for the whole backend. The training backend's single `tool_scope` must keep working without an edit to its configuration.

[ADR 004](004-backend-namespacing.md) already decides the names. The brain tools are registered as `search`, `read_entry`, `open_items` and, later, `add_entry`, `confirm_entry`, `track_items`, `set_item_status`. Prefix `brain` produces the public names `brain_search`, `brain_read_entry`, `brain_open_items`, and the same pattern for the write tools. The prefix is not applied twice when a backend name already starts with `brain_`.

## Decision

- **Any-of list per tool.** A backend may map an original tool name to a list of its own scopes. A call is allowed when the request's effective scopes contain at least one scope from that list. `tools/list` omits tools that fail the check, the same as the allowlist already does.
- **Default list.** Tools with no entry use `default_tool_scopes`, also an any-of list. The legacy key `tool_scope` is that default as a single scope. A file sets one of the two keys, not both. The training configuration is unchanged.
- **Keys are original names.** `tools` and `tool_scopes` use the backend's own tool names. The client allowlist keeps using public names.
- **No write-to-read expansion.** The gateway does not treat `*:write` as satisfying a list that only names `*:read`, and read lists do not repeat the write scopes. [ADR 002](002-scopes-per-backend-and-client.md) already refuses a write grant that lacks the matching read scope, so a caller who can write also holds that read scope and passes the read list. A write scope satisfies a tool only when that tool's list names it.
- **Resources, prompts and instructions** stay on the default list. They are not split per name.
- **Assertion scopes are unchanged.** The assertion for a backend still carries every scope the client holds for that backend, and no scope of another backend. The brain applies per-domain checks from those scopes. Startup discovery sends the default list plus any scope named on a tool, so a tool gated outside the default is still visible when the gateway starts. For a legacy `tool_scope` that set is still the one scope.

## Alternatives considered

- **Expand `brain:*:write` in code so it satisfies read lists.** Hidden, and it would accept a write-only token that ADR 002 already forbids. The grant rule is the one place that pairs write with read.
- **One new scope per tool.** Rejected in ADR 002: the consent page would list tools. These lists reuse the scopes the consent page already shows.
- **Keep a single `tool_scope` and put only one brain read scope in it.** A client with the other read scope would see no brain tool.

## Consequences

- Adding the brain backend is a configuration block, a second key (`GATEWAY_KEY_BRAIN`, same rules as `GATEWAY_KEY_TRAINING`) and a `set-scopes` on the pre-registered client. Until that maximum includes the new scopes, narrowing removes them from a request that asks for every announced scope.
- Phase 1 lists the three read tools and leaves the write tools commented out. Their lists name the write scopes, so they must not inherit the read default.
- A scope bug that puts a training scope on the brain assertion is still a bug. The filter is the intersection with that backend's declared scopes, as before.
