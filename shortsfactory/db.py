"""Base SQLite (mode WAL) : shorts, file de jobs, réglages modifiables, petit magasin clé/valeur.

Les anciennes bases (v1) sont migrées automatiquement : les colonnes manquantes sont ajoutées au démarrage."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS shorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT,
    topic TEXT,
    format TEXT,
    title TEXT,
    status TEXT NOT NULL,
    video_path TEXT,
    post_id TEXT,
    error TEXT,
    published_at TEXT,
    script_json TEXT,
    details_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_shorts_created ON shorts(created_at);
CREATE INDEX IF NOT EXISTS idx_shorts_topic ON shorts(topic);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    short_id INTEGER,
    payload_json TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    run_after TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Colonnes ajoutées depuis la v1 (ALTER TABLE si absentes)
NEW_COLUMNS = {
    "caption": "TEXT",
    "hashtags_json": "TEXT",
    "scheduled_at": "TEXT",
    "duration": "REAL",
    "topic_json": "TEXT",
    "auto_publish": "INTEGER DEFAULT 1",
    "error_stage": "TEXT",
    "updated_at": "TEXT",
    "thumb_path": "TEXT",
    "platforms_json": "TEXT",
}

# Statuts : queued, writing, rendering, rendered (à valider), scheduled, publishing,
#           published, dry_run, failed, rejected, skipped, cancelled
IN_FLIGHT = ("queued", "writing", "rendering", "publishing")
SETTLED = ("published", "dry_run", "failed", "rejected", "skipped", "cancelled")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._conn() as c:
            c.executescript(SCHEMA)
            have = {r["name"] for r in c.execute("PRAGMA table_info(shorts)")}
            for col, decl in NEW_COLUMNS.items():
                if col not in have:
                    c.execute(f"ALTER TABLE shorts ADD COLUMN {col} {decl}")

    @contextmanager
    def _conn(self):
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=15)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------ shorts
    def create(
        self,
        kind: str,
        topic: str,
        *,
        topic_data: dict | None = None,
        auto_publish: bool = True,
        status: str = "writing",
    ) -> int:
        now = iso(utcnow())
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO shorts(created_at, updated_at, kind, topic, status, topic_json, auto_publish) VALUES (?,?,?,?,?,?,?)",
                (now, now, kind, topic, status, json.dumps(topic_data, ensure_ascii=False) if topic_data else None, int(auto_publish)),
            )
            return int(cur.lastrowid)

    def update(self, short_id: int, **fields) -> None:
        if not fields:
            return
        for key in ("script_json", "details_json", "hashtags_json", "platforms_json", "topic_json"):
            if key in fields and fields[key] is not None and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE shorts SET {cols} WHERE id=?", (*fields.values(), short_id))

    def transition(self, short_id: int, allowed: tuple[str, ...], **fields) -> bool:
        """Change le statut seulement si le short est dans l'un des statuts `allowed` (atomique : un double clic
        ou deux onglets ne peuvent pas déclencher deux publications)."""
        for key in ("script_json", "details_json", "hashtags_json", "platforms_json", "topic_json"):
            if key in fields and fields[key] is not None and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k}=?" for k in fields)
        marks = ",".join("?" * len(allowed))
        with self._conn() as c:
            cur = c.execute(f"UPDATE shorts SET {cols} WHERE id=? AND status IN ({marks})", (*fields.values(), short_id, *allowed))
            return cur.rowcount == 1

    def get(self, short_id: int) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM shorts WHERE id=?", (short_id,)).fetchone()
            return dict(row) if row else None

    def delete(self, short_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM jobs WHERE short_id=?", (short_id,))
            c.execute("DELETE FROM shorts WHERE id=?", (short_id,))

    def list_shorts(self, statuses: tuple[str, ...] | None = None, q: str = "", limit: int = 60, offset: int = 0) -> list[dict]:
        where, args = self._filters(statuses, q)
        with self._conn() as c:
            rows = c.execute(
                f"SELECT * FROM shorts {where} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset)
            ).fetchall()
            return [dict(r) for r in rows]

    def count_shorts(self, statuses: tuple[str, ...] | None = None, q: str = "") -> int:
        where, args = self._filters(statuses, q)
        with self._conn() as c:
            return int(c.execute(f"SELECT COUNT(*) AS n FROM shorts {where}", args).fetchone()["n"])

    @staticmethod
    def _filters(statuses: tuple[str, ...] | None, q: str) -> tuple[str, list]:
        clauses: list[str] = []
        args: list[Any] = []
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        if q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(title LIKE ? OR topic LIKE ?)")
            args += [like, like]
        return ("WHERE " + " AND ".join(clauses)) if clauses else "", args

    def posted_since(self, since_utc: datetime) -> int:
        """Shorts publiés (ou simulés en dry-run) depuis `since_utc`."""
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM shorts WHERE published_at IS NOT NULL AND published_at >= ?", (iso(since_utc),)
            ).fetchone()
            return int(row["n"])

    def published_times(self, since_utc: datetime) -> list[str]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT published_at FROM shorts WHERE published_at IS NOT NULL AND published_at >= ? ORDER BY published_at",
                (iso(since_utc),),
            ).fetchall()
            return [r["published_at"] for r in rows]

    def inflight_auto(self) -> int:
        """Shorts automatiques déjà lancés mais pas encore publiés (comptent dans le quota du jour)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM shorts WHERE auto_publish=1 AND status IN ('queued','writing','rendering')"
            ).fetchone()
            return int(row["n"])

    def topic_seen(self, topic: str, since_utc: datetime) -> bool:
        with self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM shorts WHERE lower(topic)=lower(?) AND created_at >= ? AND status NOT IN ('failed','cancelled') LIMIT 1",
                (topic, iso(since_utc)),
            ).fetchone()
            return row is not None

    def recent(self, column: str, n: int) -> list[str]:
        assert column in {"title", "format", "topic"}
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {column} FROM shorts WHERE {column} IS NOT NULL AND status NOT IN ('failed','rejected','skipped','cancelled') "
                "ORDER BY id DESC LIMIT ?",
                (n,),
            ).fetchall()
            return [r[0] for r in rows]

    def stats(self) -> dict[str, int]:
        with self._conn() as c:
            rows = c.execute("SELECT status, COUNT(*) AS n FROM shorts GROUP BY status").fetchall()
            return {r["status"]: int(r["n"]) for r in rows}

    def due_scheduled(self, now_utc: datetime) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM shorts WHERE status='scheduled' AND scheduled_at IS NOT NULL AND scheduled_at <= ? ORDER BY scheduled_at",
                (iso(now_utc),),
            ).fetchall()
            return [dict(r) for r in rows]

    def consecutive_failures(self, scan: int = 20) -> int:
        """Nombre d'échecs d'affilée parmi les shorts les plus récents (les rejets/écartés ne comptent pas)."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT status FROM shorts WHERE status IN ('failed','published','dry_run','rendered','scheduled') ORDER BY id DESC LIMIT ?",
                (scan,),
            ).fetchall()
        n = 0
        for r in rows:
            if r["status"] != "failed":
                break
            n += 1
        return n

    def recent_errors(self, n: int = 5) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM shorts WHERE status='failed' ORDER BY id DESC LIMIT ?", (n,)).fetchall()
            return [dict(r) for r in rows]

    def prunable(self, before_utc: datetime) -> list[dict]:
        """Shorts réglés (publiés, échoués, rejetés…) plus vieux que `before_utc` dont les fichiers peuvent partir."""
        placeholders = ",".join("?" * len(SETTLED))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT id, video_path, thumb_path FROM shorts WHERE status IN ({placeholders}) AND created_at < ? "
                "AND (video_path IS NOT NULL OR thumb_path IS NOT NULL)",
                (*SETTLED, iso(before_utc)),
            ).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------------------- jobs
    def enqueue(self, type_: str, short_id: int | None = None, payload: dict | None = None, run_after: datetime | None = None) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO jobs(type, short_id, payload_json, status, created_at, run_after) VALUES (?,?,?,?,?,?)",
                (type_, short_id, json.dumps(payload or {}, ensure_ascii=False), "queued", iso(utcnow()), iso(run_after) if run_after else None),
            )
            return int(cur.lastrowid)

    def claim_next(self) -> dict | None:
        now = iso(utcnow())
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM jobs WHERE status='queued' AND (run_after IS NULL OR run_after <= ?) ORDER BY id LIMIT 1", (now,)
            ).fetchone()
            if not row:
                return None
            c.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now, row["id"]))
            job = dict(row)
            job["status"] = "running"
            job["payload"] = json.loads(job.get("payload_json") or "{}")
            return job

    def finish_job(self, job_id: int, status: str, error: str | None = None) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET status=?, finished_at=?, error=? WHERE id=?", (status, iso(utcnow()), error, job_id))

    def list_jobs(self, limit: int = 80) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def jobs_for_short(self, short_id: int, limit: int = 12) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM jobs WHERE short_id=? ORDER BY id DESC LIMIT ?", (short_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def job_counts(self) -> dict[str, int]:
        with self._conn() as c:
            rows = c.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
            return {r["status"]: int(r["n"]) for r in rows}

    def cancel_job(self, job_id: int) -> bool:
        with self._conn() as c:
            cur = c.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'", (iso(utcnow()), job_id))
            return cur.rowcount > 0

    def cancel_jobs_for_short(self, short_id: int) -> int:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status='cancelled', finished_at=? WHERE short_id=? AND status='queued'", (iso(utcnow()), short_id)
            )
            return cur.rowcount

    def has_active_job(self, short_id: int) -> bool:
        with self._conn() as c:
            row = c.execute("SELECT 1 FROM jobs WHERE short_id=? AND status IN ('queued','running') LIMIT 1", (short_id,)).fetchone()
            return row is not None

    def interrupted_jobs(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
            return [dict(r) for r in rows]

    def reset_job(self, job_id: int, status: str, error: str | None = None) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET status=?, started_at=NULL, error=? WHERE id=?", (status, error, job_id))

    # ---------------------------------------------------------------- réglages
    def settings_all(self) -> dict[str, Any]:
        with self._conn() as c:
            rows = c.execute("SELECT key, value FROM settings").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except ValueError:
                continue
        return out

    def setting_set(self, key: str, value: Any) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), iso(utcnow())),
            )

    def setting_delete(self, key: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM settings WHERE key=?", (key,))

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
