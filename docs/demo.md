# Demo

Every command below runs on your machine, against the fictional training backend in [examples/fictional_backend](../examples/fictional_backend/server.py). The outputs are real, copied from a run on 23 December 2026. No account, token or real data is involved.

<!-- MEDIA PLACEHOLDER: a recording of this page goes here (docs/assets/demo.mp4, with a poster and captions). -->

## Set up

You need Python 3.12+, [uv](https://docs.astral.sh/uv/), `curl` and a POSIX shell.

```sh
git clone https://github.com/adayanecoutinho/mcp-gateway
cd mcp-gateway
uv sync
mkdir -p data
```

`data/` is ignored by Git. The configuration declares one backend and two clients with different tool lists:

```sh
cat > data/gateway.toml <<'TOML'
[backends.training]
url = "http://127.0.0.1:8101/mcp"
prefix = "training"
key_env = "GATEWAY_KEY_TRAINING"
scopes = ["training:read"]
tool_scope = "training:read"
tools = ["session_summary", "exercise_progression", "training_constraints", "cycle_state", "weekly_cardio"]

[clients.assistant]
scopes = ["training:read"]
tools = ["training_session_summary", "training_exercise_progression", "training_constraints", "training_cycle_state"]

[clients.reader]
scopes = ["training:read"]
tools = ["training_session_summary"]
TOML
```

Start the backend, then one gateway for each client. In this local mode there is no login, and every request acts as the client named on the command line.

```sh
export GATEWAY_KEY_TRAINING="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
EXAMPLE_BACKEND_KEY="$GATEWAY_KEY_TRAINING" uv run python examples/fictional_backend/server.py --port 8101 2> data/backend.log &
sleep 5
uv run mcp-gateway --config data/gateway.toml --port 8080 --insecure-dev-no-auth --dev-client assistant > data/audit.log 2> data/gateway.log &
uv run mcp-gateway --config data/gateway.toml --port 8081 --insecure-dev-no-auth --dev-client reader > data/reader.log 2>&1 &
sleep 10
```

Two small helpers, one to send a request and one to format the answer:

```sh
mcp() { curl -s "http://127.0.0.1:$1/mcp" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "$2"; }
names() { uv run python -c 'import json, sys; [print(t["name"]) for t in json.load(sys.stdin)["result"]["tools"]]'; }
```

## Each client sees its own tools

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}' | names
```

```text
training_session_summary
training_exercise_progression
training_constraints
training_cycle_state
```

The same request, as the second client:

```sh
mcp 8081 '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}' | names
```

```text
training_session_summary
```

The backend has six tools. The configuration names five, and `assistant` may use four of them. The public names carry the backend's prefix, which is not repeated in `training_constraints`.

## A call reaches the backend

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "training_exercise_progression", "arguments": {"exercise": "fictional squat"}}}' | uv run python -m json.tool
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
                "text": "Fictional progression for fictional squat: 10, 11, 12 fictional units.",
                "type": "text"
            }
        ],
        "isError": false,
        "structuredContent": {
            "result": "Fictional progression for fictional squat: 10, 11, 12 fictional units."
        }
    }
}
```

The gateway translated the public name to `exercise_progression`, signed the request for that tool and returned the backend's answer.

## A hidden tool looks like a missing one

`training_weekly_cardio` exists, but it is not on this client's list. `no_such_tool` does not exist.

```sh
mcp 8080 '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "training_weekly_cardio", "arguments": {}}}'; echo
mcp 8080 '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}}'; echo
```

```json
{"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"Unknown tool: training_weekly_cardio"}}
{"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"Unknown tool: no_such_tool"}}
```

Apart from the name the caller sent, the two answers are the same.

## The backend does not trust the network

This request skips the gateway and goes straight to the backend's port:

```sh
mcp 8101 '{"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "exercise_progression", "arguments": {"exercise": "fictional squat"}}}'; echo
```

```json
{"error": "identity.missing"}
```

Without the gateway's signed assertion, the backend refuses the call.

## With OAuth on, no token means no answer

The public mode needs GitHub to log in, so this page stops at the door. The values below are fictional:

```sh
GITHUB_CLIENT_ID=fictional GITHUB_CLIENT_SECRET=fictional ALLOWED_GITHUB_USER_ID=1 \
GATEWAY_TOKEN_PEPPER="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
uv run mcp-gateway --config data/gateway.toml --port 8082 --public-url https://gateway.example.invalid --auth-db data/auth.db 2> data/oauth.log &
sleep 10
curl -s -i -X POST http://127.0.0.1:8082/mcp -H "Host: gateway.example.invalid"; echo
```

```text
HTTP/1.1 401 Unauthorized
date: Wed, 23 Dec 2026 19:32:13 GMT
content-type: application/json
content-length: 74
www-authenticate: Bearer error="invalid_token", error_description="Authentication required", resource_metadata="https://gateway.example.invalid/.well-known/oauth-protected-resource/mcp"

{"error": "invalid_token", "error_description": "Authentication required"}
```

The answer tells an MCP client where to find the login. The tests cover the full flow with GitHub faked ([Quality](quality.md#tests)).

## A backend failure is an answer the model can read

Stop the backend and call the tool again:

```sh
kill %1; sleep 2
mcp 8080 '{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "training_exercise_progression", "arguments": {"exercise": "fictional squat"}}}' | uv run python -m json.tool
```

```json
{
    "jsonrpc": "2.0",
    "id": 5,
    "result": {
        "content": [
            {
                "text": "Backend error (request 64dfaf1b587e4eb1aa00cfab7366eefd)",
                "type": "text"
            }
        ],
        "isError": true
    }
}
```

The failure comes back as a tool result with `isError`, so the assistant can react to it. It carries a request id and no internal detail.

## The audit log says who and what, not the content

```sh
cat data/audit.log
```

```json
{"ts":"2026-12-23T19:32:03Z","event":"mcp.list","client_id":"assistant","backend":null,"method":"tools/list","tool":null,"outcome":"ok","duration_ms":0,"request_id":"bf3c0e295abc40cd8ffb16064fde788b"}
{"ts":"2026-12-23T19:32:04Z","event":"mcp.call","client_id":"assistant","backend":"training","method":"tools/call","tool":"training_exercise_progression","outcome":"ok","duration_ms":93,"request_id":"d5cf577d73a94abd902f725daa86fb81"}
{"ts":"2026-12-23T19:32:04Z","event":"mcp.call","client_id":"assistant","backend":"training","method":"tools/call","tool":"training_weekly_cardio","outcome":"denied","duration_ms":0,"request_id":"d0a548669e794b369f17bc373fff03ab"}
{"ts":"2026-12-23T19:32:04Z","event":"mcp.call","client_id":"assistant","backend":null,"method":"tools/call","tool":null,"outcome":"denied","duration_ms":0,"request_id":"a3b5b00fbc19432a85125aa6b2ba2832"}
{"ts":"2026-12-23T19:32:18Z","event":"mcp.call","client_id":"assistant","backend":"training","method":"tools/call","tool":"training_exercise_progression","outcome":"backend_error","duration_ms":2046,"request_id":"64dfaf1b587e4eb1aa00cfab7366eefd"}
```

`client_id` is the name of the client in the configuration. The word "squat" was in three of these requests and in one answer:

```sh
grep -c squat data/audit.log data/gateway.log data/backend.log
```

```text
data/audit.log:0
data/gateway.log:0
data/backend.log:0
```

The two refusals look the same to the client, but the owner can tell them apart: the line for the hidden tool has its name, and the line for the missing one has `null`.

## Clean up

```sh
kill $(jobs -p)
```
