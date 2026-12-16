"""Single local SQLite file. Each unit of work owns a connection and transaction."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3

from .contracts import Rejection
from .encoding import digest, dump, load


SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    pharmacy TEXT NOT NULL, revision INTEGER NOT NULL, ref TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(pharmacy,revision)
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, pharmacy TEXT NOT NULL, actor TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('purchase','query')),
    goal TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN
      ('planning','pending','edited','approved','reserved','uncertain','cancelled','stopped')),
    run TEXT, risk TEXT, current_order TEXT, approval TEXT, dispatch TEXT UNIQUE,
    checkpoint TEXT, checkpoint_hash TEXT, epoch INTEGER NOT NULL DEFAULT 0,
    UNIQUE(pharmacy,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_purchase ON tasks(pharmacy)
    WHERE mode='purchase' AND phase NOT IN ('cancelled','stopped');
CREATE TABLE IF NOT EXISTS evidence (
    pharmacy TEXT NOT NULL, task TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(pharmacy,task,kind,id), FOREIGN KEY(pharmacy,task) REFERENCES tasks(pharmacy,id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, pharmacy TEXT NOT NULL, task TEXT NOT NULL, kind TEXT NOT NULL,
    at TEXT NOT NULL, payload TEXT NOT NULL, FOREIGN KEY(pharmacy,task) REFERENCES tasks(pharmacy,id)
);
CREATE INDEX IF NOT EXISTS task_events ON events(pharmacy,task,seq);
CREATE TABLE IF NOT EXISTS sheet_status (
    pharmacy TEXT PRIMARY KEY, observation TEXT NOT NULL, state TEXT NOT NULL, snapshot TEXT
);
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY, pharmacy TEXT NOT NULL, task TEXT NOT NULL, approval TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('NOT_ATTEMPTED','FAILED','UNCERTAIN','ACCEPTED','RECEIVED')),
    attempts INTEGER NOT NULL DEFAULT 0, retryable INTEGER NOT NULL DEFAULT 0,
    checks INTEGER NOT NULL DEFAULT 0, cause TEXT, provider_id TEXT, receipt TEXT,
    UNIQUE(pharmacy,task,approval), FOREIGN KEY(pharmacy,task) REFERENCES tasks(pharmacy,id)
);
CREATE TABLE IF NOT EXISTS forecast_cache (
    pharmacy TEXT NOT NULL, task TEXT NOT NULL, dependencies TEXT NOT NULL, ref TEXT NOT NULL,
    PRIMARY KEY(pharmacy,task,dependencies), FOREIGN KEY(pharmacy,task) REFERENCES tasks(pharmacy,id)
);
"""


@dataclass(frozen=True)
class Principal:
    """Issued by a host authentication callback, never parsed from the model."""
    pharmacy: str
    actor: str
    pharmacist: bool
    recipients: frozenset[str]


class Store:
    def __init__(self, path: Path, *, retention: timedelta | None = None):
        if retention is not None and retention <= timedelta(0):
            raise ValueError("positive retention period required")
        self.path, self.retention = path, retention
        self._recent = {}
        with self.transaction() as db:
            db.executescript(SCHEMA)
            # Batch 2 identities predate the transport ledger. Preserve existing holds on upgrade.
            db.execute("""INSERT OR IGNORE INTO deliveries(id,pharmacy,task,approval,state,cause)
                SELECT dispatch,pharmacy,id,approval,
                       CASE phase WHEN 'uncertain' THEN 'UNCERTAIN' ELSE 'NOT_ATTEMPTED' END,
                       'LEGACY_RESERVATION'
                FROM tasks WHERE phase IN ('reserved','uncertain') AND dispatch IS NOT NULL AND approval IS NOT NULL""")
            for table in ("snapshots", "evidence", "events"):
                for operation in ("UPDATE", "DELETE"):
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS keep_{table}_{operation}
                                   BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable'); END""")

    @contextmanager
    def transaction(self, *, write=False):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def task(db, principal, key):
        row = db.execute("SELECT * FROM tasks WHERE pharmacy=? AND id=? AND actor=?",
                         (principal.pharmacy, key, principal.actor)).fetchone()
        if row is None or (row["mode"] == "purchase" and not principal.pharmacist):
            raise Rejection("TASK_ACCESS_DENIED")
        return row

    @staticmethod
    def snapshot(db, pharmacy):
        return db.execute("SELECT * FROM snapshots WHERE pharmacy=? ORDER BY revision DESC LIMIT 1",
                          (pharmacy,)).fetchone()

    @staticmethod
    def put(db, task, kind, record):
        payload = dump((task["pharmacy"], task["id"], kind, record))
        ref = digest(payload)
        db.execute("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?)",
                   (task["pharmacy"], task["id"], kind, ref, payload))
        return ref

    def get(self, db, task, kind, ref, *, detached=False):
        row = db.execute("SELECT payload FROM evidence WHERE pharmacy=? AND task=? AND kind=? AND id=?",
                         (task["pharmacy"], task["id"], kind, ref)).fetchone()
        if row is None or digest(row[0]) != ref:
            raise Rejection("EVIDENCE_INTEGRITY_FAILURE")
        identity = task["pharmacy"], task["id"], kind, ref
        cached = self._recent.get(kind)
        if not detached and cached and cached[0] == identity:
            return cached[1]
        ph, key, tag, value = load(row[0])
        if (ph, key, tag) != (task["pharmacy"], task["id"], kind):
            raise Rejection("EVIDENCE_SCOPE_FAILURE")
        if not detached:
            self._recent[kind] = identity, value
        return value

    @staticmethod
    def event(db, task, kind, **details):
        db.execute("INSERT INTO events(pharmacy,task,kind,at,payload) VALUES (?,?,?,?,?)",
                   (task["pharmacy"], task["id"], kind, datetime.now(UTC).isoformat(), dump(details)))

