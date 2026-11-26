# LLM Providers

The swarm supports multiple LLM providers simultaneously. You can set a global
default, route specific phases or task types to different providers, register
custom or local providers, and configure automatic fallback when a provider
rate-limits.

---

## Built-in providers

| Name | Format | Env var | Default model | Notes |
|------|--------|---------|---------------|-------|
| `minimax` | `anthropic` | `MINIMAX_API_KEY` | MiniMax-M3.1-Flash | Subscription; 200k context; default provider |
| `claude` | `anthropic_native` | `ANTHROPIC_API_KEY` | claude-sonnet-4-6 | Pay-per-token; native caching |
| `openrouter` | `openai` | `OPENROUTER_API_KEY` | anthropic/claude-3.5-sonnet | Routes to many backends |
| `kimi` | `anthropic` | `KIMI_API_KEY` | k2p5 | Subscription; Anthropic-compatible wire format |
| `local` | `openai` | _(none)_ | your-local-model | Template for self-hosted servers |

Set `.env` in the project root:

```
MINIMAX_API_KEY=your_key
ANTHROPIC_API_KEY=your_key
OPENROUTER_API_KEY=your_key
KIMI_API_KEY=your_key
```

---

## Formats

`format` controls the HTTP wire protocol. Every provider uses one of three:

| Format | Auth header | Endpoint | Body shape |
|--------|-------------|----------|-----------|
| `anthropic` | `Authorization: Bearer <key>` | `/messages` | Anthropic messages API |
| `anthropic_native` | `x-api-key: <key>` + `anthropic-version: 2023-06-01` | `/messages` | Anthropic messages API |
| `openai` | `Authorization: Bearer <key>` | `/chat/completions` | OpenAI chat completions API |

Use `anthropic_native` only for the real Anthropic API — it sends the
`anthropic-version` header that Anthropic requires and other providers reject.
Use `anthropic` for any provider that speaks the Anthropic body format but
uses a Bearer token (MiniMax, Kimi, most proxies).

---

## Setting the active provider

### Via `config.json`

```json
{
  "llm_provider": "minimax"
}
```

### Live (no restart)

```bash
curl -X POST http://localhost:5001/api/provider \
  -H "Content-Type: application/json" \
  -d '{"provider": "claude"}'
```

### Check current provider

```bash
curl http://localhost:5001/api/provider
# → {"provider": "claude", "model": "claude-sonnet-4-6"}
```

---

## Overriding the model

Per-provider model override in `config.json`:

```json
{
  "llm_provider": "minimax",
  "llm_providers": {
    "minimax": {"model": "MiniMax-M3"},
    "claude":  {"model": "claude-opus-4-8"}
  }
}
```

Or live:

```bash
curl -X POST http://localhost:5001/api/provider \
  -H "Content-Type: application/json" \
  -d '{"provider": "claude", "model": "claude-opus-4-8"}'
```

---

## Registering a custom provider

Any provider can be registered if it speaks one of the three wire formats.
No restart required.

### Via API

```bash
curl -X POST http://localhost:5001/api/provider \
  -H "Content-Type: application/json" \
  -d '{
    "provider":    "my-proxy",
    "base_url":    "http://localhost:8888/anthropic/v1",
    "model":       "MiniMax-M3",
    "format":      "anthropic",
    "api_key_env": "MINIMAX_API_KEY",
    "max_tokens":  32768
  }'
```

The registration is persisted to `config.json` under `llm_providers` so it
survives a restart.

### Via `config.json` (persisted from the start)

```json
{
  "llm_providers": {
    "my-proxy": {
      "base_url":    "http://localhost:8888/anthropic/v1",
      "model":       "MiniMax-M3",
      "format":      "anthropic",
      "api_key_env": "MINIMAX_API_KEY",
      "max_tokens":  32768
    }
  }
}
```

### Provider config fields

| Field | Required | Description |
|-------|----------|-------------|
| `base_url` | yes | API endpoint root (e.g. `https://api.minimax.io/anthropic/v1`) |
| `model` | yes | Model ID sent in the request body |
| `format` | yes | Wire format: `anthropic`, `anthropic_native`, or `openai` |
| `api_key_env` | yes* | Environment variable name that holds the API key |
| `api_key` | alt | Inline API key (stored in env; use `api_key_env` for prod) |
| `max_tokens` | no | Max output tokens (default 8096 for a provider registered through the API) |
| `context_window` | no | Context window size in tokens (informational) |
| `thinking_budget` | no | Extended thinking token budget (MiniMax-specific; 0 = off) |

*Either `api_key_env` or `api_key` must be provided for non-built-in providers.

---

## Per-phase provider routing

Route specific pipeline phases to different providers without changing the
global default:

```json
{
  "scout_provider":      "athena",
  "work_provider":       "minimax",
  "plan_provider":       "athena",
  "synthesize_provider": "athena",
  "compaction_provider": "athena"
}
```

A phase with an empty or missing provider key falls back to `llm_provider`.

---

## Fallback providers

`fallback_providers` is the list `rotate_provider()` picks from when an agent
has to stop using its provider.

The default `fallback_providers` is empty, so none of the rotation below happens
unless you set it.

```json
{
  "fallback_providers": ["minimax", "kimi", "claude"]
}
```

When an agent switches (`swarm/llm_utils.py`):
- A loopback provider (for example a local router) refuses connections twice
  in a row: the agent calls the fallback directly for that request.
- A provider keeps answering with empty replies (`[LLM] PROVIDER_FAULT`): the
  agent uses the fallback for the rest of its run.

`rotate_provider()` takes the first entry in `fallback_providers` that is not
the failing provider and is a known provider, preferring one whose
`api_key_env` is set in the environment. The switch is per agent; the
configured `llm_provider` does not change.

A 429 alone does not switch providers. The agent retries with backoff
(7 attempts); when those are used up it writes a `rate_limited_<provider>.flag`
file and the monitor pauses spawning for a cooldown (unless `auto_scale` is on,
which reacts to 429 pressure instead).

`POST /api/provider` moves the new primary to the front of the fallback list.
`fallback_providers` acts as a priority list — put your most capable providers
first.

---

## Quota auto-pause

When `used_percent` reaches `quota_limit_percent` (default 90%), the quota watcher
thread automatically sets `suspended_for_quota=true`, stopping new agent spawns and
SIGSTOPping active agents. It lifts the suspension automatically once usage drops
back below the threshold.

To manually trigger the same paused state without hitting the quota threshold:

```bash
curl -X POST http://localhost:5001/api/auto-mode \
  -H "Content-Type: application/json" \
  -d '{"enabled": true, "suspend": true}'
```

Auto-mode stays enabled but suspended. The quota watcher will resume it
automatically. To fully disable auto-mode (watcher won't auto-resume):

```bash
curl -X POST http://localhost:5001/api/auto-mode \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

**Note:** `quota_limit_percent` applies to MiniMax usage regardless of which
provider (`llm_provider`) is currently active. The quota check always reads
directly from the MiniMax API using `MINIMAX_API_KEY`.

---

## Local fallback on quota exhaustion

When the quota limit is hit (`quota_limit_percent` threshold reached), you can
fall back to a local self-hosted server instead of stopping:

```json
{
  "local_fallback_on_quota": true,
  "llm_providers": {
    "local": {
      "base_url": "http://localhost:10098/v1",
      "model":    "your-local-model",
      "format":   "openai",
      "max_tokens": 32768
    }
  }
}
```

When the quota check fires, the monitor switches new spawns to the first
entry in `fallback_providers` whose `llm_providers.<name>.base_url` starts with
`http://localhost` or `http://127.`, so the local provider must be in that
list (for example `"fallback_providers": ["local"]`). It switches back to the
previous `llm_provider` when quota recovers. With no such entry the swarm
suspends as in [quota auto-pause](#quota-auto-pause).

---

## Quota cutover through shrimp-router (keep running on fallbacks)

Quota auto-pause stops all work at the MiniMax limit. With
[shrimp-router](https://github.com/shrimplabs/shrimp-router) in front of the
providers, the swarm can instead keep agents running and spawning on fallback
subscriptions until MiniMax's window resets:

1. At its `cutover_percent`, the router's MiniMax quota poller skips every
   MiniMax backend and serves each phase from the next backends in its
   routing lists (OpenCode Go, then Mistral, in the setup below).
2. The swarm's quota watcher sees MiniMax over `quota_limit_percent`, but with
   `quota_router_cutover` on it does not suspend or SIGSTOP agents while any
   fallback still has room.
3. Once every fallback is used up too, the swarm suspends and freezes agents
   as in [quota auto-pause](#quota-auto-pause), and resumes them on reset.

### Swarm side

Point the providers at the router (default port 8090) and turn the cutover on:

```json
{
  "llm_provider": "minimax",
  "llm_providers": {
    "minimax": {
      "base_url": "http://localhost:8090/v1",
      "model": "MiniMax-M3.1-Flash",
      "format": "anthropic"
    }
  },
  "quota_limit_percent": 90,
  "quota_router_cutover": true
}
```

Put the fallback keys in the swarm's `.env` as well as the router's. The swarm
only reads usage with them; requests still go through the router:

```bash
MINIMAX_API_KEY=...
OPENCODE_API_KEY=...   # OpenCode Go subscription
MISTRAL_API_KEY=...    # Mistral API key
```

A provider without a key is not treated as a fallback. A fallback whose usage
endpoint cannot be read counts as available, so an outage of that endpoint
never freezes the swarm (the router still sees the provider's real 429s).

`GET /api/provider-usage` shows every keyed provider's windows as percent
**used** with reset times (MiniMax reports percent remaining; it is converted).
The OpenCode Go and Mistral usage routes are undocumented, so a failure is
reported per provider rather than raised.

### Router side

In the router's `config.yaml`, give the MiniMax backend a `cutover_percent`
and list fallbacks after it for each task type and phase:

```yaml
backends:
  minimax:
    base_url: "https://api.minimax.io/anthropic/v1"
    models: ["MiniMax-M3.1-Flash"]
    auth_env: "MINIMAX_API_KEY"  # required: the cutover poller reads usage with this key
    quota:
      window_seconds: 18000
      max_requests: 999999       # the router's own request cap (default 1000); leave the limit to MiniMax's real usage
      cutover_percent: 90        # skip MiniMax at 90% used until the window resets
  opencode-go:
    base_url: "https://opencode.ai/zen/go/v1"
    models: ["deepseek-v4.1-flash"]
    auth_env: "OPENCODE_API_KEY"
    format: "openai"
    session_header: "x-opencode-session"   # Go rejects requests without one
    max_concurrency: 6
  mistral:
    base_url: "https://api.mistral.ai/v1"
    models: ["deepseek-v4-1-flash-1017"]
    auth_env: "MISTRAL_API_KEY"
    format: "openai"
    max_concurrency: 4

routing:
  phase_backends:
    work:       [minimax, opencode-go, mistral]
    synthesize: [minimax, opencode-go, mistral]
```

Each backend may also set `max_inflight` (open requests, streaming included).
Requests beyond it overflow to the next backend instead of queueing, which
keeps a slow local model from stalling every agent.

### Spotting a broken fallback

A misconfigured fallback often answers with empty replies rather than errors.
Agents log `[LLM] EMPTY_REPLY` for each one and `[LLM] PROVIDER_FAULT` after
several in a row (then route around it). `GET /api/health` reports both under
`model_faults`, per provider, phase and backend, for the last hour.

---

## Adaptive flat routing (per-call provider switching)

When `adaptive_flat` is enabled, each LLM call is routed to either a
`fast_provider` (cheap, for read-only tool loops) or a `strong_provider`
(capable, for write/commit loops) — independently of the global `llm_provider`.

```json
{
  "adaptive_flat": true,
  "loop_model_routing": {
    "enabled":         true,
    "fast_provider":   "athena",
    "strong_provider": "minimax"
  }
}
```

See [adaptive-flat.md](adaptive-flat.md) for the full routing decision logic.

---

## Thinking / extended reasoning

MiniMax and Claude support extended thinking (chain-of-thought before
answering). Enable it per task type:

```json
{
  "thinking_task_types":  ["bug", "qa"],
  "thinking_task_budget": 10000
}
```

Tasks whose type is listed get `thinking_task_budget` (default 10000) on the
active provider. Separately, `thinking_enabled` + `thinking_budget` set a
budget on the active provider for every task; `POST /api/thinking` writes
those two keys and `thinking_task_types`.

Budgets are in tokens. `0` disables. High budgets
significantly increase output token usage and worsen rate limits — start at
5000 and measure before raising.

Toggle live:

```bash
# Enable (if thinking_task_types is empty, it is filled with the main
# coding, QA, plan and research types)
curl -X POST http://localhost:5001/api/thinking \
  -H "Content-Type: application/json" \
  -d '{"enabled": true, "budget_tokens": 8000}'

# Disable
curl -X POST http://localhost:5001/api/thinking \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'

# Check
curl http://localhost:5001/api/thinking
```

---

## Viewing all providers

```bash
curl http://localhost:5001/api/providers
```

Returns `{"providers": {...}, "current": "<name>"}`: every registered
provider with its config and `api_key_set` (whether its `api_key_env` is
populated). A key given inline with `api_key` on registration is part of the
config and is not redacted.

---

## Common setups

### Single subscription provider (simplest)

```json
{
  "llm_provider": "minimax"
}
```

`.env`: `MINIMAX_API_KEY=your_key`

### Cheap reads, strong writes (adaptive flat)

```json
{
  "llm_provider": "minimax",
  "adaptive_flat": true,
  "loop_model_routing": {
    "enabled":         true,
    "fast_provider":   "athena",
    "strong_provider": "minimax"
  },
  "llm_providers": {
    "athena": {
      "base_url":    "http://localhost:8888/anthropic/v1",
      "model":       "MiniMax-M3",
      "format":      "anthropic",
      "api_key_env": "MINIMAX_API_KEY",
      "max_tokens":  32768
    }
  }
}
```

### Redundant providers with fallback

```json
{
  "llm_provider":       "minimax",
  "fallback_providers": ["minimax", "kimi", "claude"]
}
```

`.env`: all three API keys set.

### Phase routing — fast scout, strong work

```json
{
  "llm_provider":   "minimax",
  "scout_provider": "athena",
  "work_provider":  "minimax"
}
```

---

## Related

- [Adaptive Flat](adaptive-flat.md) — per-call routing between fast and strong providers
- [Pipeline Configuration](pipeline-configuration.md) — per-phase and per-project provider overrides
- `swarm/provider_utils.py` — `LLM_PROVIDERS` defaults and `TOKEN_PRICING` table
- `swarm/api_config.py` — `/api/provider`, `/api/providers`, `/api/thinking` endpoints
- `swarm/orchestrator.py:rotate_provider()` — fallback choice; `swarm/llm_utils.py` — when an agent switches
- `swarm/provider_usage.py` — per-provider usage (`/api/provider-usage`) and the cutover's fallback check
- `swarm/model_faults.py` — empty-reply detection reported in `/api/health`
