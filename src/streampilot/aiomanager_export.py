"""Write the backup format accepted by AIOManager v2.0.1."""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .manager import Manager, entry_key, entry_url
from .providers import Target
from .state import State, UserError

AIOMANAGER_RELEASE = "2.0.1"
BACKUP_VERSION = "2.0.0"
LIBRARY_VERSION = "1.0"


def stable_id(kind: str, ref: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"streampilot:aiomanager:{kind}:{ref}"))


def manifest_for(row: dict) -> dict:
    manifest = row.get("manifest") or {}
    return {
        "id": f"streampilot.{entry_key(row)}",
        "name": row.get("name") or "Addon",
        "version": "0.0.0",
        "types": [],
        "resources": [],
    } | manifest


class Backup:
    def __init__(self) -> None:
        self.timestamp = datetime.now(timezone.utc)
        self.iso_time = self.timestamp.isoformat()
        self.manifests: dict[str, dict] = {}
        self.by_url: dict[str, dict] = {}
        self.warnings: list[dict] = []

    def addon(self, row: dict) -> dict:
        url = entry_url(row)
        manifest = manifest_for(row)
        manifest_id = f"{manifest['id']}:{manifest['version']}"
        self.manifests.setdefault(manifest_id, manifest)
        self.by_url[url] = manifest
        flags = row.get("flags")
        return {
            "transportUrl": url,
            "transportName": row.get("transportName", "http"),
            "manifestId": manifest_id,
            "manifest": manifest,
            "flags": flags
            if isinstance(flags, dict)
            else {"enabled": row.get("enabled") is not False},
        }

    def collection(self, core: Manager, state: State, target: Target) -> list[dict]:
        try:
            rows = core.read_scope(state, target, "addons")
        except UserError as error:
            self.warnings.append({"target": target.ref, "section": "addons", "message": str(error)})
            return []
        return [self.addon(row) for row in rows]

    def saved_addon(self, alias: str, url: str) -> dict:
        manifest = self.by_url.get(url) or manifest_for({"url": url, "name": alias})
        return {
            "id": stable_id("saved-addon", alias),
            "name": alias,
            "installUrl": url,
            "manifest": manifest,
            "tags": [],
            "sourceType": "manual",
            "createdAt": self.iso_time,
            "updatedAt": self.iso_time,
        }


def connection_for_nuvio(target: Target, account: dict) -> dict:
    return {
        "id": stable_id("nuvio-connection", target.ref),
        "platform": "nuvio",
        "connectionType": "native",
        "enabled": False,
        "credentials": {
            "profileId": target.profile,
            "baseUrl": account["base"],
            "publishableKey": account["publishable_key"],
        },
        "capabilities": ["addons", "profiles", "plugins"],
        "displayName": target.name or target.ref,
    }


def vault_provider(state: State, alias: str) -> str:
    supported = {
        "debrid:torbox": "torbox",
        "debrid:premiumize": "premiumize",
        "debrid:realdebrid": "real-debrid",
        "debrid:alldebrid": "alldebrid",
        "debrid:debridlink": "debrid-link",
    }
    if registered := state.data["secrets"][alias].get("provider"):
        return supported.get(registered, "other")
    known = {
        supported[scope.removeprefix("credential/")]
        for scopes in state.data["bindings"].values()
        for scope, reference in scopes.items()
        if reference == alias and scope.removeprefix("credential/") in supported
    }
    if len(known) == 1:
        return known.pop()
    return "other"


def create_backup(
    core: Manager, state: State, include_credentials: bool
) -> tuple[dict, list[dict]]:
    backup = Backup()
    account_rows: list[dict] = []
    profiles: dict[str, list[Target]] = {}
    nuvio: dict[str, Target] = {}
    accounts = state.data["accounts"]
    for ref, account in sorted(accounts.items()):
        try:
            targets = core._profiles(state, ref, profiles)
        except UserError as error:
            targets = []
            backup.warnings.append({"target": ref, "section": "profiles", "message": str(error)})
        if account["provider"] == "nuvio":
            nuvio.update((target.ref, target) for target in targets)
            continue

        root = next((target for target in targets if target.ref == ref), None)
        subprofiles = [target for target in targets if target.profile]
        row = {
            "id": stable_id("account", f"stremio/{account['uid']}"),
            "name": ref.split("/", 1)[1],
            "streampilotProvider": "stremio",
            "addons": backup.collection(core, state, root) if root else [],
            "profiles": [
                {
                    "id": stable_id("profile", target.ref),
                    "name": target.name or target.profile,
                    "addons": backup.collection(core, state, target),
                }
                for target in subprofiles
            ],
            "connections": [],
        }
        if include_credentials:
            # Tagged AIOManager encrypts this top-level field during import.
            row["authKey"] = account["session"]
        account_rows.append(row)

    stremio_rows = {f"stremio/{row['name']}": row for row in account_rows}
    nuvio_addons: dict[str, list[dict]] = {}
    paired_nuvio: set[str] = set()
    for left, right in state.data["links"].values():
        linked_profile = nuvio.get(right)
        row = stremio_rows.get(left)
        if linked_profile is None or row is None:
            backup.warnings.append(
                {
                    "target": right,
                    "section": "link",
                    "message": "The link requires an available Nuvio profile and a primary Stremio account.",
                }
            )
            continue
        row["connections"].append(
            connection_for_nuvio(linked_profile, accounts[linked_profile.account])
        )
        if right not in nuvio_addons:
            nuvio_addons[right] = backup.collection(core, state, linked_profile)
        row["profiles"].append(
            {
                "id": stable_id("nuvio-snapshot", right),
                "name": f"Nuvio · {linked_profile.name or right}",
                "addons": nuvio_addons[right],
            }
        )
        paired_nuvio.add(right)

    for ref, target in nuvio.items():
        if ref not in paired_nuvio:
            row_name = target.name or target.ref
            account_rows.append(
                {
                    "id": stable_id("account", f"nuvio/{target.identity}/{target.profile}"),
                    "name": row_name,
                    "addons": backup.collection(core, state, target),
                    "connections": [connection_for_nuvio(target, accounts[target.account])],
                }
            )

    if nuvio:
        backup.warnings.append(
            {
                "section": "nuvio",
                "message": "Nuvio profiles and links include their identifiers. Authorize Nuvio separately.",
            }
        )

    secrets = state.data["secrets"]
    if any(entry["kind"] in {"trakt", "manifest-template"} for entry in secrets.values()):
        backup.warnings.append(
            {
                "section": "vault",
                "message": "Trakt authorizations and URL templates have no equivalent in the AIOManager backup format.",
            }
        )
    if state.data["groups"]:
        backup.warnings.append(
            {
                "section": "groups",
                "message": "StreamPilot groups do not map to AIOManager library profiles.",
            }
        )
    document = {
        "version": BACKUP_VERSION,
        "exportedAt": backup.iso_time,
        "manifests": backup.manifests,
        "accounts": account_rows,
        "addons": {
            "version": LIBRARY_VERSION,
            "exportedAt": backup.iso_time,
            "savedAddons": [
                backup.saved_addon(alias, entry["value"])
                for alias, entry in sorted(secrets.items())
                if entry["kind"] == "manifest"
            ],
        },
    }
    if include_credentials:
        document["vault"] = [
            {
                "id": stable_id("vault", alias),
                "name": alias,
                "provider": vault_provider(state, alias),
                "value": entry["value"],
                "updatedAt": int(backup.timestamp.timestamp() * 1000),
            }
            for alias, entry in sorted(secrets.items())
            if entry["kind"] == "key"
        ]
    return document, backup.warnings


def write_backup(path: Path, document: dict) -> None:
    temporary = None
    try:
        # Publish only a complete file. Linking prevents concurrent overwrite.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(document, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    except FileExistsError:
        raise UserError("The destination file already exists. Choose a new filename.") from None
    except OSError:
        raise UserError("Could not write the backup to the destination directory.") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def export_backup(core: Manager, path: Path, *, include_credentials: bool = False) -> dict:
    path = path.expanduser().absolute()
    if path.suffix.lower() != ".json":
        raise UserError("Use a filename ending in .json.")
    if path.exists() or path.is_symlink():
        raise UserError("The destination file already exists. Choose a new filename.")
    with core.store.open() as state:
        document, warnings = create_backup(core, state, include_credentials)
    write_backup(path, document)
    return {
        "path": str(path),
        "aiomanager_release": AIOMANAGER_RELEASE,
        "backup_version": BACKUP_VERSION,
        "accounts": len(document["accounts"]),
        "saved_addons": len(document["addons"]["savedAddons"]),
        "vault_keys": len(document.get("vault", [])),
        "includes_credentials": include_credentials,
        "warnings": warnings,
    }
