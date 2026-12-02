"""The Travel Desk store: one small portable layer over Postgres (production, schema `travel` in the
existing `insights` database on aterp) and SQLite (tests). SQL is written once with :name parameters;
JSON is kept as text and times as ISO strings, so both engines run the same statements.

One connection, one lock: the shared login has a connection budget (INFRA.md 5.1), and a Travel Desk request
is a few short statements. Every session has a statement timeout; a dropped connection is reopened once.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

SCHEMA_NAME = os.getenv("TD_SCHEMA", "travel")     # a test run uses its own schema and drops it afterwards
# The connection is KEPT between requests (0 = never let go). Letting it go after 20 s was a trap on the shared Postgres: when the server is at its
# connection limit (2 Dec 2026: ~125 of 125 in use, mostly people's laptops) a released connection cannot be reopened and every call fails.
# A held connection costs one slot, which is the budget this login needs anyway.
IDLE_CLOSE_S = int(os.getenv("TD_DB_IDLE_S", "0"))
CONNECT_TRIES = 3                                  # a full server often has a free slot a second later

_TABLES = [
    """CREATE TABLE IF NOT EXISTS td_people (
        emp_id TEXT PRIMARY KEY, data TEXT NOT NULL, seen_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS td_meta (k TEXT PRIMARY KEY, v TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_profiles (
        emp_id TEXT PRIMARY KEY, name_as_id TEXT, home_city TEXT, flight_seat TEXT, flight_meal TEXT,
        train_berth TEXT, bus_seat TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_staff (
        id {PK}, role TEXT NOT NULL, emp_id TEXT, phone TEXT, name TEXT, active INTEGER DEFAULT 1,
        unavailable_until TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_unavailable (emp_id TEXT PRIMARY KEY, until_date TEXT, note TEXT, by_id TEXT, at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_visits (
        id {PK}, traveller_id TEXT NOT NULL, raised_by_id TEXT NOT NULL, visit_type TEXT, client TEXT, location TEXT,
        from_date TEXT, to_date TEXT, purpose TEXT, travel_desk INTEGER DEFAULT 0, status TEXT NOT NULL,
        approver_id TEXT, covered_for TEXT, decided_by TEXT, decided_at TEXT, decision_note TEXT,
        created_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_groups (id {PK}, raised_by_id TEXT, created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_tickets (
        id {PK}, visit_id INTEGER NOT NULL, group_id INTEGER, traveller_id TEXT NOT NULL, status TEXT NOT NULL,
        urgent INTEGER DEFAULT 0, purpose_of_travel TEXT, chances_cancel INTEGER, remarks TEXT, files TEXT,
        closed_reason TEXT, created_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_legs (
        id {PK}, ticket_id INTEGER NOT NULL, leg_type TEXT NOT NULL, status TEXT NOT NULL, modes TEXT NOT NULL,
        snapshot TEXT, pending TEXT, edit_reason TEXT, version INTEGER DEFAULT 1, flagged TEXT,
        created_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_approvals (
        id {PK}, kind TEXT NOT NULL, visit_id INTEGER, ticket_id INTEGER, leg_id INTEGER, approver_id TEXT,
        approver_phone TEXT, covering_for TEXT, status TEXT NOT NULL, decided_by TEXT, decided_at TEXT, note TEXT,
        summary TEXT, created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_timeline (
        id {PK}, ticket_id INTEGER NOT NULL, leg_id INTEGER, at TEXT, by_id TEXT, channel TEXT, booked INTEGER DEFAULT 0,
        price DOUBLE PRECISION, remark TEXT, files TEXT, shared INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS td_bookings (
        id {PK}, ticket_id INTEGER NOT NULL, leg_ids TEXT, traveller_ids TEXT, status TEXT NOT NULL, channel TEXT,
        fare DOUBLE PRECISION, reschedule_amount DOUBLE PRECISION, platform_charges DOUBLE PRECISION,
        cancellation_fee DOUBLE PRECISION, refund DOUBLE PRECISION, card_label TEXT, card_last4 TEXT,
        hotel_name TEXT, remarks TEXT, ticket_file TEXT, extra TEXT, created_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_events (id {PK}, at TEXT, actor_id TEXT, kind TEXT, ref TEXT, data TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_sessions (
        phone TEXT PRIMARY KEY, state TEXT, last_inbound_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_msgs (id {PK}, phone TEXT, role TEXT, text TEXT, at TEXT, wamid TEXT)""",
    """CREATE TABLE IF NOT EXISTS td_seen (wamid TEXT PRIMARY KEY, at TEXT)""",
    # what the ERP asked us to send (notice / approval / share): the send log, one row per ERP reference, and the approval's answer
    """CREATE TABLE IF NOT EXISTS td_erp (
        id {PK}, kind TEXT NOT NULL, erp_ref TEXT NOT NULL, to_id TEXT, to_phone TEXT, to_name TEXT, status TEXT NOT NULL,
        detail TEXT, payload TEXT, decided_by TEXT, decided_at TEXT, note TEXT, created_at TEXT, updated_at TEXT,
        cb_status TEXT, cb_at TEXT, cb_tries INTEGER DEFAULT 0)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS td_erp_ref ON td_erp (kind, erp_ref)",
    "CREATE INDEX IF NOT EXISTS td_visits_trav ON td_visits (traveller_id, status)",
    "CREATE INDEX IF NOT EXISTS td_tickets_visit ON td_tickets (visit_id)",
    "CREATE INDEX IF NOT EXISTS td_tickets_status ON td_tickets (status)",
    "CREATE INDEX IF NOT EXISTS td_legs_ticket ON td_legs (ticket_id)",
    "CREATE INDEX IF NOT EXISTS td_appr_status ON td_approvals (status, approver_id)",
    "CREATE INDEX IF NOT EXISTS td_msgs_phone ON td_msgs (phone, id)",
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ago(hours: float = 0, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours, days=days)).isoformat(timespec="seconds")


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def loads(s, default=None):
    if s in (None, ""):
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")


class Db:
    def __init__(self, dsn: str = "sqlite://:memory:"):
        self.dsn = dsn
        self.pg = not dsn.startswith("sqlite")
        self._lock = threading.RLock()
        self._con = None
        self._depth = 0
        self._used = 0.0

    # ── connection ──
    def _connect(self):
        if self.pg:
            import psycopg2
            for i in range(CONNECT_TRIES):
                try:
                    con = psycopg2.connect(self.dsn, connect_timeout=10, keepalives=1, keepalives_idle=60, keepalives_interval=15, keepalives_count=4,
                                           options="-c statement_timeout=15000 -c idle_in_transaction_session_timeout=60000 "
                                                   f"-c search_path={SCHEMA_NAME},public")
                    con.autocommit = False
                    return con
                except psycopg2.OperationalError:
                    if i == CONNECT_TRIES - 1:
                        raise
                    time.sleep(1.5 * (i + 1))
        path = self.dsn.split("://", 1)[1] or ":memory:"
        con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        con.row_factory = sqlite3.Row
        return con

    def con(self):
        if self._con is None:
            self._con = self._connect()
        self._used = time.monotonic()
        return self._con

    def reap(self):
        """Close the connection when nobody has used it for a while (called every few seconds by the service)."""
        if IDLE_CLOSE_S > 0 and self.pg and self._con is not None and self._depth == 0 and time.monotonic() - self._used > IDLE_CLOSE_S:
            if self._lock.acquire(blocking=False):
                try:
                    if self._depth == 0:
                        self.close()
                finally:
                    self._lock.release()

    def close(self):
        with self._lock:
            if self._con is not None:
                try:
                    self._con.close()
                except Exception:
                    pass
                self._con = None

    def init(self):
        pk = "BIGSERIAL PRIMARY KEY" if self.pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        with self._lock:
            if self.pg:
                con = self.con()
                cur = con.cursor()
                # Only when missing: in axeserp the login owns its schema but may not create others, and Postgres checks
                # that right before IF NOT EXISTS (1 Dec 2026)
                cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (SCHEMA_NAME,))
                if not cur.fetchone():
                    cur.execute(f"CREATE SCHEMA {SCHEMA_NAME}")
                cur.execute(f"SET search_path TO {SCHEMA_NAME}, public")
                con.commit()
            for t in _TABLES:
                self._run(t.replace("{PK}", pk), {}, fetch=False)
            for col in ("cb_status TEXT", "cb_at TEXT", "cb_tries INTEGER DEFAULT 0"):      # td_erp as first created on 1 Dec had no callback columns
                try:
                    self._run(f"ALTER TABLE td_erp ADD COLUMN {'IF NOT EXISTS ' if self.pg else ''}{col}", {}, fetch=False)
                except Exception:
                    pass
            if self.pg:
                self.con().commit()

    def reset(self):
        """Tests only: an empty schema. Refuses the real one."""
        if SCHEMA_NAME == "travel":
            raise RuntimeError("reset() would drop the live schema: set TD_SCHEMA=travel_test for a test run")
        if self.pg:
            self._run(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE", {}, fetch=False)
            self.con().commit()
        self.init()

    # ── statements ──
    def _sql(self, sql: str) -> str:
        return _PARAM.sub(r"%(\1)s", sql) if self.pg else sql

    def _run(self, sql: str, params: dict, fetch: bool):
        sql = self._sql(sql)
        for attempt in (0, 1):
            try:
                con = self.con()
                if self.pg:
                    import psycopg2.extras
                    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                else:
                    cur = con.cursor()
                cur.execute(sql, params)
                rows = [dict(r) for r in cur.fetchall()] if (fetch and cur.description) else []
                last = getattr(cur, "lastrowid", None)
                if self.pg and self._depth == 0:
                    con.commit()
                return rows, last
            except Exception as e:
                if self.pg:
                    try:
                        self.con().rollback()
                    except Exception:
                        pass
                    if attempt == 0 and self._depth == 0 and e.__class__.__name__ in ("OperationalError", "InterfaceError"):
                        self.close()
                        continue
                raise

    def q(self, sql: str, **p) -> list[dict]:
        with self._lock:
            return self._run(sql, p, True)[0]

    def one(self, sql: str, **p) -> dict | None:
        rows = self.q(sql, **p)
        return rows[0] if rows else None

    def x(self, sql: str, **p) -> int | None:
        """Run a write. For an INSERT into a table with an id, returns that id."""
        with self._lock:
            if self.pg and re.match(r"\s*INSERT\s", sql, re.I) and "RETURNING" not in sql.upper() \
                    and re.search(r"INSERT\s+INTO\s+(td_people|td_meta|td_profiles|td_sessions|td_seen|td_unavailable)\b", sql, re.I) is None:
                rows, _ = self._run(sql.rstrip().rstrip(";") + " RETURNING id", p, True)
                return rows[0]["id"] if rows else None
            _, last = self._run(sql, p, False)
            return last

    @contextmanager
    def tx(self):
        """All-or-nothing: a request that fails halfway leaves nothing behind."""
        with self._lock:
            self._depth += 1
            if self._depth == 1 and not self.pg:
                self.con().execute("BEGIN")
            try:
                yield self
                if self._depth == 1:
                    self.con().commit() if self.pg else self.con().execute("COMMIT")
            except BaseException:
                if self._depth == 1:
                    try:
                        self.con().rollback() if self.pg else self.con().execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                self._depth -= 1
