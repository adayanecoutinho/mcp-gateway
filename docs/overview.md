# mcp-gateway

One login in front of several private MCP servers, with separate access rules for each AI client.

## The problem

Each MCP server needs its own connector, its own login and its own access rules. With several servers holding personal data, that is several places to get access control wrong.

<picture>
  <source media="(max-width: 640px)" srcset="assets/gateway-overview-vertical.svg">
  <img src="assets/gateway-overview.svg" width="720" alt="I ask in the Claude app, on my phone or computer, with one connection and one login. The mcp-gateway checks who is asking, what this app may use and which service has it, then calls training, knowledge base or finance review. It logs who, what and when, never the content, and answers 401 to a call with no token.">
</picture>

**403** tests passed in CI · **3** backends in production · **0** test markers found in the logs of fictional calls

The [tests](quality.md#tests) use fictional backends and a fake GitHub. They show that the rules hold, not how fast or how available the service is: see [what is not measured](quality.md#not-measured).

## The solution

A small Python service between the assistant and the servers. The assistant sees one MCP server. Behind it, each call goes to the backend that has the tool.

- **One login.** The gateway has its own OAuth 2.1 server, and only one GitHub account can log in.
- **Each client gets only its own tools.** The others are left out of its list, and a call to one gets the same answer as a call to a tool that does not exist.
- **Every backend checks again.** The gateway signs a short proof of identity for each call. The client's token stops at the gateway.
- **The log says who and which tool,** never what was asked or answered.

When an assistant calls a tool, the answer does reach that assistant's model provider. The gateway controls which tools can be called, not what happens to the answer afterwards.

## Status

In personal use since December 2026. One user. Behind the gateway are the [training data](https://github.com/adayanecoutinho/training-tracker), the [personal knowledge base](https://github.com/adayanecoutinho/personal-brain) and the review of card captures from a finance bridge.

## Go deeper

[Demo](demo.md) · [Architecture](../ARCHITECTURE.md) · [Decisions](decisions.md) · [Quality](quality.md) · [Code](https://github.com/adayanecoutinho/mcp-gateway)

## My role

I defined the problem, the safety rules and the acceptance criteria, made and recorded the architecture decisions, and own the system in production. AI coding agents wrote code under my direction and review.
