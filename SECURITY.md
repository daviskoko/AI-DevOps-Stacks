# Security Model

## What this project is

AI-DevOps-Stacks is a **starter / demo** for an autonomous DevOps loop:
Prometheus collects metrics, a Haystack service adds context, an LLM agent
decides whether to scale, and an executor can carry that decision out. It is
built to run on a single machine (Docker Compose) for evaluation and learning.

**As shipped it is not hardened for a shared network or the public internet.**
The defaults favour "works on first run" over "safe by default"; the checklist
below is what to change before running it anywhere else.

## What it does NOT protect against (as-is)

- **Unauthenticated internal APIs.** By default the compose file publishes
  Prometheus (`9090`), cAdvisor (`8080`), node-exporter (`9100`) and Grafana
  (`3000`) on the host with no authentication in front of them, and Haystack
  (`8000`) exposes `/metrics/context` with no auth unless `HAYSTACK_API_KEY`
  is set. Anyone who can reach those ports can read the data (and, for
  Grafana with default creds, administer it).
- **LLM output driving command execution.** The agent asks an LLM whether to
  `scale_up` / `scale_down`, and the executor can run a real command for that
  decision. A wrong model output, a prompt-injection via metric labels, or a
  compromised model endpoint can therefore *attempt* an infrastructure
  action. This is constrained (see below) but not eliminated.
- **Secrets in plaintext.** API keys, the Slack webhook and the Gmail app
  password live in `.env` in cleartext. There is no secret manager, no
  encryption at rest, and secrets are passed to containers as environment
  variables (visible to anyone who can `docker inspect` / exec).
- **No transport security.** All service-to-service and browser traffic is
  plain HTTP. There is no TLS, and no network policy isolating the compose
  network from the host.
- **Docker access when the `docker` backend is enabled.** Running real scaling
  means giving the agent container the Docker socket, which is effectively
  root on the host. The default `demo` backend does not do this.
- **Supply chain / dependency integrity.** Python deps are installed
  unpinned-by-hash from PyPI at build time; base images are pinned by tag, not
  digest.
- **Multi-tenant / abuse concerns.** No rate limiting on the HTTP APIs, no
  audit of who queried what, no RBAC.

## What it does provide

- **Dry-run by default.** `AGENT_DRY_RUN` defaults to `true` (even if unset):
  the executor logs the command it *would* run and executes nothing.
- **Policy guardrails.** `agent/policies.yaml` is an allow-list; unknown
  actions are refused. A missing/malformed policy fails closed.
- **Human approval gate.** Actions marked `requires_approval` (the default for
  anything that isn't a no-op) are queued and only run after explicit
  approval via `agent/approvals.py`.
- **Rate limit + hard bounds.** A per-hour cap on executed actions and
  in-code min/max clamps on any scale quantity, independent of what the LLM
  or the policy file asks for.
- **Audit trail.** Every attempt (dry-run or live, with approver, command,
  exit code, output) is written to a local SQLite DB; see
  `python agent/audit.py recent`.
- **Optional API key** on `/metrics/context` (`HAYSTACK_API_KEY`).
- **Honest data source labelling.** `/metrics/context` reports
  `data_source: live | simulated` so simulated fallback data is never
  mistaken for real metrics.
- **Validated, structured LLM output.** The decision must be JSON matching a
  schema; anything else becomes "no action" with a logged reason.

## Hardening checklist

Before running outside a trusted local machine:

1. **Grafana:** set strong unique `GRAFANA_USER` / `GRAFANA_PASSWORD`
   (never `admin`/`admin`); prefer injecting them from a secret manager.
2. **Haystack:** set `HAYSTACK_API_KEY` (`openssl rand -hex 32`).
3. **Ports:** do not publish `9090` / `8080` / `9100` / `3000` / `8000` to
   untrusted networks. Put anything that must be reachable behind a reverse
   proxy that terminates TLS and enforces auth.
4. **Secrets:** move `.env` values into a real secret store; rotate anything
   that has ever been committed or shared. Keep `.env` out of git (it is
   git-ignored).
5. **Email:** use a dedicated, low-privilege Gmail sending account with 2FA;
   the `EMAIL_PASSWORD` is an *app password* — rotate it regularly and revoke
   it immediately if `.env` is exposed.
6. **Executor:** keep `AGENT_DRY_RUN=true` until you have reviewed
   `agent/policies.yaml`; keep `requires_approval: true` on real actions;
   review the rate limit and scale bounds. Only enable the `docker` backend
   (and mount the Docker socket) when you accept that it is host-root access.
7. **Review the agent loop's trust in metric content** if you scrape targets
   you do not control (labels/values flow into the LLM prompt).

## Reporting

This is a demo project with no formal security process. If you find an issue,
open a GitHub issue describing it (omit any real secrets from the report).
