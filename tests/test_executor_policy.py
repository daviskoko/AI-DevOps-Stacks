"""executor.py: policy loading + action permission checks."""

import importlib

import pytest

from conftest import DEMO_POLICY, GITOPS_POLICY


@pytest.fixture
def executor(monkeypatch):
    """Fresh executor module with notifications stubbed out."""
    import executor as _executor

    importlib.reload(_executor)
    monkeypatch.setattr(_executor, "notify", lambda *a, **k: None)
    return _executor


# --------------------------------------------------------------------------- #
# load_policies
# --------------------------------------------------------------------------- #
def test_load_valid_policy(executor, policy_file):
    policy_file(DEMO_POLICY)
    policy = executor.load_policies()
    assert policy["backend"] == "demo"
    assert policy["allowed_actions"] == ["scale_up", "scale_down", "noop"]


def test_missing_policy_file_raises(executor, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_POLICY_PATH", str(tmp_path / "nope.yaml"))
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_malformed_yaml_raises(executor, policy_file):
    policy_file("this: [is, not: valid")
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_policy_not_a_mapping_raises(executor, policy_file):
    policy_file("- just\n- a\n- list\n")
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_empty_allowed_actions_raises(executor, policy_file):
    policy_file("backend: demo\nallowed_actions: []\nactions: {}\n")
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_unknown_backend_raises(executor, policy_file):
    policy_file(DEMO_POLICY.replace("backend: demo", "backend: kubernetes"))
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_allowed_action_without_config_block_raises(executor, policy_file):
    policy_file("backend: demo\n" "allowed_actions: [scale_up]\n" "actions: {}\n")
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


def test_collapsed_scale_bounds_raise(executor, policy_file):
    policy_file(DEMO_POLICY.replace("{min: 1, max: 10}", "{min: 9, max: 2}"))
    with pytest.raises(executor.PolicyError):
        executor.load_policies()


# --------------------------------------------------------------------------- #
# execute_action: permission + fail-closed behavior
# --------------------------------------------------------------------------- #
def test_malformed_policy_fails_closed(executor, policy_file, fresh_db):
    policy_file("this: [is, not: valid")
    result = executor.execute_action("scale_up")
    assert result.outcome == "error"
    assert result.command == []  # nothing was built or run


def test_missing_policy_fails_closed(executor, monkeypatch, tmp_path, fresh_db):
    monkeypatch.setenv("AGENT_POLICY_PATH", str(tmp_path / "nope.yaml"))
    result = executor.execute_action("scale_up")
    assert result.outcome == "error"


def test_disallowed_action_is_blocked(executor, policy_file, fresh_db):
    policy_file(DEMO_POLICY)
    result = executor.execute_action("rm_rf_everything")
    assert result.outcome == "blocked_policy"
    assert result.mode == "none"


def test_disallowed_action_records_audit_row_and_runs_nothing(executor, policy_file, fresh_db):
    policy_file(DEMO_POLICY)
    import audit

    importlib.reload(audit)
    executor.execute_action("something_evil")
    rows = audit.recent_executions(limit=5)
    assert rows and rows[0]["outcome"] == "blocked_policy"
    assert rows[0]["command"] is None


def test_allowed_action_dry_run_does_not_execute(executor, policy_file, fresh_db, monkeypatch):
    monkeypatch.setenv("AGENT_DRY_RUN", "true")
    policy_file(DEMO_POLICY)
    result = executor.execute_action("noop")
    assert result.outcome == "dry_run"
    assert result.mode == "dry_run"
    assert result.exit_code is None


def test_requires_approval_defaults_true_for_non_noop(executor, policy_file):
    policy_file(DEMO_POLICY)
    policy = executor.load_policies()
    # field present -> honored
    assert executor._requires_approval("scale_up", policy["actions"]["scale_up"]) is True
    # field absent on a non-noop -> defaults True
    assert executor._requires_approval("scale_up", {}) is True
    # a no-op may default to False
    assert executor._requires_approval("noop", {}) is False


def test_scale_quantity_clamped_by_code_bounds(executor, policy_file, fresh_db, monkeypatch):
    monkeypatch.setenv("AGENT_DRY_RUN", "true")
    policy_file(DEMO_POLICY.replace("backend: demo", "backend: docker"))
    over = executor.execute_action("scale_up", quantity=999)
    assert over.quantity == 10  # policy max
    under = executor.execute_action("scale_down", quantity=-5)
    assert under.quantity == 1  # floor


# --------------------------------------------------------------------------- #
# mode: local | gitops  (dispatch + fail-closed)
# --------------------------------------------------------------------------- #
def test_invalid_mode_in_policy_fails_closed(executor, policy_file, fresh_db):
    policy_file(DEMO_POLICY.replace("mode: local, requires_approval: false", "mode: sideways"))
    result = executor.execute_action("noop")
    assert result.outcome == "error"


def test_gitops_mode_dispatches_and_dry_runs(executor, policy_file, fresh_db, monkeypatch):
    monkeypatch.setenv("AGENT_DRY_RUN", "true")
    policy_file(GITOPS_POLICY)
    result = executor.execute_action("scale_up", context={"audit_ref": "dec-xyz"})
    assert result.outcome == "dry_run"
    assert result.mode == "gitops"  # went down the GitOps path, not local


def test_gitops_mode_without_config_fails_closed(executor, policy_file, fresh_db, monkeypatch):
    # armed (not dry-run) but GITOPS_* unset -> propose_change preflight fails
    monkeypatch.setenv("AGENT_DRY_RUN", "false")
    for var in ("GITOPS_REPO_URL", "GITOPS_MANIFEST_PATH", "GITHUB_TOKEN", "GITLAB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(executor, "notify", lambda *a, **k: None)
    policy_file(GITOPS_POLICY)
    result = executor.execute_action("scale_up")
    assert result.outcome == "error"
    assert result.mode == "gitops"


def test_local_mode_still_works_intact(executor, policy_file, fresh_db, monkeypatch):
    monkeypatch.setenv("AGENT_DRY_RUN", "true")
    policy_file(DEMO_POLICY)
    result = executor.execute_action("noop")
    assert result.outcome == "dry_run"
    assert result.mode == "dry_run"
    assert result.command == ["echo", "noop"]
