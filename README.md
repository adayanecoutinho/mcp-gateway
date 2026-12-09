# mcp-gateway

> **Status: draft, under construction.** This repository has design documents only. There is no runnable code yet.

One remote MCP endpoint in front of several MCP servers, with:

1. **Routing:** each tool call goes to the backend that owns the tool.
2. **Per-client scopes:** a client only reaches the backends and areas it was granted.
3. **Tool allowlists:** a client only sees and calls the tools on its list.
4. **Audit:** who called which tool, when, and the outcome. Never the content.

```text
Claude app (web, desktop, phone)
        |
        |  HTTPS, OAuth 2.1 (token bound to the gateway)
        v
+------------------+
|   mcp-gateway    |  authorization server, scopes, allowlist,
|                  |  public tool names, audit log
+------------------+
   |            |      internal network, Streamable HTTP,
   |            |      one signed identity assertion per backend
   v            v
training     knowledge base
backend      backend (later)
```

## Backends

| Backend | Repository | When |
|---|---|---|
| Training data (read-only) | [training-tracker](https://github.com/adayanecoutinho/training-tracker) | first backend |
| Personal knowledge base | [personal-brain](https://github.com/adayanecoutinho/personal-brain) | after the first backend is proven |

Both backends keep working on their own while the gateway is built. The training backend stays reachable over an SSH tunnel for evaluation and maintenance.

## Documents

| File | Open when |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | you want the components, the flow of one call and the guarantees |
| [docs/adr/README.md](docs/adr/README.md) | you want to know why a decision was made |

## Data

All examples in this repository are fictional. Hosts use `*.example.invalid`. No secret, real host, account id or personal data belongs in Git; deployment values live in the server environment.

## License

[MIT](LICENSE)
