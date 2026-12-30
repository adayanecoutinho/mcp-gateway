# 004. Backend namespacing: public names, routed resources, merged instructions

- **Status:** Accepted, changed by [ADR 011](011-running-with-a-backend-down.md) in two points: the lists are read more than once, and a URI scheme clash no longer stops the start
- **Date:** 2026-12-09

## Context

Tool names are unique only within one server. The 2026-07-28 specification asks aggregators to disambiguate them, for example with a prefix. Mechanical prefixing breaks in two places:

- a backend tool may already carry the prefix, so `training_constraints` would become `training_training_constraints`;
- backend instructions and tool descriptions cite tools by their original names ("call `training_constraints` first").

## Decision

- **Explicit public names.** The gateway configuration maps every allowed backend tool to a public name. The default is `<prefix>_<name>`, and the prefix is not repeated when the name already starts with it. Public names use only `A-Z a-z 0-9 _ -` and have at most 64 characters. They are checked for uniqueness at start, and the gateway refuses to start on a collision.
- **Rewriting.** The gateway rewrites whole-word occurrences of original tool names in that backend's instructions and tool descriptions, using the same map. A test fails if an original name survives.
- **Instructions.** `InitializeResult` has one `instructions` field. The gateway composes it from a short gateway preamble plus the instructions of each backend the token can see, each in a labelled section, within a size limit. A backend the token cannot see contributes nothing.
- **Resources.** Each backend must use a URI scheme that no other backend uses. The gateway builds a URI-to-backend map from `resources/list` and refuses to start on a clash. URIs are not rewritten, so citations in answers stay stable.
- **Prompts** follow the same public-name rule as tools.

## Alternatives considered

- **Dots as separator (`training.progress`).** The MCP specification allows dots. They are not used because some client tool-name rules accept only letters, digits, `_` and `-`. Whether Claude connectors accept dots is not verified.
- **Ask each backend to publish already-prefixed names.** It couples every backend to one gateway and breaks their direct (stdio) clients.

## Consequences

- One configuration file lists every exposed tool. It doubles as the allowlist of [ADR 002](002-scopes-per-backend-and-client.md).
- **Visible renames, accepted by the owner.** When the knowledge-base backend moves behind the gateway, its tools get the `brain_` prefix (for example, `search` becomes `brain_search`). Saved prompts and habits that name the old tools must change once.
- Whether Claude follows server instructions is not documented. The training backend's tool descriptions repeat the important ordering rule, and its live evaluation runs once through the gateway to check it.
