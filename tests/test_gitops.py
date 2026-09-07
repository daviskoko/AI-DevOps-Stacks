"""agent/gitops.py: manifest editing + fail-closed behavior + PR orchestration.

git and the GitHub/GitLab API are stubbed - the suite never runs `git` against
a network or calls a real API.
"""

import importlib
import types
from subprocess import CalledProcessError

import pytest


@pytest.fixture
def gitops(monkeypatch):
    monkeypatch.setenv("GITOPS_REPO_URL", "https://github.com/acme/manifests.git")
    monkeypatch.setenv("GITOPS_REPO_BRANCH", "main")
    monkeypatch.setenv("GITOPS_MANIFEST_PATH", "deploy.yaml")
    monkeypatch.setenv("GITHUB_TOKEN", "ghtok-secret")
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GITOPS_SIGN_COMMITS", raising=False)
    monkeypatch.delenv("GITOPS_SIGNING_KEY", raising=False)

    import gitops as _g

    importlib.reload(_g)
    # git binary is never actually used (we stub _run_git), so don't require it.
    monkeypatch.setattr(_g.shutil, "which", lambda name: f"/usr/bin/{name}")
    return _g


K8S_MANIFEST = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: haystack          # do not touch this name
spec:
  replicas: 2  # current replica count
  selector:
    matchLabels: {app: haystack}
"""

COMPOSE_MANIFEST = """\
services:
  haystack:
    image: haystack:latest
    deploy:
      replicas: 2   # keep me
"""


def _executor(g, tmp_path, manifest_text, filename="deploy.yaml"):
    ex = g.GitOpsExecutor()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / filename).write_text(manifest_text)
    ex._clone_or_refresh = lambda: repo
    ex._git_calls = []
    ex._run_git = lambda *a, **k: ex._git_calls.append(a) or types.SimpleNamespace(
        returncode=0, stdout="", stderr=""
    )
    ex._find_open_pr = lambda *a, **k: None
    ex._create_pr = lambda *a, **k: "https://github.com/acme/manifests/pull/42"
    return ex, repo


# --------------------------------------------------------------------------- #
# Happy path: minimal, comment-preserving edit
# --------------------------------------------------------------------------- #
def test_k8s_edit_preserves_comments_and_opens_pr(gitops, tmp_path):
    ex, repo = _executor(gitops, tmp_path, K8S_MANIFEST)
    res = ex.propose_change(action="scale_up", service="haystack", delta=1, bounds=(1, 10))
    assert res.outcome == "pr_opened"
    assert (res.current, res.desired) == (2, 3)
    assert res.pr_url.endswith("/pull/42")
    text = (repo / "deploy.yaml").read_text()
    assert "replicas: 3" in text
    assert "do not touch this name" in text  # unrelated comment kept
    assert "current replica count" in text  # inline comment kept
    assert text.count("\n") == K8S_MANIFEST.count("\n")  # no full-file rewrite


def test_compose_edit(gitops, tmp_path):
    ex, repo = _executor(gitops, tmp_path, COMPOSE_MANIFEST)
    res = ex.propose_change(
        action="scale_up",
        service="haystack",
        target_replicas=5,
        bounds=(1, 10),
        gitops_cfg={"manifest_kind": "compose"},
    )
    assert (res.current, res.desired, res.outcome) == (2, 5, "pr_opened")
    assert "replicas: 5" in (repo / "deploy.yaml").read_text()
    assert "keep me" in (repo / "deploy.yaml").read_text()


def test_clamped_to_bounds(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    res = ex.propose_change(
        action="scale_up", service="haystack", target_replicas=999, bounds=(1, 4)
    )
    assert res.desired == 4


def test_no_change_is_noop_no_pr(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    created = []
    ex._create_pr = lambda *a, **k: created.append(a) or "x"
    res = ex.propose_change(
        action="scale_up", service="haystack", target_replicas=2, bounds=(1, 10)
    )
    assert res.outcome == "noop"
    assert created == []


# --------------------------------------------------------------------------- #
# Fail closed (item 5) - never guess a structure
# --------------------------------------------------------------------------- #
def test_missing_manifest_file_fails_closed(gitops, tmp_path):
    ex, repo = _executor(gitops, tmp_path, K8S_MANIFEST)
    (repo / "deploy.yaml").unlink()
    with pytest.raises(gitops.GitOpsError, match="not found"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


def test_malformed_yaml_fails_closed(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, "spec:\n  replicas: [1, 2\n : :bad")
    with pytest.raises(gitops.GitOpsError, match="not valid YAML"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


def test_missing_replicas_field_fails_closed(gitops, tmp_path):
    m = "kind: Deployment\nmetadata: {name: haystack}\nspec:\n  selector: {}\n"
    ex, _ = _executor(gitops, tmp_path, m)
    with pytest.raises(gitops.GitOpsError, match="not present|guess"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


def test_templated_replicas_not_edited(gitops, tmp_path):
    m = 'kind: Deployment\nmetadata: {name: haystack}\nspec:\n  replicas: "{{ .Values.rc }}"\n'
    ex, _ = _executor(gitops, tmp_path, m)
    with pytest.raises(gitops.GitOpsError, match="not a plain integer"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


def test_wrong_service_name_fails_closed(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    with pytest.raises(gitops.GitOpsError, match="no Deployment"):
        ex.propose_change(action="scale_up", service="other", delta=1)


def test_unset_repo_url_fails_closed(gitops, tmp_path, monkeypatch):
    monkeypatch.setenv("GITOPS_REPO_URL", "")
    importlib.reload(gitops)
    monkeypatch.setattr(gitops.shutil, "which", lambda n: "/usr/bin/git")
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    with pytest.raises(gitops.GitOpsError, match="GITOPS_REPO_URL"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


# --------------------------------------------------------------------------- #
# Signing (edge case) - fail closed, never silently push unsigned
# --------------------------------------------------------------------------- #
def test_signing_required_but_unconfigured_fails_closed(gitops, tmp_path, monkeypatch):
    monkeypatch.setenv("GITOPS_SIGN_COMMITS", "true")
    monkeypatch.delenv("GITOPS_SIGNING_KEY", raising=False)
    importlib.reload(gitops)
    monkeypatch.setattr(gitops.shutil, "which", lambda n: "/usr/bin/git")
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    with pytest.raises(gitops.GitOpsError, match="unsigned|SIGNING_KEY"):
        ex.propose_change(action="scale_up", service="haystack", delta=1)


def test_commit_signing_failure_fails_closed(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)

    def run_git(*a, **k):
        if a[:1] == ("commit",):
            raise CalledProcessError(
                1, ["git", "commit"], stderr="error: gpg failed to sign the data"
            )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    ex._run_git = run_git
    with pytest.raises(gitops.GitOpsError, match="signing"):
        ex.propose_change(action="scale_up", service="haystack", delta=1, bounds=(1, 10))


# --------------------------------------------------------------------------- #
# Edge: push rejected by branch protection - expected, not a bug
# --------------------------------------------------------------------------- #
def test_push_rejected_is_expected_error(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)

    def run_git(*a, **k):
        if a[:1] == ("push",):
            raise CalledProcessError(
                1, ["git", "push"], stderr="remote: error: GH006 Protected branch update failed"
            )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    ex._run_git = run_git
    with pytest.raises(gitops.GitOpsError) as ei:
        ex.propose_change(action="scale_up", service="haystack", delta=1, bounds=(1, 10))
    assert ei.value.expected is True
    assert "not a bug" in str(ei.value)


# --------------------------------------------------------------------------- #
# Edge: network failure mid-clone - clean the partial dir, retry once
# --------------------------------------------------------------------------- #
def test_clone_failure_cleans_partial_and_retries(gitops, tmp_path, monkeypatch):
    monkeypatch.setenv("GITOPS_WORKDIR", str(tmp_path / "work"))
    importlib.reload(gitops)
    monkeypatch.setattr(gitops.shutil, "which", lambda n: "/usr/bin/git")
    ex = gitops.GitOpsExecutor()

    attempts = {"n": 0}
    removed = []
    monkeypatch.setattr(gitops.shutil, "rmtree", lambda p, **k: removed.append(str(p)))

    def run_git(*a, **k):
        if a[:1] == ("clone",):
            attempts["n"] += 1
            raise CalledProcessError(
                128, ["git", "clone"], stderr="fatal: unable to access ... Could not resolve host"
            )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    ex._run_git = run_git
    with pytest.raises(gitops.GitOpsError, match="could not clone"):
        ex._clone_or_refresh()
    assert attempts["n"] == 2  # retried once
    assert removed  # partial dir cleaned before retry / on give-up


# --------------------------------------------------------------------------- #
# Item 6: an open PR for the same service already exists
# --------------------------------------------------------------------------- #
def test_existing_pr_skip(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    ex._find_open_pr = lambda *a, **k: {
        "url": "https://github.com/acme/manifests/pull/9",
        "head": "agent/scale-haystack-20260101T000000Z",
        "number": 9,
    }
    created = []
    ex._create_pr = lambda *a, **k: created.append(a) or "NEW"
    res = ex.propose_change(
        action="scale_up", service="haystack", delta=1, on_existing_pr="skip", bounds=(1, 10)
    )
    assert res.outcome == "pr_exists"
    assert res.pr_url.endswith("/pull/9")
    assert created == []


def test_existing_pr_update_reuses_branch_no_new_pr(gitops, tmp_path):
    ex, _ = _executor(gitops, tmp_path, K8S_MANIFEST)
    ex._find_open_pr = lambda *a, **k: {
        "url": "https://github.com/acme/manifests/pull/9",
        "head": "agent/scale-haystack-20260101T000000Z",
        "number": 9,
    }
    created = []
    ex._create_pr = lambda *a, **k: created.append(a) or "NEW"
    res = ex.propose_change(
        action="scale_up", service="haystack", delta=1, on_existing_pr="update", bounds=(1, 10)
    )
    assert res.outcome == "pr_updated"
    assert res.pr_url.endswith("/pull/9")
    assert created == []  # no duplicate PR
    assert any(c and c[0] == "push" for c in ex._git_calls)  # pushed to the branch


# --------------------------------------------------------------------------- #
# PR body content (item 2c)
# --------------------------------------------------------------------------- #
def test_pr_body_includes_reasoning_confidence_and_audit_ref(gitops):
    title, body, commit = gitops._build_texts(
        "scale_up",
        "haystack",
        2,
        3,
        {
            "reasoning": "cpu sustained above target",
            "confidence": 0.87,
            "audit_ref": "dec-abc123",
            "data_source": "live",
            "metrics": {"avg_cpu_usage": 0.91},
        },
        "http://audit.local",
    )
    assert "cpu sustained above target" in body
    assert "0.87" in body
    assert "dec-abc123" in body
    assert "avg_cpu_usage" in body
    assert "not** auto-merged" in body
    assert "audit-ref: dec-abc123" in commit
