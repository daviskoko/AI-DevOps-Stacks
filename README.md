# AI-Driven DevOps Stack Starter

A plug-and-play starter pack for building **autonomous DevOps pipelines** — from monitoring to AI-powered optimization.

This stack combines **Prometheus**, **Haystack**, and **agentic AI** (via OpenAI) to create a self-aware, self-healing system that observes, reasons, and acts — all with human-defined policies.

---

## What It Does

- Collects real-time infrastructure metrics with **Prometheus**  
- Interprets context using **Haystack** reasoning API  
- Uses **LLM agents** to detect anomalies and propose fixes  
- Applies scaling or recovery actions with policy guardrails, in one of two modes (below)  
- Notifies engineers via **Slack** and/or email  
- Generates summaries and runbook updates using **Generative AI**

---

## Execution modes

Each action in `agent/policies.yaml` runs in one of two modes:

| Aspect | `local` | `gitops` |
|---|---|---|
| What it does | Runs a command on this host (the hardened executor: dry-run by default, approval gate, per-hour rate limit, command timeout, audit trail) | Opens a **pull request** against your manifests repo; a human merges it and your existing GitOps tool (Argo CD / Flux / pipeline) applies it |
| Touches running infra directly? | Yes | **No** |
| Review step | Optional local approval queue | The PR itself — always a human (or a separate approval workflow) |
| Auto-merge | n/a | **Never** (out of scope by design) |
| Good for | single-host / demo | anything closer to production |

`gitops` is the default when an action omits `mode:`. The shipped demo actions
set `mode: local` so `docker compose up` works with no Git repo configured.
See **[docs/gitops-mode.md](docs/gitops-mode.md)** for the full flow, config,
and fail-closed behavior.

---

## Quick Start

### Prerequisites
- Docker and Docker Compose installed
- OpenAI API key
- (Optional) Slack webhook URL for notifications
- (Optional) Gmail credentials for email notifications

### Setup Instructions

**1. Clone and Navigate**

```bash
git clone git@github.com:daviskoko/ai-devops-stacks.git
```

```bash
cd ai-devops-stacks
```

**2. Configure Environment**

```bash
cp .env.example .env
```
To use Gemini, just set `AI_PROVIDER=gemini` and `GEMINI_API_KEY=your_key` in your `.env` file!

Edit `.env` with your credentials. Before running anywhere other than your own machine:

- **Grafana:** replace the placeholder `GRAFANA_USER` / `GRAFANA_PASSWORD` with
  strong, unique values (never `admin` / `admin`).
- **Haystack API:** set `HAYSTACK_API_KEY` (e.g. `openssl rand -hex 32`) so
  `/metrics/context` isn't world-readable on port 8000. Left unset it stays open
  and logs a warning.
- **Notifications:** `NOTIFY_CHANNELS` selects `slack`, `email`, or both.
- **Gmail / `EMAIL_PASSWORD`:** this is a Gmail **app password** and it sits in
  `.env` in **plaintext**. Use a **dedicated, low-privilege sending account** —
  not your personal or an admin mailbox — with 2FA and only the app password
  scoped to mail sending. **Rotate the app password regularly** (and immediately
  if `.env` is ever exposed); revoke it from the Google Account → Security →
  App passwords screen. Keep `.env` out of version control (it is git-ignored).

See [SECURITY.md](SECURITY.md) for the full threat model and hardening checklist.

#### 3. Lauch the stack**
```bash
docker-compose up -d --build
```

#### 4. Verify Services**

#### Open these URLs in your browser:
- Prometheus Dashboard: http://localhost:9090
- Haystack API: http://localhost:8000/metrics/context
- Check cAdvisor metrics: http://localhost:8080
- Check Node Exporter metrics: http://localhost:9100/metrics
- Access Grafana: http://localhost:3000
- Agent Logs: ```docker-compose logs -f agent```

### What Happens Next?
- The AI agent starts monitoring every 30 seconds
- Prometheus collects container metrics
- Haystack provides contextual analysis
- The agent makes scaling decisions based on CPU usage
- Notifications are sent to your configured channels

---

### Development

Run the test suite and linters locally (the same checks CI runs on every push/PR
via `.github/workflows/ci.yml`):

```bash
pip install -r agent/requirements.txt -r haystack/requirements.txt -r requirements-dev.txt
pytest                # unit tests (all external HTTP/LLM calls are mocked)
ruff check .          # lint
black --check .        # formatting
```

### Self-observability

The agent exposes its own Prometheus metrics on `:8001/metrics`
(`AGENT_METRICS_PORT`) — decisions per action, executions vs dry-runs, approval
queue depth, error count — and Prometheus scrapes them via the `agent` job, so
the watcher is itself watched. Set `LOG_LEVEL` (`DEBUG|INFO|WARNING|ERROR`) to
control log verbosity for the agent and Haystack.

---

### Troubleshooting
- **Agent not starting?** Check your OpenAI API key in `.env`
- **Module import errors?** Restart the containers: `docker-compose down && docker-compose up -d --build`
- **No metrics?** Ensure Docker containers are running: `docker ps`
- **Notifications failing?** Verify Slack/email credentials in `.env`
- **Check logs**: `docker-compose logs -f agent` for detailed error messages

---

## Link to article
- LinkedIn: https://www.linkedin.com/pulse/my-new-ai-devops-stack-from-monitoring-autonomous-godswill-koko-jpdrf

---

## License

MIT — see [LICENSE](LICENSE).

---

## Architecture Overview

┌──────────────────────────┐
│ Prometheus │
│ Collects metrics from │
│ containers & hosts │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ Haystack │
│ Contextualizes metrics │
│ (CPU, memory, latency) │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ AI Agent (LLM) │
│ Analyzes + Decides │
│ Executes scale/recover │
│ Updates runbooks │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ Notifications Layer │
│ Slack / Email / Logs │
└──────────────────────────┘
