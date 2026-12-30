"""SQLite connection, schema initialization, and explicit transaction helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from backend.config import SCHEMA_PATH, parse_iso_date

BUSY_TIMEOUT_MS = 5000


class Database:
    """Thin SQLite wrapper enforcing foreign keys, WAL mode, and explicit transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        """Open a fresh SQLite connection with required PRAGMAs."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,  # Explicit BEGIN / COMMIT / ROLLBACK control.
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
        return conn

    def initialize(self) -> None:
        """Enable WAL mode and create tables, constraints, and indexes."""
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(schema_sql)
            # executescript resets nothing, but re-assert foreign keys for clarity.
            conn.execute("PRAGMA foreign_keys = ON;")
        finally:
            conn.close()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a managed SQLite connection closed on exit."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Run a block inside an explicit SQLite transaction."""
        conn = self.connect()
        begin_sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
        try:
            conn.execute(begin_sql)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def is_empty(self) -> bool:
        """Return True when no seed data has been inserted yet."""
        with self.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM customers").fetchone()
            return int(row["cnt"]) == 0

    def get_ledger_date(self, conn: sqlite3.Connection | None = None) -> date:
        """Read the fixed ledger_date from the meta table."""
        query = "SELECT value FROM meta WHERE key = 'ledger_date'"
        if conn is not None:
            row = conn.execute(query).fetchone()
        else:
            with self.connection() as owned:
                row = owned.execute(query).fetchone()
        if row is None:
            raise RuntimeError("meta.ledger_date is missing; database is not initialized.")
        return parse_iso_date(row["value"])

    def clear_all_data(self) -> None:
        """Delete all rows in foreign-key-safe order inside one immediate transaction."""
        tables = (
            "refunds",
            "escalations",
            "refund_operations",
            "shipments",
            "orders",
            "customers",
            "sessions",
            "gateway_transactions",
            "meta",
        )
        with self.transaction(immediate=True) as conn:
            for table in tables:
                conn.execute(f"DELETE FROM {table}")
