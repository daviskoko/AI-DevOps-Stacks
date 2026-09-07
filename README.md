# AI-DevOps-Stacks

<!-- These badges assume the repo lives at github.com/daviskoko/AI-DevOps-Stacks.
     Update the owner/repo if you fork it. -->
[![CI](https://github.com/daviskoko/AI-DevOps-Stacks/actions/workflows/ci.yml/badge.svg)](https://github.com/daviskoko/AI-DevOps-Stacks/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Docker Compose v2](https://img.shields.io/badge/Docker%20Compose-v2-2496ED.svg)

**Every change this agent proposes starts as a dry run: it records what it would
do and the reasoning behind it, and changes nothing.** Before it can run a real
command it needs your approval, and once it runs, the command, its output, and
the model's reasoning all land in a local audit log you can read back.

AI-DevOps-Stacks is a small, self-hostable stack — Prometheus for metrics, a
lightweight context service, and an LLM decision loop — that watches your
containers and decides whether to scale a service up or down. You bring the
metrics stack; it adds a reviewable decision layer on top.

> If you want a fully autonomous agent that changes infrastructure directly with
> no review step, this isn't that. If you want to see how an LLM-driven decision
> layer can be built safely on top of your existing metrics stack, start here.

<!-- TODO: capture a short demo and drop it in docs/media/ (one GIF is ideal;
     three stills also work). It should show, in order:
       1. a CPU spike on the Grafana dashboard
       2. the agent's Slack message with its action, confidence, and reasoning
       3. the approval prompt (CLI) OR a GitOps pull request the agent opened -->
<p align="center">
  <img src="docs/media/demo.gif" alt="A CPU spike, the agent's Slack message with its reasoning, and the approval prompt / pull request it produced" width="760">
</p>

---

## Why this exists

Most "AI for infrastructure" demos wire a model straight to a shell or a cluster
client and let it run. That is a fast way to a good screenshot and a bad
afternoon. This project starts from the opposite assumption: on day one you do
not want a model executing changes against real infrastructure. So every action
climbs an explicit **trust ladder**, and you move a service up a rung only when
you have seen enough to trust it:

1. **Simulated data** — if the agent can't reach real metrics it says so
   (`data_source: "simulated"`), so a fallback is never mistaken for the real thing.
2. **Dry run** (the default) — the agent logs the exact command or pull request
   it *would* produce, and does nothing.
3. **Approval-gated local execution** — the agent runs the command on this host,
   but only after you approve that specific action from the command line.
4. **GitOps pull request** — the agent doesn't touch the running system at all;
   it opens a PR against your manifests repo for a human to review and merge.
5. **Unattended execution** — only if you turn it on, per action, once you trust it.

---

## Try it in a minute (no API key)

You do **not** need any LLM API key, a `.env` file, or any credentials to see
the shape of the project.

```bash
git clone git@github.com:daviskoko/AI-DevOps-Stacks.git
cd AI-DevOps-Stacks
docker compose up -d --build
```

Then open:

| URL | What you see |
|---|---|
| <http://localhost:8000/metrics/context> | the snapshot the agent would receive, tagged `"live"` or `"simulated"` |
| <http://localhost:3000> | Grafana (metrics dashboards; login `admin` / `admin` when you start with no `.env`) |
| <http://localhost:9090> | Prometheus |
| <http://localhost:8080> | cAdvisor (per-container metrics) |

This brings up the metrics stack (Prometheus, cAdvisor, Grafana) and the context
service. The **`agent` container will restart-loop** until you set `AI_MODEL`
and its API key in `.env` — that's expected; everything else runs fine without
one. To see the agent make decisions, do the full setup below. A free-tier key
from any supported provider is enough.

---

## How decisions get made

One cycle, end to end.

**1. The context service hands the agent a snapshot** (`GET /metrics/context`):

```json
{
  "avg_cpu_usage": 0.91,
  "memory_usage": 0.63,
  "data_source": "live",
  "status": "ok",
  "timestamp": 1788797467.79
}
```

**2. The model must reply with this exact shape** (validated against a schema;
anything else, or `confidence` below the threshold, is treated as "no action"
with a logged reason):

```json
{
  "action": "scale_up",
  "confidence": 0.82,
  "reasoning": "avg CPU has sat near 0.9 for the last few cycles, above the 0.85 target; one more replica should bring it down"
}
```

**3. Guardrails run before anything happens:** `confidence` must clear the
threshold (0.6 by default); the same action must repeat for 2 consecutive cycles
(so a metric flapping around a threshold doesn't flap the agent); a 5-minute
cooldown follows any action; and the replica count is clamped in code to a
configured range (1–10 by default), never trusted from the model.

**4. What happens next depends on the action's `mode` in `agent/policies.yaml`:**

- **Dry run** (default, `AGENT_DRY_RUN=true`): logs
  `[DRY RUN] would execute: docker compose up -d --scale haystack=3 haystack`,
  writes an audit row, and sends one Slack line with the reasoning. Nothing changes.
- **`mode: local`**: writes a pending approval and Slack posts
  *"Action `scale_up` needs approval (id `ap_1a2b3c4d`)"*. You run
  `python agent/approvals.py approve ap_1a2b3c4d --by you`. The agent then runs
  the command, recording its exit code and output in the audit log. Capped at 4
  real actions/hour; killed if it runs past its timeout; approvals expire after
  an hour.
- **`mode: gitops`**: the agent clones your manifests repo, bumps
  `spec.replicas: 2 → 3` in the one file (comments and formatting preserved),
  commits to a branch `agent/scale-haystack-<timestamp>`, and opens a pull
  request whose body carries the metrics snapshot above, the reasoning, the
  confidence score, and a link to the audit entry. It posts the PR link to
  Slack. A human merges; your existing GitOps tool (Argo CD, Flux, a pipeline)
  applies it. **The agent never merges.**

**See it for real:** `python agent/audit.py recent` prints every decision with
its mode, reasoning, outcome, and the **model that produced it** — so "which
model told it to scale up at 3am" is answerable from the audit trail, not just
the logs. (`--model <name>` filters by it.)

---

## What it monitors and does

- Collects container metrics with **Prometheus** + **cAdvisor** + **node-exporter**.
- A small **context service** (`haystack/`) reads one signal from Prometheus —
  average container CPU today — and returns it as a compact snapshot tagged
  `live` or `simulated`. (Memory in the snapshot is currently a placeholder; see
  [Roadmap](#roadmap).)
- An **LLM decision loop** (`agent/`) polls that snapshot every 30 seconds and
  returns a structured `scale_up` / `scale_down` / `ok` decision with a
  confidence score and a reasoning string. Provider is a one-line config choice
  (OpenAI, Anthropic Claude, Gemini, DeepSeek, or a local Ollama model) through
  a single code path — see the table under [Full setup](#full-setup-with-a-model-key).
- Acts on the decision through the trust ladder above, and **notifies** Slack
  and/or email — only when the action or data source changes, or once an hour,
  so it doesn't flood a channel.
- Exposes **its own** Prometheus metrics (`:8001/metrics`) so the thing watching
  your infra is itself observable.

---

## Execution modes: local vs GitOps

Every action in `agent/policies.yaml` runs in one of two modes.

| Aspect | `local` | `gitops` |
|---|---|---|
| What it does | Runs a command on this host, behind: dry-run default, approval, 4/hour rate limit, command timeout, audit log | Opens a **pull request** against your manifests repo; a human merges it and your GitOps tool applies it |
| Touches running infra directly? | Yes | **No** |
| Review step | Approve the specific action from the CLI | The PR review itself — always a human |
| Auto-merge | n/a | **Never** — out of scope by design |
| Good for | a single host, or a demo | anything closer to production |

`gitops` is the default when an action omits `mode:`. The shipped demo actions
set `mode: local` so `docker compose up` works with no Git repo configured. Full
flow, config, and fail-closed behavior: **[docs/gitops-mode.md](docs/gitops-mode.md)**.

---

## Full setup (with a model key)

**1. Configure**

```bash
cp .env.example .env
```

**Pick a model.** `AI_MODEL` decides the provider (one code path, via LiteLLM);
set only the key that model needs. If `AI_MODEL` is unset or LiteLLM doesn't
recognize it, the agent exits at startup with a clear error — it never guesses a
default that might not match the key you set.

| Provider | Example `AI_MODEL` | Env var it needs | Note |
|---|---|---|---|
| OpenAI | `gpt-4o` | `OPENAI_API_KEY` | bare model string = OpenAI |
| Anthropic Claude | `anthropic/claude-sonnet-4-5` | `ANTHROPIC_API_KEY` | uses a forced tool call for reliable JSON (automatic; override with `AI_STRUCTURED_MODE`) |
| Google Gemini | `gemini/gemini-2.0-flash` | `GEMINI_API_KEY` | — |
| DeepSeek | `deepseek/deepseek-chat` | `DEEPSEEK_API_KEY` | — |
| Local (Ollama) | `ollama/llama3` | none | `ollama pull llama3` first; set `OLLAMA_API_BASE` to the **Docker host** (`http://host.docker.internal:11434` on Mac/Windows, the host's LAN IP on Linux) — **not** `localhost` |

`AI_FALLBACK_MODEL` (optional) is tried once if the primary model fails after
its retries; `python agent/audit.py recent` shows a `model` column so you can
see which model actually produced each decision that was acted on.

Every other value is optional. Notable ones:

- `AGENT_DRY_RUN` — **`true` by default.** Leave it until you've read
  `agent/policies.yaml`. Setting it `false` is what arms real execution.
- `NOTIFY_CHANNELS` — `slack`, `email`, or both.
- `GITOPS_*` — only needed for `mode: gitops` (repo URL, base branch, manifest
  path, and a token scoped to **pull-request + contents write on that one
  repo**, nothing broader).

Before running anywhere other than your own machine, also set a real
`GRAFANA_USER` / `GRAFANA_PASSWORD` (never `admin`/`admin`) and a
`HAYSTACK_API_KEY` so `/metrics/context` isn't open on port 8000. If you use
email, `EMAIL_PASSWORD` is a Gmail **app password** stored in plaintext — use a
dedicated low-privilege sending account and rotate it. Full threat model and
checklist: **[SECURITY.md](SECURITY.md)**.

**2. Launch**

```bash
docker compose up -d --build
```

**3. Watch it work**

```bash
docker compose logs -f agent          # decisions + reasoning as they happen
python agent/audit.py recent          # the decision/audit history
python agent/approvals.py list        # anything waiting for your approval
```

---

## Development

Same checks CI runs on every push/PR (`.github/workflows/ci.yml`):

```bash
pip install -r agent/requirements.txt -r haystack/requirements.txt -r requirements-dev.txt
pytest               # unit tests — all external HTTP/LLM calls are mocked
ruff check .         # lint
black --check .       # formatting
```

---

## Self-observability

The agent exposes its own Prometheus metrics on `:8001/metrics`
(`AGENT_METRICS_PORT`) — decisions per action, dry-runs vs executions, approval
queue depth, error count — and Prometheus scrapes them via the `agent` job. Set
`LOG_LEVEL` (`DEBUG` / `INFO` / `WARNING` / `ERROR`) for the agent and the
context service.

---

## Architecture

Implementation detail, once the behavior above makes sense.

```text
Prometheus ──► context service ─────► agent (LLM decision loop, every 30s)
(container      (/metrics/context:      │
 metrics via     one CPU snapshot,      ├─ dry run  → log + audit row, no change
 cAdvisor +      tagged live |          ├─ local    → approve via CLI → run command → audit
 node-exporter)  simulated)             └─ gitops   → open PR → human merges → Argo CD / Flux applies

                                        ├─► Slack / email   (on change, or hourly)
                                        └─► :8001/metrics   (the agent's own metrics)
```

- `prometheus/`, `grafana/` — metrics collection and dashboards
- `haystack/` — the context service (FastAPI)
- `agent/` — the decision loop, policy-guarded executor, GitOps executor,
  approval queue, and SQLite audit log

---

## Roadmap

Rough near-term direction (not commitments):

- **Kubernetes HPA backend** — a third executor backend alongside `docker` and
  the demo one, for `mode: local` on a cluster.
- **Richer metric context** — real memory, request rate, and latency in the
  snapshot the agent reasons over, not just CPU.
- **Multi-service policies** — per-service `target_service` and bounds instead
  of one service at a time.
- **Cost-aware scaling** — factor instance/pod cost into the decision, not only
  utilization.
- **LLM-call cost guardrail** — cap or alert on model spend; the 30-second loop
  multiplies per-call cost, and models vary ~10–100x.
- **Guardrailed auto-merge for GitOps** — a separate, clearly-labeled opt-in
  with its own required checks and allow-list, never bundled into the base flow.

---

## Troubleshooting

- **`agent` container keeps restarting** — it needs a valid `AI_MODEL` and the
  matching API key in `.env`. On a bad or missing `AI_MODEL` it exits with a
  clear error — check `docker compose logs agent`. The rest of the stack runs
  without one.
- **`/metrics/context` always says `"simulated"`** — the context service can't
  reach Prometheus. Check `PROMETHEUS_API` and that the `prometheus` container
  is healthy.
- **No decisions in the logs** — confirm the agent container is up
  (`docker compose ps`) and that a model key is set.
- **Nothing ever executes** — that's the default. `AGENT_DRY_RUN=true` logs
  intent only; set it `false` and (for `mode: local`) approve the action.
- **Detail** — `docker compose logs -f agent`.

---

## Links

- Article: <https://www.linkedin.com/pulse/my-new-ai-devops-stack-from-monitoring-autonomous-godswill-koko-jpdrf>
- License: [MIT](LICENSE)
