# GitOps remediation mode

`local` mode (the hardened executor from earlier work) has the agent run a
command against running infrastructure on this host. That is fine for a
single-host demo, but it means the AI agent has **direct write access to
production with no review step**.

**GitOps mode** is the alternative. Instead of mutating anything, the agent
**proposes the change as a pull request** against a Git repo that holds your
manifests (Kubernetes YAML, a Docker Compose override, Terraform, …). A human —
or a separate approval workflow — merges it, and whatever GitOps tooling you
already run (Argo CD, Flux, a deploy pipeline) applies the merged state. The
agent never touches the running system in this mode, and **it never
auto-merges** (see "Not in scope" below).

## Flow

```
 container metrics (Prometheus)
            │
            ▼
   Haystack context  ──►  Agent LLM decision  ──►  structured decision
 {metrics snapshot}       (Prompt 2: action,        {scale_up, confidence,
                           confidence, reasoning}     reasoning}
            │
            ▼
   agent/executor.py  ──►  mode: gitops  ──►  agent/gitops.py (GitOpsExecutor)
            │
            ▼
 ┌───────────────────────────────────────────────────────────────────┐
 │ 1. clone/pull the manifests repo (GITOPS_REPO_URL @ BRANCH)        │
 │ 2. edit ONLY the replicas field in GITOPS_MANIFEST_PATH            │
 │    (ruamel.yaml round-trip: comments + formatting preserved)       │
 │ 3. commit on a new branch  agent/scale-<service>-<UTC timestamp>   │
 │    message + PR body carry: metric snapshot, LLM reasoning,        │
 │    confidence score, and a link to the audit-log entry            │
 │ 4. push (repo-scoped token) and open a PR via the GitHub/GitLab API│
 │ 5. post the PR link to Slack                                       │
 └───────────────────────────────────────────────────────────────────┘
            │
            ▼
     Human review  ──►  merge  ──►  Argo CD / Flux / pipeline  ──►  cluster converges
   (or a separate           (NOT the agent)        (existing GitOps tool applies it)
    approval workflow)
```

The agent's audit trail (`agent/audit.py`) records every proposal with a
correlation id (`ref`), and the PR links back to it:
`python agent/audit.py recent --ref <ref>`.

## Enabling it

1. Set the `GITOPS_*` variables in `.env` (see `.env.example`). The PR API
   token needs **only** pull-request write + contents write **on the target
   repo** — not account-wide, admin, or workflow scope.
2. In `agent/policies.yaml`, set `mode: gitops` on the action(s) you want (or
   remove `mode:` entirely — `gitops` is the default). Optionally add a
   per-action `gitops:` block:

   ```yaml
   scale_up:
     mode: gitops
     delta: 1
     gitops:
       manifest_kind: kubernetes        # kubernetes | compose
       replicas_key_path: [spec, replicas]
       on_existing_pr: update           # update | skip
       branch_prefix: agent/scale
   ```

3. Keep `AGENT_DRY_RUN=true` (the default) until you've reviewed the policy. In
   dry-run, GitOps mode logs the PR it *would* open and does nothing.

## What each manifest kind edits

| `manifest_kind` | field bumped (default) | override with |
|---|---|---|
| `kubernetes` | the `spec.replicas` of the `Deployment`/`StatefulSet` whose `metadata.name` equals `target_service` | `replicas_key_path` |
| `compose` | `services.<target_service>.deploy.replicas` in a single-document compose file | `replicas_key_path` |

The new replica count is `clamp(current ± delta, scale_bounds)` — read from the
manifest itself, and clamped by the same in-code bounds as local mode.

## Fail-closed behavior

GitOps mode **never guesses a structure to insert**. It logs the error, posts a
Slack message that remediation could not be proposed, and takes no action when:

- the manifest file does not exist at `GITOPS_MANIFEST_PATH`;
- the file is not valid YAML;
- no `Deployment`/`StatefulSet` (or compose service) matches `target_service`;
- the expected replicas field is absent, or is not a plain integer (e.g. a
  Helm/Kustomize template placeholder);
- `GITOPS_REPO_URL` / the token / (`GITOPS_MANIFEST_PATH`) are unset;
- `GITOPS_SIGN_COMMITS=true` but no `GITOPS_SIGNING_KEY` is configured — it will
  **not** push unsigned;
- committing fails because the repo requires signed commits and signing is not
  working.

Expected, non-bug conditions (logged at WARNING, still no action):

- **push rejected by branch protection / a pre-receive hook.** Give the token
  push access to the `agent/*` branch namespace, or adjust the protection rule.
- **an open PR for the same service already exists.** Controlled by
  `on_existing_pr`: `update` re-pushes the change onto that PR's branch (no
  duplicate PR); `skip` leaves it alone and notes it in the log.

Network failure mid-clone: the partial clone directory is removed before a
single retry; a second failure fails closed.

## Not in scope (deliberately)

**Auto-merge is not part of this flow, under any configuration.** Merging stays
a human action. An auto-merge policy — if it is ever added — must be a separate,
clearly-labeled change with its own guardrails (required checks, approvals,
service allow-list, business-hours window, …), never bundled in here.
