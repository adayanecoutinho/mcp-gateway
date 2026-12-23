# mcp-gateway

One login in front of several private MCP servers, with separate access rules for each AI client.

## The problem

Each MCP server needs its own connector, its own login and its own access rules. With several servers holding personal data, that is several places to get access control wrong.

<div class="diagram overview not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Overview diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "15px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 80
    curve: basis
    nodeSpacing: 20
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Overview
  accDescr: I ask in the Claude app, on phone or computer, with one login. The gateway checks who is asking and what that app may use, then sends the call to the one service that has the tool: training or knowledge base. It keeps a log of who called what, never the content.
  me(["<b>I ask</b><br/>on my phone or computer"]):::ext
  app["<b>Claude app</b><br/>one connection, one login"]:::ext
  gw["<b>mcp-gateway</b><br/>1. Who is asking?<br/>2. What may this app use?<br/>3. Which service has it?"]:::core
  log[("<b>Log</b><br/>who, what,<br/>when. Never<br/>the content")]:::store
  t["<b>Training</b>"]:::ext
  b["<b>Knowledge<br/>base</b>"]:::ext

  me ==> app
  app ==> gw
  gw --> t
  gw --> b
  gw -.-> log

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#f0f9ff,stroke:#0369a1,stroke-width:1.5px,color:#0c4a6e
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
```

</div>

**403** tests passed in CI · **2** backends in production · **0** test markers found in logs ([see Quality](quality.md))

## The solution

A small Python service between the assistant and the servers. The assistant sees one MCP server. Behind it, each call goes to the backend that has the tool.

- **One login.** The gateway has its own OAuth 2.1 server, and only one GitHub account can log in.
- **Each client gets only its own tools.** The others are left out of its list, and a call to one gets the same answer as a call to a tool that does not exist.
- **Every backend checks again.** The gateway signs a short proof of identity for each call. The client's token stops at the gateway.
- **The log says who and which tool,** never what was asked or answered.

When an assistant calls a tool, the answer does reach that assistant's model provider. The gateway controls which tools can be called, not what happens to the answer afterwards.

## Results

| Result | Value | Measured on | Source |
|---|---|---|---|
| Automated tests | 403 | CI, commit `be9c128` | [Quality](quality.md#tests) |
| Backends in production | 2 | the server, December 2026 | [Quality](quality.md#operations) |
| Test markers found in logs | 0 | fictional data, in CI | [Quality](quality.md#quality-scenarios) |

> **Note.** The tests use fictional backends and a fake GitHub. They show that the rules hold, not how fast or how available the service is. [Quality](quality.md#not-measured) lists what is not measured.

## Status

In personal use since December 2026. One user. Behind the gateway are the [training data](https://github.com/adayanecoutinho/training-tracker) and the [personal knowledge base](https://github.com/adayanecoutinho/personal-brain).

## Go deeper

[Demo](demo.md) · [Architecture](../ARCHITECTURE.md) · [Decisions](decisions.md) · [Quality](quality.md) · [Code](https://github.com/adayanecoutinho/mcp-gateway)

## My role

<!-- DRAFT: this text comes from the personal-brain site. The owner still has to confirm it for this project. -->

I defined the problem, the safety rules and the acceptance criteria, made and recorded the architecture decisions, and own the system in production. AI coding agents wrote code under my direction and review.
