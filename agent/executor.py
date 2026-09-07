"""Policy-guarded action executor for the AI agent.

Hardening over the original `subprocess.run(cmd, shell=True)`:

  * shell=False with explicit argv lists -- no shell-interpolation surface
  * per-action `requires_approval` gate; human sign-off via agent/approvals.py
  * per-hour rate limit AND in-code hard bounds on any scale quantity
  * dry-run by default (AGENT_DRY_RUN) -- logs the intended command, runs nothing
  * every attempt persisted to a SQLite audit trail (agent/audit.py)
  * command timeout; a timeout is a logged failure and is NOT retried
  * fail-closed on a missing or malformed policy file
  * policy-selectable backend: `demo` (echo) or `docker` (compose --scale)
"""

import logging
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import yaml

import audit
import approvals
from notifier import notify

logger = logging.getLogger("agent.executor")

# Hard limits enforced in code, regardless of the policy file or LLM input.
HARD_SCALE_FLOOR = 1
HARD_SCALE_CEILING = 20
DEFAULT_RATE_LIMIT_PER_HOUR = 4
DEFAULT_ACTION_TIMEOUT = 60
# Only these actions may default to requires_approval: false.
NOOP_ACTIONS = {"noop", "ok", "none"}
# Execution mode when an action does not set one explicitly. GitOps (propose a
# PR, never touch running infra) is the safer default; `local` is opt-in.
DEFAULT_MODE = "gitops"


class PolicyError(Exception):
    """Missing or malformed policy. The executor always fails closed on this."""


@dataclass
class ExecutionResult:
    action: str
    outcome: str  # executed | dry_run | awaiting_approval | rate_limited |
    # blocked_policy | timeout | error | pr_opened | pr_updated | pr_exists | noop
    mode: str = "none"  # dry_run | live | gitops | none
    command: list = field(default_factory=list)
    quantity: Optional[int] = None
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    approval_id: Optional[str] = None
    approved_by: Optional[str] = None
    pr_url: Optional[str] = None  # gitops mode
    branch: Optional[str] = None  # gitops mode
    message: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Config helpers (read at call time so tests / ops can flip them per run)
# --------------------------------------------------------------------------- #
def _dry_run_enabled() -> bool:
    v = os.getenv("AGENT_DRY_RUN")
    if v is None:
        return True  # default: safe
    return v.strip().lower() not in {"false", "0", "no", "off"}


def _action_timeout() -> int:
    try:
        return max(1, int(os.getenv("AGENT_ACTION_TIMEOUT", str(DEFAULT_ACTION_TIMEOUT))))
    except (TypeError, ValueError):
        return DEFAULT_ACTION_TIMEOUT


def _rate_limit(policy: dict) -> int:
    env = os.getenv("AGENT_RATE_LIMIT_PER_HOUR")
    if env and env.strip().lstrip("-").isdigit():
        return max(0, int(env))
    try:
        return max(0, int(policy.get("rate_limit_per_hour", DEFAULT_RATE_LIMIT_PER_HOUR)))
    except (TypeError, ValueError):
        return DEFAULT_RATE_LIMIT_PER_HOUR


def _clamp(n: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, n))


def _effective_bounds(policy: dict) -> tuple:
    b = policy.get("scale_bounds") or {}
    try:
        pmin = int(b.get("min", HARD_SCALE_FLOOR))
        pmax = int(b.get("max", HARD_SCALE_CEILING))
    except (TypeError, ValueError):
        raise PolicyError("scale_bounds.min / scale_bounds.max must be integers")
    # The policy file can only narrow the in-code window, never widen it.
    return max(HARD_SCALE_FLOOR, pmin), min(HARD_SCALE_CEILING, pmax)


# --------------------------------------------------------------------------- #
# Policy loading -- fail closed
# --------------------------------------------------------------------------- #
def policy_path() -> Path:
    return Path(os.getenv("AGENT_POLICY_PATH") or Path(__file__).with_name("policies.yaml"))


def load_policies() -> dict:
    path = policy_path()
    if not path.is_file():
        raise PolicyError(f"policy file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise PolicyError(f"policy file is not valid YAML: {exc}")

    if not isinstance(raw, dict):
        raise PolicyError("policy file must be a YAML mapping")

    allowed = raw.get("allowed_actions")
    if not isinstance(allowed, list) or not allowed or not all(isinstance(a, str) for a in allowed):
        raise PolicyError("'allowed_actions' must be a non-empty list of strings")

    backend = raw.get("backend", "demo")
    if backend not in BACKENDS:
        raise PolicyError(f"unknown backend {backend!r}; valid: {sorted(BACKENDS)}")

    actions = raw.get("actions")
    if not isinstance(actions, dict):
        raise PolicyError("'actions' must be a mapping of action name -> config")
    for name in allowed:
        acfg = actions.get(name)
        if not isinstance(acfg, dict):
            raise PolicyError(f"action {name!r} is in allowed_actions but has no config block")
        m = str(acfg.get("mode", DEFAULT_MODE)).strip().lower()
        if m not in ("local", "gitops"):
            raise PolicyError(f"action {name!r}: mode must be 'local' or 'gitops', got {m!r}")

    emin, emax = _effective_bounds(raw)  # also validates types
    if emin > emax:
        raise PolicyError(f"scale_bounds collapse to an empty range ({emin} > {emax})")
    return raw


def _requires_approval(action: str, cfg: dict) -> bool:
    if "requires_approval" in cfg:
        return bool(cfg["requires_approval"])
    return action not in NOOP_ACTIONS  # default: non-noop actions need approval


def _action_mode(cfg: dict) -> str:
    m = str(cfg.get("mode", DEFAULT_MODE)).strip().lower()
    if m not in ("local", "gitops"):
        raise PolicyError(f"action mode must be 'local' or 'gitops', got {m!r}")
    return m


# --------------------------------------------------------------------------- #
# Backends (policy-selectable)
# --------------------------------------------------------------------------- #
class Backend:
    name = "base"

    def build(self, action, cfg, policy, quantity=None):
        """Return (argv_list, resolved_quantity_or_None, human_detail)."""
        raise NotImplementedError


class DemoBackend(Backend):
    """Harmless echo commands -- lets people evaluate the project without infra."""

    name = "demo"

    def build(self, action, cfg, policy, quantity=None):
        cmd = cfg.get("demo_command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise PolicyError(
                f"action {action!r}: 'demo_command' must be a non-empty list of strings"
            )
        argv = [str(x) for x in cmd]
        return argv, None, " ".join(argv)


class DockerComposeBackend(Backend):
    """Real scaling via `docker compose up -d --scale <service>=<n> <service>`.

    The target replica count is tracked in the audit DB's `state` table so the
    executor does not have to parse `docker compose ps` output.
    """

    name = "docker"

    def build(self, action, cfg, policy, quantity=None):
        service = policy.get("target_service")
        if not isinstance(service, str) or not service:
            raise PolicyError("docker backend requires a string 'target_service'")

        emin, emax = _effective_bounds(policy)
        baseline = _clamp(int(policy.get("baseline_replicas", emin)), emin, emax)
        try:
            current = int(audit.get_state(f"replicas:{service}", baseline))
        except (TypeError, ValueError):
            current = baseline

        if quantity is not None:
            desired = _clamp(int(quantity), emin, emax)
        else:
            desired = _clamp(current + int(cfg.get("delta", 0)), emin, emax)

        argv = ["docker", "compose", "up", "-d", "--scale", f"{service}={desired}", service]
        return argv, desired, f"{service}: {current} -> {desired} replicas"


BACKENDS = {b.name: b for b in (DemoBackend(), DockerComposeBackend())}


# --------------------------------------------------------------------------- #
# Notification
# --------------------------------------------------------------------------- #
def _notify_pending(rec: dict) -> None:
    notify(
        f":lock: Action `{rec['action']}` needs approval (id `{rec['id']}`).\n"
        f"Command: `{rec['command']}`\n"
        f"Approve: `python agent/approvals.py approve {rec['id']} --by <you>`\n"
        f"Deny:    `python agent/approvals.py deny {rec['id']} --by <you>`\n"
        f"Expires: {rec['expires_at']}",
        subject="AI DevOps Agent - action needs approval",
    )


def _text(v) -> str:
    if isinstance(v, bytes):
        return v.decode(errors="replace")
    return v or ""


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def execute_action(
    action, *, quantity=None, approved_by=None, _approval_id=None, context=None
) -> ExecutionResult:
    """Run (or dry-run, queue for approval, or propose as a PR) a policy action.

    Per-action `mode` in policies.yaml selects the path:
      * local  - the hardened local executor (dry-run / approval / rate limit /
                 timeout, below).
      * gitops - propose the change as a pull request (agent/gitops.py); the
                 agent never touches running infrastructure and never merges.

    Never raises for operational problems -- every path returns an
    ExecutionResult and records an audit row. `context` carries the decision
    snapshot (metrics, reasoning, confidence, audit_ref) for the PR body / logs.
    """
    _ref = (context or {}).get("audit_ref")
    _model = (context or {}).get("model")  # LLM model behind this decision

    # 1. Policy: fail closed.
    try:
        policy = load_policies()
    except PolicyError as exc:
        logger.error("policy error, no action taken: %s", exc)
        audit.record_execution(
            action, mode="none", outcome="error", error=str(exc), ref=_ref, model=_model
        )
        return ExecutionResult(action, "error", message=f"policy error: {exc}")

    # 2. Allow-list (kept from the original).
    if action not in policy["allowed_actions"]:
        msg = f"action {action!r} is not in allowed_actions; refusing"
        logger.warning(msg)
        audit.record_execution(
            action, mode="none", outcome="blocked_policy", error=msg, ref=_ref, model=_model
        )
        return ExecutionResult(action, "blocked_policy", message=msg)

    cfg = policy["actions"][action]

    # 2b. GitOps mode: propose a PR instead of touching the running system.
    if _action_mode(cfg) == "gitops":
        return _execute_gitops(action, cfg, policy, quantity, context, _ref, _model)

    backend = BACKENDS[policy.get("backend", "demo")]

    # 3. Resolve the command and clamp the quantity in code.
    try:
        argv, resolved_qty, detail = backend.build(action, cfg, policy, quantity)
    except PolicyError as exc:
        logger.error("policy error building command for %s: %s", action, exc)
        audit.record_execution(
            action, mode="none", outcome="error", error=str(exc), ref=_ref, model=_model
        )
        return ExecutionResult(action, "error", message=f"policy error: {exc}")

    if quantity is not None and resolved_qty is not None and int(quantity) != resolved_qty:
        emin, emax = _effective_bounds(policy)
        logger.warning(
            "requested quantity %s clamped to %s by code bounds [%s, %s]",
            quantity,
            resolved_qty,
            emin,
            emax,
        )

    # 4. Dry-run (the default): log the intent, execute nothing, do not block on a human.
    if _dry_run_enabled():
        need = _requires_approval(action, cfg)
        msg = f"[DRY RUN] would execute {argv} ({detail}); requires_approval={need}"
        logger.info(msg)
        audit.record_execution(
            action,
            mode="dry_run",
            outcome="dry_run",
            quantity=resolved_qty,
            command=argv,
            approved_by=approved_by,
            ref=_ref,
            model=_model,
        )
        return ExecutionResult(
            action, "dry_run", mode="dry_run", command=argv, quantity=resolved_qty, message=msg
        )

    # 5. Approval gate.
    if _requires_approval(action, cfg) and not approved_by:
        existing = approvals.find_open_pending(action)
        if existing:
            msg = f"action {action!r} already awaiting approval (id {existing['id']})"
            logger.info(msg)
            return ExecutionResult(
                action,
                "awaiting_approval",
                command=argv,
                quantity=resolved_qty,
                approval_id=existing["id"],
                message=msg,
            )
        rec = approvals.create_pending(action, argv, resolved_qty)
        _notify_pending(rec)
        audit.record_execution(
            action,
            mode="none",
            outcome="awaiting_approval",
            quantity=resolved_qty,
            command=argv,
            ref=_ref,
            model=_model,
        )
        msg = f"action {action!r} queued for approval (id {rec['id']})"
        logger.info(msg)
        return ExecutionResult(
            action,
            "awaiting_approval",
            command=argv,
            quantity=resolved_qty,
            approval_id=rec["id"],
            message=msg,
        )

    # 6. Rate limit -- hard backstop, applied even to human-approved actions.
    limit = _rate_limit(policy)
    used = audit.executed_count_since(3600)
    if used >= limit:
        msg = (
            f"rate limit reached ({used}/{limit} live actions in the last hour); "
            f"skipping {action}"
        )
        logger.warning(msg)
        audit.record_execution(
            action,
            mode="none",
            outcome="rate_limited",
            quantity=resolved_qty,
            command=argv,
            approved_by=approved_by,
            error=msg,
            ref=_ref,
            model=_model,
        )
        return ExecutionResult(
            action,
            "rate_limited",
            command=argv,
            quantity=resolved_qty,
            approved_by=approved_by,
            approval_id=_approval_id,
            message=msg,
        )

    # 7. Execute: shell=False, explicit argv, bounded by a timeout.
    timeout = _action_timeout()
    logger.info(
        "executing %s (%s)%s", argv, detail, f" approved_by={approved_by}" if approved_by else ""
    )
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=policy.get("project_dir") or None,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"command timed out after {timeout}s (not retried): {argv}"
        logger.error(msg)
        audit.record_execution(
            action,
            mode="live",
            outcome="timeout",
            quantity=resolved_qty,
            command=argv,
            stdout=_text(exc.stdout),
            stderr=_text(exc.stderr),
            approved_by=approved_by,
            error=msg,
            ref=_ref,
            model=_model,
        )
        return ExecutionResult(
            action,
            "timeout",
            mode="live",
            command=argv,
            quantity=resolved_qty,
            approved_by=approved_by,
            approval_id=_approval_id,
            message=msg,
        )
    except (OSError, ValueError) as exc:
        msg = f"failed to launch {argv}: {exc}"
        logger.error(msg)
        audit.record_execution(
            action,
            mode="live",
            outcome="error",
            quantity=resolved_qty,
            command=argv,
            approved_by=approved_by,
            error=str(exc),
            ref=_ref,
            model=_model,
        )
        return ExecutionResult(
            action,
            "error",
            mode="live",
            command=argv,
            quantity=resolved_qty,
            approved_by=approved_by,
            approval_id=_approval_id,
            message=msg,
        )

    outcome = "executed" if proc.returncode == 0 else "error"
    audit.record_execution(
        action,
        mode="live",
        outcome=outcome,
        quantity=resolved_qty,
        command=argv,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        approved_by=approved_by,
        error=None if outcome == "executed" else f"exit code {proc.returncode}",
        ref=_ref,
        model=_model,
    )

    if outcome == "executed" and backend.name == "docker" and resolved_qty is not None:
        audit.set_state(f"replicas:{policy['target_service']}", resolved_qty)

    msg = (
        f"{action} {'succeeded' if outcome == 'executed' else 'failed'} "
        f"(exit {proc.returncode})"
    )
    logger.log(logging.INFO if outcome == "executed" else logging.ERROR, msg)
    return ExecutionResult(
        action,
        outcome,
        mode="live",
        command=argv,
        quantity=resolved_qty,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        approved_by=approved_by,
        approval_id=_approval_id,
        message=msg,
    )


# --------------------------------------------------------------------------- #
# GitOps mode -- propose a pull request instead of touching running infra.
# Never auto-merges. Fails closed (log + Slack + no action) on any problem.
# --------------------------------------------------------------------------- #
def _execute_gitops(action, cfg, policy, quantity, context, ref, model) -> ExecutionResult:
    service = policy.get("target_service")
    if not isinstance(service, str) or not service:
        msg = "gitops mode requires a string 'target_service' in the policy"
        logger.error(msg)
        audit.record_execution(
            action, mode="gitops", outcome="error", error=msg, ref=ref, model=model
        )
        notify(
            f":warning: GitOps remediation could not be proposed: {msg}",
            subject="AI DevOps Agent - GitOps remediation failed",
        )
        return ExecutionResult(action, "error", mode="gitops", message=msg)

    emin, emax = _effective_bounds(policy)
    delta = int(cfg.get("delta", 0))
    top_gitops = policy.get("gitops") or {}
    action_gitops = cfg.get("gitops") or {}
    merged_gitops = {**top_gitops, **action_gitops}
    on_existing = str(
        action_gitops.get("on_existing_pr", top_gitops.get("on_existing_pr", "update"))
    ).lower()

    # Dry-run: describe the PR that would be proposed; open nothing.
    if _dry_run_enabled():
        want = quantity if quantity is not None else f"delta {delta:+d}"
        msg = (
            f"[DRY RUN] would propose a GitOps PR: scale {service} ({want}), "
            f"bounds [{emin}, {emax}], on_existing_pr={on_existing}"
        )
        logger.info(msg)
        audit.record_execution(
            action,
            mode="gitops",
            outcome="dry_run",
            command=[f"gitops:{service}"],
            ref=ref,
            model=model,
        )
        return ExecutionResult(action, "dry_run", mode="gitops", message=msg)

    # Rate limit -- cap PRs/hour just like live actions.
    limit = _rate_limit(policy)
    opened = audit.gitops_pr_count_since(3600)
    if opened >= limit:
        msg = (
            f"rate limit reached ({opened}/{limit} GitOps PRs in the last hour); skipping {action}"
        )
        logger.warning(msg)
        audit.record_execution(
            action,
            mode="gitops",
            outcome="rate_limited",
            command=[f"gitops:{service}"],
            error=msg,
            ref=ref,
            model=model,
        )
        return ExecutionResult(action, "rate_limited", mode="gitops", message=msg)

    try:
        from gitops import GitOpsExecutor

        result = GitOpsExecutor().propose_change(
            action=action,
            service=service,
            delta=delta,
            target_replicas=quantity,
            bounds=(emin, emax),
            on_existing_pr=on_existing,
            gitops_cfg=merged_gitops,
            context=context,
        )
    except Exception as exc:  # GitOpsError or anything unexpected -> fail closed
        expected = getattr(exc, "expected", False)  # branch protection etc.
        logger.log(
            logging.WARNING if expected else logging.ERROR,
            "GitOps remediation not applied for %s: %s",
            action,
            exc,
        )
        audit.record_execution(
            action,
            mode="gitops",
            outcome="error",
            command=[f"gitops:{service}"],
            error=str(exc),
            ref=ref,
            model=model,
        )
        notify(
            f":warning: GitOps remediation could not be proposed for `{service}`: {exc}",
            subject="AI DevOps Agent - GitOps remediation failed",
        )
        return ExecutionResult(action, "error", mode="gitops", message=str(exc))

    audit_outcome = result.outcome if result.outcome in audit.OUTCOMES else "error"
    audit.record_execution(
        action,
        mode="gitops",
        outcome=audit_outcome,
        quantity=result.desired,
        command=[f"gitops:{service}:{result.branch or '-'}"],
        stdout=result.pr_url or "",
        error=None if audit_outcome != "error" else result.message,
        ref=ref,
        model=model,
    )

    if result.outcome in ("pr_opened", "pr_updated"):
        verb = "opened" if result.outcome == "pr_opened" else "updated"
        logger.info("GitOps PR %s for %s: %s", verb, service, result.pr_url)
        notify(
            f":inbox_tray: GitOps PR {verb} for `{service}` "
            f"({result.current} -> {result.desired} replicas) - review & merge: {result.pr_url}",
            subject="AI DevOps Agent - GitOps PR",
        )
    elif result.outcome == "pr_exists":
        logger.info("GitOps: open PR already exists for %s (%s); skipped", service, result.pr_url)
    elif result.outcome == "noop":
        logger.info("GitOps: %s", result.message)

    return ExecutionResult(
        action,
        result.outcome,
        mode="gitops",
        quantity=result.desired,
        message=result.message,
        pr_url=result.pr_url,
        branch=result.branch,
    )
