"""SQLite audit trail for the agent executor, plus a read-only history view.

Every execution attempt (dry-run or live) is persisted here so there is a
durable record of what the autonomous agent did, when, on whose approval, and
with what result.

Read-only CLI / HTTP:

    python agent/audit.py recent --limit 20
    python agent/audit.py recent --action scale_up --since 2h --json
    python agent/audit.py serve --host 127.0.0.1 --port 8787
        # GET /executions?limit=&action=   GET /approvals   (read-only)
"""

import argparse
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).with_name("data") / "agent_audit.db"

# Outcomes recorded in the `executions` table.
OUTCOMES = (
    "executed",  # ran live, exit 0
    "dry_run",  # AGENT_DRY_RUN active, nothing executed
    "awaiting_approval",  # queued for human sign-off
    "rate_limited",  # per-hour cap reached
    "blocked_policy",  # action not in allowed_actions
    "timeout",  # command killed after AGENT_ACTION_TIMEOUT
    "error",  # policy error, launch failure, or non-zero exit
    "pr_opened",  # gitops mode: pull request opened
    "pr_updated",  # gitops mode: existing pull request branch updated
    "pr_exists",  # gitops mode: open PR already existed, skipped
    "noop",  # nothing to change (already at desired state)
)


def db_path() -> Path:
    return Path(os.getenv("AGENT_DB_PATH") or DEFAULT_DB_PATH)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    _ensure_schema(conn)
    return conn


@contextmanager
def connection():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS executions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT NOT NULL,
            action      TEXT NOT NULL,
            mode        TEXT NOT NULL,        -- dry_run | live | none
            outcome     TEXT NOT NULL,
            quantity    INTEGER,
            command     TEXT,
            exit_code   INTEGER,
            stdout      TEXT DEFAULT '',
            stderr      TEXT DEFAULT '',
            approved_by TEXT,
            error       TEXT,
            ref         TEXT,             -- decision correlation id (links PRs, logs)
            model       TEXT              -- LLM model that produced the decision acted on
        );
        CREATE INDEX IF NOT EXISTS ix_executions_ts ON executions(ts);
        CREATE INDEX IF NOT EXISTS ix_executions_ref ON executions(ref);

        CREATE TABLE IF NOT EXISTS approvals (
            id           TEXT PRIMARY KEY,
            ts_requested TEXT NOT NULL,
            action       TEXT NOT NULL,
            quantity     INTEGER,
            command      TEXT NOT NULL,
            status       TEXT NOT NULL,       -- pending | approved | denied | expired
            expires_at   TEXT NOT NULL,
            ts_decided   TEXT,
            decided_by   TEXT
        );

        CREATE TABLE IF NOT EXISTS state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Migration: add columns to executions tables created before they existed.
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(executions)")}
    if "ref" not in cols:
        conn.execute("ALTER TABLE executions ADD COLUMN ref TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_executions_ref ON executions(ref)")
    if "model" not in cols:
        conn.execute("ALTER TABLE executions ADD COLUMN model TEXT")


def _clip(s, n=10000):
    s = s or ""
    if isinstance(s, bytes):
        s = s.decode(errors="replace")
    return s[:n]


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def record_execution(
    action,
    *,
    mode,
    outcome,
    quantity=None,
    command=None,
    exit_code=None,
    stdout="",
    stderr="",
    approved_by=None,
    error=None,
    ref=None,
    model=None,
) -> None:
    if outcome not in OUTCOMES:
        outcome = "error"
    cmd_text = " ".join(command) if isinstance(command, (list, tuple)) else command
    with connection() as conn:
        conn.execute(
            """INSERT INTO executions
                 (ts, action, mode, outcome, quantity, command, exit_code,
                  stdout, stderr, approved_by, error, ref, model)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                utcnow_iso(),
                action,
                mode,
                outcome,
                quantity,
                cmd_text,
                exit_code,
                _clip(stdout),
                _clip(stderr),
                approved_by,
                error,
                ref,
                model,
            ),
        )


def get_state(key, default=None):
    with connection() as conn:
        row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_state(key, value) -> None:
    with connection() as conn:
        conn.execute(
            "INSERT INTO state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


# --------------------------------------------------------------------------- #
# Readers
# --------------------------------------------------------------------------- #
def executed_count_since(seconds: int) -> int:
    """Number of live (outcome='executed') actions in the last `seconds`."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM executions " "WHERE outcome = 'executed' AND ts >= ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"])


def gitops_pr_count_since(seconds: int) -> int:
    """GitOps PRs opened or updated in the last `seconds` (for rate limiting)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM executions "
            "WHERE outcome IN ('pr_opened', 'pr_updated') AND ts >= ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"])


def pending_approval_count() -> int:
    """Approvals still waiting for a human decision (not yet expired)."""
    with connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM approvals " "WHERE status = 'pending' AND expires_at >= ?",
            (utcnow_iso(),),
        ).fetchone()
        return int(row["n"])


def recent_executions(limit=20, action=None, since_iso=None, ref=None, model=None):
    q = "SELECT * FROM executions"
    clauses, args = [], []
    if action:
        clauses.append("action = ?")
        args.append(action)
    if since_iso:
        clauses.append("ts >= ?")
        args.append(since_iso)
    if ref:
        clauses.append("ref = ?")
        args.append(ref)
    if model:
        clauses.append("model = ?")
        args.append(model)
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with connection() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def parse_since(s):
    """Accept an ISO timestamp or a relative shorthand like '30m', '2h', '1d'."""
    if not s:
        return None
    s = s.strip()
    units = {"m": 60, "h": 3600, "d": 86400}
    if len(s) > 1 and s[-1] in units and s[:-1].isdigit():
        delta = timedelta(seconds=int(s[:-1]) * units[s[-1]])
        return (datetime.now(timezone.utc) - delta).isoformat()
    return s


# --------------------------------------------------------------------------- #
# CLI / HTTP
# --------------------------------------------------------------------------- #
def _cmd_recent(args) -> int:
    rows = recent_executions(args.limit, args.action, parse_since(args.since), args.ref, args.model)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("(no executions recorded)")
        return 0
    print(
        f"{'timestamp':<27}  {'action':<10}  {'mode':<7}  {'outcome':<17}  "
        f"{'model':<24}  {'exit':<4}  command"
    )
    for r in rows:
        print(
            f"{r['ts']:<27}  {r['action']:<10}  {r['mode']:<7}  "
            f"{r['outcome']:<17}  {str(r.get('model') or '-'):<24}  "
            f"{str(r['exit_code']):<4}  {(r['command'] or '')[:60]}"
        )
    return 0


def _cmd_serve(args) -> int:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import urlparse, parse_qs

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, payload):
            body = json.dumps(payload, indent=2).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            limit = int(qs.get("limit", ["20"])[0])
            if u.path == "/executions":
                self._send(
                    200,
                    recent_executions(
                        limit,
                        qs.get("action", [None])[0],
                        parse_since(qs.get("since", [None])[0]),
                        qs.get("ref", [None])[0],
                        qs.get("model", [None])[0],
                    ),
                )
            elif u.path == "/approvals":
                import approvals

                self._send(200, approvals.list_all(limit))
            elif u.path in ("/", "/health"):
                self._send(200, {"ok": True, "db": str(db_path())})
            else:
                self._send(404, {"error": "not found"})

        def _read_only(self):
            self._send(405, {"error": "audit API is read-only"})

        do_POST = do_PUT = do_DELETE = do_PATCH = _read_only  # noqa: N815

        def log_message(self, *a):  # silence default stderr logging
            pass

    srv = HTTPServer((args.host, args.port), Handler)
    print(f"audit read-only API on http://{args.host}:{args.port}  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="agent executor audit trail (read-only)")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("recent", help="show recent execution attempts")
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--action", default=None)
    r.add_argument("--since", default=None, help="ISO time or shorthand: 30m, 2h, 1d")
    r.add_argument("--ref", default=None, help="filter by decision correlation id")
    r.add_argument("--model", default=None, help="filter by the LLM model that decided")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_recent)

    s = sub.add_parser("serve", help="tiny read-only HTTP view")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8787)
    s.set_defaults(func=_cmd_serve)

    args = p.parse_args(argv)
    if not getattr(args, "func", None):
        args = p.parse_args(["recent"])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
