"""Nuvio profile configuration, home catalogs, settings blobs, collections and native backups."""

import copy
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .providers import Target
from .state import State, UserError

if TYPE_CHECKING:
    from .manager import Manager

PLATFORMS = ("tv", "mobile")
HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
SENSITIVE_KEY = re.compile(r"(secret|token|password|passwd|apikey|api_key|url)", re.IGNORECASE)
EPHEMERAL_SECTIONS = frozenset({"trakt_settings", "track_preference"})
PROFILE_FIELDS = (
    "profile_index",
    "name",
    "avatar_color_hex",
    "uses_primary_addons",
    "uses_primary_plugins",
    "avatar_id",
    "avatar_url",
)
BACKUP_TABLES = (
    "profiles",
    "addons",
    "plugins",
    "library_items",
    "watch_progress",
    "watched_items",
    "profile_settings_blobs",
    "home_catalog_settings",
    "collections",
    "profile_tracker_settings",
)


def _check_platform(platform: str) -> str:
    if platform not in PLATFORMS:
        raise UserError("Nuvio platform must be 'tv' or 'mobile'.")
    return platform


def _redact(value: Any, key: str = "") -> Any:
    if key and SENSITIVE_KEY.search(key):
        if isinstance(value, dict) and "value" in value:
            return value | {"value": "<redacted>" if value["value"] else value["value"]}
        return "<redacted>" if value else value
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _encode_setting(value: Any, existing: Any = None) -> dict[str, Any]:
    """Encode a plain value or typed Nuvio entry into Nuvio's {type, value} format."""
    if isinstance(value, dict) and set(value) >= {"type", "value"}:
        return copy.deepcopy(value)
    existing_type = existing.get("type") if isinstance(existing, dict) else None
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, int):
        return {
            "type": existing_type if existing_type in {"int", "long", "float"} else "int",
            "value": value,
        }
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, list):
        return {
            "type": existing_type or "string_set",
            "value": value,
        }
    return {"type": existing_type or "string", "value": str(value)}


def _backup_counts(backup: dict | None) -> dict[str, int]:
    data = (backup or {}).get("data") or {}
    return {
        table: len(data[table]) if isinstance(data.get(table), list) else 0
        for table in BACKUP_TABLES
    }


def _profile_view(row: dict | None) -> dict:
    row = row or {}
    return {
        "profile_index": row.get("profile_index"),
        "name": row.get("name") or "",
        "avatar_color_hex": row.get("avatar_color_hex") or "#1E88E5",
        "uses_primary_addons": bool(row.get("uses_primary_addons")),
        "uses_primary_plugins": bool(row.get("uses_primary_plugins")),
        "avatar_id": row.get("avatar_id"),
        "avatar_url": row.get("avatar_url"),
    }


class NuvioConfig:
    """Reviewable, restorable management for Nuvio profile settings, home rows, collections and backups."""

    def __init__(self, manager: "Manager"):
        self.m = manager

    @property
    def api(self):
        return self.m.api

    @staticmethod
    def handles(scope: str) -> bool:
        return scope in {"nuvio-profile", "nuvio-collections", "nuvio-backup"} or scope.startswith(
            ("nuvio-home/", "nuvio-settings/")
        )

    def _require_nuvio(self, target: Target) -> None:
        if target.provider != "nuvio":
            raise UserError("This operation is only available for Nuvio profiles.")

    def _nuvio_account_primary(self, state: State, account: str, cache: dict) -> Target:
        if account not in state.data["accounts"]:
            raise UserError("Unknown account.")
        if state.data["accounts"][account]["provider"] != "nuvio":
            raise UserError("Specify a Nuvio account (nuvio/<alias>).")
        profiles = self.m._profiles(state, account, cache)
        if not profiles:
            raise UserError("The Nuvio account returned no profiles.")
        return min(profiles, key=lambda target: target.index or 99)

    # Scopes (for plans, snapshots, history and restore) ---------------------

    def read_scope(self, state: State, target: Target, scope: str) -> Any:
        self._require_nuvio(target)
        if scope == "nuvio-profile":
            rows = self.api.nuvio_raw_profiles(state, target.account)
            row = next((item for item in rows if item.get("profile_index") == target.index), None)
            if row is None:
                raise UserError(f"Profile {target.ref} not found in Nuvio.")
            return _profile_view(row)
        if scope.startswith("nuvio-home/"):
            platform = _check_platform(scope.split("/", 1)[1])
            return self.api.nuvio_home_catalog_settings(state, target, platform)
        if scope.startswith("nuvio-settings/"):
            platform = _check_platform(scope.split("/", 1)[1])
            return self.api.nuvio_profile_settings(state, target, platform)
        if scope == "nuvio-collections":
            return self.api.nuvio_collections(state, target)
        if scope == "nuvio-backup":
            return self.api.nuvio_export_backup(state, target.account)
        raise UserError(f"Unknown Nuvio scope: {scope}.")

    def write_scope(self, state: State, target: Target, scope: str, desired: Any) -> None:
        self._require_nuvio(target)
        if scope == "nuvio-profile":
            self.api.nuvio_push_profiles(state, target.account, [_profile_view(desired)])
        elif scope.startswith("nuvio-home/"):
            platform = _check_platform(scope.split("/", 1)[1])
            self.api.nuvio_push_home_catalog_settings(state, target, desired or {}, platform)
        elif scope.startswith("nuvio-settings/"):
            platform = _check_platform(scope.split("/", 1)[1])
            self.api.nuvio_push_profile_settings(
                state, target, desired or {"version": 1, "features": {}}, platform
            )
        elif scope == "nuvio-collections":
            self.api.nuvio_push_collections(state, target, desired or [])
        elif scope == "nuvio-backup":
            self.api.nuvio_restore_backup(state, target.account, desired)
        else:
            raise UserError(f"Unknown Nuvio scope: {scope}.")

    def equivalent(self, target: Target, scope: str, actual: Any, expected: Any) -> bool:
        if scope == "nuvio-profile":
            return _profile_view(actual) == _profile_view(expected)
        if scope == "nuvio-backup":
            if _backup_counts(actual) != _backup_counts(expected):
                return False
            actual_profiles = [
                (row.get("profile_index"), row.get("name"))
                for row in ((actual or {}).get("data") or {}).get("profiles", [])
            ]
            expected_profiles = [
                (row.get("profile_index"), row.get("name"))
                for row in ((expected or {}).get("data") or {}).get("profiles", [])
            ]
            return actual_profiles == expected_profiles
        return actual == expected

    @staticmethod
    def preview(step: dict) -> dict:
        if step.get("nuvio_summary"):
            return step["nuvio_summary"]
        scope = step["scope"]
        before, after = step["before"], step["after"]
        if scope == "nuvio-profile":
            changed = {
                field: {"before": (before or {}).get(field), "after": (after or {}).get(field)}
                for field in PROFILE_FIELDS
                if (before or {}).get(field) != (after or {}).get(field)
            }
            return {"profile_changes": changed}
        if scope.startswith("nuvio-home/"):
            return {
                "before_items": len((before or {}).get("items") or []),
                "after_items": len((after or {}).get("items") or []),
            }
        if scope.startswith("nuvio-settings/"):
            old_f = (before or {}).get("features") or {}
            new_f = (after or {}).get("features") or {}
            sections = sorted(
                section
                for section in (set(old_f) | set(new_f))
                if old_f.get(section) != new_f.get(section)
            )
            return {"changed_sections": sections}
        if scope == "nuvio-collections":
            return {
                "before_collections": len(before or []),
                "after_collections": len(after or []),
            }
        if scope == "nuvio-backup":
            return {
                "before_counts": _backup_counts(before),
                "after_counts": _backup_counts(after),
            }
        return {"restore": True}

    # Reads ------------------------------------------------------------------

    def get_home_catalogs(self, target: str, platform: str = "tv") -> dict:
        platform = _check_platform(platform)
        with self.m.store.open() as state:
            resolved = self.m._target(state, target, {})
            self._require_nuvio(resolved)
            settings = self.m.read_scope(state, resolved, f"nuvio-home/{platform}")
            items = settings.get("items") if isinstance(settings.get("items"), list) else []
            return (
                {"target": resolved.ref, "profile": resolved.name, "platform": platform}
                | self.m._labelled(state, resolved.ref)
                | {"items_count": len(items), "settings": _redact(settings)}
            )

    def get_settings(
        self, target: str, platform: str = "tv", sections: list[str] | None = None
    ) -> dict:
        platform = _check_platform(platform)
        with self.m.store.open() as state:
            resolved = self.m._target(state, target, {})
            self._require_nuvio(resolved)
            blob = self.m.read_scope(state, resolved, f"nuvio-settings/{platform}")
            features = blob.get("features") if isinstance(blob.get("features"), dict) else {}
            if sections:
                selected = {name: features[name] for name in sections if name in features}
            else:
                selected = features
            return (
                {"target": resolved.ref, "profile": resolved.name, "platform": platform}
                | self.m._labelled(state, resolved.ref)
                | {
                    "available_sections": sorted(features),
                    "features": _redact(selected),
                }
            )

    def list_collections(self, target: str) -> dict:
        with self.m.store.open() as state:
            resolved = self.m._target(state, target, {})
            self._require_nuvio(resolved)
            collections = self.m.read_scope(state, resolved, "nuvio-collections")
            return (
                {"target": resolved.ref, "profile": resolved.name}
                | self.m._labelled(state, resolved.ref)
                | {"total": len(collections), "collections": _redact(collections)}
            )

    # Plans ------------------------------------------------------------------

    def plan_profile(
        self,
        target: str,
        name: str | None = None,
        avatar_color_hex: str | None = None,
        uses_primary_addons: bool | None = None,
        uses_primary_plugins: bool | None = None,
        avatar_id: str | None = None,
        avatar_url: str | None = None,
        clear_avatar_url: bool = False,
    ) -> dict:
        if (
            name is None
            and avatar_color_hex is None
            and uses_primary_addons is None
            and uses_primary_plugins is None
            and avatar_id is None
            and avatar_url is None
            and not clear_avatar_url
        ):
            raise UserError("Specify at least one profile field to change.")
        if avatar_color_hex is not None and not HEX_COLOR.match(avatar_color_hex):
            raise UserError("avatar_color_hex must use the #RRGGBB format.")
        if name is not None and not name.strip():
            raise UserError("Profile name cannot be empty.")
        with self.m.store.open() as state:
            resolved = self.m._target(state, target, {})
            self._require_nuvio(resolved)
            if resolved.index == 1 and (uses_primary_addons or uses_primary_plugins):
                raise UserError("The primary profile cannot inherit addons or plugins from itself.")
            scope = "nuvio-profile"
            before = self.m.read_scope(state, resolved, scope)
            after = copy.deepcopy(before)
            if name is not None:
                after["name"] = name.strip()
            if avatar_color_hex is not None:
                after["avatar_color_hex"] = avatar_color_hex.upper()
            if uses_primary_addons is not None:
                after["uses_primary_addons"] = bool(uses_primary_addons)
            if uses_primary_plugins is not None:
                after["uses_primary_plugins"] = bool(uses_primary_plugins)
            if clear_avatar_url:
                after["avatar_url"] = None
            if avatar_url is not None:
                after["avatar_url"] = avatar_url.strip() or None
                if after["avatar_url"]:
                    after["avatar_id"] = None
            if avatar_id is not None:
                after["avatar_id"] = avatar_id.strip() or None
                if after["avatar_id"] and avatar_url is None:
                    after["avatar_url"] = None
            if after == before:
                raise UserError("Nothing to change: the profile is already in that state.")
            diff = {
                field: {"before": before.get(field), "after": after.get(field)}
                for field in PROFILE_FIELDS
                if before.get(field) != after.get(field)
            }
            step = self.m._step(
                resolved, scope, before, after, nuvio_summary={"profile_changes": diff}
            )
            return self.m._plan(state, [step])

    def plan_home_catalogs(
        self,
        targets: list[str],
        platform: str = "tv",
        copy_from: str | None = None,
        items: list[dict[str, Any]] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict:
        platform = _check_platform(platform)
        if copy_from is None and items is None and settings is None:
            raise UserError("Specify copy_from, items, or settings.")
        if copy_from is not None and (items is not None or settings is not None):
            raise UserError("Use either copy_from or items/settings, not both.")
        scope = f"nuvio-home/{platform}"
        with self.m.store.open() as state:
            cache: dict = {}
            chosen = self.m._targets(state, targets, cache)
            for target in chosen:
                self._require_nuvio(target)
            source_settings = None
            source_ref = None
            if copy_from is not None:
                source = self.m._target(state, copy_from, cache)
                self._require_nuvio(source)
                source_settings = self.m.read_scope(state, source, scope)
                source_ref = source.ref
            steps = []
            for target in chosen:
                before = self.m.read_scope(state, target, scope)
                if source_settings is not None:
                    after = copy.deepcopy(source_settings)
                else:
                    after = copy.deepcopy(before) if isinstance(before, dict) else {}
                    if settings is not None:
                        after.update(copy.deepcopy(settings))
                    if items is not None:
                        normalized = []
                        for index, item in enumerate(items):
                            entry = copy.deepcopy(item)
                            entry.setdefault("order", index)
                            normalized.append(entry)
                        after["items"] = normalized
                if after == before:
                    continue
                summary: dict[str, Any] = {
                    "platform": platform,
                    "before_items": len((before or {}).get("items") or []),
                    "after_items": len((after or {}).get("items") or []),
                }
                if source_ref:
                    summary["copied_from"] = source_ref
                steps.append(self.m._step(target, scope, before, after, nuvio_summary=summary))
            if not steps:
                raise UserError("Nothing to change in home catalogs.")
            return self.m._plan(state, steps)

    def plan_settings(
        self,
        targets: list[str],
        platform: str = "tv",
        copy_from: str | None = None,
        sections: list[str] | None = None,
        changes: dict[str, dict[str, Any]] | None = None,
        mode: str = "merge",
    ) -> dict:
        platform = _check_platform(platform)
        if mode not in {"merge", "mirror"}:
            raise UserError("Mode must be merge or mirror.")
        if copy_from is None and not changes:
            raise UserError("Specify copy_from or changes.")
        if copy_from is not None and changes:
            raise UserError("Use copy_from or changes separately (or combine them in plan_batch).")
        scope = f"nuvio-settings/{platform}"
        with self.m.store.open() as state:
            cache: dict = {}
            chosen = self.m._targets(state, targets, cache)
            for target in chosen:
                self._require_nuvio(target)
            source_blob = None
            source_ref = None
            if copy_from is not None:
                source = self.m._target(state, copy_from, cache)
                self._require_nuvio(source)
                source_blob = self.m.read_scope(state, source, scope)
                source_ref = source.ref
            steps = []
            for target in chosen:
                before = self.m.read_scope(state, target, scope)
                after = (
                    copy.deepcopy(before)
                    if isinstance(before, dict)
                    else {"version": 1, "features": {}}
                )
                after.setdefault("version", 1)
                after_features = after.setdefault("features", {})
                if source_blob is not None:
                    src_features = source_blob.get("features") or {}
                    if mode == "mirror" and not sections:
                        after = copy.deepcopy(source_blob)
                        after_features = after.setdefault("features", {})
                    else:
                        chosen_sections = (
                            list(sections)
                            if sections
                            else [key for key in src_features if key not in EPHEMERAL_SECTIONS]
                        )
                        for section in chosen_sections:
                            if section in src_features:
                                after_features[section] = copy.deepcopy(src_features[section])
                            elif mode == "mirror":
                                after_features.pop(section, None)
                elif changes:
                    for section, entries in changes.items():
                        if not isinstance(entries, dict):
                            raise UserError(f"Section {section} must be a key-value object.")
                        bucket = after_features.setdefault(section, {})
                        for key, value in entries.items():
                            if value is None:
                                bucket.pop(key, None)
                            else:
                                bucket[key] = _encode_setting(value, bucket.get(key))
                if after == before:
                    continue
                old_features = (before or {}).get("features") or {}
                changed_sections = sorted(
                    section
                    for section in (set(old_features) | set(after_features))
                    if old_features.get(section) != after_features.get(section)
                )
                summary: dict[str, Any] = {
                    "platform": platform,
                    "changed_sections": changed_sections,
                }
                if source_ref:
                    summary["copied_from"] = source_ref
                    summary["mode"] = mode
                if changes:
                    summary["changes"] = _redact(changes)
                steps.append(self.m._step(target, scope, before, after, nuvio_summary=summary))
            if not steps:
                raise UserError("Nothing to change in settings.")
            return self.m._plan(state, steps)

    def plan_collections(
        self,
        targets: list[str],
        copy_from: str | None = None,
        collections: list[dict[str, Any]] | None = None,
        mode: str = "replace",
    ) -> dict:
        if mode not in {"replace", "merge"}:
            raise UserError("Mode must be replace or merge.")
        if copy_from is None and collections is None:
            raise UserError("Specify copy_from or collections.")
        if copy_from is not None and collections is not None:
            raise UserError("Use either copy_from or collections, not both.")
        scope = "nuvio-collections"
        with self.m.store.open() as state:
            cache: dict = {}
            chosen = self.m._targets(state, targets, cache)
            for target in chosen:
                self._require_nuvio(target)
            incoming = copy.deepcopy(collections)
            source_ref = None
            if copy_from is not None:
                source = self.m._target(state, copy_from, cache)
                self._require_nuvio(source)
                incoming = self.m.read_scope(state, source, scope)
                source_ref = source.ref
            steps = []
            for target in chosen:
                before = self.m.read_scope(state, target, scope)
                if mode == "replace":
                    after = copy.deepcopy(incoming or [])
                else:
                    after = copy.deepcopy(before or [])

                    def key_of(item: dict) -> Any:
                        return item.get("id") or item.get("name")

                    index = {key_of(item): pos for pos, item in enumerate(after) if key_of(item)}
                    for item in incoming or []:
                        ident = key_of(item)
                        if ident and ident in index:
                            after[index[ident]] = copy.deepcopy(item)
                        else:
                            if ident:
                                index[ident] = len(after)
                            after.append(copy.deepcopy(item))
                if after == before:
                    continue
                summary: dict[str, Any] = {
                    "mode": mode,
                    "before_collections": len(before or []),
                    "after_collections": len(after),
                }
                if source_ref:
                    summary["copied_from"] = source_ref
                steps.append(self.m._step(target, scope, before, after, nuvio_summary=summary))
            if not steps:
                raise UserError("Nothing to change in collections.")
            return self.m._plan(state, steps)

    # Native Nuvio backup & restorable restore -------------------------------

    def export_backup(self, account: str, backup_path: Path) -> dict:
        path = backup_path.expanduser()
        if path.exists():
            raise UserError("Backup file already exists; choose a new path.")
        if path.parent and not path.parent.exists():
            raise UserError("Destination directory does not exist.")
        with self.m.store.open() as state:
            self._nuvio_account_primary(state, account, {})
            backup = self.api.nuvio_export_backup(state, account)
        payload = json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            raise UserError("Could not write the backup file to that path.") from None
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return {
            "account": account,
            "backup_path": str(path),
            "format": backup.get("format"),
            "version": backup.get("version"),
            "exported_at": backup.get("exported_at"),
            "counts": backup.get("counts") or _backup_counts(backup),
            "sensitive_data_excluded": backup.get("sensitive_data_excluded"),
            "note": "The file contains addon URLs and was saved with 0600 permissions.",
        }

    def plan_restore_backup(self, account: str, backup_path: Path) -> dict:
        path = backup_path.expanduser()
        if not path.is_file():
            raise UserError("Nuvio backup file not found.")
        try:
            backup = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise UserError("The Nuvio backup file is not valid JSON.") from None
        if (
            not isinstance(backup, dict)
            or backup.get("format") != "nuvio_account_backup"
            or backup.get("version") != 1
            or not isinstance(backup.get("data"), dict)
        ):
            raise UserError("The file is not a valid official Nuvio backup (v1).")
        with self.m.store.open() as state:
            primary = self._nuvio_account_primary(state, account, {})
            scope = "nuvio-backup"
            before = self.m.read_scope(state, primary, scope)
            step = self.m._step(
                primary,
                scope,
                before,
                backup,
                nuvio_summary={
                    "account": account,
                    "backup_path": str(path),
                    "exported_at": backup.get("exported_at"),
                    "before_counts": _backup_counts(before),
                    "after_counts": _backup_counts(backup),
                    "warning": "Replaces profiles, addons, library, watched items, progress, settings, and collections for the Nuvio account. A full backup is saved before applying.",
                },
            )
            return self.m._plan(state, [step])
