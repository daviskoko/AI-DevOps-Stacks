"""haystack/app.py: Prometheus fallback logic + API-key guard.

Every ``requests`` call is mocked - the suite never contacts a real Prometheus.
"""

import importlib

import pytest


@pytest.fixture
def app(monkeypatch):
    import app as _app

    importlib.reload(_app)
    monkeypatch.setattr(_app, "PROMETHEUS_API", "http://prometheus:9090")
    return _app


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _result(value):
    return {"data": {"result": [{"value": [0, str(value)]}]}}


# --------------------------------------------------------------------------- #
# query_prometheus_cpu
# --------------------------------------------------------------------------- #
def test_prometheus_up_returns_live_value(app, monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse(_result(0.42)))
    value, source = app.query_prometheus_cpu()
    assert source == "live"
    assert value == pytest.approx(0.42)


def test_prometheus_empty_result_is_live_zero(app, monkeypatch):
    monkeypatch.setattr(
        app.requests,
        "get",
        lambda *a, **k: FakeResponse({"data": {"result": []}}),
    )
    value, source = app.query_prometheus_cpu()
    assert (value, source) == (0.0, "live")


def test_prometheus_unreachable_falls_back_to_simulated(app, monkeypatch):
    def boom(*a, **k):
        raise app.requests.RequestException("connection refused")

    monkeypatch.setattr(app.requests, "get", boom)
    value, source = app.query_prometheus_cpu()
    assert source == "simulated"
    assert 0.0 <= value <= 1.0


def test_prometheus_non_200_falls_back_to_simulated(app, monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse({}, status_code=503))
    _, source = app.query_prometheus_cpu()
    assert source == "simulated"


def test_prometheus_bad_shape_falls_back_to_simulated(app, monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse({"unexpected": True}))
    _, source = app.query_prometheus_cpu()
    assert source == "simulated"


def test_prometheus_api_unset_is_simulated(app, monkeypatch):
    monkeypatch.setattr(app, "PROMETHEUS_API", None)
    _, source = app.query_prometheus_cpu()
    assert source == "simulated"


def test_metrics_context_reports_data_source(app, monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse(_result(0.1)))
    body = app.metrics_context()
    assert body["data_source"] == "live"
    assert body["status"] == "ok"
    assert "avg_cpu_usage" in body


def test_prometheus_metrics_endpoint_is_plaintext(app):
    from fastapi.responses import PlainTextResponse

    route = next(r for r in app.app.routes if getattr(r, "path", None) == "/metrics")
    # Prometheus 3.x rejects a JSON content type on a scrape target.
    assert route.response_class is PlainTextResponse
    assert "haystack_requests_total" in app.prometheus_metrics()


# --------------------------------------------------------------------------- #
# require_api_key
# --------------------------------------------------------------------------- #
def test_api_key_open_when_unset(app, monkeypatch):
    monkeypatch.setattr(app, "API_KEY", "")
    assert app.require_api_key("") is None  # no exception


def test_api_key_enforced_when_set(app, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(app, "API_KEY", "s3cr3t")
    assert app.require_api_key("s3cr3t") is None
    with pytest.raises(HTTPException):
        app.require_api_key("")
    with pytest.raises(HTTPException):
        app.require_api_key("wrong")
