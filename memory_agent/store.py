"""Shared memory store for multi-agent systems.

A small, dependency-free, SQLite-backed store that several agents can read
and write concurrently.  Every record carries provenance (who wrote it,
when, and from what source), a monotonically increasing version for
optimistic concurrency, an optional TTL, tags for retrieval, and a
visibility scope (``private`` / ``team`` / ``public``).  An append-only
history table makes every change auditable and reversible.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

VISIBILITIES = ("private", "team", "public")


class MemoryError_(Exception):
    """Base class for store errors."""


class NotFoundError(MemoryError_):
    pass


class PermissionDeniedError(MemoryError_):
    pass


class VersionConflictError(MemoryError_):
    """Raised when ``expected_version`` does not match the stored version."""

    def __init__(self, namespace: str, key: str, expected: int, actual: int):
        super().__init__(
            f"version conflict on {namespace}/{key}: "
            f"expected {expected}, found {actual}"
        )
        self.namespace, self.key = namespace, key
        self.expected, self.actual = expected, actual


@dataclass
class MemoryRecord:
    namespace: str
    key: str
    value: Any
    owner: str
    visibility: str = "team"
    tags: list = field(default_factory=list)
    version: int = 1
    source: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    expires_at: Optional[float] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _now() -> float:
    return time.time()


def _tokens(text: str) -> list:
    return re.findall(r"[a-z0-9_]+", text.lower())


class MemoryStore:
    """Thread-safe shared memory backed by a single SQLite file.

    Pass ``":memory:"`` for an ephemeral store (tests, demos).
    """

    def __init__(self, db_path: str | Path = "memory.db"):
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    namespace  TEXT NOT NULL,
                    key        TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    owner      TEXT NOT NULL,
                    visibility TEXT NOT NULL DEFAULT 'team',
                    tags_json  TEXT NOT NULL DEFAULT '[]',
                    version    INTEGER NOT NULL DEFAULT 1,
                    source     TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL,
                    PRIMARY KEY (namespace, key)
                );
                CREATE TABLE IF NOT EXISTS history (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace  TEXT NOT NULL,
                    key        TEXT NOT NULL,
                    action     TEXT NOT NULL,
                    actor      TEXT NOT NULL,
                    version    INTEGER NOT NULL,
                    value_json TEXT,
                    note       TEXT NOT NULL DEFAULT '',
                    ts         REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mem_ns ON memories(namespace);
                CREATE INDEX IF NOT EXISTS idx_hist ON history(namespace, key);
                """
            )
            self._conn.commit()

    # ------------------------------------------------------------------ util
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @staticmethod
    def _check_visibility(visibility: str) -> None:
        if visibility not in VISIBILITIES:
            raise ValueError(
                f"visibility must be one of {VISIBILITIES}, got {visibility!r}"
            )

    @staticmethod
    def _can_read(row: sqlite3.Row, agent: str) -> bool:
        return row["visibility"] in ("team", "public") or row["owner"] == agent

    def _row_to_record(self, row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            namespace=row["namespace"],
            key=row["key"],
            value=json.loads(row["value_json"]),
            owner=row["owner"],
            visibility=row["visibility"],
            tags=json.loads(row["tags_json"]),
            version=row["version"],
            source=row["source"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
        )

    def _fetch(self, namespace: str, key: str) -> Optional[sqlite3.Row]:
        row = self._conn.execute(
            "SELECT * FROM memories WHERE namespace=? AND key=?",
            (namespace, key),
        ).fetchone()
        if row is not None and row["expires_at"] is not None \
                and row["expires_at"] <= _now():
            self._conn.execute(
                "DELETE FROM memories WHERE namespace=? AND key=?",
                (namespace, key),
            )
            self._log(namespace, key, "expire", "system", row["version"], None)
            self._conn.commit()
            return None
        return row

    def _log(self, namespace, key, action, actor, version, value, note=""):
        self._conn.execute(
            "INSERT INTO history(namespace,key,action,actor,version,"
            "value_json,note,ts) VALUES (?,?,?,?,?,?,?,?)",
            (namespace, key, action, actor, version,
             None if value is None else json.dumps(value, ensure_ascii=False),
             note, _now()),
        )

    # ----------------------------------------------------------------- write
    def write(
        self,
        namespace: str,
        key: str,
        value: Any,
        agent: str,
        *,
        visibility: str = "team",
        tags: Optional[Iterable[str]] = None,
        ttl_seconds: Optional[float] = None,
        source: str = "",
        expected_version: Optional[int] = None,
    ) -> MemoryRecord:
        """Create or update a record.

        ``expected_version`` enables optimistic concurrency: pass the
        version you last read (``0`` for "must not exist yet") and the
        write fails with :class:`VersionConflictError` if another agent
        changed the record in between, instead of silently overwriting it.
        """
        if not namespace or not key or not agent:
            raise ValueError("namespace, key and agent are required")
        self._check_visibility(visibility)
        tag_list = sorted({str(t).strip().lower() for t in (tags or []) if str(t).strip()})
        now = _now()
        expires = now + ttl_seconds if ttl_seconds else None
        with self._lock:
            row = self._fetch(namespace, key)
            if row is None:
                if expected_version not in (None, 0):
                    raise VersionConflictError(namespace, key, expected_version, 0)
                self._conn.execute(
                    "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (namespace, key, json.dumps(value, ensure_ascii=False),
                     agent, visibility, json.dumps(tag_list), 1, source,
                     now, now, expires),
                )
                self._log(namespace, key, "create", agent, 1, value)
                version, created = 1, now
            else:
                if row["visibility"] == "private" and row["owner"] != agent:
                    raise PermissionDeniedError(
                        f"{namespace}/{key} is private to {row['owner']}")
                if expected_version is not None \
                        and expected_version != row["version"]:
                    raise VersionConflictError(
                        namespace, key, expected_version, row["version"])
                version = row["version"] + 1
                created = row["created_at"]
                # Owner/visibility only change when the owner rewrites;
                # a teammate editing shared memory keeps the original owner.
                owner = agent if row["owner"] == agent else row["owner"]
                vis = visibility if row["owner"] == agent else row["visibility"]
                self._conn.execute(
                    "UPDATE memories SET value_json=?, owner=?, visibility=?,"
                    " tags_json=?, version=?, source=?, updated_at=?,"
                    " expires_at=? WHERE namespace=? AND key=?",
                    (json.dumps(value, ensure_ascii=False), owner, vis,
                     json.dumps(tag_list), version, source or row["source"],
                     now, expires, namespace, key),
                )
                self._log(namespace, key, "update", agent, version, value)
            self._conn.commit()
            return MemoryRecord(
                namespace=namespace, key=key, value=value,
                owner=agent if row is None or row["owner"] == agent else row["owner"],
                visibility=visibility if row is None or row["owner"] == agent
                else row["visibility"],
                tags=tag_list, version=version, source=source,
                created_at=created, updated_at=now, expires_at=expires,
            )

    # ------------------------------------------------------------------ read
    def read(self, namespace: str, key: str, agent: str) -> MemoryRecord:
        with self._lock:
            row = self._fetch(namespace, key)
            if row is None:
                raise NotFoundError(f"no memory at {namespace}/{key}")
            if not self._can_read(row, agent):
                raise PermissionDeniedError(
                    f"{namespace}/{key} is private to {row['owner']}")
            return self._row_to_record(row)

    def get(self, namespace: str, key: str, agent: str,
            default: Any = None) -> Any:
        try:
            return self.read(namespace, key, agent).value
        except (NotFoundError, PermissionDeniedError):
            return default

    def list(self, namespace: Optional[str] = None, agent: str = "",
             tag: Optional[str] = None, limit: int = 100) -> list:
        with self._lock:
            self.purge_expired()
            sql = "SELECT * FROM memories"
            args: list = []
            if namespace:
                sql += " WHERE namespace=?"
                args.append(namespace)
            sql += " ORDER BY updated_at DESC LIMIT ?"
            args.append(int(limit))
            rows = self._conn.execute(sql, args).fetchall()
            out = []
            for row in rows:
                if not self._can_read(row, agent):
                    continue
                rec = self._row_to_record(row)
                if tag and tag.lower() not in rec.tags:
                    continue
                out.append(rec)
            return out

    def search(self, query: str, agent: str = "",
               namespace: Optional[str] = None,
               tags: Optional[Iterable[str]] = None,
               limit: int = 20) -> list:
        """Ranked keyword search over keys, tags and values.

        Returns ``[{"record": MemoryRecord, "score": float}, ...]``,
        best match first.  Key/tag hits weigh more than value hits, so a
        memory *about* a topic outranks one that merely mentions it.
        """
        q_tokens = _tokens(query)
        if not q_tokens:
            return []
        wanted_tags = {t.lower() for t in (tags or [])}
        results = []
        for rec in self.list(namespace=namespace, agent=agent, limit=10000):
            if wanted_tags and not wanted_tags.issubset(set(rec.tags)):
                continue
            key_tokens = _tokens(rec.key)
            value_text = rec.value if isinstance(rec.value, str) \
                else json.dumps(rec.value, ensure_ascii=False)
            value_tokens = _tokens(value_text)
            score = 0.0
            for tok in q_tokens:
                score += 3.0 * key_tokens.count(tok)
                score += 2.0 * (1 if tok in rec.tags else 0)
                score += 1.0 * min(value_tokens.count(tok), 5)
                # prefix matches help with plurals / compounds
                if any(t.startswith(tok) and t != tok for t in key_tokens):
                    score += 1.0
            if score > 0:
                results.append({"record": rec, "score": score})
        results.sort(key=lambda r: (-r["score"], -r["record"].updated_at))
        return results[: int(limit)]

    # ---------------------------------------------------------------- delete
    def delete(self, namespace: str, key: str, agent: str) -> bool:
        """Only the owner may delete a record."""
        with self._lock:
            row = self._fetch(namespace, key)
            if row is None:
                return False
            if row["owner"] != agent:
                raise PermissionDeniedError(
                    f"only owner {row['owner']} may delete {namespace}/{key}")
            self._conn.execute(
                "DELETE FROM memories WHERE namespace=? AND key=?",
                (namespace, key))
            self._log(namespace, key, "delete", agent, row["version"], None)
            self._conn.commit()
            return True

    # --------------------------------------------------------------- history
    def history(self, namespace: str, key: str, limit: int = 50) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM history WHERE namespace=? AND key=?"
                " ORDER BY id DESC LIMIT ?",
                (namespace, key, int(limit))).fetchall()
            return [{
                "action": r["action"], "actor": r["actor"],
                "version": r["version"],
                "value": None if r["value_json"] is None
                else json.loads(r["value_json"]),
                "note": r["note"], "ts": r["ts"],
            } for r in rows]

    def rollback(self, namespace: str, key: str, to_version: int,
                 agent: str) -> MemoryRecord:
        """Restore the value a record had at ``to_version`` (as a new version)."""
        with self._lock:
            row = self._fetch(namespace, key)
            if row is None:
                raise NotFoundError(f"no memory at {namespace}/{key}")
            if not self._can_read(row, agent):
                raise PermissionDeniedError(
                    f"{namespace}/{key} is private to {row['owner']}")
            snap = self._conn.execute(
                "SELECT value_json FROM history WHERE namespace=? AND key=?"
                " AND version=? AND value_json IS NOT NULL"
                " ORDER BY id DESC LIMIT 1",
                (namespace, key, int(to_version))).fetchone()
            if snap is None:
                raise NotFoundError(
                    f"no snapshot of {namespace}/{key} at version {to_version}")
            rec = self.write(namespace, key, json.loads(snap["value_json"]),
                             agent, visibility=row["visibility"],
                             tags=json.loads(row["tags_json"]),
                             source=f"rollback to v{to_version}")
            self._log(namespace, key, "rollback", agent, rec.version,
                      rec.value, note=f"restored v{to_version}")
            self._conn.commit()
            return rec

    # ------------------------------------------------------------ housekeeping
    def purge_expired(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM memories WHERE expires_at IS NOT NULL"
                " AND expires_at <= ?", (_now(),))
            self._conn.commit()
            return cur.rowcount

    def stats(self, agent: str = "") -> dict:
        with self._lock:
            self.purge_expired()
            rows = self._conn.execute("SELECT * FROM memories").fetchall()
            visible = [r for r in rows if self._can_read(r, agent)]
            namespaces: dict = {}
            owners: dict = {}
            for r in visible:
                namespaces[r["namespace"]] = namespaces.get(r["namespace"], 0) + 1
                owners[r["owner"]] = owners.get(r["owner"], 0) + 1
            edits = self._conn.execute(
                "SELECT COUNT(*) c FROM history").fetchone()["c"]
            return {"records": len(visible), "namespaces": namespaces,
                    "owners": owners, "history_events": edits}

    # --------------------------------------------------------- export/import
    def export_snapshot(self, agent: str = "",
                        namespace: Optional[str] = None) -> dict:
        """Portable JSON snapshot — hand context to another team/process."""
        records = self.list(namespace=namespace, agent=agent, limit=100000)
        return {
            "format": "memory-agent/snapshot@1",
            "exported_at": _now(),
            "records": [r.to_dict() for r in records],
        }

    def import_snapshot(self, snapshot: dict, agent: str,
                        overwrite: bool = False) -> dict:
        if snapshot.get("format") != "memory-agent/snapshot@1":
            raise ValueError("unsupported snapshot format")
        imported = skipped = 0
        for item in snapshot.get("records", []):
            existing = None
            try:
                existing = self.read(item["namespace"], item["key"], agent)
            except (NotFoundError, PermissionDeniedError):
                pass
            if existing is not None and not overwrite:
                skipped += 1
                continue
            self.write(item["namespace"], item["key"], item["value"], agent,
                       visibility=item.get("visibility", "team"),
                       tags=item.get("tags", []),
                       source=item.get("source", "import"))
            imported += 1
        return {"imported": imported, "skipped": skipped}
