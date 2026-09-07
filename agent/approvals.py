"""Pending-approval queue for executor actions that require human sign-off.

Interactive Slack buttons need a public callback endpoint + request-signature
verification, which is out of scope here. Instead, an action that
`requires_approval` is written to a durable queue (the SQLite audit DB) and a
plain Slack message tells an operator how to approve it from the CLI:

    python agent/approvals.py list
    python agent/approvals.py approve ap_1a2b3c4d --by alice
    python agent/approvals.py deny    ap_1a2b3c4d --by alice

`approve` runs the action immediately (subject to the same rate-limit and
in-code bound checks as any other execution).
"""

import argparse
import getpass
import json
import uuid
from datetime import datetime, timedelta, timezone

import audit

DEFAULT_TTL_SECONDS = 3600


def _now():
    return datetime.now(timezone.utc)


def expire_stale() -> None:
    with audit.connection() as conn:
        conn.execute(
            "UPDATE approvals SET status = 'expired' "
            "WHERE status = 'pending' AND expires_at < ?",
            (audit.utcnow_iso(),),
        )


def find_open_pending(action):
    """Newest still-pending approval for `action`, or None. Expires stale rows first."""
    expire_stale()
    with audit.connection() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE action = ? AND status = 'pending' "
            "ORDER BY ts_requested DESC LIMIT 1",
            (action,),
        ).fetchone()
        return dict(row) if row else None


def create_pending(action, command, quantity=None, ttl_seconds=DEFAULT_TTL_SECONDS):
    approval_id = "ap_" + uuid.uuid4().hex[:8]
    cmd_text = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
    expires_at = (_now() + timedelta(seconds=ttl_seconds)).isoformat()
    with audit.connection() as conn:
        conn.execute(
            "INSERT INTO approvals "
            "(id, ts_requested, action, quantity, command, status, expires_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (approval_id, audit.utcnow_iso(), action, quantity, cmd_text, expires_at),
        )
    return {
        "id": approval_id,
        "action": action,
        "command": cmd_text,
        "quantity": quantity,
        "expires_at": expires_at,
    }


def get(approval_id):
    with audit.connection() as conn:
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return dict(row) if row else None


def list_all(limit=50):
    with audit.connection() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM approvals ORDER BY ts_requested DESC LIMIT ?", (int(limit),)
            )
        ]


def _decide(approval_id, status, by):
    expire_stale()
    row = get(approval_id)
    if row is None:
        return None, f"no such approval: {approval_id}"
    if row["status"] != "pending":
        return row, f"approval {approval_id} is already '{row['status']}'"
    with audit.connection() as conn:
        conn.execute(
            "UPDATE approvals SET status = ?, ts_decided = ?, decided_by = ? " "WHERE id = ?",
            (status, audit.utcnow_iso(), by, approval_id),
        )
    row.update(status=status, decided_by=by)
    return row, None


def approve(approval_id, by):
    row, err = _decide(approval_id, "approved", by)
    if err:
        return {"ok": False, "error": err, "approval": row}
    import executor  # lazy import: avoids an executor <-> approvals import cycle

    result = executor.execute_action(
        row["action"], quantity=row["quantity"], approved_by=by, _approval_id=approval_id
    )
    return {"ok": result.outcome == "executed", "approval": row, "execution": result.as_dict()}


def deny(approval_id, by):
    row, err = _decide(approval_id, "denied", by)
    return {"ok": err is None, "error": err, "approval": row}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _cmd_list(args) -> int:
    rows = list_all(args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("(no approvals on record)")
        return 0
    print(
        f"{'id':<12}  {'action':<10}  {'status':<9}  {'requested':<27}  "
        f"{'decided_by':<12}  command"
    )
    for r in rows:
        print(
            f"{r['id']:<12}  {r['action']:<10}  {r['status']:<9}  "
            f"{r['ts_requested']:<27}  {(r['decided_by'] or ''):<12}  "
            f"{r['command'][:60]}"
        )
    return 0


def _cmd_decide(args) -> int:
    by = args.by or getpass.getuser()
    fn = approve if args.cmd == "approve" else deny
    res = fn(args.id, by)
    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("ok") else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="executor pending-approval queue")
    sub = p.add_subparsers(dest="cmd")

    ls = sub.add_parser("list", help="list approvals (newest first)")
    ls.add_argument("--limit", type=int, default=50)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_list)

    for name in ("approve", "deny"):
        d = sub.add_parser(name, help=f"{name} a pending approval by id")
        d.add_argument("id")
        d.add_argument("--by", default=None, help="operator name (defaults to $USER)")
        d.set_defaults(func=_cmd_decide)

    args = p.parse_args(argv)
    if not getattr(args, "func", None):
        p.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
