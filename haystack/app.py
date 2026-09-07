from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.responses import PlainTextResponse
import requests
import os
import hmac
import logging
import time
import random

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))
logger = logging.getLogger("haystack")

app = FastAPI()
PROMETHEUS_API = os.getenv("PROMETHEUS_API")

# --------------------------------------------------------------------------- #
# API-key auth for the contextual data endpoint.
#
# If HAYSTACK_API_KEY is set, /metrics/context requires the header
#   X-API-Key: <that value>
# and the agent sends it automatically. If it is unset the endpoint stays open
# (convenient for a local demo) and we log a loud warning so it is never an
# accident in a real deployment. (/metrics stays open for Prometheus scraping.)
# --------------------------------------------------------------------------- #
API_KEY = os.getenv("HAYSTACK_API_KEY") or ""
API_KEY_HEADER = "X-API-Key"

if not API_KEY:
    logger.warning(
        "HAYSTACK_API_KEY is not set - /metrics/context is UNAUTHENTICATED. "
        "Anyone who can reach this port can read it. Set HAYSTACK_API_KEY to "
        "require the %s header.",
        API_KEY_HEADER,
    )


def require_api_key(x_api_key: str = Header(default="", alias=API_KEY_HEADER)):
    if not API_KEY:
        return  # unauthenticated mode; see startup warning
    if not (x_api_key and hmac.compare_digest(x_api_key, API_KEY)):
        raise HTTPException(status_code=401, detail="missing or invalid API key")


# Simple metrics storage for demonstration
metrics_data = {"requests_total": 0, "cpu_usage": 0.0, "memory_usage": 0.0}


def query_prometheus_cpu():
    """Query Prometheus for average container CPU usage.

    Returns a tuple (value, data_source) where data_source is "live" when the
    number came from Prometheus and "simulated" when we fell back to a random
    value. A fallback is always logged at WARNING level so a broken
    service-to-service link can never masquerade as real data.
    """
    query = "avg(rate(container_cpu_usage_seconds_total[2m]))"

    if not PROMETHEUS_API:
        logger.warning("PROMETHEUS_API is not set; serving SIMULATED cpu data")
        return random.uniform(0.1, 0.9), "simulated"

    try:
        resp = requests.get(
            f"{PROMETHEUS_API}/api/v1/query",
            params={"query": query},
            timeout=5,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Prometheus at %s unreachable (%s); serving SIMULATED cpu data", PROMETHEUS_API, exc
        )
        return random.uniform(0.1, 0.9), "simulated"

    # Reachable but unhappy: non-200 status.
    if resp.status_code != 200:
        logger.warning(
            "Prometheus at %s returned HTTP %s; serving SIMULATED cpu data",
            PROMETHEUS_API,
            resp.status_code,
        )
        return random.uniform(0.1, 0.9), "simulated"

    try:
        payload = resp.json()
        result = payload["data"]["result"]
    except (ValueError, requests.RequestException, KeyError, IndexError) as exc:
        logger.warning("Unexpected Prometheus response shape (%s); serving SIMULATED cpu data", exc)
        return random.uniform(0.1, 0.9), "simulated"

    # Empty result array: query is valid but no series matched (e.g. cAdvisor
    # has not produced samples yet). Treat as a real "no load" reading.
    if not result:
        logger.info("Prometheus query returned an empty result set; reporting 0.0 cpu (live)")
        return 0.0, "live"

    try:
        avg_cpu = float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        logger.warning("Could not parse Prometheus sample (%s); serving SIMULATED cpu data", exc)
        return random.uniform(0.1, 0.9), "simulated"

    return avg_cpu, "live"


@app.get("/metrics/context", dependencies=[Depends(require_api_key)])
def metrics_context():
    avg_cpu, data_source = query_prometheus_cpu()

    metrics_data["requests_total"] += 1
    metrics_data["cpu_usage"] = avg_cpu
    metrics_data["memory_usage"] = random.uniform(0.3, 0.8)

    return {
        "avg_cpu_usage": avg_cpu,
        "memory_usage": metrics_data["memory_usage"],
        "data_source": data_source,
        "status": "ok",
        "timestamp": time.time(),
    }


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics():
    """Prometheus-compatible metrics endpoint.

    Served as text/plain: Prometheus 3.x rejects a JSON content type when no
    fallback scrape protocol is configured. Left unauthenticated on purpose:
    Prometheus scrapes this (see prometheus/prometheus.yml) and it only
    exposes coarse counters. If you protect it, add matching `authorization`
    to the scrape job.
    """
    metrics_data["requests_total"] += 1

    return f"""# HELP haystack_requests_total Total number of requests
# TYPE haystack_requests_total counter
haystack_requests_total {metrics_data["requests_total"]}

# HELP haystack_cpu_usage Current CPU usage
# TYPE haystack_cpu_usage gauge
haystack_cpu_usage {metrics_data["cpu_usage"]}

# HELP haystack_memory_usage Current memory usage
# TYPE haystack_memory_usage gauge
haystack_memory_usage {metrics_data["memory_usage"]}
"""


@app.get("/health")
def health_check():
    return {"status": "healthy", "service": "haystack"}
