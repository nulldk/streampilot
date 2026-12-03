"""Accounts, reusable assignments and reviewable mutations."""

import base64
import copy
import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .activity import Activity
from .addon_config import config_differences, describe_config
from .addon_credentials import PROVIDERS
from .advisor import Advisor
from .nuvio_config import NuvioConfig
from .providers import (
    NUVIO,
    NUVIO_FIELDS,
    NUVIO_PUBLIC_KEY,
    STREMIO_PROTECTED,
    Providers,
    RemoteError,
    Target,
    addon_url,
    as_object,
    as_rows,
    identity,
    manifest_url,
)
from .state import State, Store, UserError, configuration, prepare_local_restore

ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
NOTE_SUBJECT = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}(/[a-z0-9][a-z0-9._-]{0,62}){0,2}")
NOTE_LIMIT = 20_000
SECRET_ACCOUNT_FIELDS = {"session", "access", "refresh"}
PLACEHOLDER = re.compile(r"\{(api_key|username|password|host|port)(\|url)?\}")
TEMPLATE_ENCODINGS = ("base64url-json", "json", "pairs")
LOGIN_PROTOCOLS = ("nntp", "easynews", "none")
# Some servers stamp the build time into the version on every request.
DYNAMIC_VERSION = re.compile(r"\d{10,}")
FIX_REMOVES = {"unreachable", "unconfigured", "localhost", "private_network", "legacy", "duplicate"}
FIX_CODES = FIX_REMOVES | {"outdated"}
LEGACY_ADDONS = {
    "org.stremio.opensubtitles": "Legacy OpenSubtitles addon; use OpenSubtitles v3.",
}
# Simulated collections while a combined plan is assembled.
OVERLAY: ContextVar[dict | None] = ContextVar("streampilot_overlay", default=None)
PLAN_TTL = 3600
CREDENTIAL_DEFAULT_PROVIDERS = frozenset(PROVIDERS.values()) | NUVIO_FIELDS.keys()


def checked_alias(value: str) -> str:
    if not ALIAS.fullmatch(value):
        raise UserError(
            "Use an alias up to 63 characters using lowercase letters, numbers, dots, hyphens, or underscores."
        )
    return value


def checked_subject(value: str) -> str:
    if not NOTE_SUBJECT.fullmatch(value):
        raise UserError(
            "Use a subject like general, group/home, stremio/account, nuvio/account/profile, or login/alias."
        )
    return value


def note_title(content: str) -> str:
    for line in content.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:120]
    return ""


def stored_secrets(state: State) -> set[str]:
    """Values a note must never contain; usernames, hosts and public URLs stay allowed."""
    found: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, str):
            found.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    for entry in state.data["secrets"].values():
        value = entry["value"]
        if entry["kind"] == "login":
            collect(value["password"])
        elif entry["kind"] == "trakt":
            collect({k: v for k, v in value.items() if k not in {"username", "uid", "client_id"}})
        elif entry["kind"] == "manifest-template":
            continue
        elif entry["kind"] == "manifest":
            path = urlsplit(value).path.removesuffix("/manifest.json").strip("/")
            if len(path) >= 16:
                found.add(value)
                found.add(path)
        else:
            collect(value)
    for account in state.data["accounts"].values():
        collect({k: v for k, v in account.items() if k in SECRET_ACCOUNT_FIELDS})
    return {value for value in found if len(value) >= 6}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def entry_url(row: dict) -> str:
    return row.get("transportUrl") or row["url"]


def entry_key(row: dict) -> str:
    return hashlib.sha256(entry_url(row).encode()).hexdigest()[:24]


def entry_match(row: dict) -> str:
    return hashlib.sha256(entry_identity(row).encode()).hexdigest()[:24]


def url_identity(url: str) -> str:
    try:
        return manifest_url(url)
    except UserError:
        return url


def addon_kind(row: dict) -> tuple:
    """Same addon, possibly configured differently: host plus manifest id or name."""
    manifest = row.get("manifest") or {}
    label = manifest.get("id") or " ".join((row.get("name") or "").split()).casefold()
    return urlsplit(entry_url(row)).hostname, label


def is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_private_network(url: str) -> bool:
    try:
        return ipaddress.ip_address(urlsplit(url).hostname or "").is_private
    except ValueError:
        return False


def fill_placeholders(value: Any, values: dict, encode: bool) -> Any:
    if isinstance(value, dict):
        return {key: fill_placeholders(item, values, encode) for key, item in value.items()}
    if isinstance(value, list):
        return [fill_placeholders(item, values, encode) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match) -> str:
        name, encoded = match[1], match[2]
        if values.get(name) in (None, ""):
            raise UserError(
                f"The credential does not have '{name}', which is required by the template."
            )
        text = str(values[name])
        return quote(text, safe="") if encode or encoded else text

    return PLACEHOLDER.sub(replace, value)


def has_placeholder(value: Any) -> bool:
    if isinstance(value, dict):
        return any(has_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(has_placeholder(item) for item in value)
    return isinstance(value, str) and bool(PLACEHOLDER.search(value))


def encode_config(config: dict, encoding: str) -> str:
    if encoding == "base64url-json":
        raw = json.dumps(config, separators=(",", ":"), ensure_ascii=False).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")
    if encoding == "json":
        return quote(json.dumps(config, separators=(",", ":"), ensure_ascii=False), safe="")
    return "|".join(f"{key}={value}" for key, value in config.items())


def entry_identity(row: dict) -> str:
    """Same installation regardless of how the app stored the manifest suffix."""
    url = entry_url(row)
    try:
        return manifest_url(url)
    except UserError:
        return url


def is_protected(row: dict) -> bool:
    return bool(
        (row.get("flags") or {}).get("protected")
        or (row.get("manifest") or {}).get("id") in STREMIO_PROTECTED
    )


def entry_summary(row: dict) -> dict:
    manifest = row.get("manifest") or {}
    return {
        "id": entry_key(row),
        "match": entry_match(row),
        "name": manifest.get("name") or row.get("name"),
        "addon_id": manifest.get("id"),
        "host": urlsplit(entry_url(row)).hostname,
        "enabled": (row.get("flags") or {}).get("enabled", row.get("enabled")) is not False,
        "protected": is_protected(row),
    }


def typed_secret(state: State, alias: str, kind: str | None = None) -> dict:
    entry = state.data["secrets"].get(alias)
    if entry is None or (kind is not None and entry["kind"] != kind):
        raise UserError("No credential found with that alias and kind.")
    return entry


def target_summary(target: Target) -> dict:
    return {
        "target": target.ref,
        "name": target.name,
        "provider": target.provider,
        "profile_index": target.index,
        "inherits_addons": target.inherits_addons,
        "inherits_plugins": target.inherits_plugins,
        "locked": target.locked,
    }


class Manager:
    def __init__(self, store: Store | None = None, providers: Providers | None = None):
        self.store = store or Store()
        self.api = providers or Providers()
        self.watch = Activity(self)
        self.nuvio_cfg = NuvioConfig(self)
        self.advisor = Advisor(self)

    def save_account(
        self,
        provider: str,
        alias: str,
        account: dict,
        *,
        reuse_existing: bool = False,
    ) -> dict:
        ref = f"{provider}/{checked_alias(alias)}"
        with self.store.open("save_account") as state:
            accounts = state.data["accounts"]
            existing = accounts.get(ref)
            signature = (account["uid"], account.get("base"))
            if reuse_existing:
                for key, saved in accounts.items():
                    if (
                        saved["provider"] == provider
                        and (saved["uid"], saved.get("base")) == signature
                    ):
                        return {"account": key, "status": "already_linked"}
            if existing and (existing["uid"], existing.get("base")) != signature:
                raise UserError("That alias already refers to another account.")
            for key, other in accounts.items():
                if (
                    key != ref
                    and other["provider"] == provider
                    and (other["uid"], other.get("base")) == signature
                ):
                    raise UserError(f"This account is already linked as {key}.")
            accounts[ref] = account | {"provider": provider}
            state.save()
        return {"account": ref, "status": "linked"} if reuse_existing else {"account": ref}

    def link_stremio(
        self,
        alias: str,
        secret: str,
        email: str | None = None,
        *,
        reuse_existing: bool = False,
    ) -> dict:
        uid, key = self.api.stremio_login(email, secret)
        return self.save_account(
            "stremio",
            alias,
            {"uid": uid, "session": key},
            reuse_existing=reuse_existing,
        )

    def link_nuvio(
        self, alias: str, email: str | None, credential: str, base: str, publishable_key: str | None
    ) -> dict:
        base = addon_url(base).rstrip("/")
        parts = urlsplit(base)
        if parts.query or (
            parts.scheme != "https" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise UserError("Use HTTPS for Nuvio, or HTTP for a loopback instance.")
        public_key = publishable_key or (NUVIO_PUBLIC_KEY if base == NUVIO else None)
        if not public_key:
            raise UserError("Provide the Supabase publishable key for that instance.")
        if email is None:
            session, user = self.api.nuvio_grant(
                base,
                public_key,
                "refresh_token",
                require_user=True,
                refresh_token=credential,
            )
        else:
            session, user = self.api.nuvio_grant(
                base,
                public_key,
                "password",
                require_user=True,
                email=email,
                password=credential,
            )
        return self.save_nuvio_session(alias, base, public_key, session, user)

    def save_nuvio_session(
        self, alias: str, base: str, public_key: str, session: dict, user: dict
    ) -> dict:
        return self.save_account(
            "nuvio",
            alias,
            {
                "uid": identity(user.get("id"), "Nuvio"),
                "base": base,
                "publishable_key": public_key,
                "session": session,
            },
        )

    def save_secret(self, alias: str, kind: str, value: str) -> dict:
        checked_alias(alias)
        if kind not in {"key", "manifest", "manifest-template"}:
            raise UserError("Invalid secret kind.")
        if not value.strip():
            raise UserError("The secret is empty.")
        if kind == "manifest-template":
            value = value.strip()
            self._check_template_url(value, needs_config=False)
            if not PLACEHOLDER.search(value):
                raise UserError(
                    "The template must include {api_key}, {username}, {password}, {host}, or {port}."
                )
        if kind == "manifest":
            value = addon_url(value)
        return self._put_secret(alias, kind, value)

    @staticmethod
    def _check_template_url(value: str, needs_config: bool) -> None:
        sample = PLACEHOLDER.sub("x", value).replace("{config}", "x")
        parts = urlsplit(addon_url(sample))
        raw = urlsplit(value)
        if parts.scheme != "https" or "{" in raw.netloc:
            raise UserError("The template must use HTTPS and cannot use placeholders in the host.")
        if needs_config and value.count("{config}") != 1:
            raise UserError("The template URL must contain {config} exactly once.")

    def save_manifest_template(
        self,
        alias: str,
        url: str,
        config: dict | None = None,
        encoding: str = "base64url-json",
    ) -> dict:
        """Templates hold no secrets: the credential fills them when an addon is installed."""
        checked_alias(alias)
        if config is None:
            return self.save_secret(alias, "manifest-template", url)
        if encoding not in TEMPLATE_ENCODINGS:
            raise UserError("Unknown encoding. Use base64url-json, json, or pairs.")
        if not isinstance(config, dict) or not config:
            raise UserError("The template config must be a non-empty JSON object.")
        url = url.strip()
        self._check_template_url(url, needs_config=True)
        if not (has_placeholder(config) or PLACEHOLDER.search(url)):
            raise UserError("The template does not use any credential placeholder.")
        value = {"url": url, "config": config, "encoding": encoding}
        return self._put_secret(alias, "manifest-template", value)

    def save_trakt(self, alias: str, client_id: str, client_secret: str, token: dict) -> dict:
        ref = f"trakt/{checked_alias(alias)}"
        value = {"client_id": client_id, "client_secret": client_secret, "session": token}
        user = as_object(
            as_object(self.api.trakt_request(value, "users/settings"), "Trakt").get("user"), "Trakt"
        )
        slug = user.get("ids", {}).get("slug") or user.get("username")
        value["username"] = identity(user.get("username") or slug, "Trakt")
        value["uid"] = identity(slug, "Trakt")
        return self._put_secret(ref, "trakt", value)

    def save_login(
        self,
        alias: str,
        service: str,
        username: str,
        password: str,
        host: str | None = None,
        port: int | None = None,
        ssl: bool | None = None,
        protocol: str | None = None,
        verify: bool = True,
    ) -> dict:
        checked_alias(alias)
        if protocol is not None and protocol not in LOGIN_PROTOCOLS:
            raise UserError("Unknown protocol. Use nntp, easynews, or none.")
        if not service.strip() or not username.strip() or not password:
            raise UserError("Provide service, username, and password.")
        if host is not None and (not host.strip() or any(ch in host for ch in "/@: ")):
            raise UserError("Provide only the hostname, without username, port, or path.")
        if port is not None and not 0 < port < 65536:
            raise UserError("Invalid port.")
        value = {
            "service": service.strip(),
            "username": username.strip(),
            "password": password,
            "host": host.strip() if host else None,
            "port": port,
            "ssl": ssl,
        }
        value["protocol"] = protocol or self._login_protocol(value)
        verified = self._verify_login(value) if verify else "unverified"
        return self._put_secret(alias, "login", value) | {"verified": verified}

    @staticmethod
    def _login_protocol(value: dict) -> str:
        service = value["service"].casefold()
        if "easynews" in service:
            return "easynews"
        if value.get("host") and (
            value.get("port") in {119, 563} or "usenet" in service or "nntp" in service
        ):
            return "nntp"
        return "none"

    def _verify_login(self, value: dict) -> str:
        protocol = value.get("protocol") or self._login_protocol(value)
        if protocol == "none":
            return "verification unavailable"
        try:
            if protocol == "nntp":
                if not value.get("host"):
                    raise UserError("Provide the NNTP host to verify the login.")
                secure = value.get("ssl") is not False
                port = value.get("port") or (563 if secure else 119)
                accepted = self.api.check_nntp(
                    value["host"], port, secure, value["username"], value["password"]
                )
            else:
                accepted = self.api.check_easynews(value["username"], value["password"])
        except RemoteError as error:
            raise UserError(
                f"{error} Could not verify the login. Use verify: false to save it anyway."
            ) from None
        if not accepted:
            raise UserError("The server rejected the username or password. Not saved.")
        return "accepted by server"

    def verify_login(self, alias: str) -> dict:
        with self.store.open() as state:
            entry = typed_secret(state, alias, "login")
            value = dict(entry["value"])
        return {"alias": alias, "verified": self._verify_login(value)}

    def _put_secret(self, alias: str, kind: str, value: str | dict) -> dict:
        with self.store.open("save_credential") as state:
            secrets = state.data["secrets"]
            previous = secrets.get(alias)
            if previous and (
                previous["kind"] != kind
                or kind == "trakt"
                and previous["value"]["uid"] != value["uid"]
            ):
                raise UserError("That alias refers to another credential. Use a new alias.")
            version = (previous["version"] + 1) if previous else 1
            secrets[alias] = {"kind": kind, "value": value, "version": version}
            if previous and previous.get("provider"):
                secrets[alias]["provider"] = previous["provider"]
            state.save()
            return {"alias": alias, "kind": kind, "version": version}

    def accounts(self) -> list[dict]:
        with self.store.open() as state:
            return [
                {"account": ref, "provider": value["provider"]}
                for ref, value in sorted(state.data["accounts"].items())
            ]

    def _profiles(self, state: State, account: str, cache: dict) -> list[Target]:
        if account not in state.data["accounts"]:
            raise UserError("Unknown account. Check list_accounts.")
        if account not in cache:
            cache[account] = self.api.profiles(state, account)
        return cache[account]

    def profiles(self, account: str) -> list[dict]:
        with self.store.open() as state:
            return [
                target_summary(target) | self._labelled(state, target.ref)
                for target in self._profiles(state, account, {})
            ]

    @staticmethod
    def _labelled(state: State, ref: str) -> dict:
        label = state.data["labels"].get(ref)
        return {"label": label} if label else {}

    @staticmethod
    def _display(state: State, target: Target) -> str | None:
        return state.data["labels"].get(target.ref) or target.name

    def set_label(self, ref: str, label: str | None) -> dict:
        with self.store.open("set_label") as state:
            if ref not in state.data["accounts"]:
                ref = self._target(state, ref, {}).ref
            text = " ".join((label or "").split())
            if len(text) > 60:
                raise UserError("Use a label of up to 60 characters.")
            if text:
                state.data["labels"][ref] = text
            else:
                state.data["labels"].pop(ref, None)
            state.save()
            return {"target": ref, "label": text or None}

    def forget_account(self, account: str) -> dict:
        """Remove local access and objects tied to that account."""

        def belongs(ref: str) -> bool:
            return ref == account or ref.startswith(account + "/")

        with self.store.open("forget_account") as state:
            if state.data["accounts"].pop(account, None) is None:
                raise UserError("Unknown account.")
            data = state.data
            data["links"] = {
                key: pair for key, pair in data["links"].items() if not any(map(belongs, pair))
            }
            data["groups"] = {
                name: [ref for ref in members if not belongs(ref)]
                for name, members in data["groups"].items()
            }
            data["bindings"] = {
                ref: binding for ref, binding in data["bindings"].items() if not belongs(ref)
            }
            data["credential_defaults"] = {
                ref: settings
                for ref, settings in data["credential_defaults"].items()
                if not belongs(ref)
            }
            data["addon_bindings"] = {
                ref: binding for ref, binding in data["addon_bindings"].items() if not belongs(ref)
            }
            data["plans"] = {
                key: plan
                for key, plan in data["plans"].items()
                if all(not belongs(step["target"]) for step in plan["steps"])
                and not (plan.get("source") and belongs(plan["source"]))
            }
            state.save()
            self.watch.log.forget(account)
            return {"removed": account}

    def forget_secret(self, alias: str) -> dict:
        with self.store.open("forget_credential") as state:
            typed_secret(state, alias)
            bound = any(alias in bindings.values() for bindings in state.data["bindings"].values())
            bound_addon = any(
                alias in {template, config["credential"]}
                for templates in state.data["addon_bindings"].values()
                for template, config in templates.items()
            )
            is_default = any(
                alias in settings.values()
                for settings in state.data["credential_defaults"].values()
            )
            in_group = any(
                alias in (source.get("manifest"), source.get("template"), source.get("credential"))
                for entries in state.data["group_addons"].values()
                for entry in entries
                for source in [entry.get("default") or {}, *entry["members"].values()]
            )
            if bound or bound_addon or is_default or in_group:
                raise UserError("This credential is still assigned. Remove its assignments first.")
            del state.data["secrets"][alias]
            state.save()
            return {"removed": alias}

    def _target(self, state: State, ref: str, cache: dict) -> Target:
        parts = ref.split("/")
        if len(parts) not in {2, 3} or any(not part for part in parts):
            raise UserError("Use an account or profile reference shown by list_profiles.")
        account = "/".join(parts[:2])
        targets = self._profiles(state, account, cache)
        exact = next((target for target in targets if target.ref == ref), None)
        if exact:
            return exact
        if len(parts) == 3 and parts[0] == "nuvio" and parts[2].isdigit():
            match = next((target for target in targets if target.index == int(parts[2])), None)
            if match:
                return match
        raise UserError("Unknown profile. Check list_profiles and choose an explicit target.")

    def _targets(self, state: State, refs: list[str], cache: dict) -> list[Target]:
        expanded = []
        for ref in refs:
            if ref.startswith("group/"):
                group = state.data["groups"].get(ref.removeprefix("group/"))
                if group is None:
                    raise UserError("Unknown group.")
                expanded.extend(group)
            else:
                expanded.append(ref)
        found = {}
        for ref in dict.fromkeys(expanded):
            target = self._target(state, ref, cache)
            found[target.ref] = target
        if not found:
            raise UserError("Select at least one target.")
        return list(found.values())

    def secret_status(self) -> list[dict]:
        with self.store.open() as state:
            return [
                {"alias": alias, "kind": entry["kind"], "version": entry["version"]}
                | ({"username": entry["value"]["username"]} if entry["kind"] == "trakt" else {})
                | (
                    {
                        key: entry["value"][key]
                        for key in ("service", "username", "host", "port", "ssl", "protocol")
                        if entry["value"].get(key) is not None
                    }
                    if entry["kind"] == "login"
                    else {}
                )
                | ({"provider": entry["provider"]} if entry.get("provider") else {})
                for alias, entry in sorted(state.data["secrets"].items())
            ]

    def links(self) -> list[dict]:
        with self.store.open() as state:
            return [
                {"id": uid, "stremio": pair[0], "nuvio": pair[1]}
                for uid, pair in state.data["links"].items()
            ]

    def link_targets(self, stremio: str, nuvio: str) -> dict:
        with self.store.open("link_targets") as state:
            cache: dict = {}
            left, right = self._target(state, stremio, cache), self._target(state, nuvio, cache)
            if left.provider != "stremio" or right.provider != "nuvio":
                raise UserError("Linking requires a Stremio target and a Nuvio profile.")
            pair = [left.ref, right.ref]
            uid = digest(pair)[:24]
            state.data["links"][uid] = pair
            state.save()
            return {"id": uid, "stremio": pair[0], "nuvio": pair[1]}

    def unlink_targets(self, link_id: str) -> dict:
        with self.store.open("unlink_targets") as state:
            removed = state.data["links"].pop(link_id, None)
            if removed is not None:
                state.save()
            return {"removed": removed is not None}

    def notes(self) -> list[dict]:
        with self.store.open() as state:
            return [
                {
                    "subject": subject,
                    "title": note_title(note["content"]),
                    "updated": note["updated"],
                    "size": len(note["content"]),
                }
                for subject, note in sorted(state.data["notes"].items())
            ]

    def note(self, subject: str) -> dict:
        with self.store.open() as state:
            note = state.data["notes"].get(checked_subject(subject))
            if note is None:
                raise UserError("No note found with that subject. Check list_notes.")
            return {"subject": subject, "updated": note["updated"], "content": note["content"]}

    def save_note(self, subject: str, content: str, append: bool = False) -> dict:
        checked_subject(subject)
        with self.store.open("save_note") as state:
            previous = state.data["notes"].get(subject)
            text = content.strip()
            if append and previous:
                text = previous["content"].rstrip() + "\n\n" + text
            if not text:
                raise UserError("The note is empty. Use delete_note to remove it.")
            if len(text) > NOTE_LIMIT:
                raise UserError(
                    "The note exceeds 20,000 characters. Split it across multiple subjects."
                )
            if any(secret in text for secret in stored_secrets(state)):
                raise UserError(
                    "The note contains a password, token, or private URL from the vault. "
                    "Reference its alias instead of the value."
                )
            state.data["notes"][subject] = {"content": text + "\n", "updated": int(time.time())}
            state.save()
            return {"subject": subject, "title": note_title(text), "size": len(text) + 1}

    def delete_note(self, subject: str) -> dict:
        with self.store.open("delete_note") as state:
            if state.data["notes"].pop(checked_subject(subject), None) is None:
                raise UserError("No note found with that subject. Check list_notes.")
            state.save()
            return {"subject": subject, "deleted": True}

    def groups(self) -> list[dict]:
        with self.store.open() as state:
            return [
                {"name": name, "members": members} for name, members in state.data["groups"].items()
            ]

    def set_group(self, name: str, members: list[str]) -> dict:
        checked_alias(name)
        if any(member.startswith("group/") for member in members):
            raise UserError("Group members must be accounts or profiles.")
        with self.store.open("set_group") as state:
            if members:
                refs = [target.ref for target in self._targets(state, members, {})]
                state.data["groups"][name] = refs
            else:
                refs = []
                state.data["groups"].pop(name, None)
                state.data["credential_defaults"].pop(f"group/{name}", None)
                state.data["group_addons"].pop(name, None)
                state.data["group_options"].pop(name, None)
            state.save()
            return {"name": name, "members": refs}

    def _credential_scope(self, state: State, scope: str, cache: dict) -> str:
        if scope.startswith("group/"):
            if scope.removeprefix("group/") not in state.data["groups"]:
                raise UserError("Unknown group. Check list_groups.")
            return scope
        if scope in state.data["accounts"]:
            return scope
        return self._target(state, scope, cache).ref

    def set_credential_default(self, scopes: list[str], provider: str, alias: str | None) -> dict:
        if provider not in CREDENTIAL_DEFAULT_PROVIDERS:
            raise UserError("Provider is not available for credential defaults.")
        if not scopes:
            raise UserError("Select at least one account, profile, or group.")
        with self.store.open("set_credential_default") as state:
            if alias is not None:
                entry = typed_secret(state, alias, "key")
                if entry.get("provider") not in {None, provider}:
                    raise UserError("The vault key belongs to a different provider.")
            cache: dict = {}
            resolved = list(
                dict.fromkeys(self._credential_scope(state, scope, cache) for scope in scopes)
            )
            defaults = state.data["credential_defaults"]
            for scope in resolved:
                if alias is not None:
                    defaults.setdefault(scope, {})[provider] = alias
                elif scope in defaults:
                    defaults[scope].pop(provider, None)
                    if not defaults[scope]:
                        del defaults[scope]
            state.save()
            return {"provider": provider, "credential_alias": alias, "scopes": resolved}

    def _credential_resolution(self, state: State, scope: str, provider: str) -> dict:
        defaults = state.data["credential_defaults"]
        account = "/".join(scope.split("/")[:2])
        for candidate in dict.fromkeys((scope, account)):
            if alias := defaults.get(candidate, {}).get(provider):
                return {"credential_alias": alias, "scopes": [candidate]}
        inherited = {
            f"group/{group}": defaults[f"group/{group}"][provider]
            for group, members in state.data["groups"].items()
            if (scope in members or account in members)
            and provider in defaults.get(f"group/{group}", {})
        }
        if len(set(inherited.values())) == 1:
            return {"credential_alias": next(iter(inherited.values())), "scopes": sorted(inherited)}
        if inherited:
            return {"conflicts": inherited}
        return {}

    def _default_credential(self, state: State, scope: str, provider: str) -> str | None:
        return self._credential_resolution(state, scope, provider).get("credential_alias")

    def _require_credential_default(self, state: State, scope: str, provider: str) -> str:
        resolved = self._credential_resolution(state, scope, provider)
        if resolved.get("conflicts"):
            raise UserError(f"Groups have conflicting {provider} defaults for {scope}.")
        if alias := resolved.get("credential_alias"):
            return alias
        raise UserError(f"Missing default {provider} credential for {scope}.")

    def credential_defaults(self, scope: str | None = None) -> dict:
        with self.store.open() as state:
            if scope is None:
                return {"defaults": state.data["credential_defaults"]}
            resolved = self._credential_scope(state, scope, {})
            assigned = state.data["credential_defaults"].get(resolved, {})
            effective = {}
            for provider in sorted(CREDENTIAL_DEFAULT_PROVIDERS):
                value = self._credential_resolution(state, resolved, provider)
                if value:
                    effective[provider] = value
            return {"scope": resolved, "defaults": assigned, "effective": effective}

    def read_scope(self, state: State, target: Target, scope: str) -> Any:
        overlay = OVERLAY.get()
        if overlay is not None:
            if (target.ref, scope) in overlay:
                return copy.deepcopy(overlay[(target.ref, scope)])
            if target.provider == "stremio" and scope.startswith(("watch/", "library/")):
                prefix, content = scope.split("/", 1)
                sibling = f"{'library' if prefix == 'watch' else 'watch'}/{content}"
                if (target.ref, sibling) in overlay:
                    return copy.deepcopy(overlay[(target.ref, sibling)])
        if scope == "addons":
            return self.api.addons(state, target)
        if scope == "plugins":
            return self.api.plugins(state, target)
        if scope == "trakt":
            return state.data["bindings"].get(target.ref, {}).get("trakt")
        if self.watch.handles(scope):
            return self.watch.read_scope(state, target, scope)
        if self.nuvio_cfg.handles(scope):
            return self.nuvio_cfg.read_scope(state, target, scope)
        return self.api.native_credential(state, target, scope.removeprefix("credential/"))

    def write_scope(self, state: State, target: Target, step: dict) -> None:
        scope, desired = step["scope"], step["after"]
        if scope == "addons":
            self.api.write_addons(state, target, desired)
        elif scope == "plugins":
            self.api.write_plugins(state, target, desired)
        elif scope == "trakt":
            return
        elif self.watch.handles(scope):
            self.watch.write_scope(state, target, scope, desired)
        elif self.nuvio_cfg.handles(scope):
            self.nuvio_cfg.write_scope(state, target, scope, desired)
        else:
            self.api.write_credential(state, target, scope.removeprefix("credential/"), desired)

    def check_writable(self, target: Target, scope: str) -> None:
        if scope == "addons" and target.locked:
            raise UserError(
                "The Stremio profile appears locked or lacks permission to manage addons."
            )
        if (scope == "addons" and target.inherits_addons) or (
            scope == "plugins" and target.inherits_plugins
        ):
            raise UserError(
                "This profile inherits this collection. Explicitly select the primary profile."
            )

    def list_collection(self, target: str, scope: str = "addons") -> dict:
        with self.store.open() as state:
            resolved = self._target(state, target, {})
            rows = self.read_scope(state, resolved, scope)
            return (
                target_summary(resolved)
                | self._labelled(state, resolved.ref)
                | {"items": [entry_summary(row) for row in rows]}
            )

    def _step(self, target: Target, scope: str, before: Any, after: Any, **kwargs: Any) -> dict:
        self.check_writable(target, scope)
        if scope == "addons" and target.provider == "stremio":
            after_keys = {entry_key(row): row for row in after}
            if any(after_keys.get(entry_key(row)) != row for row in before if is_protected(row)):
                raise UserError("The plan modifies or removes a protected Stremio addon.")
        if (
            scope in {"addons", "plugins"}
            and isinstance(after, list)
            and len({entry_key(row) for row in after}) != len(after)
        ):
            raise UserError("The collection contains duplicate URLs.")
        return {
            "target": target.ref,
            "signature": target.signature,
            "scope": scope,
            "before": before,
            "after": after,
            "status": "pending",
            **kwargs,
        }

    def _preview(self, step: dict) -> dict:
        before, after = step["before"], step["after"]
        scope = step["scope"]
        result = {"target": step["target"], "scope": scope, "changed": self.step_changed(step)}
        if step.get("also_affects"):
            result["also_affects"] = step["also_affects"]
        if self.watch.handles(scope):
            result |= self.watch.preview(step)
        elif self.nuvio_cfg.handles(scope):
            result |= self.nuvio_cfg.preview(step)
        elif scope in {"addons", "plugins"}:
            old = {entry_key(row): row for row in before}
            new = {entry_key(row): row for row in after}
            result |= {
                "add": [entry_summary(row) for key, row in new.items() if key not in old],
                "remove": [entry_summary(row) for key, row in old.items() if key not in new],
                "update": [
                    entry_summary(row) for key, row in new.items() if key in old and old[key] != row
                ],
                "order": list(new) if list(old) != list(new) else None,
            }
            if "addon_bindings" in step:
                result["credential_assignments"] = [
                    {
                        "template": alias,
                        "credential": binding["credential"],
                        "version": binding["version"],
                    }
                    for alias, binding in step["addon_bindings"].items()
                    if step["previous_addon_bindings"].get(alias) != binding
                ]
        else:
            result |= {
                "previously_set": before is not None,
                "credential": step.get("binding"),
                "remove": after is None,
            }
        return result

    def _plan(
        self,
        state: State,
        steps: list[dict],
        source: str | None = None,
        *,
        restore: dict | None = None,
    ) -> dict:
        self._mark_heirs(state, steps)
        uid = uuid4().hex
        now = time.time()
        plans = state.data["plans"]
        # Keep recent records for status and retries across restarts.
        for key in list(plans)[:-99]:
            del plans[key]
        plans[uid] = {"created": now, "steps": steps, "source": source}
        if restore is not None:
            plans[uid]["restore"] = restore
        state.save()
        return {
            "plan_id": uid,
            "expires_in": PLAN_TTL,
            "changes": [
                self._preview(step) | self._labelled(state, step["target"]) for step in steps
            ],
        }

    def _mark_heirs(self, state: State, steps: list[dict]) -> None:
        """Nuvio profiles that use the primary collection change with it."""
        cache: dict = {}
        for step in steps:
            scope = step["scope"]
            if scope not in {"addons", "plugins"} or not step["target"].startswith("nuvio/"):
                continue
            account = "/".join(step["target"].split("/")[:2])
            try:
                profiles = self._profiles(state, account, cache)
            except UserError:
                continue
            owner = next((item for item in profiles if item.ref == step["target"]), None)
            if owner is None or owner.index != 1:
                continue
            heirs = [
                {"target": item.ref, "name": item.name}
                for item in profiles
                if (item.inherits_addons if scope == "addons" else item.inherits_plugins)
            ]
            if heirs:
                step["also_affects"] = heirs

    @contextmanager
    def _editing(
        self, refs: list[str], scope: str
    ) -> Iterator[tuple[State, list[tuple[Target, list[dict]]]]]:
        with self.store.open() as state:
            targets = self._targets(state, refs, {})
            for target in targets:
                self.check_writable(target, scope)
            yield state, [(target, self.read_scope(state, target, scope)) for target in targets]

    def plan_install(
        self,
        refs: list[str],
        url: str | None,
        manifest_alias: str | None,
        position: int | None,
        scope: str,
        plugin_name: str | None = None,
        repo_type: str | None = None,
        credential_alias: str | None = None,
        default_provider: str | None = None,
        after: str | None = None,
        from_target: str | None = None,
        addon_id: str | None = None,
    ) -> dict:
        if bool(from_target) != bool(addon_id):
            raise UserError("To reuse an installed addon, provide both from_target and addon_id.")
        if [bool(url), bool(manifest_alias), bool(from_target)].count(True) != 1:
            raise UserError("Provide a public URL, a manifest alias, or from_target + addon_id.")
        if from_target:
            with self.store.open() as state:
                origin = self._target(state, from_target, {})
                url = entry_url(self._find_row(self.read_scope(state, origin, scope), addon_id))
        if position is not None and position < 1:
            raise UserError("Position starts at 1.")
        if position is not None and after:
            raise UserError("Specify either position or after, not both.")
        if credential_alias and default_provider:
            raise UserError("Specify either a credential alias or a default provider.")
        if (credential_alias or default_provider) and (scope != "addons" or not manifest_alias):
            raise UserError("Using a credential requires an addon manifest template.")
        with self._editing(refs, scope) as (state, collections):
            steps = []
            prepared = {}
            for target, before in collections:
                credential = (
                    self._require_credential_default(state, target.ref, default_provider)
                    if default_provider
                    else credential_alias
                )
                if credential not in prepared:
                    if credential:
                        raw, versions, binding = self._render_manifest(
                            state, manifest_alias, credential
                        )
                    else:
                        entry = (
                            typed_secret(state, manifest_alias, "manifest")
                            if manifest_alias
                            else None
                        )
                        raw = entry["value"] if entry else url
                        versions = [[manifest_alias, entry["version"]]] if entry else []
                        binding = None
                    selected = manifest_url(raw) if scope == "addons" else addon_url(raw)
                    manifest = self.api.load_manifest(selected) if scope == "addons" else None
                    prepared[credential] = selected, manifest, versions, binding
                selected, manifest, versions, binding = prepared[credential]
                if scope == "plugins":
                    row = {
                        "url": selected,
                        "name": plugin_name,
                        "repo_type": repo_type,
                        "enabled": True,
                    }
                    result = self._replace_entry(before, row, position, anchor=after)
                    extra = {}
                else:
                    old_bindings = state.data["addon_bindings"].get(target.ref, {})
                    if binding and any(
                        name != manifest_alias and item["url"] == selected
                        for name, item in old_bindings.items()
                    ):
                        raise UserError(
                            "That installation is already assigned to another template."
                        )
                    old_url = (
                        (old_bindings.get(manifest_alias) or {}).get("url") if binding else None
                    )
                    row = self._addon_descriptor(target, before, selected, manifest, old_url)
                    result = self._replace_entry(before, row, position, old_url, anchor=after)
                    extra = {}
                    if binding:
                        extra = {
                            "previous_addon_bindings": old_bindings,
                            "addon_bindings": old_bindings | {manifest_alias: binding},
                        }
                steps.append(
                    self._step(target, scope, before, result, secret_versions=versions, **extra)
                )
            return self._plan(state, steps)

    def _render_manifest(
        self, state: State, template: str, credential: str
    ) -> tuple[str, list, dict]:
        definition = typed_secret(state, template, "manifest-template")
        key = typed_secret(state, credential)
        if key["kind"] == "key":
            values = {"api_key": key["value"]}
        elif key["kind"] == "login":
            login = key["value"]
            values = {
                "username": login["username"],
                "password": login["password"],
                "api_key": login["password"],
                "host": login.get("host"),
                "port": login.get("port"),
            }
        else:
            raise UserError("Templates require a vault key or login.")
        spec = definition["value"]
        if isinstance(spec, str):
            url = manifest_url(fill_placeholders(spec, values, encode=True))
        else:
            config = encode_config(
                fill_placeholders(spec["config"], values, False), spec["encoding"]
            )
            url = fill_placeholders(spec["url"], values, encode=True).replace("{config}", config)
            url = manifest_url(url)
        versions = [[template, definition["version"]], [credential, key["version"]]]
        return url, versions, {"url": url, "credential": credential, "version": key["version"]}

    def _addon_descriptor(
        self,
        target: Target,
        before: list[dict],
        url: str,
        manifest: dict,
        old_url: str | None,
    ) -> dict:
        previous = next((row for row in before if entry_url(row) == (old_url or url)), {})
        if target.provider == "stremio":
            return {
                "transportName": "http",
                "flags": {},
                **previous,
                "transportUrl": url,
                "manifest": manifest,
            }
        return {"url": url, "name": manifest["name"], "enabled": previous.get("enabled", True)}

    def _replace_entry(
        self,
        before: list[dict],
        row: dict,
        position: int | None,
        old_url: str | None = None,
        anchor: str | None = None,
    ) -> list[dict]:
        replaced = {entry_url(row), old_url}
        idx = next(
            (index for index, entry in enumerate(before) if entry_url(entry) in replaced),
            len(before),
        )
        if position is not None:
            idx = position - 1
        remaining = [entry for entry in before if entry_url(entry) not in replaced]
        if anchor:
            idx = self._anchor_index(remaining, anchor)
        return remaining[:idx] + [row] + remaining[idx:]

    @staticmethod
    def _anchor_index(rows: list[dict], anchor: str) -> int:
        """Index just after the addon named by ID, match or exact name."""
        found = [i for i, row in enumerate(rows) if anchor in {entry_key(row), entry_match(row)}]
        if not found:
            wanted = " ".join(anchor.split()).casefold()
            found = [
                i
                for i, row in enumerate(rows)
                if " ".join((entry_summary(row)["name"] or "").split()).casefold() == wanted
            ]
        if not found:
            raise UserError(
                f"Could not find '{anchor}' in a target. Use an ID from list_addons or the exact name."
            )
        if len(found) > 1:
            raise UserError(f"'{anchor}' matches multiple entries in a target. Use its ID.")
        return found[0] + 1

    @staticmethod
    def _match_row(rows: list[dict], reference: str) -> dict | None:
        """Row named by ID, match or exact name. None when absent; error when ambiguous."""
        found = [row for row in rows if reference in {entry_key(row), entry_match(row)}]
        if not found:
            wanted = " ".join(reference.split()).casefold()
            found = [
                row
                for row in rows
                if " ".join((entry_summary(row)["name"] or "").split()).casefold() == wanted
            ]
        if len(found) > 1:
            raise UserError(f"'{reference}' matches multiple entries in a target. Use its ID.")
        return found[0] if found else None

    def plan_edit(
        self,
        refs: list[str],
        scope: str,
        action: str,
        ids: list[str],
        include_linked: bool = False,
    ) -> dict:
        if not ids or len(ids) != len(set(ids)):
            raise UserError("Select unique identifiers from the collection.")
        if include_linked and action == "reorder":
            raise UserError(
                "include_linked does not support reorder; use plan_copy_addons with mode='order'."
            )
        with self.store.open() as state:
            cache: dict = {}
            targets = self._targets(state, refs, cache)
            primary = {target.ref for target in targets}
            if include_linked:
                for target in list(targets):
                    for partner in self._partners(state, target.ref):
                        resolved = self._target(state, partner, cache)
                        if resolved.ref not in {item.ref for item in targets}:
                            targets.append(resolved)
            steps = []
            matched = set()
            identities: set[str] = set()
            for target in targets:
                self.check_writable(target, scope)
                before = self.read_scope(state, target, scope)
                if target.ref in primary:
                    chosen = {}
                    for reference in ids:
                        row = self._match_row(before, reference)
                        if row is not None:
                            matched.add(reference)
                            chosen[reference] = row
                    identities |= {entry_identity(row) for row in chosen.values()}
                    keys = {entry_key(row) for row in chosen.values()}
                else:
                    keys = {entry_key(row) for row in before if entry_identity(row) in identities}
                    if not keys:
                        continue
                if action == "reorder":
                    if len(keys) != len(before) or len(chosen) != len(ids):
                        raise UserError(
                            "To reorder, include all current identifiers from the target."
                        )
                    after = [chosen[reference] for reference in ids]
                elif action == "remove":
                    after = [row for row in before if entry_key(row) not in keys]
                else:
                    if target.provider != "nuvio":
                        if target.ref not in primary:
                            continue
                        raise UserError(
                            "Enabling or disabling via a flag is only available for Nuvio."
                        )
                    after = [
                        row | {"enabled": action == "enable"} if entry_key(row) in keys else row
                        for row in before
                    ]
                steps.append(self._step(target, scope, before, after))
            if matched != set(ids):
                raise UserError("One or more selected identifiers do not exist in the targets.")
            return self._plan(state, steps)

    def _converted(self, row: dict, source: Target, target: Target, manifests: dict) -> dict | None:
        if source.provider == target.provider:
            if target.provider == "nuvio" or not is_protected(row):
                return copy.deepcopy(row)
            return None
        if target.provider == "nuvio":
            if is_protected(row):
                return None
            return {
                "url": entry_url(row),
                "name": (row.get("manifest") or {}).get("name"),
                "enabled": True,
            }
        if row.get("enabled") is False:
            return None
        url = manifest_url(entry_url(row))
        if url not in manifests:
            manifests[url] = self.api.load_manifest(url)
        return {
            "transportUrl": url,
            "transportName": "http",
            "manifest": manifests[url],
            "flags": {},
        }

    def _mirrored(self, converted: dict, before: list[dict]) -> list[dict]:
        current = {entry_identity(row): row for row in before}
        result = [
            current[key]
            if key in current and is_protected(current[key])
            else self._kept(current.get(key), row)
            for key, row in converted.items()
        ]
        for index, row in enumerate(before):
            if is_protected(row) and entry_identity(row) not in converted:
                result.insert(index, row)
        return result

    @staticmethod
    def _kept(current: dict | None, wanted: dict) -> dict:
        """Keep a Nuvio URL's stored form when only the manifest suffix differs."""
        if current is None or "url" not in current or "url" not in wanted:
            return wanted
        return wanted | {"url": current["url"]}

    def plan_copy(
        self,
        source: str,
        refs: list[str],
        mode: str,
        scope: str,
        addon_ids: list[str] | None = None,
        after: str | None = None,
    ) -> dict:
        if (addon_ids or after) and mode != "merge":
            raise UserError(
                "Selecting specific addons or a position is only supported in merge mode."
            )
        with self.store.open() as state:
            cache: dict = {}
            origin = self._target(state, source, cache)
            if not refs:
                refs = [
                    pair[1 - pair.index(origin.ref)]
                    for pair in state.data["links"].values()
                    if origin.ref in pair
                ]
            targets = self._targets(state, refs, cache)
            if any(target.ref == origin.ref for target in targets):
                raise UserError("Source and target must be different.")
            rows = self.read_scope(state, origin, scope)
            if addon_ids:
                wanted = set(addon_ids)
                rows = [row for row in rows if {entry_key(row), entry_match(row)} & wanted]
                found = {key for row in rows for key in (entry_key(row), entry_match(row))}
                if not wanted <= found:
                    raise UserError(
                        "One or more identifiers do not exist in the source. Check list_addons."
                    )
            steps = []
            manifests: dict = {}
            for target in targets:
                self.check_writable(target, scope)
                before = self.read_scope(state, target, scope)
                if mode == "order":
                    by_url = {entry_identity(row): row for row in before}
                    common = [entry_identity(row) for row in rows if entry_identity(row) in by_url]
                    if len(by_url) != len(before):
                        raise UserError("The target contains duplicate URLs.")
                    ordered = iter(dict.fromkeys(common))
                    common_set = set(common)
                    result = [
                        by_url[next(ordered)] if entry_identity(row) in common_set else row
                        for row in before
                    ]
                else:
                    source_rows = (
                        [self._converted(row, origin, target, manifests) for row in rows]
                        if scope == "addons"
                        else rows
                    )
                    converted = {entry_identity(row): row for row in source_rows if row is not None}
                    current = {entry_identity(row): row for row in before}
                    if mode == "merge":
                        added = [row for key, row in converted.items() if key not in current]
                        index = self._anchor_index(before, after) if after else len(before)
                        result = before[:index] + added + before[index:]
                    else:
                        result = self._mirrored(converted, before)
                steps.append(self._step(target, scope, before, result))
            return self._plan(state, steps, source=origin.ref)

    def plan_assign(
        self,
        refs: list[str],
        provider: str,
        alias: str | None,
        *,
        use_default: bool = False,
    ) -> dict:
        if provider != "trakt" and provider not in NUVIO_FIELDS:
            raise UserError("Provider not available. Check list_credential_providers.")
        scope = "trakt" if provider == "trakt" else f"credential/{provider}"
        if use_default and (alias is not None or provider == "trakt"):
            raise UserError("Choose a Nuvio default or provide an explicit alias.")
        with self.store.open() as state:
            targets = self._targets(state, refs, {})
            steps = []
            for target in targets:
                selected = (
                    self._require_credential_default(state, target.ref, provider)
                    if use_default
                    else alias
                )
                entry = (
                    typed_secret(state, selected, "trakt" if scope == "trakt" else "key")
                    if selected
                    else None
                )
                if entry and provider != "trakt" and entry.get("provider") not in {None, provider}:
                    raise UserError("The vault key belongs to a different provider.")
                steps.append(self._assignment_step(state, target, scope, selected, entry))
            return self._plan(state, steps)

    def _assignment_step(
        self, state: State, target: Target, scope: str, alias: str | None, entry: dict | None
    ) -> dict:
        before = self.read_scope(state, target, scope)
        if scope == "trakt":
            after = alias
        elif entry:
            field = NUVIO_FIELDS[scope.removeprefix("credential/")]
            after = (before or {}) | {field: entry["value"]}
        else:
            after = None
        old_binding = state.data["bindings"].get(target.ref, {}).get(scope)
        return self._step(
            target,
            scope,
            before,
            after,
            binding=alias,
            previous_binding=old_binding,
            secret_versions=[[alias, entry["version"]]] if entry else [],
        )

    def plan_refresh_assignments(self, alias: str) -> dict:
        with self.store.open() as state:
            entry = typed_secret(state, alias)
            if entry["kind"] not in {"key", "login"}:
                raise UserError("Provide the alias of a vault key or login.")
            cache: dict = {}
            steps = [
                self._assignment_step(state, self._target(state, ref, cache), scope, alias, entry)
                for ref, scopes in state.data["bindings"].items()
                for scope, bound in scopes.items()
                if bound == alias and entry["kind"] == "key"
            ]
            rendered: dict = {}
            for ref, bindings in state.data["addon_bindings"].items():
                templates = [
                    template for template, value in bindings.items() if value["credential"] == alias
                ]
                if not templates:
                    continue
                target = self._target(state, ref, cache)
                self.check_writable(target, "addons")
                before = self.read_scope(state, target, "addons")
                after = before
                updated_bindings = dict(bindings)
                versions = []
                for template in templates:
                    if template not in rendered:
                        url, checks, binding = self._render_manifest(state, template, alias)
                        rendered[template] = url, checks, binding, self.api.load_manifest(url)
                    url, checks, binding, manifest = rendered[template]
                    old_url = bindings[template]["url"]
                    if any(
                        name != template and item["url"] == url
                        for name, item in updated_bindings.items()
                    ):
                        raise UserError(
                            f"Another template already manages that installation on {ref}."
                        )
                    if not any(entry_url(row) == old_url for row in before):
                        raise UserError(
                            f"The addon managed by {template} is no longer installed on {ref}."
                        )
                    row = self._addon_descriptor(target, after, url, manifest, old_url)
                    after = self._replace_entry(after, row, None, old_url)
                    updated_bindings[template] = binding
                    versions.extend(checks)
                steps.append(
                    self._step(
                        target,
                        "addons",
                        before,
                        after,
                        secret_versions=versions,
                        addon_bindings=updated_bindings,
                        previous_addon_bindings=bindings,
                    )
                )
            if not steps:
                raise UserError("This credential has no current assignments.")
            return self._plan(state, steps)

    def bindings(self, ref: str) -> dict:
        with self.store.open() as state:
            target = self._target(state, ref, {})
            templates = state.data["addon_bindings"].get(target.ref, {})
            return {
                "target": target.ref,
                "bindings": state.data["bindings"].get(target.ref, {}),
                "configured_addons": [
                    {"template": alias, "credential": row["credential"], "version": row["version"]}
                    for alias, row in templates.items()
                ],
            }

    def snapshots(self, ref: str | None = None) -> list[dict]:
        with self.store.open() as state:
            canonical = self._target(state, ref, {}).ref if ref else None
            return [
                {
                    "id": uid,
                    "target": saved["target"],
                    "scope": saved["scope"],
                    "created": saved["created"],
                    "change_id": saved.get("change_id"),
                }
                for uid, saved in reversed(state.data["snapshots"].items())
                if canonical is None or saved["target"] == canonical
            ]

    def change_history(self) -> dict:
        with self.store.open() as state:
            return {
                "limit": state.history_limit,
                "changes": [
                    {
                        "change_id": uid,
                        "action": row["action"],
                        "created": row["created"],
                        "local_changed": row["local_changed"],
                        "remote": [
                            {"target": saved["target"], "scope": saved["scope"]}
                            for saved in row["remote"]
                        ],
                    }
                    for uid, row in reversed(state.data["history"].items())
                ],
            }

    def plan_restore_change(self, change_id: str) -> dict:
        with self.store.open() as state:
            history = state.data["history"]
            if change_id not in history:
                raise UserError("That change is no longer in the available history.")
            tail = list(history)[list(history).index(change_id) :]
            baseline = history[change_id]["before"]
            remote: dict[tuple[str, str], dict] = {}
            for uid in tail:
                for snapshot in history[uid]["remote"]:
                    remote.setdefault((snapshot["target"], snapshot["scope"]), snapshot)
            targets: dict = {}
            steps = []
            for (ref, scope), snapshot in remote.items():
                try:
                    target = self._target(state, ref, targets)
                except UserError:
                    raise UserError(
                        f"Relink the account for {ref} to restore its remote state."
                    ) from None
                if not self._signature_matches(scope, target.signature, snapshot["signature"]):
                    raise UserError(f"The profile for {ref} does not match the saved snapshot.")
                before = self.read_scope(state, target, scope)
                steps.append(
                    self._step(target, scope, before, snapshot["before"], restore_local=True)
                )
            current = configuration(state.data, ignore_renewals=True)
            saved = configuration(baseline, ignore_renewals=True)
            changes = sorted(key for key, value in current.items() if value != saved[key])
            restore = {
                "before": digest(current),
                "baseline": baseline,
                "anchor": tail[-1],
                "attempts": [],
            }
            result = self._plan(state, steps, restore=restore)
            return result | {
                "restore_before": change_id,
                "changes_to_restore": len(tail),
                "local_sections": changes,
            }

    def plan_restore(self, snapshot_id: str) -> dict:
        with self.store.open() as state:
            saved = state.data["snapshots"].get(snapshot_id)
            if saved is None:
                raise UserError("Unknown snapshot.")
            target = self._target(state, saved["target"], {})
            scope = saved["scope"]
            if not self._signature_matches(scope, target.signature, saved["signature"]):
                raise UserError(
                    "The snapshot's profile has changed. Prepare a new plan for the current target."
                )
            before = self.read_scope(state, target, scope)
            metadata = {}
            if scope == "trakt" or scope.startswith("credential/"):
                alias = saved.get("previous_binding")
                if scope == "trakt" and alias is not None:
                    typed_secret(state, alias, "trakt")
                if scope.startswith("credential/") and alias:
                    entry = state.data["secrets"].get(alias)
                    if (
                        entry is None
                        or (saved["before"] or {}).get(
                            NUVIO_FIELDS[scope.removeprefix("credential/")]
                        )
                        != entry["value"]
                    ):
                        alias = None
                metadata = {
                    "binding": alias,
                    "previous_binding": state.data["bindings"].get(target.ref, {}).get(scope),
                }
            elif scope == "addons":
                metadata = {
                    "addon_bindings": {
                        alias: config
                        for alias, config in saved.get("addon_bindings", {}).items()
                        if alias in state.data["secrets"]
                        and config["credential"] in state.data["secrets"]
                    },
                    "previous_addon_bindings": state.data["addon_bindings"].get(target.ref, {}),
                }
            return self._plan(
                state, [self._step(target, scope, before, saved["before"], **metadata)]
            )

    def step_changed(self, step: dict) -> bool:
        return (
            step["before"] != step["after"]
            or step.get("binding") != step.get("previous_binding")
            or step.get("addon_bindings") != step.get("previous_addon_bindings")
        )

    @staticmethod
    def _signature_matches(scope: str, actual: list, saved: list) -> bool:
        if scope in {"addons", "plugins"}:
            return actual == saved
        return actual[:4] == saved[:4] and actual[6:] == saved[6:]

    def _equivalent(self, target: Target, scope: str, actual: Any, expected: Any) -> bool:
        if self.watch.handles(scope):
            return self.watch.equivalent(target, scope, actual, expected)
        if self.nuvio_cfg.handles(scope):
            return self.nuvio_cfg.equivalent(target, scope, actual, expected)
        if scope == "addons" and target.provider == "stremio":
            return len(actual) == len(expected) and all(
                entry_url(observed) == entry_url(planned)
                and is_protected(observed) == is_protected(planned)
                and all(
                    observed["manifest"].get(key) == value
                    for key, value in planned["manifest"].items()
                )
                for observed, planned in zip(actual, expected)
            )
        return actual == expected

    def _record_snapshot(self, state: State, step: dict, writes_remote: bool) -> None:
        snapshots = state.data["snapshots"]
        before = {field: step[field] for field in ("target", "signature", "scope", "before")}
        change_id = state.checkpoint(before if writes_remote else None)
        if step.get("snapshot_id") not in snapshots:
            uid = uuid4().hex
            snapshots[uid] = before | {
                "created": time.time(),
                "previous_binding": step.get("previous_binding"),
                "change_id": change_id,
            }
            if step["scope"] == "addons":
                snapshots[uid]["addon_bindings"] = state.data["addon_bindings"].get(
                    step["target"], {}
                )
            step["snapshot_id"] = uid
        state.save()

    def _update_binding(self, state: State, step: dict) -> None:
        if step.get("restore_local"):
            return
        if step["scope"] == "addons":
            present = {entry_url(row) for row in step["after"]}
            stored = state.data["addon_bindings"]
            current = stored.get(step["target"], {})
            changed = step.get("addon_bindings", current)
            available = {
                alias: entry for alias, entry in changed.items() if entry["url"] in present
            }
            if available:
                stored[step["target"]] = available
            else:
                stored.pop(step["target"], None)
        if "binding" not in step:
            return
        stored = state.data["bindings"]
        if step["binding"] is None:
            current = stored.get(step["target"], {})
            current.pop(step["scope"], None)
            if not current:
                stored.pop(step["target"], None)
        else:
            stored.setdefault(step["target"], {})[step["scope"]] = step["binding"]

    def _apply_step(self, state: State, step: dict) -> None:
        if step["status"] in {"applied", "unchanged"}:
            return
        target = self._target(state, step["target"], {})
        scope = step["scope"]
        self.check_writable(target, scope)
        if not self._signature_matches(scope, target.signature, step["signature"]):
            raise UserError("The profile changed since the preview.")
        for alias, version in step.get("secret_versions", []):
            if typed_secret(state, alias)["version"] != version:
                raise UserError("The credential changed since the preview. Generate a new plan.")
        if "addon_bindings" in step:
            if state.data["addon_bindings"].get(target.ref, {}) != step["previous_addon_bindings"]:
                raise UserError("The addon assignment changed since the preview.")
        if "binding" in step:
            actual_binding = state.data["bindings"].get(target.ref, {}).get(scope)
            if actual_binding != step.get("previous_binding"):
                raise UserError("The assignment changed since the preview.")
        actual = self.read_scope(state, target, scope)
        if step.get("snapshot_id") and self._equivalent(target, scope, actual, step["after"]):
            self._update_binding(state, step)
            step["status"] = "applied"
            return
        if actual != step["before"]:
            raise UserError("The target changed since the preview. Generate a new plan.")
        if not self.step_changed(step):
            step["status"] = "unchanged"
            return

        self._record_snapshot(
            state, step, writes_remote=scope != "trakt" and actual != step["after"]
        )
        if scope == "trakt":
            self._update_binding(state, step)
        else:
            if actual != step["after"]:
                self.write_scope(state, target, step)
                verified = self.read_scope(state, target, scope)
                if not self._equivalent(target, scope, verified, step["after"]):
                    raise UserError(
                        "The provider responded, but the post-write verification differs from the plan."
                    )
            self._update_binding(state, step)
        step["status"] = "applied"

    def apply_plan(self, plan_id: str) -> dict:
        with self.store.open("apply_plan") as state:
            plan = state.data["plans"].get(plan_id)
            if plan is None:
                raise UserError("Unknown plan.")
            if time.time() > plan["created"] + PLAN_TTL:
                raise UserError("The plan has expired. Generate a new preview.")
            restore = plan.get("restore")
            if restore and not restore.get("done"):
                anchor = next(reversed(state.data["history"]), None)
                if anchor not in {restore["anchor"], *restore["attempts"]} or (
                    digest(configuration(state.data, ignore_renewals=True)) != restore["before"]
                ):
                    raise UserError("History or configuration changed. Prepare a new restore plan.")
                state.change.action = "restore_change"
                restore["attempts"].append(state.change.uid)
            for step in plan["steps"]:
                try:
                    self._apply_step(state, step)
                    step.pop("error", None)
                except UserError as error:
                    step["status"] = "failed"
                    step["error"] = str(error)
                state.save()
            if (
                restore
                and not restore.get("done")
                and all(step["status"] in {"applied", "unchanged"} for step in plan["steps"])
            ):
                state.data.update(prepare_local_restore(restore["baseline"], state.data))
                restore["done"] = True
                # Other previews were calculated against the pre-restore configuration.
                state.data["plans"] = {plan_id: plan}
                state.save()
            return {
                "plan_id": plan_id,
                **({"restored": bool(restore.get("done"))} if restore else {}),
                "results": [
                    {
                        field: step[field]
                        for field in ("target", "scope", "status", "snapshot_id", "error")
                        if field in step
                    }
                    for step in plan["steps"]
                ],
            }

    # Inspection -------------------------------------------------------------

    def _find_row(self, rows: list[dict], addon_id: str) -> dict:
        found = [row for row in rows if addon_id in {entry_key(row), entry_match(row)}]
        if len(found) != 1:
            raise UserError("Unknown identifier. Use an ID from list_addons.")
        return found[0]

    def inspect_addon(self, ref: str, addon_id: str) -> dict:
        with self.store.open() as state:
            target = self._target(state, ref, {})
            row = self._find_row(self.read_scope(state, target, "addons"), addon_id)
            secrets = stored_secrets(state)
        manifest = row.get("manifest") or {}
        return (
            {"target": target.ref}
            | entry_summary(row)
            | {"version": manifest.get("version")}
            | {"config": describe_config(entry_url(row), secrets)}
        )

    def compare_collections(self, source: str, target: str, scope: str = "addons") -> dict:
        with self.store.open() as state:
            cache: dict = {}
            left_target = self._target(state, source, cache)
            right_target = self._target(state, target, cache)
            left = self.read_scope(state, left_target, scope)
            right = self.read_scope(state, right_target, scope)
            secrets = stored_secrets(state)
        left_rows = {entry_identity(row): row for row in left}
        right_rows = {entry_identity(row): row for row in right}
        only_left = [row for key, row in left_rows.items() if key not in right_rows]
        only_right = [row for key, row in right_rows.items() if key not in left_rows]
        differences = []
        if scope == "addons":
            unpaired = list(only_right)
            for row in only_left:
                host = urlsplit(entry_url(row)).hostname
                name = " ".join((entry_summary(row)["name"] or "").split()).casefold()
                partner = next(
                    (
                        other
                        for other in unpaired
                        if urlsplit(entry_url(other)).hostname == host
                        and (
                            addon_kind(other) == addon_kind(row)
                            or " ".join((entry_summary(other)["name"] or "").split()).casefold()
                            == name
                        )
                    ),
                    None,
                )
                if partner is None:
                    continue
                unpaired.remove(partner)
                differences.append(
                    {
                        "name": entry_summary(row)["name"],
                        "source_id": entry_key(row),
                        "target_id": entry_key(partner),
                        "differences": config_differences(
                            entry_url(row), entry_url(partner), secrets
                        ),
                    }
                )
        return {
            "source": left_target.ref,
            "target": right_target.ref,
            "only_source": [entry_summary(row) for row in only_left],
            "only_target": [entry_summary(row) for row in only_right],
            "config_differences": differences,
            "source_order": [entry_key(row) for row in left_rows.values()],
            "target_order": [entry_key(row) for row in right_rows.values()],
            "same_order": [key for key in left_rows if key in right_rows]
            == [key for key in right_rows if key in left_rows],
        }

    def check_addons(self, refs: list[str]) -> dict:
        with self.store.open() as state:
            targets = self._targets(state, refs, {})
            collections = [(target, self.read_scope(state, target, "addons")) for target in targets]
            names = {target.ref: self._display(state, target) for target in targets}
        health, _ = self._health(collections)
        report = []
        for (target, rows), issues in zip(collections, health):
            items = [
                entry_summary(row) | {"issues": found} for row, found in zip(rows, issues) if found
            ]
            report.append(
                {
                    "target": target.ref,
                    "name": names[target.ref],
                    "total": len(rows),
                    "with_issues": len(items),
                    "items": items,
                }
            )
        return {"targets": report}

    def _health(
        self, collections: list[tuple[Target, list[dict]]]
    ) -> tuple[list[list[list[dict]]], dict]:
        """Issues per row of each collection, plus the fetched manifests by URL."""
        urls = {
            manifest_url(entry_url(row))
            for _, rows in collections
            for row in rows
            if not is_loopback(entry_url(row))
        }

        def fetch(url: str) -> tuple[str, dict | str]:
            try:
                return url, self.api.load_manifest(url)
            except UserError as error:
                return url, str(error)

        with ThreadPoolExecutor(max_workers=8) as pool:
            remote = dict(pool.map(fetch, sorted(urls)))
        health = []
        for target, rows in collections:
            per_row = []
            kinds: dict = {}
            for row in rows:
                url = entry_url(row)
                fetched = remote.get(manifest_url(url)) if not is_loopback(url) else None
                manifest = fetched if isinstance(fetched, dict) else row.get("manifest") or {}
                key = (urlsplit(url).hostname, manifest.get("id") or addon_kind(row)[1])
                kinds.setdefault(key, []).append(row)
            for row in rows:
                url = entry_url(row)
                summary = entry_summary(row)
                issues = []
                stored = row.get("manifest") or {}
                fetched = remote.get(manifest_url(url)) if not is_loopback(url) else None
                if is_loopback(url):
                    if not (target.provider == "stremio" and is_protected(row)):
                        issues.append(
                            {
                                "code": "localhost",
                                "message": "Points to this machine; only works where that server is running.",
                            }
                        )
                elif isinstance(fetched, str):
                    issues.append({"code": "unreachable", "message": f"Not responding: {fetched}"})
                else:
                    if is_private_network(url):
                        issues.append(
                            {
                                "code": "private_network",
                                "message": "Only works on your local network.",
                            }
                        )
                    hints = fetched.get("behaviorHints") or {}
                    if hints.get("configurationRequired"):
                        issues.append(
                            {
                                "code": "unconfigured",
                                "message": "This addon requires configuration, but this installation has none.",
                            }
                        )
                    if fetched.get("id") in LEGACY_ADDONS:
                        issues.append({"code": "legacy", "message": LEGACY_ADDONS[fetched["id"]]})
                    if (
                        stored.get("version")
                        and stored["version"] != fetched.get("version")
                        and not DYNAMIC_VERSION.search(str(fetched.get("version")))
                    ):
                        issues.append(
                            {
                                "code": "outdated",
                                "message": f"Stremio has version {stored['version']} cached while "
                                f"the server serves {fetched.get('version')}. plan_fix_addons "
                                "reinstalls it to refresh catalogs.",
                            }
                        )
                if summary["enabled"] is False:
                    issues.append({"code": "disabled", "message": "Addon is disabled."})
                manifest = fetched if isinstance(fetched, dict) else stored
                key = (urlsplit(url).hostname, manifest.get("id") or addon_kind(row)[1])
                twins = [other for other in kinds[key] if other is not row]
                if twins and not is_protected(row):
                    issues.append(
                        {
                            "code": "duplicate",
                            "message": "Another installation of the same addon exists: "
                            + ", ".join(entry_key(other) for other in twins),
                        }
                    )
                per_row.append(issues)
            health.append(per_row)
        return health, remote

    def plan_fix_addons(
        self,
        refs: list[str],
        fix: list[str] | None = None,
        addon_ids: list[str] | None = None,
        include_linked: bool = True,
    ) -> dict:
        """Refresh outdated manifests and remove the flagged installations the user chose."""
        codes = set(fix or ["outdated"])
        if not codes <= FIX_CODES:
            raise UserError(
                "Use issue codes from check_addons: " + ", ".join(sorted(FIX_CODES)) + "."
            )
        if "duplicate" in codes and not addon_ids:
            raise UserError("To remove duplicates, specify which ones to remove in addon_ids.")
        with self.store.open() as state:
            cache: dict = {}
            targets = self._targets(state, refs, cache)
            collections = []
            for target in targets:
                self.check_writable(target, "addons")
                collections.append((target, self.read_scope(state, target, "addons")))
            health, remote = self._health(collections)
            removals: dict[str, set[str]] = {}
            refreshes: dict[str, dict[str, dict]] = {}
            selected = set(addon_ids or [])
            seen: set[str] = set()
            for (target, rows), issues in zip(collections, health):
                for row, found in zip(rows, issues):
                    if selected and not {entry_key(row), entry_match(row)} & selected:
                        continue
                    seen |= {entry_key(row), entry_match(row)}
                    hits = {issue["code"] for issue in found} & codes
                    if hits & FIX_REMOVES and not is_protected(row):
                        removals.setdefault(target.ref, set()).add(entry_identity(row))
                        if include_linked:
                            for partner in self._partners(state, target.ref):
                                ref = self._target(state, partner, cache).ref
                                removals.setdefault(ref, set()).add(entry_identity(row))
                    elif "outdated" in hits:
                        manifest = remote[manifest_url(entry_url(row))]
                        refreshes.setdefault(target.ref, {})[entry_identity(row)] = manifest
            if selected and not selected <= seen:
                raise UserError("One or more identifiers do not exist in the targets.")
            loaded = {target.ref: (target, rows) for target, rows in collections}
            for ref in removals:
                if ref not in loaded:
                    partner = self._target(state, ref, cache)
                    self.check_writable(partner, "addons")
                    loaded[ref] = (partner, self.read_scope(state, partner, "addons"))
            steps = []
            for ref, (target, before) in loaded.items():
                gone = removals.get(ref, set())
                fresh = refreshes.get(ref, {})
                after = [
                    row | {"manifest": fresh[entry_identity(row)]}
                    if entry_identity(row) in fresh
                    else row
                    for row in before
                    if entry_identity(row) not in gone
                ]
                if after != before:
                    steps.append(self._step(target, "addons", before, after))
            if not steps:
                raise UserError("Nothing to fix for those issue codes.")
            return self._plan(state, steps)

    def save_addon_manifest(self, ref: str, addon_id: str, alias: str) -> dict:
        with self.store.open() as state:
            target = self._target(state, ref, {})
            url = entry_url(self._find_row(self.read_scope(state, target, "addons"), addon_id))
        return self.save_secret(alias, "manifest", url)

    # Group desired state ----------------------------------------------------

    def _source(self, state: State, raw: dict, cache: dict) -> dict:
        keys = {key for key, value in raw.items() if value not in (None, "")}
        if keys == {"url"}:
            url = manifest_url(raw["url"])
            if is_loopback(url):
                raise UserError("A localhost URL cannot be used as a shared addon.")
            return {"url": url}
        if keys == {"manifest_alias"}:
            typed_secret(state, raw["manifest_alias"], "manifest")
            return {"manifest": raw["manifest_alias"]}
        if keys == {"template", "credential_alias"}:
            typed_secret(state, raw["template"], "manifest-template")
            if typed_secret(state, raw["credential_alias"])["kind"] not in {"key", "login"}:
                raise UserError("Templates require a vault key or login.")
            return {"template": raw["template"], "credential": raw["credential_alias"]}
        if keys == {"from_target", "addon_id"}:
            target = self._target(state, raw["from_target"], cache)
            row = self._find_row(self.read_scope(state, target, "addons"), raw["addon_id"])
            return {"url": manifest_url(entry_url(row))}
        raise UserError(
            "Each source must use url, manifest_alias, template + credential_alias, "
            "or from_target + addon_id."
        )

    def _partners(self, state: State, ref: str) -> list[str]:
        return [pair[1 - pair.index(ref)] for pair in state.data["links"].values() if ref in pair]

    def _member_source(self, state: State, entry: dict, ref: str) -> tuple[dict, str]:
        if ref in entry["members"]:
            return entry["members"][ref], "own"
        for partner in self._partners(state, ref):
            if partner in entry["members"]:
                return entry["members"][partner], f"linked to {partner}"
        if entry.get("default"):
            return entry["default"], "shared"
        raise UserError(f"'{entry['name']}' has no source for {ref}.")

    def _source_url(self, state: State, source: dict) -> tuple[str, list, dict | None]:
        if "url" in source:
            return source["url"], [], None
        if "manifest" in source:
            entry = typed_secret(state, source["manifest"], "manifest")
            return manifest_url(entry["value"]), [[source["manifest"], entry["version"]]], None
        return self._render_manifest(state, source["template"], source["credential"])

    def set_group_addons(self, group: str, entries: list[dict]) -> dict:
        with self.store.open("set_group_addons") as state:
            members = state.data["groups"].get(group)
            if members is None:
                raise UserError("Unknown group. Create it with set_group.")
            if not entries:
                state.data["group_addons"].pop(group, None)
                state.save()
                return {"group": group, "addons": []}
            cache: dict = {}
            stored = []
            names = set()
            for raw in entries:
                name = " ".join(str(raw.get("name") or "").split())
                if not name or name.casefold() in names:
                    raise UserError("Each group addon needs a unique name.")
                names.add(name.casefold())
                default_keys = {
                    key: raw.get(key)
                    for key in (
                        "url",
                        "manifest_alias",
                        "template",
                        "credential_alias",
                        "from_target",
                        "addon_id",
                    )
                    if raw.get(key) not in (None, "")
                }
                per_member = {}
                for ref, source in (raw.get("per_member") or {}).items():
                    resolved = self._target(state, ref, cache).ref
                    if resolved not in members:
                        raise UserError(f"{ref} is not a member of group {group}.")
                    per_member[resolved] = self._source(state, source, cache)
                entry = {
                    "name": name,
                    "default": self._source(state, default_keys, cache) if default_keys else None,
                    "members": per_member,
                }
                for ref in members:
                    self._member_source(state, entry, ref)
                stored.append(entry)
            state.data["group_addons"][group] = stored
            state.save()
        return self.group_addons(group)

    def group_addons(self, group: str) -> dict:
        with self.store.open() as state:
            if group not in state.data["groups"]:
                raise UserError("Unknown group.")
            entries = state.data["group_addons"].get(group, [])
            rows = []
            for entry in entries:
                members = {}
                for ref in state.data["groups"][group]:
                    source, via = self._member_source(state, entry, ref)
                    url = source.get("url")
                    members[ref] = {
                        "origin": via,
                        "kind": next(iter(source)),
                        **(
                            {"alias": source.get("manifest") or source.get("template")}
                            if "url" not in source
                            else {}
                        ),
                        **({"credential": source["credential"]} if "credential" in source else {}),
                        **(
                            {
                                "host": urlsplit(url).hostname,
                                "match": hashlib.sha256(url_identity(url).encode()).hexdigest()[
                                    :24
                                ],
                            }
                            if url
                            else {}
                        ),
                    }
                rows.append({"name": entry["name"], "members": members})
            return {"group": group, "addons": rows}

    def plan_sync_group(self, group: str, remove_duplicates: bool = False) -> dict:
        with self.store.open() as state:
            entries = state.data["group_addons"].get(group)
            if not entries:
                raise UserError(
                    "This group has no shared addons. Define them with set_group_addons."
                )
            targets = self._targets(state, [f"group/{group}"], {})
            mirror_links = state.data["group_options"].get(group, {}).get("mirror_links", False)
            manifests: dict = {}
            pending = []
            report = []
            for target in targets:
                self.check_writable(target, "addons")
                before = self.read_scope(state, target, "addons")
                old_bindings = state.data["addon_bindings"].get(target.ref, {})
                bindings = dict(old_bindings)
                versions: list = []
                wanted: list[dict] = []
                replaced: set[str] = set()
                for entry in entries:
                    source, _ = self._member_source(state, entry, target.ref)
                    url, checks, binding = self._source_url(state, source)
                    versions.extend(checks)
                    identity_url = url_identity(url)
                    old_url = None
                    if binding:
                        old_url = (old_bindings.get(source["template"]) or {}).get("url")
                        if old_url and url_identity(old_url) != identity_url:
                            replaced.add(url_identity(old_url))
                        bindings[source["template"]] = binding
                    existing = next(
                        (row for row in before if entry_identity(row) == identity_url), None
                    )
                    if existing is None:
                        if url not in manifests:
                            manifests[url] = self.api.load_manifest(url)
                        existing = self._addon_descriptor(
                            target, before, url, manifests[url], old_url
                        )
                    wanted.append(existing)
                wanted_ids = {entry_identity(row) for row in wanted} | replaced
                wanted_kinds = {addon_kind(row) for row in wanted}
                rest, duplicates = [], []
                for row in before:
                    if entry_identity(row) in wanted_ids or is_protected(row):
                        continue
                    if addon_kind(row) in wanted_kinds:
                        duplicates.append(row)
                        if remove_duplicates:
                            continue
                    rest.append(row)
                result = wanted + rest
                # Protected Stremio addons such as Cinemeta keep their slot.
                for index, row in enumerate(before):
                    if is_protected(row) and entry_identity(row) not in wanted_ids:
                        result.insert(min(index, len(result)), row)
                extra = (
                    {"previous_addon_bindings": old_bindings, "addon_bindings": bindings}
                    if bindings != old_bindings
                    else {}
                )
                pending.append([target, before, result, versions, extra])
                present = {entry_identity(row) for row in before}
                report.append(
                    {
                        "target": target.ref,
                        "name": self._display(state, target),
                        "in_sync": before == result,
                        "missing": [
                            entry["name"]
                            for entry, row in zip(entries, wanted)
                            if entry_identity(row) not in present
                        ],
                        "possible_duplicates": [entry_summary(row) for row in duplicates],
                        "duplicates_removed": remove_duplicates and bool(duplicates),
                        "personal": [entry_summary(row)["name"] for row in rest],
                    }
                )
            if mirror_links:
                self._mirror_group_links(state, pending, report, manifests)
            steps = [
                self._step(target, "addons", before, result, secret_versions=versions, **extra)
                for target, before, result, versions, extra in pending
            ]
            plan = self._plan(state, steps)
        return plan | {"group": report}

    def _mirror_group_links(
        self, state: State, pending: list[list], report: list[dict], manifests: dict
    ) -> None:
        """A Nuvio member linked to a Stremio member copies that member's final list."""
        by_ref = {item[0].ref: item for item in pending}
        for item, row in zip(pending, report):
            target, before = item[0], item[1]
            if target.provider != "nuvio":
                continue
            origin = next(
                (
                    by_ref[partner]
                    for partner in self._partners(state, target.ref)
                    if partner in by_ref and by_ref[partner][0].provider == "stremio"
                ),
                None,
            )
            if origin is None:
                continue
            converted = {}
            for source_row in origin[2]:
                copied = self._converted(source_row, origin[0], target, manifests)
                if copied is not None:
                    converted[entry_identity(copied)] = copied
            item[2] = self._mirrored(converted, before)
            names = {entry_identity(entry) for entry in item[2]}
            source_report = next(entry for entry in report if entry["target"] == origin[0].ref)
            row["mirrored_from"] = origin[0].ref
            row["in_sync"] = item[2] == before
            row["personal"] = list(source_report["personal"])
            row["extra_removed"] = [
                entry_summary(entry)["name"]
                for entry in before
                if entry_identity(entry) not in names and not is_protected(entry)
            ]

    def set_group_options(self, group: str, mirror_links: bool) -> dict:
        with self.store.open("set_group_options") as state:
            if group not in state.data["groups"]:
                raise UserError("Unknown group.")
            options = state.data["group_options"].setdefault(group, {})
            options["mirror_links"] = mirror_links
            state.save()
            return {"group": group, **options}

    # Combined plans ---------------------------------------------------------

    def plan_batch(self, builders: list[Callable[[], dict]]) -> dict:
        if not builders:
            raise UserError("Provide at least one step.")
        overlay: dict = {}
        token = OVERLAY.set(overlay)
        plan_ids = []
        details = []
        try:
            for build in builders:
                plan = build()
                if not plan.get("plan_id"):
                    continue
                plan_ids.append(plan["plan_id"])
                details.append({key: value for key, value in plan.items() if key == "group"})
                with self.store.open() as state:
                    for step in state.data["plans"][plan["plan_id"]]["steps"]:
                        overlay[(step["target"], step["scope"])] = copy.deepcopy(step["after"])
        finally:
            OVERLAY.reset(token)
        if not plan_ids:
            raise UserError("There is nothing to change.")
        with self.store.open() as state:
            merged: dict = {}
            for uid in plan_ids:
                for step in state.data["plans"].pop(uid)["steps"]:
                    key = (step["target"], step["scope"])
                    if (
                        key not in merged
                        and step["target"].startswith("stremio/")
                        and step["scope"].startswith(("watch/", "library/"))
                    ):
                        prefix, content = step["scope"].split("/", 1)
                        sibling = (
                            step["target"],
                            f"{'library' if prefix == 'watch' else 'watch'}/{content}",
                        )
                        if sibling in merged:
                            key = sibling
                    if key not in merged:
                        merged[key] = step
                        continue
                    current = merged[key]
                    if (
                        step["target"].startswith("stremio/")
                        and step["scope"].startswith("watch/")
                        and current["scope"].startswith("library/")
                    ):
                        current["scope"] = step["scope"]
                    current["after"] = step["after"]
                    current["secret_versions"] = current.get("secret_versions", []) + [
                        item
                        for item in step.get("secret_versions", [])
                        if item not in current.get("secret_versions", [])
                    ]
                    if "watch_summary" in step:
                        base = dict(current.get("watch_summary") or {})
                        for k, v in step["watch_summary"].items():
                            if isinstance(v, list) and isinstance(base.get(k), list):
                                base[k] = list(dict.fromkeys([*base[k], *v]))
                            else:
                                base[k] = v
                        current["watch_summary"] = base
                    if "nuvio_summary" in step:
                        base = dict(current.get("nuvio_summary") or {})
                        for k, v in step["nuvio_summary"].items():
                            if isinstance(v, list) and isinstance(base.get(k), list):
                                base[k] = sorted(set(base[k]) | set(v))
                            elif isinstance(v, dict) and isinstance(base.get(k), dict):
                                base[k] = base[k] | v
                            else:
                                base[k] = v
                        current["nuvio_summary"] = base
                    if "addon_bindings" in step:
                        previous = current.get(
                            "previous_addon_bindings", step["previous_addon_bindings"]
                        )
                        combined = dict(current.get("addon_bindings", previous))
                        combined.update(
                            {
                                alias: binding
                                for alias, binding in step["addon_bindings"].items()
                                if step["previous_addon_bindings"].get(alias) != binding
                            }
                        )
                        current["previous_addon_bindings"] = previous
                        current["addon_bindings"] = combined
                    for field in ("binding", "previous_binding"):
                        if field in step and field not in current:
                            current[field] = step[field]
                    if "binding" in step:
                        current["binding"] = step["binding"]
            for step in merged.values():
                step.pop("also_affects", None)
            plan = self._plan(state, list(merged.values()))
        groups = [item["group"] for item in details if item]
        return plan | ({"group": groups} if groups else {})

    def trakt_native(self, ref: str) -> dict:
        with self.store.open() as state:
            target = self._target(state, ref, {})
            return {"target": target.ref} | self.api.trakt_native_status(state, target)

    def trakt_read(self, ref: str, resource: str, page: int, limit: int) -> dict:
        endpoints = {
            "history": "sync/history",
            "watchlist": "sync/watchlist",
            "stats": "users/me/stats",
            "watched_movies": "sync/watched/movies",
            "watched_shows": "sync/watched/shows",
            "playback": "sync/playback",
            "ratings": "sync/ratings",
            "collection_movies": "sync/collection/movies",
            "collection_shows": "sync/collection/shows",
        }
        if resource not in endpoints:
            raise UserError("Unknown Trakt resource.")
        paged = resource in {"history", "watchlist", "ratings"}
        with self.store.open() as state:
            target = self._target(state, ref, {})
            alias = state.data["bindings"].get(target.ref, {}).get("trakt")
            if not alias:
                raise UserError("Assign a Trakt account to this target first.")
            entry = typed_secret(state, alias, "trakt")["value"]
            data = self.watch._trakt(
                state,
                alias,
                "GET",
                endpoints[resource],
                params={"page": page, "limit": limit} if paged else {},
            )
            result = {"target": target.ref, "trakt": entry["username"], "resource": resource}
            if isinstance(data, dict):
                return result | {"data": data}
            rows = as_rows(data, "Trakt")
            if not paged:
                total = len(rows)
                rows = rows[(page - 1) * limit : page * limit]
                result["total"] = total
            return result | {"page": page, "items": rows}
