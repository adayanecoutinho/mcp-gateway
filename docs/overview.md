# mcp-gateway

One login and one address for several private MCP servers, with a separate decision about what each AI assistant may use.

## The problem

Training data, personal records and card captures live in separate services. Connected to an assistant one by one, each would need a public address, a login and its own access rules, and a mistake in any of them would expose private data.

<!-- IMAGE PLACEHOLDER: overview diagram (docs/assets/overview.svg and overview-vertical.svg). -->

**403** automated tests in CI · **0** marker words found in the logs ([see Quality](quality.md)) · **3** backends behind one login ([see the list](../README.md#backends))

## The solution

A small Python service between the assistant and the servers. The assistant sees one MCP server. Behind it, each call goes to the backend that owns the tool.

- **One login.** The gateway has its own OAuth 2.1 server, and only one GitHub account can log in.
- **Each client gets its own tools.** The others are left out of its list, and a call to one gets the same answer as a call to a tool that does not exist.
- **Access is checked twice.** The gateway checks first. Then it signs a short proof of identity for the backend, which checks again. The client's token never leaves the gateway.
- **The log has no content.** It records who called which tool, when and with what outcome, never what was asked or answered.

When an assistant calls a tool, the answer does reach that assistant's model provider. The gateway controls which tools can be called, not what happens to the answer afterwards.

## Results

| Result | Value | Measured on | Source |
|---|---|---|---|
| Automated tests | 403 passed | CI, commit `be9c128` | [Quality](quality.md#tests) |
| Hidden tool compared with a missing one | same answer | fictional backend, in CI | [`tests/test_e2e.py`](../tests/test_e2e.py) |
| Marker words found in gateway and backend output | 0 of 2 | fictional backend, in CI | [`tests/test_e2e.py`](../tests/test_e2e.py) |
| Secrets found in the Git history | 0, in 21 commits scanned | CI, commit `be9c128` | [Quality](quality.md#tests) |

> **Note.** The tests use fictional backends and a fake GitHub. They show that the rules hold, not how fast or how available the service is. [Quality](quality.md#not-measured) lists what is not measured.

## Status

In production, with one user, in front of [three backends](../README.md#backends): [training data](https://github.com/adayanecoutinho/training-tracker), a [personal knowledge base](https://github.com/adayanecoutinho/personal-brain) and a finance review service that lives in this repository. These pages describe the code in `main`. The repository does not record which commit is running on the server.

## Go deeper

[Demo](demo.md) · [Architecture](../ARCHITECTURE.md) · [Decisions](decisions.md) · [Quality](quality.md) · [Code](https://github.com/adayanecoutinho/mcp-gateway)

## My role

<!-- DRAFT: this text comes from the personal-brain site. The owner still has to confirm it for this project. -->

I defined the problem, the safety rules and the acceptance criteria, made and recorded the architecture decisions, and own the system in production. AI coding agents wrote code under my direction and review.
