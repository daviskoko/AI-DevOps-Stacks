"""agent.py: structured-decision parsing/validation + the LiteLLM layer.

No provider SDKs and no network: ``litellm.completion`` is mocked directly, or
the ``_llm_raw`` seam is stubbed for the parsing tests. ``time.sleep`` is
patched so retry backoff does not slow the suite.
"""

import importlib
import types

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


def _completion(content=None, tool_arguments=None, model="mock-model"):
    """Build an object shaped like litellm.completion()'s return value."""
    if tool_arguments is not None:
        fn = types.SimpleNamespace(arguments=tool_arguments)
        msg = types.SimpleNamespace(content=None, tool_calls=[types.SimpleNamespace(function=fn)])
    else:
        msg = types.SimpleNamespace(content=content, tool_calls=None)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)], model=model)


_GOOD = '{"action":"scale_up","confidence":0.9,"reasoning":"cpu hot"}'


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


# --------------------------------------------------------------------------- #
# LiteLLM layer: both structured-output mechanisms, via a mocked
# litellm.completion (never a provider SDK).
# --------------------------------------------------------------------------- #
def test_json_mode_path_parses_message_content(agent, monkeypatch):
    monkeypatch.setattr(agent.PRIMARY, "structured_mode", "json_object")
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return _completion(content=_GOOD, model=kw["model"])

    monkeypatch.setattr(agent.litellm, "completion", fake)
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "scale_up" and d["downgrade"] is None
    assert d["model"] == agent.PRIMARY.model
    assert seen["response_format"] == {"type": "json_object"}
    assert "tools" not in seen


def test_tool_call_path_parses_tool_arguments(agent, monkeypatch):
    monkeypatch.setattr(agent.PRIMARY, "structured_mode", "tool_call")
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return _completion(tool_arguments=_GOOD, model=kw["model"])

    monkeypatch.setattr(agent.litellm, "completion", fake)
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "scale_up" and d["downgrade"] is None
    assert "response_format" not in seen
    assert seen["tool_choice"]["function"]["name"] == "report_decision"
    assert seen["tools"][0]["function"]["name"] == "report_decision"


def test_tool_call_malformed_arguments_is_schema_failure(agent, monkeypatch):
    monkeypatch.setattr(agent.PRIMARY, "structured_mode", "tool_call")
    monkeypatch.setattr(
        agent.litellm, "completion", lambda **kw: _completion(tool_arguments="not json")
    )
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "ok" and d["downgrade"] == "schema_failure"


# --------------------------------------------------------------------------- #
# Fallback model (item 5)
# --------------------------------------------------------------------------- #
def _cfg(agent, model):
    return agent.ModelCfg(model=model, provider="openai", structured_mode="json_object", extra={})


def test_fallback_used_once_when_primary_fails(agent, monkeypatch):
    monkeypatch.setattr(agent, "FALLBACK", _cfg(agent, "backup-model"))
    calls = []

    def fake(**kw):
        calls.append(kw["model"])
        if kw["model"] == agent.PRIMARY.model:
            raise RuntimeError("primary down")
        return _completion(content='{"action":"ok","confidence":0.9,"reasoning":"fine"}')

    monkeypatch.setattr(agent.litellm, "completion", fake)
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "ok" and d["downgrade"] is None
    assert d["model"] == "backup-model"  # audit trail learns which model decided
    assert calls.count(agent.PRIMARY.model) == agent.MAX_RETRIES  # retried primary
    assert calls.count("backup-model") == 1  # fallback tried exactly once


def test_both_models_failing_is_llm_error(agent, monkeypatch):
    monkeypatch.setattr(agent, "FALLBACK", _cfg(agent, "backup-model"))

    def boom(**kw):
        raise RuntimeError("everything is down")

    monkeypatch.setattr(agent.litellm, "completion", boom)
    d = agent.get_llm_decision({"data_source": "live"}, [])
    assert d["action"] == "ok" and d["downgrade"] == "llm_error"
    assert d["model"] is None


# --------------------------------------------------------------------------- #
# Startup validation (item 8) - fail fast, never a silent default
# --------------------------------------------------------------------------- #
def test_unrecognized_model_fails_fast(agent):
    with pytest.raises(agent.ModelConfigError):
        agent._resolve_model("totally-bogus-model-xyz", role="test")


def test_missing_model_fails_fast(agent):
    with pytest.raises(agent.ModelConfigError, match="AI_MODEL is required"):
        agent._resolve_model("", role="test")


def test_ollama_requires_api_base(agent, monkeypatch):
    monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    with pytest.raises(agent.ModelConfigError, match="OLLAMA_API_BASE"):
        agent._resolve_model("ollama/llama3", role="test")


def test_missing_provider_key_fails_fast(agent, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(agent.ModelConfigError, match="DEEPSEEK_API_KEY"):
        agent._resolve_model("deepseek/deepseek-chat", role="test")


def test_provider_label_is_derived_from_model_string(agent, monkeypatch):
    # AI_MODEL=gpt-4o (conftest) -> provider label "openai", derived, not read from env.
    assert agent.PRIMARY.provider == "openai"
    assert agent.AI_PROVIDER == "openai"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    anth = agent._resolve_model("anthropic/claude-sonnet-4-5", role="t")
    assert anth.provider == "anthropic"
    assert anth.structured_mode == "tool_call"  # auto -> tool call for Anthropic
