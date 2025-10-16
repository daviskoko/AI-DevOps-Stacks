
from fastapi import FastAPI
import requests, os
import time
import random

app = FastAPI()
PROMETHEUS_API = os.getenv("PROMETHEUS_API")

# Simple metrics storage for demonstration
metrics_data = {
    "requests_total": 0,
    "cpu_usage": 0.0,
    "memory_usage": 0.0
}

@app.get("/metrics/context")
def metrics_context():
    # Simulate getting metrics from Prometheus
    # In a real scenario, this would query actual Prometheus metrics
    query = "avg(rate(container_cpu_usage_seconds_total[2m]))"
    
    try:
        if PROMETHEUS_API:
            response = requests.get(f"{PROMETHEUS_API}/api/v1/query", params={"query": query}).json()
            avg_cpu = float(response["data"]["result"][0]["value"][1]) if response["data"]["result"] else 0.0
        else:
            # Simulate CPU usage for demo purposes
            avg_cpu = random.uniform(0.1, 0.9)
    except:
        # Fallback to simulated data
        avg_cpu = random.uniform(0.1, 0.9)
    
    metrics_data["requests_total"] += 1
    metrics_data["cpu_usage"] = avg_cpu
    metrics_data["memory_usage"] = random.uniform(0.3, 0.8)
    
    return {
        "avg_cpu_usage": avg_cpu, 
        "memory_usage": metrics_data["memory_usage"],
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
