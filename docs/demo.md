# Demo

Every command below runs on your machine, against a [fictional training backend](../examples/fictional_backend/server.py). The outputs are real, copied from a run on 23 December 2026. It needs no account and no server.

<!-- MEDIA: a recording of this page goes here (docs/assets/demo.mp4, with a poster). -->

The demonstration runs in local mode, **without the OAuth login**: every request acts as one client from the configuration. The login is described in [Architecture](../ARCHITECTURE.md#login).

## Set up

You need Python 3.12+, [uv](https://docs.astral.sh/uv/), `curl` and a POSIX shell.

```sh
git clone https://github.com/adayanecoutinho/mcp-gateway
cd mcp-gateway
uv sync
```

Create one key for both sides, then start the backend and the gateway. The configuration is [examples/gateway.local.toml](../examples/gateway.local.toml).

```sh
mkdir -p data
export GATEWAY_KEY_TRAINING="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
EXAMPLE_BACKEND_KEY="$GATEWAY_KEY_TRAINING" uv run python examples/fictional_backend/server.py --port 8101 2> data/backend.log &
sleep 5
uv run mcp-gateway --config examples/gateway.local.toml --insecure-dev-no-auth --dev-client local-dev > data/audit.log 2> data/gateway.log &
sleep 5
```

`data/` is ignored by Git. This helper sends one MCP request to a port:

```sh
mcp() { curl -s "http://127.0.0.1:$1/mcp" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "$2"; echo; }
```

## The client sees four tools

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}' \
  | uv run python -c 'import json, sys; [print(t["name"]) for t in json.load(sys.stdin)["result"]["tools"]]'
```

```text
training_session_summary
training_exercise_progression
training_constraints
training_cycle_state
```

The gateway knows five tools. The fifth, `training_weekly_cardio`, is not on this client's list.

## A call reaches the backend

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "training_session_summary", "arguments": {"weeks": 2}}}' \
  | uv run python -m json.tool
```

```json
{
    "jsonrpc": "2.0",
    "id": 2,
    "result": {
        "_meta": {
            "io.modelcontextprotocol/serverInfo": {
                "name": "fictional-training",
                "version": "0.0.1"
            }
        },
        "content": [
            {
                "text": "2 weeks: 3 fictional sessions per week, 40 fictional sets each.",
                "type": "text"
            }
        ],
        "isError": false,
        "structuredContent": {
            "result": "2 weeks: 3 fictional sessions per week, 40 fictional sets each."
        }
    }
}
```

The gateway translated the public name to `session_summary`, signed the request for that tool and returned the backend's answer.

## A tool it may not use gets the same answer as a missing one

`training_weekly_cardio` exists. `training_does_not_exist` does not.

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "training_weekly_cardio", "arguments": {}}}'
mcp 8080 '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "training_does_not_exist", "arguments": {}}}'
```

```json
{"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"Unknown tool: training_weekly_cardio"}}
{"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"Unknown tool: training_does_not_exist"}}
```

Apart from the name the caller sent, the two answers are the same.

## The backend refuses a call that skips the gateway

This request goes straight to the backend's port:

```sh
mcp 8101 '{"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "session_summary", "arguments": {"weeks": 2}}}'
curl -s -o /dev/null -w "HTTP %{http_code}\n" http://127.0.0.1:8101/mcp -d '{"jsonrpc": "2.0", "id": 5, "method": "tools/list"}'
```

```text
{"error": "identity.missing"}
HTTP 401
```

Without the gateway's signed assertion, no tool runs.

## The log says who and which tool, not the content

```sh
cat data/audit.log
```

```json
{"ts":"2026-12-23T19:40:39Z","event":"mcp.list","client_id":"local-dev","backend":null,"method":"tools/list","tool":null,"outcome":"ok","duration_ms":0,"request_id":"d205e86dcac54cb2bc1870a1863cc982"}
{"ts":"2026-12-23T19:40:40Z","event":"mcp.call","client_id":"local-dev","backend":"training","method":"tools/call","tool":"training_session_summary","outcome":"ok","duration_ms":593,"request_id":"796c21b2746a4927af4cc2d33f74162b"}
{"ts":"2026-12-23T19:40:41Z","event":"mcp.call","client_id":"local-dev","backend":"training","method":"tools/call","tool":"training_weekly_cardio","outcome":"denied","duration_ms":0,"request_id":"a3e4ce2331d74b64b08e550ee8473eba"}
{"ts":"2026-12-23T19:40:41Z","event":"mcp.call","client_id":"local-dev","backend":null,"method":"tools/call","tool":null,"outcome":"denied","duration_ms":0,"request_id":"0bcbfdd7623648a3beaaf39e1c3060e5"}
```

There is no argument and no result: the `2` weeks and the answer about sessions are not there. `client_id` is the name of the client in the configuration. The durations come from one run on a laptop, so they are not a measurement.

The two refusals look the same to the client, but the owner can tell them apart. The line for the hidden tool has its name, and the line for the missing one has `null`.

## Clean up

```sh
kill $(jobs -p)
```
