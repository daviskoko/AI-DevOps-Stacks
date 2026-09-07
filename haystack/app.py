
from fastapi import FastAPI
import requests, os
import logging
import time
import random

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("haystack")

app = FastAPI()
PROMETHEUS_API = os.getenv("PROMETHEUS_API")

# Simple metrics storage for demonstration
metrics_data = {
    "requests_total": 0,
    "cpu_usage": 0.0,
    "memory_usage": 0.0
}


def query_prometheus_cpu():
    """Query Prometheus for average container CPU usage.

    Returns a tuple (value, data_source) where data_source is "live" when the
    number came from Prometheus and "simulated" when we fell back to a random
    value. A fallback is always logged at WARNING level so a broken
    service-to-service link can never masquerade as real data.
    """
    query = "avg(rate(container_cpu_usage_seconds_total[2m]))"

    if not PROMETHEUS_API:
        logger.warning(
            "PROMETHEUS_API is not set; serving SIMULATED cpu data")
        return random.uniform(0.1, 0.9), "simulated"

    try:
        resp = requests.get(
            f"{PROMETHEUS_API}/api/v1/query",
            params={"query": query},
            timeout=5,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Prometheus at %s unreachable (%s); serving SIMULATED cpu data",
            PROMETHEUS_API, exc)
        return random.uniform(0.1, 0.9), "simulated"

    # Reachable but unhappy: non-200 status.
    if resp.status_code != 200:
        logger.warning(
            "Prometheus at %s returned HTTP %s; serving SIMULATED cpu data",
            PROMETHEUS_API, resp.status_code)
        return random.uniform(0.1, 0.9), "simulated"

    try:
        payload = resp.json()
        result = payload["data"]["result"]
    except (ValueError, requests.RequestException, KeyError, IndexError) as exc:
        logger.warning(
            "Unexpected Prometheus response shape (%s); serving SIMULATED cpu data",
            exc)
        return random.uniform(0.1, 0.9), "simulated"

    # Empty result array: query is valid but no series matched (e.g. cAdvisor
    # has not produced samples yet). Treat as a real "no load" reading.
    if not result:
        logger.info(
            "Prometheus query returned an empty result set; reporting 0.0 cpu (live)")
        return 0.0, "live"

    try:
        avg_cpu = float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        logger.warning(
            "Could not parse Prometheus sample (%s); serving SIMULATED cpu data",
            exc)
        return random.uniform(0.1, 0.9), "simulated"

    return avg_cpu, "live"


@app.get("/metrics/context")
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
        "timestamp": time.time()
    }

@app.get("/metrics")
def prometheus_metrics():
    """Prometheus-compatible metrics endpoint"""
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
