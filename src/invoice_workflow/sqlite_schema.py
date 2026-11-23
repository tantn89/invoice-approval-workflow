"""SQLite DDL for invoice state, stored PDFs, the audit log and small key/value state."""

from __future__ import annotations

import sqlite3
from pathlib import Path

DDL = """
CREATE TABLE IF NOT EXISTS invoices (
    id                 INTEGER PRIMARY KEY,
    idempotency_key    TEXT NOT NULL UNIQUE,
    message_id         TEXT NOT NULL,
    sender             TEXT NOT NULL DEFAULT '',
    filename           TEXT NOT NULL,
    attachment_sha256  TEXT NOT NULL,
    status             TEXT NOT NULL,
    retry_from         TEXT,
    failed_runs        INTEGER NOT NULL DEFAULT 0,
    last_error         TEXT,
    dead_letter_reason TEXT,
    pdf_text           TEXT,
    extraction_json    TEXT,
    validation_json    TEXT,
    decision_json      TEXT,
    vendor_key         TEXT,
    number_key         TEXT,
    approval_ref       TEXT,
    decided_by         TEXT,
    ledger_ref         TEXT,
    lease_until        TEXT,
    lease_token        TEXT,
    next_attempt_at    TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS invoices_status ON invoices(status);
CREATE INDEX IF NOT EXISTS invoices_vendor_number ON invoices(vendor_key, number_key);

CREATE TABLE IF NOT EXISTS documents (
    invoice_id INTEGER PRIMARY KEY REFERENCES invoices(id),
    pdf        BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id),
    ts          TEXT NOT NULL,
    event       TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT,
    actor       TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_invoice ON audit_log(invoice_id);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """Open (and create) the DB in autocommit mode; callers use explicit transactions."""
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if str(db_path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(DDL)
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}
    if "lease_token" not in columns:  # databases created before leases were fenced
        conn.execute("ALTER TABLE invoices ADD COLUMN lease_token TEXT")
    return conn
