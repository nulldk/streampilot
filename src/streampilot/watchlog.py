"""Local watch-event log. Separate from the encrypted vault because it grows with every play."""

import json
import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    raw TEXT,
    type TEXT,
    title TEXT,
    season INTEGER,
    episode INTEGER,
    ts INTEGER,
    minutes REAL,
    progress REAL,
    estimated INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_origin ON events (target, source, kind);
CREATE TABLE IF NOT EXISTS snapshots (
    target TEXT NOT NULL,
    item TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (target, item)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    fetched INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exclusions (
    person TEXT NOT NULL,
    content TEXT NOT NULL,
    episodes TEXT,
    title TEXT,
    note TEXT,
    created INTEGER NOT NULL,
    PRIMARY KEY (person, content)
);
CREATE TABLE IF NOT EXISTS syncs (
    target TEXT NOT NULL,
    source TEXT NOT NULL,
    synced INTEGER NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (target, source)
);
"""
FIELDS = (
    "id",
    "target",
    "source",
    "kind",
    "content",
    "raw",
    "type",
    "title",
    "season",
    "episode",
    "ts",
    "minutes",
    "progress",
    "estimated",
)


class WatchLog:
    def __init__(self, directory: Path):
        self.path = directory / "watch.sqlite3"
        self.directory = directory

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.executescript(SCHEMA)
            yield connection
            connection.commit()
        finally:
            connection.close()

    # Events -----------------------------------------------------------------

    def add(
        self, events: Iterable[dict], *, accumulate: bool = False, keep_existing: bool = False
    ) -> int:
        """Insert or refresh events. With accumulate, minutes add up on the same id;
        with keep_existing, an event already recorded is left untouched."""
        now = int(time.time())
        rows = [tuple(event.get(field) for field in FIELDS) + (now,) for event in events]
        if not rows:
            return 0
        if keep_existing:
            with self.connect() as connection:
                connection.executemany(
                    f"INSERT OR IGNORE INTO events ({', '.join(FIELDS)}, updated) "
                    f"VALUES ({', '.join('?' for _ in FIELDS)}, ?)",
                    rows,
                )
            return len(rows)
        update = (
            "minutes = COALESCE(events.minutes, 0) + COALESCE(excluded.minutes, 0)"
            if accumulate
            else "minutes = excluded.minutes"
        )
        with self.connect() as connection:
            connection.executemany(
                f"""
                INSERT INTO events ({", ".join(FIELDS)}, updated)
                VALUES ({", ".join("?" for _ in FIELDS)}, ?)
                ON CONFLICT(id) DO UPDATE SET
                    {update},
                    kind = excluded.kind,
                    ts = MAX(COALESCE(events.ts, 0), COALESCE(excluded.ts, 0)),
                    progress = COALESCE(excluded.progress, events.progress),
                    title = COALESCE(NULLIF(excluded.title, ''), events.title),
                    content = excluded.content,
                    type = COALESCE(excluded.type, events.type),
                    estimated = excluded.estimated,
                    updated = excluded.updated
                """,
                rows,
            )
        return len(rows)

    def keep_only(self, target: str, source: str, kinds: tuple[str, ...], ids: set[str]) -> int:
        """Remove events of a source that the provider no longer reports."""
        with self.connect() as connection:
            existing = [
                row["id"]
                for row in connection.execute(
                    f"SELECT id FROM events WHERE target = ? AND source = ? AND kind IN "
                    f"({', '.join('?' for _ in kinds)})",
                    (target, source, *kinds),
                )
            ]
            stale = [uid for uid in existing if uid not in ids]
            connection.executemany("DELETE FROM events WHERE id = ?", [(uid,) for uid in stale])
        return len(stale)

    def remove_identities(
        self, target: str, source: str, content: str, episodes: Iterable[tuple]
    ) -> None:
        with self.connect() as connection:
            for season, episode in episodes:
                connection.execute(
                    "DELETE FROM events WHERE target = ? AND source = ? AND content = ? "
                    "AND kind IN ('watched', 'backfill') AND season IS ? AND episode IS ?",
                    (target, source, content, season, episode),
                )

    def events(
        self,
        targets: Iterable[str] | None = None,
        since: int | None = None,
        until: int | None = None,
    ) -> list[dict]:
        clauses, values = [], []
        if targets is not None:
            selected = list(targets)
            if not selected:
                return []
            clauses.append(f"target IN ({', '.join('?' for _ in selected)})")
            values.extend(selected)
        if since is not None:
            clauses.append("(ts >= ? OR kind = 'backfill')")
            values.append(since)
        if until is not None:
            clauses.append("(ts < ? OR kind = 'backfill')")
            values.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(f"SELECT * FROM events {where} ORDER BY ts", values)
            ]

    def counts(self) -> list[dict]:
        with self.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT target, source, kind, COUNT(*) AS events, MIN(ts) AS first, "
                    "MAX(ts) AS last FROM events GROUP BY target, source, kind"
                )
            ]

    def reset(self, targets: list[str], keep_real_plays: bool) -> tuple[int, int]:
        """Drop what a sync can rebuild. Real Stremio play time cannot be read again."""
        if not targets:
            return 0, 0
        marks = ", ".join("?" for _ in targets)
        keep = "source = 'stremio' AND kind = 'play' AND estimated = 0"
        with self.connect() as connection:
            kept = 0
            if keep_real_plays:
                kept = connection.execute(
                    f"SELECT COUNT(*) FROM events WHERE target IN ({marks}) AND {keep}", targets
                ).fetchone()[0]
            condition = f"target IN ({marks})" + (f" AND NOT ({keep})" if keep_real_plays else "")
            removed = connection.execute(f"DELETE FROM events WHERE {condition}", targets).rowcount
            for table in ("snapshots", "syncs"):
                connection.execute(f"DELETE FROM {table} WHERE target IN ({marks})", targets)
        return removed, kept

    def clear_meta(self, prefixes: tuple[str, ...]) -> int:
        with self.connect() as connection:
            return sum(
                connection.execute("DELETE FROM meta WHERE key LIKE ?", (prefix + "%",)).rowcount
                for prefix in prefixes
            )

    def exclusions(self) -> list[dict]:
        with self.connect() as connection:
            return [
                dict(row) | {"episodes": json.loads(row["episodes"]) if row["episodes"] else None}
                for row in connection.execute("SELECT * FROM exclusions ORDER BY person, title")
            ]

    def put_exclusion(
        self, person: str, content: str, episodes: list | None, title: str, note: str
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO exclusions VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(person, content) "
                "DO UPDATE SET episodes = excluded.episodes, title = excluded.title, "
                "note = excluded.note, created = excluded.created",
                (
                    person,
                    content,
                    json.dumps(episodes) if episodes is not None else None,
                    title,
                    note,
                    int(time.time()),
                ),
            )

    def delete_exclusion(self, person: str, content: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM exclusions WHERE person = ? AND content = ?", (person, content)
            )

    def forget(self, prefix: str) -> None:
        with self.connect() as connection:
            for table in ("events", "snapshots", "syncs"):
                connection.execute(
                    f"DELETE FROM {table} WHERE target = ? OR target LIKE ?",
                    (prefix, prefix + "/%"),
                )

    # Stremio snapshots ------------------------------------------------------

    def snapshots(self, target: str) -> dict[str, dict]:
        with self.connect() as connection:
            return {
                row["item"]: json.loads(row["payload"])
                for row in connection.execute(
                    "SELECT item, payload FROM snapshots WHERE target = ?", (target,)
                )
            }

    def save_snapshots(self, target: str, snapshots: dict[str, dict]) -> None:
        with self.connect() as connection:
            connection.executemany(
                "INSERT INTO snapshots VALUES (?, ?, ?) ON CONFLICT(target, item) "
                "DO UPDATE SET payload = excluded.payload",
                [(target, item, json.dumps(value)) for item, value in snapshots.items()],
            )

    # Metadata cache ---------------------------------------------------------

    def meta(self, key: str, max_age: float | None = None) -> Any:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT fetched, payload FROM meta WHERE key = ?", (key,)
            ).fetchone()
        if row is None or (max_age is not None and time.time() - row["fetched"] > max_age):
            return None
        return json.loads(row["payload"])

    def metas(self, keys: Iterable[str]) -> dict[str, Any]:
        selected = list(dict.fromkeys(keys))
        found = {}
        with self.connect() as connection:
            for start in range(0, len(selected), 500):
                chunk = selected[start : start + 500]
                for row in connection.execute(
                    f"SELECT key, payload FROM meta WHERE key IN ({', '.join('?' for _ in chunk)})",
                    chunk,
                ):
                    found[row["key"]] = json.loads(row["payload"])
        return found

    def aliases(self) -> dict[str, str]:
        """Other catalog ids known to be the same title, mapped to the canonical id."""
        with self.connect() as connection:
            return {
                row["key"].removeprefix("alias:"): json.loads(row["payload"])
                for row in connection.execute(
                    "SELECT key, payload FROM meta WHERE key LIKE 'alias:%' AND payload != '\"\"'"
                )
            }

    def put_meta(self, values: dict[str, Any]) -> None:
        now = int(time.time())
        with self.connect() as connection:
            connection.executemany(
                "INSERT INTO meta VALUES (?, ?, ?) ON CONFLICT(key) "
                "DO UPDATE SET fetched = excluded.fetched, payload = excluded.payload",
                [(key, now, json.dumps(value)) for key, value in values.items()],
            )

    # Sync bookkeeping -------------------------------------------------------

    def mark_sync(self, target: str, source: str, detail: dict) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO syncs VALUES (?, ?, ?, ?) ON CONFLICT(target, source) "
                "DO UPDATE SET synced = excluded.synced, detail = excluded.detail",
                (target, source, int(time.time()), json.dumps(detail)),
            )

    def syncs(self) -> dict[tuple[str, str], dict]:
        with self.connect() as connection:
            return {
                (row["target"], row["source"]): {
                    "synced": row["synced"],
                    **json.loads(row["detail"]),
                }
                for row in connection.execute("SELECT * FROM syncs")
            }

    def size(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0
