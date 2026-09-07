"""agent.py: structured-decision parsing + validation.

The LLM call itself (``_llm_raw``) is always monkeypatched - no OpenAI/Gemini
traffic. ``time.sleep`` is patched so retry backoff does not slow the suite.
"""

import importlib

import pytest


@pytest.fixture
def agent(monkeypatch):
    import agent as _agent

    importlib.reload(_agent)
    monkeypatch.setattr(_agent.time, "sleep", lambda *_a, **_k: None)
    return _agent


def _decide(agent, raw):
    agent._llm_raw = lambda metrics, history: raw
    return agent.get_llm_decision({"data_source": "live"}, [])


# --------------------------------------------------------------------------- #
# valid / invalid JSON
# --------------------------------------------------------------------------- #
def test_valid_json_passes_through(agent):
    d = _decide(agent, '{"action":"scale_up","confidence":0.9,"reasoning":"cpu hot"}')
    assert d["action"] == "scale_up"
    assert d["downgrade"] is None
    assert d["confidence"] == pytest.approx(0.9)


def test_fenced_json_is_tolerated(agent):
    d = _decide(agent, '```json\n{"action":"scale_down","confidence":0.8,"reasoning":"x"}\n```')
    assert d["action"] == "scale_down"
    assert d["downgrade"] is None


def test_free_text_is_schema_failure(agent):
    d = _decide(agent, "we should NOT scale up right now")
    assert d["action"] == "ok"
    assert d["downgrade"] == "schema_failure"


def test_missing_required_key_is_schema_failure(agent):
    d = _decide(agent, '{"action":"scale_up"}')
    assert d["action"] == "ok"
    assert d["downgrade"] == "schema_failure"


def test_confidence_out_of_range_is_schema_failure(agent):
    d = _decide(agent, '{"action":"scale_up","confidence":1.7,"reasoning":"y"}')
    assert d["action"] == "ok"
    assert d["downgrade"] == "schema_failure"


# --------------------------------------------------------------------------- #
# out-of-enum action / low confidence
# --------------------------------------------------------------------------- #
def test_out_of_enum_action_is_downgraded(agent):
    d = _decide(agent, '{"action":"explode","confidence":0.95,"reasoning":"boom"}')
    assert d["action"] == "ok"
    assert d["downgrade"] == "out_of_enum"


def test_low_confidence_is_downgraded_distinctly(agent):
    d = _decide(agent, '{"action":"scale_down","confidence":0.4,"reasoning":"maybe"}')
    assert d["action"] == "ok"
    assert d["downgrade"] == "low_confidence"


def test_low_confidence_only_blocks_non_ok(agent):
    d = _decide(agent, '{"action":"ok","confidence":0.1,"reasoning":"calm"}')
    assert d["action"] == "ok"
    assert d["downgrade"] is None


def test_llm_exception_becomes_llm_error(agent):
    calls = {"n": 0}

    def boom(metrics, history):
        calls["n"] += 1
        raise RuntimeError("429 rate limit")

    agent._llm_raw = boom
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "ok"
    assert d["downgrade"] == "llm_error"
    assert calls["n"] == agent.MAX_RETRIES  # retried, then gave up


# --------------------------------------------------------------------------- #
# hysteresis helpers
# --------------------------------------------------------------------------- #
def _hist(*actions):
    from collections import deque

    dq = deque(maxlen=8)
    for a in actions:
        dq.append({"guarded_action": a})
    return dq


def test_hysteresis_needs_consecutive_matching_non_ok(agent):
    assert agent.hysteresis_satisfied(_hist("scale_up")) is False
    assert agent.hysteresis_satisfied(_hist("scale_up", "scale_up")) is True
    assert agent.hysteresis_satisfied(_hist("scale_up", "scale_down")) is False
    assert agent.hysteresis_satisfied(_hist("ok", "ok")) is False


def test_trailing_run_counts_streak(agent):
    assert agent._trailing_run(_hist("ok", "scale_up")) == 1
    assert agent._trailing_run(_hist("scale_up", "scale_up", "scale_up")) == 3
