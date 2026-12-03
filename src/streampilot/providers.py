"""Authenticated HTTP adapters. Provider bodies and URLs stay inside the service."""

import json
import logging
import socket
import ssl as tls
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .state import State, UserError

STREMIO = "https://api.strem.io/api"
NUVIO = "https://api.nuvio.tv"
# Public Supabase client key used by the Nuvio client. Account tokens are separate.
NUVIO_PUBLIC_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
TRAKT = "https://api.trakt.tv"
EASYNEWS_CHECK = "https://members.easynews.com/2.0/search/solr-search/?gps=test&pby=1"
TRAKT_AUTH = "https://auth.trakt.tv/oauth"
CINEMETA_HOST = "https://v3-cinemeta.strem.io"
CINEMETA_LIVE_HOST = "https://cinemeta-live.strem.io"
KITSU = "https://kitsu.io/api/edge"
TMDB = "https://api.themoviedb.org/3"
ORIGIN_CLIENT = "streampilot"
NUVIO_FIELDS = {
    "debrid:torbox": "api_key",
    "debrid:premiumize": "api_key",
    "debrid:realdebrid": "api_key",
    "tmdb": "api_key",
    "mdblist": "api_key",
    "introdb": "api_key",
    "animeskip": "client_id",
}
STREMIO_PROTECTED = {"com.linvo.cinemeta", "org.stremio.local"}


class RemoteError(UserError):
    def __init__(self, label: str, status: int | None = None):
        self.status = status
        detail = f"HTTP {status}" if status is not None else "communication failure"
        super().__init__(f"{label}: {detail}.")


@dataclass(frozen=True)
class Target:
    ref: str
    account: str
    provider: str
    identity: str
    profile: str | None = None
    index: int | None = None
    name: str | None = None
    inherits_addons: bool = False
    inherits_plugins: bool = False
    locked: bool = False

    @property
    def signature(self) -> list:
        return [
            self.provider,
            self.identity,
            self.profile,
            self.index,
            self.inherits_addons,
            self.inherits_plugins,
            self.locked,
        ]


def as_object(value: Any, label: str) -> dict:
    if not isinstance(value, dict):
        raise UserError(f"{label} returned an unexpected object.")
    return value


def as_rows(value: Any, label: str) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise UserError(f"{label} returned an unexpected list.")
    return value


def identity(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or "/" in value:
        raise UserError(f"{label} did not return a valid identifier.")
    return value


def addon_url(url: str) -> str:
    url = url.strip()
    if url.lower().startswith("stremio://"):
        url = "https://" + url[len("stremio://") :]
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.username is not None
            or any(ch.isspace() for ch in url)
            or "\\" in url
            or parts.fragment
        ):
            raise ValueError
        _ = parts.port
    except ValueError:
        raise UserError("Use a full HTTP(S) manifest URL without a fragment or username.") from None
    return url


def manifest_url(url: str) -> str:
    url = addon_url(url)
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if not path.endswith(("/manifest.json", "/stremio/v1")):
        path = path.removesuffix("/configure") + "/manifest.json"
    return parts._replace(path=path).geturl()


def token_set(payload: Any) -> dict:
    token = as_object(payload, "Authorization")
    access = token.get("access_token")
    refresh = token.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise UserError("The provider did not return a renewable session.")
    try:
        expires = token.get("expires_at") or (
            (token.get("created_at") or time.time()) + token.get("expires_in", 3600)
        )
        return {"access": access, "refresh": refresh, "expires": float(expires)}
    except (TypeError, ValueError):
        raise UserError("Session expiration is invalid.") from None


class Providers:
    def __init__(self, client: httpx.Client | None = None):
        # Addon URLs can contain credentials. HTTPX's INFO logs print the full URL.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        self.http = client or httpx.Client(
            headers={"User-Agent": "Google"}, timeout=httpx.Timeout(20.0), follow_redirects=False
        )

    def request(self, label: str, method: str, url: str, **kwargs: Any) -> Any:
        try:
            with self.http.stream(method, url, **kwargs) as result:
                if not 200 <= result.status_code < 300:
                    raise RemoteError(label, result.status_code)
                raw = bytearray()
                for chunk in result.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 16 * 1024 * 1024:
                        raise UserError(f"{label} returned a response that is too large.")
        except (httpx.HTTPError, httpx.InvalidURL):
            raise RemoteError(label) from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise UserError(f"{label} returned a non-JSON response.") from None

    def stremio(self, operation: str, key: str | None = None, **body: Any) -> Any:
        leaf = operation.rsplit("/", 1)[-1]
        args = {"type": leaf[0].upper() + leaf[1:], **body}
        if key is not None:
            args["authKey"] = key
        data = as_object(
            self.request("Stremio", "POST", f"{STREMIO}/{operation}", json=args), "Stremio"
        )
        if data.get("error"):
            raise UserError(f"Stremio rejected {leaf}. Check the session and profile permissions.")
        if "result" not in data:
            raise UserError(f"Stremio did not return a result for {leaf}.")
        return data["result"]

    def stremio_login(self, email: str | None, credential: str) -> tuple[str, str]:
        key = credential
        if email is not None:
            response = as_object(self.stremio("login", email=email, password=credential), "Stremio")
            key = response.get("authKey")
        if not isinstance(key, str) or not key:
            raise UserError("Stremio requires a valid authKey.")
        user = as_object(self.stremio("getUser", key), "Stremio")
        return identity(user.get("_id") or user.get("id"), "Stremio"), key

    def nuvio_grant(
        self, base: str, key: str, grant: str, *, require_user: bool = False, **body: str
    ) -> tuple[dict, dict]:
        body_response = as_object(
            self.request(
                "Nuvio authorization",
                "POST",
                f"{base}/auth/v1/token",
                headers={"apikey": key},
                params={"grant_type": grant},
                json=body,
            ),
            "Nuvio",
        )
        session = token_set(body_response)
        user = body_response.get("user")
        if require_user and not isinstance(user, dict):
            user = self.nuvio_identity(base, key, session)
        return session, user if isinstance(user, dict) else {}

    def nuvio_identity(self, base: str, key: str, session: dict) -> dict:
        return as_object(
            self.request(
                "Nuvio identity",
                "GET",
                f"{base}/auth/v1/user",
                headers={"apikey": key, "Authorization": f"Bearer {session['access']}"},
            ),
            "Nuvio",
        )

    def nuvio(self, state: State, account: dict, method: str, path: str, **kwargs: Any) -> Any:
        def refresh() -> None:
            old_session = account["session"]
            session, user = self.nuvio_grant(
                account["base"],
                account["publishable_key"],
                "refresh_token",
                refresh_token=old_session["refresh"],
            )
            if user.get("id") and user["id"] != account["uid"]:
                raise UserError("The Nuvio session belongs to another account.")
            account["session"] = session
            state.save()

        def request() -> Any:
            return self.request(
                "Nuvio",
                method,
                f"{account['base']}/rest/v1/{path}",
                headers={
                    "apikey": account["publishable_key"],
                    "Authorization": f"Bearer {account['session']['access']}",
                },
                **kwargs,
            )

        if account["session"]["expires"] <= time.time() + 60:
            refresh()
            return request()
        try:
            return request()
        except RemoteError as error:
            if error.status != 401:
                raise
            refresh()
            return request()

    def profiles(self, state: State, account_ref: str) -> list[Target]:
        account = state.data["accounts"][account_ref]
        uid = account["uid"]
        if account["provider"] == "stremio":
            user = as_object(self.stremio("getUser", account["session"]), "Stremio")
            if (user.get("_id") or user.get("id")) != uid:
                raise UserError("The Stremio session belongs to another account.")
            prefs = user.get("premiumPrefs") or {}
            profiles = prefs.get("userProfiles") or {}
            root = Target(account_ref, account_ref, "stremio", uid, name="Primary")
            targets = [root]
            for key, profile in profiles.items():
                profile = as_object(profile, "Stremio profile")
                if key != uid:
                    profile_id = identity(key, "Stremio profile")
                    targets.append(
                        Target(
                            f"{account_ref}/{profile_id}",
                            account_ref,
                            "stremio",
                            uid,
                            profile=profile_id,
                            name=profile.get("name"),
                            locked=bool(profile.get("locked"))
                            or profile.get("canManageAddons") is False,
                        )
                    )
            return targets

        rows = as_rows(
            self.nuvio(state, account, "POST", "rpc/sync_pull_profiles", json={}), "Nuvio"
        )
        targets = []
        for row in rows:
            index = row.get("profile_index", row.get("profileIndex"))
            if type(index) is not int or index < 1:
                raise UserError("Nuvio returned an invalid profile index.")
            profile = identity(str(row.get("id") or index), "Nuvio profile")
            targets.append(
                Target(
                    f"{account_ref}/{profile}",
                    account_ref,
                    "nuvio",
                    f"{account['base']}|{uid}",
                    profile=profile,
                    index=index,
                    name=row.get("name"),
                    inherits_addons=index != 1
                    and row.get("uses_primary_addons", row.get("usesPrimaryAddons")) is True,
                    inherits_plugins=index != 1
                    and row.get("uses_primary_plugins", row.get("usesPrimaryPlugins")) is True,
                )
            )
        return sorted(targets, key=lambda target: target.index or 0)

    def addons(self, state: State, target: Target) -> list[dict]:
        account = state.data["accounts"][target.account]
        if target.provider == "stremio":
            key = account["session"]
            if target.profile is None:
                result = self.stremio("addonCollectionGet", key, update=False)
            else:
                result = self.stremio("premiumPrefs/getProfilesAddons", key)
                profiles = as_object(result, "Stremio").get("profiles")
                result = as_object(profiles, "Stremio profiles").get(target.profile)
            rows = as_rows(as_object(result, "Stremio collection").get("addons"), "Stremio addons")
            for row in rows:
                if not isinstance(row.get("transportUrl"), str) or not isinstance(
                    row.get("manifest"), dict
                ):
                    raise UserError("Stremio returned an incomplete addon descriptor.")
            return rows

        selected = 1 if target.inherits_addons else target.index
        rows = self.nuvio_rows(state, account, "addons", selected)
        return [
            {"url": row["url"], "name": row.get("name"), "enabled": row.get("enabled") is not False}
            for row in rows
        ]

    def nuvio_rows(self, state: State, account: dict, table: str, index: int | None) -> list[dict]:
        rows = []
        while True:
            page = as_rows(
                self.nuvio(
                    state,
                    account,
                    "GET",
                    table,
                    params={
                        "select": "*",
                        "profile_id": f"eq.{index}",
                        "order": "sort_order.asc,id.asc",
                        "limit": 100,
                        "offset": len(rows),
                    },
                ),
                "Nuvio",
            )
            if any(not isinstance(row.get("url"), str) for row in page):
                raise UserError("Nuvio returned an entry without a URL.")
            rows.extend(page)
            if len(page) < 100:
                return rows
            if len(rows) >= 5000:
                raise UserError("The collection exceeds the maximum size this server can handle.")

    def write_addons(self, state: State, target: Target, rows: list[dict]) -> None:
        account = state.data["accounts"][target.account]
        if target.provider == "stremio":
            if target.profile is None:
                self.stremio("addonCollectionSet", account["session"], addons=rows)
            else:
                self.stremio(
                    "premiumPrefs/setProfileAddons",
                    account["session"],
                    addons=rows,
                    profileId=target.profile,
                )
        else:
            self.nuvio(
                state,
                account,
                "POST",
                "rpc/sync_push_addons",
                json={
                    "p_profile_id": target.index,
                    "p_addons": [
                        row | {"sort_order": position} for position, row in enumerate(rows)
                    ],
                },
            )

    def plugins(self, state: State, target: Target) -> list[dict]:
        if target.provider != "nuvio":
            raise UserError("Plugin management is only available for Nuvio.")
        account = state.data["accounts"][target.account]
        rows = self.nuvio_rows(
            state, account, "plugins", 1 if target.inherits_plugins else target.index
        )
        return [
            {field: row.get(field) for field in ("url", "name", "repo_type")}
            | {"enabled": row.get("enabled") is not False}
            for row in rows
        ]

    def write_plugins(self, state: State, target: Target, rows: list[dict]) -> None:
        self.nuvio(
            state,
            state.data["accounts"][target.account],
            "POST",
            "rpc/sync_push_plugins",
            json={
                "p_profile_id": target.index,
                "p_plugins": [row | {"sort_order": position} for position, row in enumerate(rows)],
            },
        )

    def check_nntp(self, host: str, port: int, secure: bool, username: str, password: str) -> bool:
        """True when the server accepts the login. Network failures raise RemoteError."""
        if any(ch in value for value in (username, password) for ch in "\r\n"):
            raise UserError("Username or password contains line breaks.")
        try:
            raw = socket.create_connection((host, port), timeout=15)
            stream = (
                tls.create_default_context().wrap_socket(raw, server_hostname=host)
                if secure
                else raw
            )
            with stream, stream.makefile("rwb") as channel:
                if not channel.readline().startswith((b"200", b"201")):
                    raise RemoteError("NNTP server")
                channel.write(f"AUTHINFO USER {username}\r\n".encode())
                channel.flush()
                reply = channel.readline()
                if reply.startswith(b"281"):
                    return True
                if not reply.startswith(b"381"):
                    return False
                channel.write(f"AUTHINFO PASS {password}\r\n".encode())
                channel.flush()
                accepted = channel.readline().startswith(b"281")
                channel.write(b"QUIT\r\n")
                channel.flush()
                return accepted
        except (OSError, tls.SSLError):
            raise RemoteError("NNTP server") from None

    def check_easynews(self, username: str, password: str) -> bool:
        try:
            response = self.http.get(EASYNEWS_CHECK, auth=(username, password))
        except httpx.HTTPError:
            raise RemoteError("Easynews") from None
        if response.status_code in {401, 403}:
            return False
        if not 200 <= response.status_code < 300:
            raise RemoteError("Easynews", response.status_code)
        return True

    def load_manifest(self, url: str) -> dict:
        data = as_object(
            self.request("Addon server", "GET", url, follow_redirects=False), "Manifest"
        )
        if any(
            not isinstance(data.get(field), str) or not data[field]
            for field in ("id", "name", "version")
        ):
            raise UserError("The manifest requires id, name, and version.")
        return data

    def native_credential(self, state: State, target: Target, provider: str) -> dict | None:
        if target.provider != "nuvio":
            raise UserError("Native provider credentials are only available for Nuvio.")
        rows = as_rows(
            self.nuvio(
                state,
                state.data["accounts"][target.account],
                "POST",
                "rpc/sync_pull_provider_credentials",
                json={"p_profile_id": target.index},
            ),
            "Nuvio",
        )
        return next(
            (
                as_object(row.get("credential_json"), "Nuvio credential")
                for row in rows
                if row.get("provider") == provider
            ),
            None,
        )

    def write_credential(
        self, state: State, target: Target, provider: str, value: dict | None
    ) -> None:
        payload = {"p_profile_id": target.index, "p_origin_client_id": ORIGIN_CLIENT}
        operation = "sync_delete_provider_credentials"
        if value is None:
            payload["p_provider"] = provider
        else:
            operation = "sync_push_provider_credentials"
            payload["p_credentials"] = [{"provider": provider, "credential_json": value}]
        self.nuvio(
            state, state.data["accounts"][target.account], "POST", f"rpc/{operation}", json=payload
        )

    def trakt_device(self, client_id: str) -> dict:
        return as_object(
            self.request(
                "Trakt",
                "POST",
                f"{TRAKT_AUTH}/device/code",
                json={"client_id": client_id},
            ),
            "Trakt",
        )

    def trakt_token(self, operation: str, **payload: str) -> dict:
        return token_set(self.request("Trakt", "POST", f"{TRAKT_AUTH}/{operation}", json=payload))

    def trakt_request(self, entry: dict, path: str, **params: Any) -> Any:
        return self.trakt_call(entry, "GET", path, params=params)

    def trakt_call(
        self,
        entry: dict,
        method: str,
        path: str,
        params: dict | None = None,
        body: Any = None,
    ) -> Any:
        return self.request(
            "Trakt",
            method,
            f"{TRAKT}/{path}",
            params=params or {},
            headers={
                "trakt-api-key": entry["client_id"],
                "trakt-api-version": "2",
                "Authorization": f"Bearer {entry['session']['access']}",
            },
            **({"json": body} if body is not None else {}),
        )

    def trakt_refresh(self, entry: dict) -> None:
        entry["session"] = self.trakt_token(
            "token",
            client_id=entry["client_id"],
            client_secret=entry["client_secret"],
            refresh_token=entry["session"]["refresh"],
            grant_type="refresh_token",
        )

    def trakt_native_status(self, state: State, target: Target) -> dict:
        if target.provider != "stremio" or target.profile is not None:
            return {
                "status": "in_app",
                "detail": "Check the native connection in that profile within the app.",
            }
        user = as_object(
            self.stremio("getUser", state.data["accounts"][target.account]["session"]), "Stremio"
        )
        if isinstance(user.get("trakt"), dict) and user["trakt"].get("access_token"):
            return {
                "status": "connected",
                "detail": "Stremio reports a native Trakt connection.",
            }
        return {
            "status": "authorization_required",
            "authorization_url": f"https://www.strem.io/trakt/auth/{quote(target.identity, safe='')}",
        }

    # Watch activity -----------------------------------------------------------

    def stremio_library(self, state: State, target: Target, ids: list[str] | None = None) -> list:
        key = state.data["accounts"][target.account]["session"]
        body: dict[str, Any] = {"collection": "libraryItem"}
        body |= {"ids": ids, "all": False} if ids is not None else {"all": True}
        result = self.stremio("datastoreGet", key, **body)
        if isinstance(result, dict):
            result = result.get("library", result.get("items"))
        return [row for row in as_rows(result, "Stremio Library") if row.get("_id")]

    def stremio_put(self, state: State, target: Target, rows: list[dict]) -> None:
        self.stremio(
            "datastorePut",
            state.data["accounts"][target.account]["session"],
            collection="libraryItem",
            changes=rows,
        )

    def nuvio_rpc(self, state: State, target: Target, name: str, **body: Any) -> Any:
        payload = {"p_profile_id": target.index, **body}
        if name.startswith(("sync_push_", "sync_delete_")):
            payload["p_origin_client_id"] = ORIGIN_CLIENT
        return self.nuvio(
            state, state.data["accounts"][target.account], "POST", f"rpc/{name}", json=payload
        )

    def nuvio_watched(self, state: State, target: Target) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            chunk = as_rows(
                self.nuvio_rpc(
                    state, target, "sync_pull_watched_items", p_page=page, p_page_size=1000
                ),
                "Nuvio watched items",
            )
            rows.extend(chunk)
            if len(chunk) < 1000 or page >= 100:
                return rows
            page += 1

    def nuvio_progress(self, state: State, target: Target) -> list[dict]:
        return as_rows(
            self.nuvio_rpc(
                state, target, "sync_pull_watch_progress", p_since_last_watched=0, p_limit=100000
            ),
            "Nuvio watch progress",
        )

    def public_json(self, label: str, url: str, **kwargs: Any) -> Any:
        """Public metadata. Missing items return None instead of failing."""
        try:
            return self.request(label, "GET", url, **kwargs)
        except RemoteError as error:
            if error.status in {400, 404}:
                return None
            raise

    def _cinemeta_get(self, path: str) -> Any:
        try:
            return self.public_json("Cinemeta", f"{CINEMETA_HOST}/{path}")
        except RemoteError as error:
            # Newer titles are redirected to the live instance.
            if error.status not in {301, 302, 307, 308}:
                raise
            return self.public_json("Cinemeta", f"{CINEMETA_LIVE_HOST}/{path}")

    def cinemeta(self, kind: str, content: str) -> dict | None:
        data = self._cinemeta_get(f"meta/{kind}/{quote(content, safe=':')}.json")
        meta = data.get("meta") if isinstance(data, dict) else None
        return meta if isinstance(meta, dict) and meta else None

    def cinemeta_search(self, kind: str, query: str) -> list[dict]:
        data = self._cinemeta_get(f"catalog/{kind}/top/search={quote(query, safe='')}.json")
        metas = data.get("metas") if isinstance(data, dict) else None
        return [row for row in metas or [] if isinstance(row, dict) and row.get("id")]

    def kitsu_search(self, query: str, limit: int = 8) -> list[dict]:
        data = self.public_json(
            "Kitsu",
            f"{KITSU}/anime",
            params={"filter[text]": query, "page[limit]": limit},
            headers={"Accept": "application/vnd.api+json"},
        )
        rows = data.get("data") if isinstance(data, dict) else None
        return [row for row in rows or [] if isinstance(row, dict) and row.get("id")]

    def addon_search(self, base: str, kind: str, catalog: str, query: str) -> list[dict]:
        data = self.public_json(
            "Catalog addon",
            f"{base}/catalog/{kind}/{quote(catalog, safe='')}/search={quote(query, safe='')}.json",
        )
        metas = data.get("metas") if isinstance(data, dict) else None
        return [row for row in metas or [] if isinstance(row, dict) and row.get("id")]

    def nuvio_library(self, state: State, target: Target) -> list[dict]:
        rows: list[dict] = []
        while True:
            chunk = as_rows(
                self.nuvio_rpc(state, target, "sync_pull_library", p_limit=500, p_offset=len(rows)),
                "Nuvio Library",
            )
            rows.extend(chunk)
            if len(chunk) < 500 or len(rows) >= 20000:
                return rows

    def nuvio_raw_profiles(self, state: State, account_ref: str) -> list[dict]:
        return as_rows(
            self.nuvio(
                state,
                state.data["accounts"][account_ref],
                "POST",
                "rpc/sync_pull_profiles",
                json={},
            ),
            "Nuvio profiles",
        )

    def nuvio_push_profiles(
        self, state: State, account_ref: str, rows: list[dict], max_profiles: int = 6
    ) -> None:
        self.nuvio(
            state,
            state.data["accounts"][account_ref],
            "POST",
            "rpc/sync_push_profiles",
            json={
                "p_profiles": rows,
                "p_client_max_profiles": max_profiles,
                "p_origin_client_id": ORIGIN_CLIENT,
            },
        )

    def nuvio_home_catalog_settings(
        self, state: State, target: Target, platform: str = "tv"
    ) -> dict:
        rows = as_rows(
            self.nuvio_rpc(state, target, "sync_pull_home_catalog_settings", p_platform=platform),
            "Nuvio home catalog settings",
        )
        if not rows:
            return {}
        data = rows[0].get("settings_json")
        return data if isinstance(data, dict) else {}

    def nuvio_push_home_catalog_settings(
        self, state: State, target: Target, settings: dict, platform: str = "tv"
    ) -> None:
        self.nuvio_rpc(
            state,
            target,
            "sync_push_home_catalog_settings",
            p_settings_json=settings,
            p_platform=platform,
        )

    def nuvio_profile_settings(self, state: State, target: Target, platform: str = "tv") -> dict:
        rows = as_rows(
            self.nuvio_rpc(state, target, "sync_pull_profile_settings_blob", p_platform=platform),
            "Nuvio settings",
        )
        if not rows:
            return {"version": 1, "features": {}}
        data = rows[0].get("settings_json")
        return data if isinstance(data, dict) else {"version": 1, "features": {}}

    def nuvio_push_profile_settings(
        self, state: State, target: Target, settings: dict, platform: str = "tv"
    ) -> None:
        self.nuvio_rpc(
            state,
            target,
            "sync_push_profile_settings_blob",
            p_settings_json=settings,
            p_platform=platform,
        )

    def nuvio_collections(self, state: State, target: Target) -> list[dict]:
        rows = as_rows(
            self.nuvio_rpc(state, target, "sync_pull_collections"),
            "Nuvio collections",
        )
        if not rows:
            return []
        data = rows[0].get("collections_json")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def nuvio_push_collections(self, state: State, target: Target, collections: list[dict]) -> None:
        self.nuvio_rpc(
            state,
            target,
            "sync_push_collections",
            p_collections_json=collections,
        )

    def nuvio_export_backup(self, state: State, account_ref: str) -> dict:
        return as_object(
            self.nuvio(
                state,
                state.data["accounts"][account_ref],
                "POST",
                "rpc/sync_export_account_backup",
                json={},
            ),
            "Nuvio backup",
        )

    def nuvio_restore_backup(self, state: State, account_ref: str, backup: dict) -> dict:
        result = self.nuvio(
            state,
            state.data["accounts"][account_ref],
            "POST",
            "rpc/sync_restore_account_backup",
            json={"p_backup": backup, "p_mode": "replace"},
        )
        return result if isinstance(result, dict) else {}

    def tmdb(self, key: str, path: str, **params: Any) -> dict | None:
        # v4 read tokens are JWTs; v3 keys go in the query string.
        headers = {}
        if key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {key}"
        else:
            params["api_key"] = key
        data = self.public_json("TMDB", f"{TMDB}/{path}", params=params, headers=headers)
        return data if isinstance(data, dict) else None
