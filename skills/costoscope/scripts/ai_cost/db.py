from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_event (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_line INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    session_id TEXT NOT NULL,
    parent_session_id TEXT,
    request_id TEXT,
    provider TEXT,
    model TEXT NOT NULL,
    speed TEXT,
    repo TEXT,
    branch TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_event(occurred_at);
CREATE INDEX IF NOT EXISTS idx_usage_session ON usage_event(source, session_id);
CREATE INDEX IF NOT EXISTS idx_usage_repo ON usage_event(repo);
CREATE INDEX IF NOT EXISTS idx_usage_branch ON usage_event(branch);

CREATE TABLE IF NOT EXISTS scan_state (
    source TEXT NOT NULL,
    source_file TEXT NOT NULL,
    offset INTEGER NOT NULL DEFAULT 0,
    line_no INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source, source_file)
);

CREATE TABLE IF NOT EXISTS work_item (
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    source_url TEXT,
    kind TEXT NOT NULL DEFAULT 'pr',
    branch TEXT,
    merged_at TEXT,
    merge_commit TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_item_repo ON work_item(repo);

CREATE TABLE IF NOT EXISTS git_commit (
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    work_item_id TEXT,
    authored_at TEXT,
    subject TEXT NOT NULL,
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, sha)
);

CREATE TABLE IF NOT EXISTS commit_file (
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    path TEXT NOT NULL,
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    module TEXT,
    PRIMARY KEY (repo, sha, path)
);

CREATE TABLE IF NOT EXISTS attribution (
    event_id TEXT NOT NULL REFERENCES usage_event(id) ON DELETE CASCADE,
    work_item_id TEXT NOT NULL REFERENCES work_item(id),
    weight REAL NOT NULL DEFAULT 1.0,
    method TEXT NOT NULL DEFAULT 'manual',
    confidence TEXT NOT NULL DEFAULT 'explicit',
    evidence TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (event_id, work_item_id)
);
CREATE INDEX IF NOT EXISTS idx_attribution_work_item ON attribution(work_item_id);

CREATE TABLE IF NOT EXISTS invoice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    amount REAL NOT NULL,
    currency TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'invoice',
    label TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    repo TEXT,
    created_at TEXT NOT NULL
);
"""


def connect(data_dir: Path, *, create: bool = True) -> sqlite3.Connection:
    """Open the ledger, creating the database and its schema when needed."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(data_dir / "ledger.sqlite"))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if create:
        connection.executescript(SCHEMA)
        connection.commit()
    return connection


def row_dict(row: sqlite3.Row) -> dict:
    return dict(row)
