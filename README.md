# Navi Agent

English | [简体中文](README.zh-CN.md)

Navi Agent is a compact, self-evolving agent runtime inspired by Hermes. It focuses on a
single reliable execution pipeline across runtime, tools, memory, telemetry, and evolution,
with WeChat as the first gateway.

## Documentation

**[Run Navi Agent in 2 minutes](https://www.agent-io.com/navi-agent/getting-started/)**

Configuration, tools, permissions, sessions, memory, architecture, and the Weixin gateway.

## Quickstart

Install the latest stable release from PyPI:

```bash
uv tool install navi-agent
navi-agent init
# Add your DeepSeek API key to ~/.navi-agent/config.yaml
navi-agent doctor
navi-agent
```

Need the latest code from `main` instead?

```bash
uv tool install --force git+https://github.com/xushun007/navi-agent.git@main
```

Start the WeChat gateway:

```bash
navi-agent doctor --doctor-gateway weixin
navi-agent gateway start
```

Navi Agent stores config and runtime data under `~/.navi-agent`. Use
`NAVI_PROFILE=work` for an isolated profile or `NAVI_HOME=/custom/path` for a
custom location.

Allow access to additional directories explicitly:

```bash
navi-agent --add-dir ../shared --add-dir /path/to/repo
```

## WeChat

Configure `~/.navi-agent/config.yaml`:

```yaml
gateway:
  weixin:
    token: your-token
    account_id: your-account-id
    base_url: https://ilinkai.weixin.qq.com
    dm_policy: pairing
    allowed_users: []
```

`dm_policy` supports `open`, `pairing`, `allowlist`, and `disabled`. Manage
pairing requests with:

```bash
navi-agent --gateway-pairings weixin
navi-agent --approve-gateway-pairing 123456
```

## Agent Server

Start one loopback server per Navi profile. Set `NAVI_HTTP_TOKEN` to a private token,
configure the model as usual, and run `uv run python -m navi_agent.app.http_server`.
The default address is `127.0.0.1:8766`. All requests use
`Authorization: Bearer <token>`.

| Request | Result |
| --- | --- |
| `POST /turns` | Send a JSON `message` and optionally a prior `session_id`. A `202` response contains `submission_id` and `session_id`. |
| `GET /turns/{submission_id}` | Read `status`, `run_id`, `runtime_status`, and `final_response`. |
| `POST /turns/{submission_id}/cancel` | Request cooperative cancellation. Poll the submission for the outcome. |
| `GET /turns/{submission_id}/events` | Stream runtime lifecycle events and the terminal snapshot. Send `Last-Event-ID` on reconnect to continue from the last runtime event. |
| `GET /sessions/{session_id}/messages` | Read persisted history. Send `next_after_message_id` as `after_message_id` to load the next page. |

The submission ID identifies the HTTP request. The runtime supplies the run ID
in runtime events and the final result. Client disconnects leave accepted work
running. On server restart, previously accepted or running submissions become
`interrupted`. Clients can query past results and submit another turn using the
same session once its history has been saved. Runtime event streams include
lifecycle events. The final model response is available in the terminal snapshot.

## Evaluation

Inspect evaluations use the production Navi runtime and write replayable results
under `~/.navi-agent/evals/inspect/`.

```bash
uv sync --extra eval
uv run navi-agent eval run general-qa
uv run navi-agent eval run human-eval
uv run navi-agent eval run bfcl
uv run navi-agent eval run agentbench-os
uv run navi-agent eval run swe-bench-verified --limit 1
uv sync --extra terminal-bench
NAVI_EVAL_SANDBOX=modal uv run navi-agent eval run terminal-bench-2-1 --limit 1
```

See [evals/README.md](evals/README.md) for suites and usage.

## Development

```bash
uv sync
uv run pytest
uv run navi-agent
```
