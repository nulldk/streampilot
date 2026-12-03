"""Read local AIOManager backups without uploading or replaying their settings."""

import json
import os
import re
import stat
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from dataclasses import field
from hashlib import sha256
from pathlib import Path
from typing import Any

from .addon_credentials import PROVIDERS, credential_alias_base, from_addon_url, normalize_field
from .manager import Manager, checked_alias, digest
from .providers import NUVIO, addon_url
from .state import UserError

MAX_BACKUP = 100 * 1024 * 1024
SUPPORTED_SECTIONS = {
    "accounts",
    "addons",
    "vault",
    "savedAddons",
    "templates",
    "stremio-manager:addon-library",
}
OUTSIDE_SCOPE = {
    "accountStates",
    "apiKeys",
    "changelog",
    "customThemes",
    "deletedWatchEvents",
    "failover",
    "notes",
    "notesTrash",
    "profiles",
    "settings",
    "vaultTombstones",
    "watchEvents",
    "watchSnapshot",
}
EXTERNAL_CONFIG_VAULT = {"aiostreams", "aiometadata"}


def records(value: Any) -> list[dict]:
    rows = list(value.values()) if isinstance(value, dict) else value
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


class Names:
    def __init__(self) -> None:
        self.used: set[str] = set()

    def create(self, label: str | None, fallback: str) -> str:
        folded = unicodedata.normalize("NFKD", label or "").encode("ascii", "ignore").decode()
        stem = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-") or fallback
        base = stem[:52].rstrip("-") if stem.startswith("aio-") else f"aio-{stem[:48].rstrip('-')}"
        alias = base
        suffix = 2
        while alias in self.used:
            alias = f"{base}-{suffix}"
            suffix += 1
        self.used.add(alias)
        return alias


@dataclass(frozen=True)
class AccountSource:
    alias: str
    auth_key: str | None
    nuvio_only: bool


@dataclass(frozen=True)
class SecretSource:
    alias: str
    kind: str
    value: str
    provider: str | None = None


@dataclass
class DiscoveredKey:
    provider: str
    value: str = field(repr=False)
    accounts: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set, repr=False)


@dataclass(frozen=True)
class ImportedLink:
    link_id: str
    stremio_alias: str
    profile: str | None
    was_enabled: bool
    refresh_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ImportData:
    source_digest: str
    format_version: str | None
    accounts: list[AccountSource]
    secrets: list[SecretSource]
    discovered: list[DiscoveredKey]
    links: list[ImportedLink]
    unsupported_sections: list[str]
    skipped: dict[str, int]


def read_backup(path: Path) -> ImportData:
    try:
        fd = os.open(path.expanduser(), os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise UserError("Select a regular JSON file.")
            raw = stream.read(MAX_BACKUP + 1)
    except OSError:
        raise UserError("Could not read the AIOManager backup file.") from None
    if len(raw) > MAX_BACKUP:
        raise UserError("The AIOManager backup exceeds 100 MiB.")
    try:
        backup = json.loads(raw)
    except (ValueError, RecursionError):
        raise UserError("The file does not contain a valid AIOManager JSON backup.") from None
    if not isinstance(backup, dict) or not SUPPORTED_SECTIONS.intersection(backup):
        raise UserError(
            "The JSON does not contain AIOManager accounts, addon library, or vault data."
        )

    accounts: list[AccountSource] = []
    secrets: list[SecretSource] = []
    links: list[ImportedLink] = []
    addon_rows: list[tuple[dict, str | None]] = []
    aliases_by_source_id = {}
    skipped = {"vault_entries": 0, "external_connections": 0, "invalid_addon_urls": 0}
    account_names, secret_names = Names(), Names()
    account_rows = backup.get("accounts")
    if isinstance(account_rows, dict) and "accounts" in account_rows:
        account_rows = account_rows["accounts"]
    for row in records(account_rows):
        alias = account_names.create(text(row.get("name")), "account")
        if source_id := text(row.get("id")):
            aliases_by_source_id[source_id] = alias
        connections = records(row.get("connections"))
        # AIOManager decrypts the top-level key when exporting. The Stremio key
        # inside connections can still be encrypted in AIOManager's own format.
        auth_key = text(row.get("authKey"))
        has_stremio = (
            auth_key
            or row.get("streampilotProvider") == "stremio"
            or any(connection.get("platform") == "stremio" for connection in connections)
        )
        nuvio_only = not has_stremio and any(
            connection.get("platform") == "nuvio" for connection in connections
        )
        accounts.append(AccountSource(alias, auth_key, nuvio_only))
        addon_rows.extend((addon, alias) for addon in records(row.get("addons")))
        for profile in records(row.get("profiles")):
            addon_rows.extend((addon, alias) for addon in records(profile.get("addons")))
        for index, connection in enumerate(connections, start=1):
            platform = connection.get("platform")
            if platform == "nuvio":
                credentials = obj(connection.get("credentials"))
                driver = obj(connection.get("driverConfig"))
                base = driver.get("baseUrl") or credentials.get("baseUrl")
                token = text(credentials.get("refreshToken"))
                if base and str(base).rstrip("/") != NUVIO:
                    token = None
                raw_profile = credentials.get("profileId")
                if raw_profile is None or raw_profile == "":
                    raw_profile = credentials.get("profileIndex")
                profile_id = str(raw_profile) if type(raw_profile) is int else text(raw_profile)
                links.append(
                    ImportedLink(
                        f"{alias}:{index}",
                        alias,
                        profile_id,
                        connection.get("enabled") is not False,
                        token,
                    )
                )
            elif platform not in {"stremio", "nuvio"}:
                skipped["external_connections"] += 1

    for row in records(backup.get("vault")):
        value, provider = text(row.get("value")), row.get("provider")
        if value is None or (
            isinstance(provider, str) and provider.lower() in EXTERNAL_CONFIG_VAULT
        ):
            skipped["vault_entries"] += 1
            continue
        alias = secret_names.create(text(row.get("name")), "key")
        provider_id = (
            PROVIDERS.get(normalize_field(provider)) if isinstance(provider, str) else None
        )
        secrets.append(SecretSource(alias, "key", value, provider_id))

    saved = (
        backup.get("savedAddons")
        or backup.get("stremio-manager:addon-library")
        or backup.get("templates")
        or obj(backup.get("addons")).get("savedAddons")
    )
    seen_urls: set[str] = set()
    scanned: dict[str, set[tuple[str, str]]] = {}
    discovered: dict[tuple[str, str], DiscoveredKey] = {}
    library = [
        (addon, aliases_by_source_id.get(text(addon.get("sourceAccountId"))))
        for addon in records(saved)
    ]
    for row, origin in library + addon_rows:
        raw_url = text(row.get("installUrl")) or text(row.get("transportUrl"))
        if raw_url is None:
            skipped["invalid_addon_urls"] += 1
            continue
        try:
            url = addon_url(raw_url)
        except UserError:
            skipped["invalid_addon_urls"] += 1
            continue
        if url not in scanned:
            scanned[url] = from_addon_url(url)
        for provider, value in scanned[url]:
            candidate = discovered.setdefault((provider, value), DiscoveredKey(provider, value))
            candidate.urls.add(url)
            if origin:
                candidate.accounts.add(origin)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        label = text(row.get("name")) or text(obj(row.get("manifest")).get("name"))
        alias = secret_names.create(label or origin, "addon")
        secrets.append(SecretSource(alias, "manifest", url))

    return ImportData(
        sha256(raw).hexdigest(),
        text(backup.get("version")),
        accounts,
        secrets,
        sorted(
            discovered.values(), key=lambda key: (key.provider, sorted(key.accounts), key.value)
        ),
        links,
        sorted(OUTSIDE_SCOPE.intersection(backup)),
        skipped,
    )


def save_discovered(vault: dict, key: DiscoveredKey) -> tuple[str, str]:
    for alias, entry in sorted(vault.items()):
        if (
            entry["kind"] == "key"
            and entry["value"] == key.value
            and entry.get("provider")
            in {
                None,
                key.provider,
            }
        ):
            if entry.get("provider") is None:
                entry["provider"] = key.provider
                return alias, "identified"
            return alias, "already_imported"
    base = credential_alias_base(key.provider)
    alias, suffix = base, 2
    while alias in vault:
        alias = f"{base}-{suffix}"
        suffix += 1
    vault[alias] = {"kind": "key", "value": key.value, "version": 1, "provider": key.provider}
    return alias, "imported"


def import_backup(
    core: Manager,
    path: Path,
    *,
    apply: bool = False,
    nuvio_links: dict[str, str] | None = None,
    stremio_accounts: dict[str, str] | None = None,
    nuvio_sessions: dict[str, str] | None = None,
    preview_id: str | None = None,
) -> dict:
    data = read_backup(path)
    mappings = nuvio_links or {}
    existing_accounts = stremio_accounts or {}
    sessions = nuvio_sessions or {}
    links_by_id = {link.link_id: link for link in data.links}
    if (mappings.keys() | sessions.keys()) - links_by_id.keys():
        raise UserError("A Nuvio link ID was not found in the backup.")
    if mappings.keys() & sessions.keys():
        raise UserError(
            "Choose either an existing profile or import the session for each link, not both."
        )
    if any(not links_by_id[link_id].refresh_token for link_id in sessions):
        raise UserError("A link does not contain an importable official Nuvio session.")
    for alias in sessions.values():
        checked_alias(alias)
    if len(set(sessions.values())) != len(sessions):
        raise UserError("Select only one saved session for each new Nuvio account.")
    if any(
        not isinstance(target, str) or not re.fullmatch(r"nuvio/[^/]+/[^/]+", target)
        for target in mappings.values()
    ):
        raise UserError("Each link must target an explicit Nuvio profile.")
    if set(existing_accounts) - {
        account.alias for account in data.accounts if not account.nuvio_only
    }:
        raise UserError(
            "An assigned Stremio alias does not appear as a Stremio account in the backup."
        )
    if any(
        not isinstance(account, str) or not re.fullmatch(r"stremio/[^/]+", account)
        for account in existing_accounts.values()
    ):
        raise UserError("Each assigned Stremio account must use the format stremio/alias.")
    discovery_summary = [
        [key.provider, sorted(key.accounts), len(key.urls)] for key in data.discovered
    ]
    revision = digest(
        [data.source_digest, mappings, existing_accounts, discovery_summary, sessions]
    )
    if apply and sessions and preview_id is None:
        raise UserError("Generate a preview before importing Nuvio sessions.")
    if apply and preview_id is not None and revision != preview_id:
        raise UserError("The backup or targets changed. Generate a new preview.")
    with core.store.operation("import_aiomanager") if apply else nullcontext():
        return _import_backup(core, data, apply, mappings, existing_accounts, sessions, revision)


def _import_backup(
    core: Manager,
    data: ImportData,
    apply: bool,
    mappings: dict[str, str],
    existing_accounts: dict[str, str],
    sessions: dict[str, str],
    revision: str,
) -> dict:
    nuvio_only = {account.alias for account in data.accounts if account.nuvio_only}
    summary: dict[str, Any] = {
        "mode": "apply" if apply else "preview",
        "backup_version": data.format_version,
        "preview_id": revision,
        "accounts": [],
        "credentials": [],
        "discovered_keys": [],
        "default_choices": [],
        "nuvio_links": [],
        "unsupported_sections": data.unsupported_sections,
        "skipped": data.skipped,
    }
    refs: dict[str, str] = {}
    if apply and (existing_accounts or sessions):
        known = {row["account"] for row in core.accounts()}
        if set(existing_accounts.values()) - known:
            raise UserError("An assigned Stremio account is not linked in StreamPilot.")
        if known.intersection(f"nuvio/{alias}" for alias in sessions.values()):
            raise UserError("A Nuvio account already exists. Use nuvio_links to reuse its session.")
    for account in data.accounts:
        result = {"alias": account.alias, "status": "needs_auth"}
        if account.alias in existing_accounts:
            ref = existing_accounts[account.alias]
            result |= {"account": ref, "status": "already_linked" if apply else "reuse_existing"}
            refs[account.alias] = ref
        elif account.nuvio_only:
            result["status"] = "nuvio_only"
        elif account.auth_key:
            result["status"] = "ready_to_verify"
            if apply:
                try:
                    result |= core.link_stremio(
                        account.alias, account.auth_key, reuse_existing=True
                    )
                    refs[account.alias] = result["account"]
                except UserError as error:
                    result |= {"status": "failed", "error": str(error)}
        summary["accounts"].append(result)

    if apply and (data.secrets or data.discovered):
        with core.store.open() as state:
            vault = state.data["secrets"]
            changed = False
            for secret in data.secrets:
                previous = vault.get(secret.alias)
                if previous is None:
                    vault[secret.alias] = {"kind": secret.kind, "value": secret.value, "version": 1}
                    if secret.provider:
                        vault[secret.alias]["provider"] = secret.provider
                    changed = True
                    status = "imported"
                elif previous["kind"] == secret.kind and previous["value"] == secret.value:
                    status = "already_imported"
                else:
                    status = "conflict"
                summary["credentials"].append(
                    {"alias": secret.alias, "kind": secret.kind, "status": status}
                )
            for key in data.discovered:
                alias, status = save_discovered(vault, key)
                changed |= status != "already_imported"
                accounts = sorted({refs[account] for account in key.accounts if account in refs})
                record = {
                    "alias": alias,
                    "provider": key.provider,
                    "status": status,
                    "source_accounts": sorted(key.accounts),
                    "accounts": accounts,
                    "addon_count": len(key.urls),
                }
                summary["discovered_keys"].append(record)
                if len(accounts) > 1 and any(
                    core._default_credential(state, account, key.provider) != alias
                    for account in accounts
                ):
                    summary["default_choices"].append(
                        {
                            "credential_alias": alias,
                            "provider": key.provider,
                            "accounts": accounts,
                            "options": ["accounts", "group", "leave_unassigned"],
                        }
                    )
            if changed:
                state.save()
    else:
        summary["credentials"] = [
            {"alias": item.alias, "kind": item.kind, "status": "ready"} for item in data.secrets
        ]
        summary["discovered_keys"] = [
            {
                "provider": key.provider,
                "source_accounts": sorted(key.accounts),
                "addon_count": len(key.urls),
                "shared": len(key.accounts) > 1,
            }
            for key in data.discovered
        ]

    for link in data.links:
        target = mappings.get(link.link_id)
        result = {
            "link": link.link_id,
            "stremio_alias": link.stremio_alias,
            "profile_in_backup": link.profile,
            "enabled_in_backup": link.was_enabled,
            "session_importable": bool(link.refresh_token),
            "status": "needs_nuvio_profile",
        }
        if alias := sessions.get(link.link_id):
            account = f"nuvio/{alias}"
            result |= {"nuvio_account": account, "status": "ready_to_import_session"}
            if apply:
                try:
                    core.link_nuvio(alias, None, link.refresh_token, NUVIO, None)
                    result["status"] = "session_imported"
                    if link.profile is not None:
                        target = f"{account}/{link.profile}"
                except UserError as error:
                    result |= {"status": "failed", "error": str(error)}
        if target:
            result |= {"nuvio": target, "status": "ready_to_verify"}
            if apply:
                ref = refs.get(link.stremio_alias)
                if ref:
                    try:
                        created = core.link_targets(ref, target)
                        result |= {
                            "nuvio": created["nuvio"],
                            "link_id": created["id"],
                            "status": "linked",
                        }
                    except UserError as error:
                        result |= {"status": "failed", "error": str(error)}
                elif link.stremio_alias in nuvio_only:
                    try:
                        with core.store.open() as state:
                            profile = core._target(state, target, {})
                        result |= {"nuvio": profile.ref, "status": "profile_verified"}
                    except UserError as error:
                        result |= {"status": "failed", "error": str(error)}
                else:
                    result["status"] = "needs_stremio_account"
        summary["nuvio_links"].append(result)
    return summary
