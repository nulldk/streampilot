"""Encrypted, transactional local storage shared by the CLI and MCP processes."""

import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DEFAULT_HISTORY_LIMIT = 5
CONFIG_SECTIONS = (
    "accounts",
    "secrets",
    "links",
    "groups",
    "bindings",
    "credential_defaults",
    "addon_bindings",
    "notes",
    "group_addons",
    "group_options",
    "labels",
)


class UserError(Exception):
    """An error whose message is safe to show to the user."""


def state_directory() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return Path(os.environ.get("STREAMPILOT_STATE_DIR") or base / "streampilot")


@dataclass
class Change:
    action: str
    uid: str = field(default_factory=lambda: uuid4().hex)


def configuration(data: dict, *, ignore_renewals: bool = False) -> dict:
    result = {section: deepcopy(data.get(section, {})) for section in CONFIG_SECTIONS}
    if ignore_renewals:
        for account in result["accounts"].values():
            if account["provider"] == "nuvio":
                account.pop("session", None)
        for entry in result["secrets"].values():
            if entry["kind"] == "trakt":
                entry["value"].pop("session", None)
    return result


def prepare_local_restore(saved: dict, current: dict) -> dict:
    restored = configuration(saved)
    for ref, account in restored["accounts"].items():
        active = current["accounts"].get(ref)
        if (
            account["provider"] == "nuvio"
            and active
            and all(
                active.get(field) == account.get(field) for field in ("provider", "uid", "base")
            )
        ):
            account["session"] = deepcopy(active["session"])
    for alias, entry in restored["secrets"].items():
        active = current["secrets"].get(alias)
        if entry["kind"] == "trakt" and active and active["kind"] == "trakt":
            saved_value, active_value = entry["value"], active["value"]
            if all(saved_value.get(key) == active_value.get(key) for key in ("uid", "client_id")):
                saved_value["session"] = deepcopy(active_value["session"])
    return restored


class State:
    def __init__(
        self,
        connection: sqlite3.Connection,
        cipher: AESGCM | None,
        key_path: Path,
        change: Change | None,
        history_limit: int,
    ):
        self.connection = connection
        self.cipher = cipher
        self.key_path = key_path
        self.change = change
        self.history_limit = history_limit
        row = connection.execute("SELECT payload FROM state WHERE id = 1").fetchone()
        self.data: dict[str, Any] = {
            "accounts": {},
            "secrets": {},
            "links": {},
            "groups": {},
            "bindings": {},
            "credential_defaults": {},
            "addon_bindings": {},
            "notes": {},
            "group_addons": {},
            "group_options": {},
            "labels": {},
            "plans": {},
            "snapshots": {},
            "history": {},
        }
        if row:
            if cipher is None:
                raise UserError("Vault key is missing.")
            try:
                payload = row[0]
                self.data = json.loads(
                    cipher.decrypt(payload[:12], payload[12:], b"streampilot:v1")
                )
                self.data.setdefault("addon_bindings", {})
                self.data.setdefault("credential_defaults", {})
                self.data.setdefault("history", {})
                self.data.setdefault("notes", {})
                self.data.setdefault("group_addons", {})
                self.data.setdefault("group_options", {})
                self.data.setdefault("labels", {})
            except (InvalidTag, ValueError):
                raise UserError("Could not decrypt the local vault.") from None
        self._initial = configuration(self.data) if change else None
        self._trim_history()

    def _trim_history(self) -> None:
        history = self.data["history"]
        for uid in list(history)[: -self.history_limit]:
            del history[uid]
        snapshots = self.data["snapshots"]
        legacy = [uid for uid, row in snapshots.items() if not row.get("change_id")]
        free = self.history_limit - len(history)
        remove = set(legacy[: max(0, len(legacy) - free)])
        for uid, row in list(snapshots.items()):
            if uid in remove or (row.get("change_id") and row["change_id"] not in history):
                del snapshots[uid]

    def _history_entry(self) -> dict:
        if self.change is None:
            raise RuntimeError("A managed write requires a history operation.")
        return self.data["history"].setdefault(
            self.change.uid,
            {
                "action": self.change.action,
                "created": time.time(),
                "before": self._initial,
                "remote": [],
                "local_changed": False,
            },
        )

    def checkpoint(self, remote: dict | None = None) -> str:
        entry = self._history_entry()
        if remote is not None:
            entry["remote"].append(deepcopy(remote))
        self._trim_history()
        return self.change.uid

    def save(self) -> None:
        if self._initial is not None and (
            configuration(self.data, ignore_renewals=True)
            != configuration(self._initial, ignore_renewals=True)
        ):
            self._history_entry()["local_changed"] = True
        self._trim_history()
        if self.cipher is None:
            key = AESGCM.generate_key(256)
            fd = os.open(self.key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            parent = os.open(self.key_path.parent, os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            self.cipher = AESGCM(key)
        nonce = os.urandom(12)
        payload = self.cipher.encrypt(nonce, json.dumps(self.data).encode(), b"streampilot:v1")
        self.connection.execute(
            "INSERT INTO state VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
            (nonce + payload,),
        )
        self.connection.commit()


class Store:
    def __init__(self, path: Path | None = None, *, history_limit: int | None = None):
        self.path = (path or state_directory()).expanduser()
        try:
            self.history_limit = (
                history_limit
                if history_limit is not None
                else int(os.environ.get("STREAMPILOT_HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT))
            )
            if self.history_limit < 1:
                raise ValueError
        except ValueError:
            raise UserError("STREAMPILOT_HISTORY_LIMIT must be a positive integer.") from None
        self._operation: ContextVar[tuple[Change, sqlite3.Connection] | None] = ContextVar(
            "streampilot_operation", default=None
        )

    @contextmanager
    def operation(self, action: str) -> Iterator[None]:
        if self._operation.get() is not None:
            yield
            return
        # A grouped operation keeps its place in history across all its writes.
        with self._connection() as connection:
            token = self._operation.set((Change(action), connection))
            try:
                yield
            finally:
                self._operation.reset(token)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        active = self._operation.get()
        if active is not None:
            yield active[1]
            return
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = self.path.stat()
        if mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise UserError(
                "The state directory must be owned by your user and have 0700 permissions."
            )
        fd = os.open(self.path / "state.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            database = self.path / "state.sqlite3"
            os.close(os.open(database, os.O_CREAT | os.O_RDWR, 0o600))
            connection = sqlite3.connect(database)
            try:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id = 1), payload BLOB)"
                )
                yield connection
            finally:
                connection.close()

    @contextmanager
    def open(self, action: str | None = None) -> Iterator[State]:
        with self._connection() as connection:
            key_path = self.path / "vault.key"
            key = key_path.read_bytes() if key_path.exists() else None
            if key is not None and len(key) != 32:
                raise UserError("Vault key is invalid.")
            active = self._operation.get()
            change = active[0] if active else (Change(action) if action else None)
            yield State(
                connection, AESGCM(key) if key else None, key_path, change, self.history_limit
            )
