"""Self-observability for the agent.

The agent watches the infrastructure; this module lets the infrastructure watch
the agent. It defines Prometheus collectors for the agent's own operation and
serves them on a small ``/metrics`` endpoint (AGENT_METRICS_PORT, default 8001)
via ``prometheus_client``.

Import the collectors here and mutate them from the main loop; call
``start_metrics_server()`` once at startup.
"""

import logging
import os
from typing import Optional

from prometheus_client import Counter, Gauge, start_http_server

logger = logging.getLogger("agent.metrics")

DEFAULT_METRICS_PORT = 8001

# Decisions produced by the LLM layer, after guardrails, by action.
decisions_total = Counter(
    "agent_decisions_total",
    "LLM decisions produced by the agent (post-guardrail), by action",
    ["action"],
)

# LLM outputs that were rejected/downgraded to "no action", by reason.
llm_downgrades_total = Counter(
    "agent_llm_downgrades_total",
    "LLM responses downgraded before acting, by reason",
    ["reason"],
)

# Executor outcomes: executed vs dry_run vs awaiting_approval vs rate_limited ...
actions_total = Counter(
    "agent_actions_total",
    "Executor action attempts, by outcome",
    ["outcome"],
)

# Unhandled errors in the polling loop.
errors_total = Counter(
    "agent_errors_total",
    "Unhandled errors in the agent polling loop",
)

# Completed polling cycles.
cycles_total = Counter(
    "agent_cycles_total",
    "Completed agent polling cycles",
)

# Actions currently waiting for a human approval decision.
approval_queue_depth = Gauge(
    "agent_approval_queue_depth",
    "Executor actions awaiting human approval",
)

# 1 for the data source of the most recent metrics sample, 0 for the others.
data_source_active = Gauge(
    "agent_metrics_data_source",
    "Data source of the latest metrics sample (1 = active)",
    ["source"],
)


def set_data_source(source: str) -> None:
    for known in ("live", "simulated", "unknown"):
        data_source_active.labels(source=known).set(1.0 if known == source else 0.0)


def start_metrics_server(port: Optional[int] = None) -> bool:
    """Start the background /metrics HTTP server. Returns True on success."""
    if port is None:
        port = int(os.getenv("AGENT_METRICS_PORT", str(DEFAULT_METRICS_PORT)))
    try:
        start_http_server(port)
    except OSError as exc:
        logger.warning("could not start metrics server on :%d: %s", port, exc)
        return False
    logger.info("agent metrics exposed on :%d/metrics", port)
    return True
