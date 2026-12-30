# 011. The gateway runs with a backend down, and says so

- **Status:** Accepted
- **Date:** 2026-12-30
- **Changes:** two points of [ADR 004](004-backend-namespacing.md): the lists are no longer read once, and a resource URI scheme that clashes no longer stops the start.

## Context

The gateway read each backend's lists once, at start, and refused to start if one of them did not answer. One backend that was down left the clients without the others too, and a backend that came back needed a restart of the gateway.

Starting without it is not enough. If its tools just disappear, the model sees a gateway that never had them. It may then answer from memory, for example without a restriction that only that backend knows. The absence must be visible.

## Decision

**What the configuration declares.** It is checked in full, and refused with exit code 2, before any backend is contacted.

- `resource_schemes`: the URI schemes of the backend's resources, or `[]`. Routes no longer depend on what a backend sends.
- `[backends.<name>.unavailable]`: a `notice`, and the read `tool` that stays listed and carries it.
- Every profile that can use anything of a backend (a tool, a prompt or its resources) must be able to use its notice tool.
- All the notices together must fit in `instructions_limit`.

**Four states.**

| State | When | Listed | Calls |
|---|---|---|---|
| Active | the last check was good, or only one has failed | everything | sent |
| Down | an active backend failed two checks in a row | the last lists, with the notice on the notice tool | sent |
| Never answered | no good check since the start | the notice tool | not sent |
| Isolated | the backend answers, but its configuration is wrong | the notice tool | not sent |

- **Isolated** covers a refused key or scope (401 or 403), a redirect, a configured tool or prompt that the backend lacks, a resource URI without a scheme or with the scheme of another backend, and a notice tool that requires an argument. One such check is enough for a backend that never answered. An active or down backend needs two in a row; one of each kind means down.
- Only a complete and valid check ends the isolation. A connection failure does not bring the old lists back.
- Any other failure means down, including statuses such as 400, 421 and 429 and an error in the gateway's own code.
- A resource whose scheme nobody declared is left out, and the rest of the backend works.

**The notice.**

- It takes the place of the backend's section in the instructions, because that section can hold data that looks current. Notices come before every section, in the order of the backends in the configuration. Some clients cut long instructions, so the most important one goes first.
- It is in the description of the notice tool, and in the answer of every failed call, with the backend's name. The one exception is a JSON-RPC "invalid params" error from the backend itself, which proves that it is up. Only the numeric code of an error is read for this, never its message.
- There is one notice per backend, the same for every profile. It is a fixed text that does not depend on the error, so it does not reveal what the backend holds.
- A token with fewer scopes than its profile gets the notice in the instructions if it can use anything of the backend, even when it cannot use the notice tool. A client that can use nothing sees neither the notice nor the name, and gets the same "unknown tool" as before ([ADR 002](002-scopes-per-backend-and-client.md)).
- A write that fails still says that its outcome is unknown. When nothing was sent, the answer says that instead.

**The checks.**

- Each backend has its own loop: 60 seconds after a good check, 15 after a failed one. A check is a complete read of the lists, with a limit of 10 seconds or the backend's own timeout, whichever is shorter. At start all backends are asked at the same time.
- Every good check builds a new catalog, so a backend that never failed also gets its new descriptions, instructions and notes without a restart. Permissions come only from the configuration and do not change.
- One immutable object holds the lists, the states and the protocol versions. It is replaced in one step, and a request keeps the one it began with.
- An unexpected error while a backend is checked, also in the code that handles errors, counts as a failed check of that backend and of no other. The loop goes on.
- The same rule holds for building the catalog. If it breaks only with the new answer of one backend, that is a failed check of that backend: at start it has only its notice tool, and later its old lists stay and the notice comes with the second failure in a row. If this happens to every backend at start, the gateway opens with only the notice tools.
- If no catalog can be built even with that backend marked as failed, the start ends with exit code 1. In the background, the old catalog stays and the check does not count as finished, so `/health/services` answers 503 within 150 seconds. The log then has only `ERROR mcp_gateway unexpected gateway error`, with the place in the code and without the name of a backend.
- A log line that cannot be written is lost, and nothing else changes.
- The log has one line for each change of state or of reason. The repeated checks of a backend that keeps failing are quiet, and this does not hide the failure of a real call.

**Health.** `/health` says that the process answers, whatever the backends do, and the container uses only this one. `/health/services` answers 503 when a backend is not active, offers an undeclared scheme, or has had no finished check for 150 seconds. It gives a count and no names. On the private listener it needs the bearer.

## Alternatives considered

- **Hide the tools of a backend that is down.** Simple, but the model cannot tell "not available now" from "does not exist".
- **Keep every old tool of an isolated backend listed.** Its key or its lists are wrong, so what it offered before is no longer known to be true.
- **Count the failures of real calls as checks.** Faster, but one bad call could take a working backend down for every client.
- **Ask a backend again only when it failed.** Fewer requests, but new descriptions and notes would still need a restart.
- **A notice for each error or profile.** More precise, but it could reveal something, and each text would have to be approved.

## Consequences

- One backend can stop, be updated or have a wrong key without taking the others down, and it comes back without a restart.
- Every deployment must add the new lines to its configuration before the new version starts. An older version ignores them.
- **A client that kept old instructions and calls no tool does not see the notice.** The gateway cannot reach it.
- **For up to two checks, an active backend that just stopped has no notice in the lists.** A call that fails in that time does carry it.
- **A programming error in building the catalog looks like a backend that is down.** It does not refuse the start, and `/health` still answers 200. Only `/health/services` and the log show it, with the reason "the error is in the gateway" or with the line `ERROR mcp_gateway unexpected gateway error`, so a deployment must check them before and after a new version is published.
- **If the building fails while a backend is being marked as down, its old lists and its old section stay without the notice.** Failed answers still carry it, and `/health/services` answers 503 within 150 seconds. The log has only the `ERROR` line, as when no catalog can be built. This limit is accepted.
- **`/health/services` has one answer for all backends.** While it is 503 because of one, such as an undeclared scheme, a second outage raises no new alert.
- The notice also appears when a single read failed, so its text must not claim more than "unavailable or did not answer".
