"""GitOps pull-request remediation mode.

An alternative to local execution (agent/executor.py): instead of mutating
running infrastructure, the agent proposes the change as a pull request against
a manifests repo. A human (or a separate approval workflow) merges it, and
existing GitOps tooling (ArgoCD / Flux / a deploy pipeline) applies it. In this
mode the agent never touches the running system, and it NEVER auto-merges.

Config (environment):
    GITOPS_REPO_URL          e.g. https://github.com/org/k8s-manifests.git
    GITOPS_REPO_BRANCH       base branch PRs target (default: main)
    GITOPS_MANIFEST_PATH     path in that repo to the manifest to edit
    GITHUB_TOKEN | GITLAB_TOKEN   PR-scoped token (see .env.example)
    GITOPS_PROVIDER          github | gitlab   (auto-detected from the URL)
    GITOPS_API_URL           override for GHE / self-hosted GitLab
    GITOPS_WORKDIR           local clone location (default: agent/data/gitops)
    GITOPS_GIT_AUTHOR_NAME / _EMAIL
    GITOPS_SIGN_COMMITS      true|false
    GITOPS_SIGNING_FORMAT    ssh | gpg
    GITOPS_SIGNING_KEY       gpg key id, or path to an ssh private key
    AGENT_AUDIT_BASE_URL     base URL of `agent/audit.py serve`, for PR links

Every failure mode here raises GitOpsError, which the executor treats as
fail-closed: log, notify Slack, take no action. It never guesses a manifest
structure to insert.
"""

import json
import logging
import os
import shutil
import subprocess
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Optional

import requests
import ruamel.yaml

logger = logging.getLogger("agent.gitops")

GIT_TIMEOUT = int(os.getenv("GITOPS_GIT_TIMEOUT", "120"))
HTTP_TIMEOUT = 30

# Substrings that indicate a push was refused by branch protection or a
# server-side hook rather than by a real error. Expected in a locked-down repo.
_PROTECTION_MARKERS = (
    "protected branch",
    "pre-receive hook declined",
    "gh006",
    "gh013",
    "branch is read only",
    "remote rejected",
    "push declined",
    "cannot force-push to a protected branch",
    "tf401027",
)


class GitOpsError(Exception):
    """A PR could not be safely proposed. Fail closed; never guess.

    ``expected=True`` marks conditions that are normal in a hardened target
    repo (e.g. branch protection) and should be logged at WARNING, not ERROR.
    """

    def __init__(self, message, *, expected=False):
        super().__init__(message)
        self.expected = expected


@dataclass
class GitOpsResult:
    outcome: str  # pr_opened | pr_updated | pr_exists | noop
    message: str
    pr_url: Optional[str] = None
    branch: Optional[str] = None
    current: Optional[int] = None
    desired: Optional[int] = None
    manifest_path: Optional[str] = None


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def _clamp(n: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, n))


class GitOpsExecutor:
    def __init__(self, env=None):
        env = env if env is not None else os.environ
        self.repo_url = (env.get("GITOPS_REPO_URL") or "").strip()
        self.base = (env.get("GITOPS_REPO_BRANCH") or "main").strip()
        self.manifest_path = (env.get("GITOPS_MANIFEST_PATH") or "").strip()
        self.workdir = Path(
            env.get("GITOPS_WORKDIR") or (Path(__file__).with_name("data") / "gitops")
        )
        self.author_name = env.get("GITOPS_GIT_AUTHOR_NAME") or "ai-devops-agent"
        self.author_email = env.get("GITOPS_GIT_AUTHOR_EMAIL") or "ai-devops-agent@localhost"
        self.sign_commits = _truthy(env.get("GITOPS_SIGN_COMMITS"))
        self.signing_format = (env.get("GITOPS_SIGNING_FORMAT") or "ssh").strip().lower()
        self.signing_key = (env.get("GITOPS_SIGNING_KEY") or "").strip()
        self.audit_base_url = (env.get("AGENT_AUDIT_BASE_URL") or "").strip().rstrip("/")
        self.api_url_override = (env.get("GITOPS_API_URL") or "").strip().rstrip("/")
        self._github_token = (env.get("GITHUB_TOKEN") or "").strip()
        self._gitlab_token = (env.get("GITLAB_TOKEN") or "").strip()
        self.provider = (env.get("GITOPS_PROVIDER") or self._detect_provider()).strip().lower()

    # ------------------------------------------------------------------ #
    # Config
    # ------------------------------------------------------------------ #
    def _detect_provider(self) -> str:
        host = (urllib.parse.urlparse(self.repo_url).hostname or "").lower()
        return "gitlab" if "gitlab" in host else "github"

    @property
    def _token(self) -> str:
        return self._gitlab_token if self.provider == "gitlab" else self._github_token

    def _preflight(self) -> None:
        if not self.repo_url:
            raise GitOpsError("gitops mode selected but GITOPS_REPO_URL is not set")
        if not self.manifest_path:
            raise GitOpsError("gitops mode selected but GITOPS_MANIFEST_PATH is not set")
        if self.provider not in ("github", "gitlab"):
            raise GitOpsError(f"unsupported GITOPS_PROVIDER {self.provider!r}")
        if not self._token:
            tok = "GITLAB_TOKEN" if self.provider == "gitlab" else "GITHUB_TOKEN"
            raise GitOpsError(f"gitops mode selected but {tok} is not set")
        if self.sign_commits and not self.signing_key:
            raise GitOpsError(
                "GITOPS_SIGN_COMMITS is on but GITOPS_SIGNING_KEY is empty - refusing "
                "to push unsigned. Configure a signing key or disable signing."
            )
        if self.sign_commits and self.signing_format not in ("ssh", "gpg"):
            raise GitOpsError(
                f"GITOPS_SIGNING_FORMAT must be 'ssh' or 'gpg', got {self.signing_format!r}"
            )
        if shutil.which("git") is None:
            raise GitOpsError("git executable not found on PATH")

    # ------------------------------------------------------------------ #
    # URL / token handling (tokens never reach the logs)
    # ------------------------------------------------------------------ #
    def _auth_url(self) -> str:
        p = urllib.parse.urlparse(self.repo_url)
        if p.scheme not in ("http", "https"):
            return self.repo_url  # ssh remote: rely on host key config
        user = "oauth2" if self.provider == "gitlab" else "x-access-token"
        netloc = f"{user}:{self._token}@{p.hostname}"
        if p.port:
            netloc += f":{p.port}"
        return urllib.parse.urlunparse((p.scheme, netloc, p.path, "", "", ""))

    @property
    def repo_url_safe(self) -> str:
        p = urllib.parse.urlparse(self.repo_url)
        return urllib.parse.urlunparse((p.scheme, p.hostname or "", p.path, "", "", ""))

    def _redact(self, text) -> str:
        text = text if isinstance(text, str) else str(text or "")
        for t in (self._github_token, self._gitlab_token):
            if t:
                text = text.replace(t, "***")
        return text

    def _project_path(self) -> str:
        path = urllib.parse.urlparse(self.repo_url).path.strip("/")
        return path[:-4] if path.endswith(".git") else path

    def _repo_slug(self) -> str:
        return self._project_path().replace("/", "__") or "repo"

    # ------------------------------------------------------------------ #
    # git
    # ------------------------------------------------------------------ #
    def _run_git(self, *args, cwd=None, check=True) -> subprocess.CompletedProcess:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            check=False,
        )
        if check and proc.returncode != 0:
            raise subprocess.CalledProcessError(
                proc.returncode, ["git", *args], output=proc.stdout, stderr=proc.stderr
            )
        return proc

    def _clone_or_refresh(self) -> Path:
        dest = self.workdir / self._repo_slug()
        last_err = None
        for attempt in (1, 2):
            try:
                if (dest / ".git").is_dir():
                    self._run_git("remote", "set-url", "origin", self._auth_url(), cwd=dest)
                    self._run_git("fetch", "--prune", "origin", cwd=dest)
                    self._run_git("checkout", self.base, cwd=dest)
                    self._run_git("reset", "--hard", f"origin/{self.base}", cwd=dest)
                    self._run_git("clean", "-ffdx", cwd=dest)
                else:
                    # Remove any partial clone left by an earlier failure.
                    shutil.rmtree(dest, ignore_errors=True)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    self._run_git(
                        "clone",
                        "--branch",
                        self.base,
                        "--single-branch",
                        self._auth_url(),
                        str(dest),
                    )
                return dest
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last_err = self._redact(getattr(exc, "stderr", None) or str(exc))
                logger.warning(
                    "clone/refresh attempt %d/2 for %s failed: %s",
                    attempt,
                    self.repo_url_safe,
                    last_err,
                )
                # Network failure mid-clone: clean the partial dir before retrying.
                shutil.rmtree(dest, ignore_errors=True)
        raise GitOpsError(f"could not clone/refresh {self.repo_url_safe}: {last_err}")

    def _configure_identity(self, repo_dir) -> None:
        self._run_git("config", "user.name", self.author_name, cwd=repo_dir)
        self._run_git("config", "user.email", self.author_email, cwd=repo_dir)
        if self.sign_commits:
            self._run_git("config", "commit.gpgsign", "true", cwd=repo_dir)
            self._run_git("config", "user.signingkey", self.signing_key, cwd=repo_dir)
            if self.signing_format == "ssh":
                self._run_git("config", "gpg.format", "ssh", cwd=repo_dir)
        else:
            self._run_git("config", "commit.gpgsign", "false", cwd=repo_dir)

    def _commit(self, repo_dir, rel_manifest, message) -> None:
        self._run_git("add", "--", rel_manifest, cwd=repo_dir)
        try:
            self._run_git("commit", "-m", message, cwd=repo_dir)
        except subprocess.CalledProcessError as exc:
            err = self._redact(exc.stderr or exc.output or "").strip()
            low = err.lower()
            if any(k in low for k in ("gpg", "signing", "secret key", "sign")):
                raise GitOpsError(
                    "commit signing failed - is GITOPS_SIGNING_KEY valid and usable by "
                    f"the agent? Refusing to push unsigned. Detail: {err}"
                )
            raise GitOpsError(f"git commit failed: {err}")

    def _push(self, repo_dir, branch, force) -> None:
        args = ["push", "origin", f"HEAD:{branch}"]
        if force:
            args.insert(1, "--force-with-lease")
        try:
            self._run_git(*args, cwd=repo_dir)
        except subprocess.CalledProcessError as exc:
            err = self._redact(exc.stderr or exc.output or "").strip()
            if any(m in err.lower() for m in _PROTECTION_MARKERS):
                raise GitOpsError(
                    "git push was rejected by branch protection / a pre-receive hook. "
                    "This is expected in a locked-down repo, not a bug: give the agent "
                    "token push access to the agent/* branch namespace, or adjust the "
                    f"protection rule. Detail: {err}",
                    expected=True,
                )
            raise GitOpsError(f"git push failed: {err}")

    # ------------------------------------------------------------------ #
    # manifest editing (comment/format-preserving)
    # ------------------------------------------------------------------ #
    def _load_manifest(self, repo_dir):
        path = repo_dir / self.manifest_path
        if not path.is_file():
            raise GitOpsError(f"manifest file not found in repo: {self.manifest_path}")
        yaml = ruamel.yaml.YAML()  # round-trip: keeps comments, key order, quoting
        yaml.preserve_quotes = True
        yaml.width = 4096
        try:
            docs = [d for d in yaml.load_all(path.read_text()) if d is not None]
        except ruamel.yaml.YAMLError as exc:
            raise GitOpsError(f"manifest {self.manifest_path} is not valid YAML: {exc}")
        if not docs:
            raise GitOpsError(f"manifest {self.manifest_path} is empty")
        return yaml, docs, path

    @staticmethod
    def _descend(root, path):
        node = root
        for seg in path[:-1]:
            if not isinstance(node, dict) or seg not in node:
                raise GitOpsError(
                    f"path segment {seg!r} not present while locating the replicas field; "
                    "refusing to guess a structure"
                )
            node = node[seg]
        if not isinstance(node, dict):
            raise GitOpsError("the replicas field's parent is not a mapping")
        return node, path[-1]

    def _locate_replicas(self, docs, service, gcfg):
        kind = str(gcfg.get("manifest_kind", "kubernetes")).strip().lower()
        key_path = gcfg.get("replicas_key_path")

        if kind == "kubernetes":
            wanted = {"deployment", "statefulset", "replicaset"}
            target = None
            for d in docs:
                if not isinstance(d, dict):
                    continue
                meta = d.get("metadata") or {}
                if (
                    str(d.get("kind", "")).lower() in wanted
                    and str(meta.get("name", "")) == service
                ):
                    target = d
                    break
            if target is None:
                raise GitOpsError(
                    f"no Deployment/StatefulSet named {service!r} found in {self.manifest_path}"
                )
            path = list(key_path) if key_path else ["spec", "replicas"]
            container, leaf = self._descend(target, path)
        elif kind == "compose":
            if len(docs) != 1 or not isinstance(docs[0], dict):
                raise GitOpsError("compose manifest must be a single YAML mapping document")
            path = list(key_path) if key_path else ["services", service, "deploy", "replicas"]
            container, leaf = self._descend(docs[0], path)
        else:
            raise GitOpsError(
                f"unknown manifest_kind {kind!r} (expected 'kubernetes' or 'compose')"
            )

        if leaf not in container:
            raise GitOpsError(
                f"expected replicas field at {'/'.join(map(str, path))} is not present in "
                f"{self.manifest_path}; refusing to guess a structure to insert"
            )
        raw = container[leaf]
        try:
            current = int(raw)
        except (TypeError, ValueError):
            raise GitOpsError(
                f"replicas value at {'/'.join(map(str, path))} is not a plain integer "
                f"(got {raw!r} - templated?); refusing to edit"
            )
        return container, leaf, current

    def _dump_manifest(self, yaml, docs, path) -> None:
        buf = StringIO()
        if len(docs) == 1:
            yaml.dump(docs[0], buf)
        else:
            yaml.dump_all(docs, buf)
        path.write_text(buf.getvalue())

    # ------------------------------------------------------------------ #
    # provider API
    # ------------------------------------------------------------------ #
    def _api_base(self) -> str:
        if self.api_url_override:
            return self.api_url_override
        host = (urllib.parse.urlparse(self.repo_url).hostname or "").lower()
        if self.provider == "github":
            return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"
        return f"https://{host}/api/v4"

    def _gh_headers(self):
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _gl_headers(self):
        return {"PRIVATE-TOKEN": self._token}

    def _find_open_pr(self, branch_prefix, service):
        prefix = f"{branch_prefix}-{service}-"
        try:
            if self.provider == "github":
                r = requests.get(
                    f"{self._api_base()}/repos/{self._project_path()}/pulls",
                    headers=self._gh_headers(),
                    params={"state": "open", "per_page": 100},
                    timeout=HTTP_TIMEOUT,
                )
                r.raise_for_status()
                for pr in r.json():
                    ref = str(pr.get("head", {}).get("ref", ""))
                    if ref.startswith(prefix):
                        return {"url": pr["html_url"], "head": ref, "number": pr["number"]}
            else:
                proj = urllib.parse.quote(self._project_path(), safe="")
                r = requests.get(
                    f"{self._api_base()}/projects/{proj}/merge_requests",
                    headers=self._gl_headers(),
                    params={"state": "opened", "per_page": 100},
                    timeout=HTTP_TIMEOUT,
                )
                r.raise_for_status()
                for mr in r.json():
                    ref = str(mr.get("source_branch", ""))
                    if ref.startswith(prefix):
                        return {"url": mr["web_url"], "head": ref, "number": mr["iid"]}
        except requests.RequestException as exc:
            raise GitOpsError(f"could not list existing PRs: {self._redact(str(exc))}")
        return None

    def _create_pr(self, branch, title, body) -> str:
        try:
            if self.provider == "github":
                r = requests.post(
                    f"{self._api_base()}/repos/{self._project_path()}/pulls",
                    headers=self._gh_headers(),
                    json={"title": title, "head": branch, "base": self.base, "body": body},
                    timeout=HTTP_TIMEOUT,
                )
                if r.status_code >= 300:
                    raise GitOpsError(
                        f"GitHub PR API {r.status_code}: {self._redact(r.text)[:300]}"
                    )
                return r.json()["html_url"]
            proj = urllib.parse.quote(self._project_path(), safe="")
            r = requests.post(
                f"{self._api_base()}/projects/{proj}/merge_requests",
                headers=self._gl_headers(),
                json={
                    "source_branch": branch,
                    "target_branch": self.base,
                    "title": title,
                    "description": body,
                },
                timeout=HTTP_TIMEOUT,
            )
            if r.status_code >= 300:
                raise GitOpsError(f"GitLab MR API {r.status_code}: {self._redact(r.text)[:300]}")
            return r.json()["web_url"]
        except requests.RequestException as exc:
            raise GitOpsError(f"PR API call failed: {self._redact(str(exc))}")

    # ------------------------------------------------------------------ #
    # orchestration
    # ------------------------------------------------------------------ #
    def propose_change(
        self,
        *,
        action,
        service,
        delta=None,
        target_replicas=None,
        bounds=(1, 20),
        on_existing_pr="update",
        gitops_cfg=None,
        context=None,
    ) -> GitOpsResult:
        gcfg = gitops_cfg or {}
        on_existing_pr = (on_existing_pr or "update").strip().lower()
        if on_existing_pr not in ("update", "skip"):
            raise GitOpsError(f"on_existing_pr must be 'update' or 'skip', got {on_existing_pr!r}")
        if not service:
            raise GitOpsError("gitops mode needs a target_service to locate the manifest")
        branch_prefix = str(gcfg.get("branch_prefix", "agent/scale")).strip("/") or "agent/scale"
        lo, hi = int(bounds[0]), int(bounds[1])

        self._preflight()
        repo_dir = self._clone_or_refresh()

        yaml, docs, mpath = self._load_manifest(repo_dir)
        container, leaf, current = self._locate_replicas(docs, service, gcfg)
        desired = _clamp(
            int(target_replicas) if target_replicas is not None else current + int(delta or 0),
            lo,
            hi,
        )
        if desired == current:
            return GitOpsResult(
                "noop",
                f"{service} already at {current} replicas; no PR needed",
                current=current,
                desired=desired,
                manifest_path=self.manifest_path,
            )

        existing = self._find_open_pr(branch_prefix, service)
        updating = False
        if existing:
            if on_existing_pr == "skip":
                logger.info(
                    "open PR already exists for %s (%s); skipping per policy",
                    service,
                    existing["url"],
                )
                return GitOpsResult(
                    "pr_exists",
                    f"open PR already exists for {service}; skipped per policy",
                    pr_url=existing["url"],
                    branch=existing["head"],
                    current=current,
                    desired=desired,
                    manifest_path=self.manifest_path,
                )
            branch = existing["head"]
            self._run_git("fetch", "origin", branch, cwd=repo_dir)
            self._run_git("checkout", "-B", branch, "FETCH_HEAD", cwd=repo_dir)
            yaml, docs, mpath = self._load_manifest(repo_dir)
            container, leaf, current = self._locate_replicas(docs, service, gcfg)
            desired = _clamp(
                int(target_replicas) if target_replicas is not None else current + int(delta or 0),
                lo,
                hi,
            )
            if desired == current:
                return GitOpsResult(
                    "noop",
                    f"existing PR branch for {service} already at {current} replicas",
                    pr_url=existing["url"],
                    branch=branch,
                    current=current,
                    desired=desired,
                    manifest_path=self.manifest_path,
                )
            updating = True
        else:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            branch = f"{branch_prefix}-{service}-{ts}"
            self._run_git("checkout", "-B", branch, f"origin/{self.base}", cwd=repo_dir)

        container[leaf] = desired
        self._dump_manifest(yaml, docs, mpath)

        self._configure_identity(repo_dir)
        title, body, commit_msg = _build_texts(
            action, service, current, desired, context, self.audit_base_url
        )
        self._commit(repo_dir, self.manifest_path, commit_msg)
        self._push(repo_dir, branch, force=updating)

        if updating:
            return GitOpsResult(
                "pr_updated",
                f"updated existing PR for {service}: {current} -> {desired} replicas",
                pr_url=existing["url"],
                branch=branch,
                current=current,
                desired=desired,
                manifest_path=self.manifest_path,
            )
        pr_url = self._create_pr(branch, title, body)
        return GitOpsResult(
            "pr_opened",
            f"opened PR for {service}: {current} -> {desired} replicas",
            pr_url=pr_url,
            branch=branch,
            current=current,
            desired=desired,
            manifest_path=self.manifest_path,
        )


def _build_texts(action, service, current, desired, context, audit_base_url):
    ctx = context or {}
    reasoning = str(ctx.get("reasoning") or "n/a")
    conf = ctx.get("confidence")
    conf_s = f"{conf:.2f}" if isinstance(conf, (int, float)) else "n/a"
    ref = str(ctx.get("audit_ref") or "n/a")
    data_source = ctx.get("data_source", "unknown")
    metrics_json = json.dumps(ctx.get("metrics", {}), indent=2, default=str, sort_keys=True)

    title = f"agent: scale {service} {current} -> {desired} replicas"

    audit_lines = [
        f"- Reference: `{ref}`",
        f"- View locally: `python agent/audit.py recent --ref {ref}`",
    ]
    if audit_base_url:
        audit_lines.append(f"- Audit log: {audit_base_url}/executions?ref={ref}")

    body = (
        "Proposed automatically by the AI DevOps agent (**GitOps mode**). "
        "This PR is **not** auto-merged - a human (or a separate approval workflow) "
        "must review and merge it, after which your GitOps tool applies it.\n\n"
        f"## Change\n"
        f"`{service}` replicas: **{current} -> {desired}** (action: `{action}`)\n\n"
        f"## Why the agent proposed this\n"
        f"- LLM reasoning: {reasoning}\n"
        f"- Confidence: {conf_s}\n"
        f"- Metrics data source: {data_source}\n\n"
        f"## Metric snapshot that triggered it\n"
        f"```json\n{metrics_json}\n```\n\n"
        f"## Audit\n" + "\n".join(audit_lines) + "\n\n"
        "---\n"
        "_See `docs/gitops-mode.md`. Do not enable auto-merge for this flow "
        "without its own, separately-reviewed guardrails._\n"
    )
    commit_msg = (
        f"{title}\n\n"
        "Proposed by the AI DevOps agent (GitOps mode); not auto-merged.\n\n"
        f"reasoning: {reasoning}\n"
        f"confidence: {conf_s}\n"
        f"data_source: {data_source}\n"
        f"audit-ref: {ref}\n"
    )
    return title, body, commit_msg
