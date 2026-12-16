"""SQLite persistence: thread-local connections, migrations, integrity checks, backups."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def now() -> float:
    return time.time()


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def loads(text: str | None, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    return json.loads(text)


# Connections still open, by thread id, so teardown can close them even after their Database was discarded.
_OPEN: dict[int, list[sqlite3.Connection]] = {}
_OPEN_LOCK = threading.Lock()


class Database:
    """One SQLite file; one connection per thread (sqlite3 objects are not thread-safe).

    Each thread closes its own connection with close(): worker threads do so when a task ends, the CLI on exit.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()

    @staticmethod
    def close_all_in_thread() -> None:
        """Close every connection the calling thread opened, on any Database (test and eval teardown)."""
        with _OPEN_LOCK:
            conns = _OPEN.pop(threading.get_ident(), [])
        for c in conns:
            c.close()

    # --- connections ------------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)  # autocommit; explicit txns
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            with _OPEN_LOCK:
                _OPEN.setdefault(threading.get_ident(), []).append(c)
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None
            with _OPEN_LOCK:
                mine = _OPEN.get(threading.get_ident(), [])
                if c in mine:
                    mine.remove(c)

    @contextmanager
    def tx(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """Transaction. IMMEDIATE takes the write lock up front so claim races are impossible."""
        c = self.conn
        if c.in_transaction:  # nested: SAVEPOINT so a failing inner block rolls back only itself (audit B13)
            name = f"sp_{id(object())}"
            c.execute(f"SAVEPOINT {name}")
            try:
                yield c
                c.execute(f"RELEASE {name}")
            except BaseException:
                c.execute(f"ROLLBACK TO {name}")
                c.execute(f"RELEASE {name}")
                raise
            return
        c.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def insert(self, sql: str, params: tuple | dict = ()) -> int:
        """Execute an INSERT and return the new row id (raises if no row was inserted)."""
        rowid = self.conn.execute(sql, params).lastrowid
        if rowid is None:
            raise sqlite3.OperationalError("INSERT produced no row id")
        return rowid

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def scalar(self, sql: str, params: tuple | dict = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        return default if row is None or row[0] is None else row[0]

    # --- migrations -------------------------------------------------------
    def migrate(self) -> list[str]:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
        applied = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
        newly: list[str] = []
        for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = f.stem
            if version in applied:
                continue
            script = f.read_text()
            # executescript commits implicitly; wrap so a failed migration leaves no partial schema.
            try:
                c.executescript(
                    "BEGIN;\n" + script + f"\nINSERT INTO schema_migrations VALUES ('{version}', {now()});\nCOMMIT;"
                )
            except sqlite3.Error:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            newly.append(version)
        return newly

    def schema_version(self) -> str | None:
        try:
            return self.scalar("SELECT max(version) FROM schema_migrations")
        except sqlite3.OperationalError:
            return None

    # --- integrity & backup ------------------------------------------------
    def integrity_check(self) -> list[str]:
        problems = [r[0] for r in self.all("PRAGMA integrity_check") if r[0] != "ok"]
        problems += [f"foreign key violation: {tuple(r)}" for r in self.all("PRAGMA foreign_key_check")]
        # Application invariants
        for r in self.all("SELECT id FROM tasks WHERE status='running' AND lease_expires IS NULL"):
            problems.append(f"task {r['id']} running without lease")
        for r in self.all("SELECT id FROM approvals WHERE status='executed' AND executed_at IS NULL"):
            problems.append(f"approval {r['id']} executed without timestamp")
        return problems

    def backup(self, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"cbid-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.sqlite3"
        target = sqlite3.connect(dest)
        try:
            self.conn.backup(target)
        finally:
            target.close()
        return dest

    # --- small helpers ----------------------------------------------------
    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM system_state WHERE key=?", (key,))
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO system_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now()),
        )

    def audit(self, actor: str, action: str, target: str | None = None, **details: Any) -> None:
        self.execute(
            "INSERT INTO audit_log(ts,actor,action,target,details) VALUES(?,?,?,?,?)",
            (now(), actor, action, target, dumps(details) if details else None),
        )

    def record_failure(self, component: str, error_type: str, message: str, task_id: str | None = None) -> None:
        self.execute(
            "INSERT INTO failures(task_id,component,error_type,message,created_at) VALUES(?,?,?,?,?)",
            (task_id, component, error_type, message[:4000], now()),
        )

    def record_usage(self, kind: str, amount: float, provider: str | None = None, task_id: str | None = None) -> None:
        self.execute(
            "INSERT INTO resource_usage(ts,provider,task_id,kind,amount) VALUES(?,?,?,?,?)",
            (now(), provider, task_id, kind, amount),
        )

    def usage_since(self, kind: str, since: float) -> float:
        return float(self.scalar("SELECT sum(amount) FROM resource_usage WHERE kind=? AND ts>=?", (kind, since), 0.0))
