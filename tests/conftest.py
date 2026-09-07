"""Shared test setup.

The test suite never touches real services: every outbound HTTP call and every
LLM SDK call is mocked in the individual tests. This file only wires import
paths and sets harmless default env vars so the modules import cleanly without
real API keys.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The service modules use flat imports (``import executor``, ``import app``),
# so put each service directory on sys.path.
for _sub in ("agent", "haystack"):
    _p = str(ROOT / _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Harmless defaults so importing the modules never needs a real credential and
# never reaches out to anything. AI_MODEL resolves to the openai provider
# offline (LiteLLM's static model map); litellm.completion is mocked in tests.
os.environ.setdefault("AI_MODEL", "gpt-4o")
os.environ.setdefault("OPENAI_API_KEY", "test-key-not-real")
os.environ.setdefault("AGENT_DRY_RUN", "true")
os.environ.setdefault("SLACK_WEBHOOK_URL", "")
os.environ.setdefault("NOTIFY_CHANNELS", "slack")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault(
    "AGENT_DB_PATH",
    os.path.join(tempfile.mkdtemp(prefix="aidevops-tests-"), "audit.db"),
)

import pytest  # noqa: E402


@pytest.fixture
def policy_file(tmp_path, monkeypatch):
    """Write a policy YAML into a temp file and point the executor at it."""

    def _write(text):
        p = tmp_path / "policies.yaml"
        p.write_text(text)
        monkeypatch.setenv("AGENT_POLICY_PATH", str(p))
        return p

    return _write


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """Isolated SQLite audit DB per test."""
    db = tmp_path / "audit.db"
    monkeypatch.setenv("AGENT_DB_PATH", str(db))
    return db


DEMO_POLICY = """
backend: demo
rate_limit_per_hour: 4
scale_bounds: {min: 1, max: 10}
target_service: haystack
baseline_replicas: 2
allowed_actions: [scale_up, scale_down, noop]
actions:
  scale_up:   {mode: local, requires_approval: true,  delta: 1,  demo_command: ["echo", "up"]}
  scale_down: {mode: local, requires_approval: true,  delta: -1, demo_command: ["echo", "down"]}
  noop:       {mode: local, requires_approval: false, delta: 0,  demo_command: ["echo", "noop"]}
"""

# Same, but scale_up runs in GitOps mode.
GITOPS_POLICY = DEMO_POLICY.replace("scale_up:   {mode: local,", "scale_up:   {mode: gitops,")
