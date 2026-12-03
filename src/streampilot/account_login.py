"""Private login inputs and first-party device authorization for the local MCP."""

import os
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from .manager import Manager, checked_alias
from .providers import NUVIO, NUVIO_PUBLIC_KEY, STREMIO, RemoteError, as_object, as_rows, token_set
from .state import UserError

AccountProvider = Literal["stremio", "nuvio"]
AuthorizationMethod = Literal["device", "facebook", "apple"]
STREMIO_LINK = "https://link.stremio.com/api/v2"
STREMIO_WEB = "https://www.strem.io"
STREMIO_SOCIAL = {"facebook": ("fb", "authWithFacebook"), "apple": ("apple", "authWithApple")}
DEVICE_TTL = 300


def read_credential(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise UserError("The login file must be private and owned by your user.")
            raw = stream.read(8193)
            if len(raw) > 8192:
                raise UserError("Private input exceeds the maximum allowed size.")
            secret = raw.decode("utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise UserError("Could not read the private login input.") from None
    if not secret.strip() or any(c in secret for c in "\r\n\0"):
        raise UserError("Private input must contain a single non-empty credential.")
    return secret


@dataclass
class PendingAuthorization:
    provider: AccountProvider
    alias: str
    code: str = field(repr=False)
    expires: float
    interval: int
    nonce: str = field(default="", repr=False)
    anonymous: str = field(default="", repr=False)
    poll_after: float = 0
    method: AuthorizationMethod = "device"


class AccountLogin:
    def __init__(self, core: Manager) -> None:
        self.core = core
        self.lock = Lock()
        self.pending: dict[str, PendingAuthorization] = {}
        self.private_input = os.environ.get("STREAMPILOT_LOGIN_FILE")

    def direct(self, provider: AccountProvider, alias: str, email: str | None) -> dict:
        checked_alias(alias)
        if email is not None and not email.strip():
            raise UserError("Provide an email address to sign in with a password.")
        credential = self._private()
        if provider == "stremio":
            return self.core.link_stremio(alias, credential, email)
        return self.core.link_nuvio(alias, email, credential, NUVIO, None)

    def _private(self) -> str:
        with self.lock:
            if not self.private_input:
                raise UserError(
                    "Start the server with STREAMPILOT_LOGIN_FILE or use authorize_account."
                )
            credential = read_credential(Path(self.private_input))
            self.private_input = None
            return credential

    def save_login(
        self,
        alias: str,
        service: str,
        username: str,
        host: str | None,
        port: int | None,
        ssl: bool | None,
        protocol: str | None = None,
        verify: bool = True,
    ) -> dict:
        checked_alias(alias)
        return self.core.save_login(
            alias, service, username, self._private(), host, port, ssl, protocol, verify
        )

    def start(
        self, provider: AccountProvider, alias: str, method: AuthorizationMethod = "device"
    ) -> dict:
        checked_alias(alias)
        if provider == "nuvio" and method != "device":
            raise UserError("Use the official device authorization flow for Nuvio.")
        with self.lock:
            now = time.time()
            self.pending = {
                key: value for key, value in self.pending.items() if value.expires > now
            }
            if len(self.pending) >= 16:
                raise UserError("Too many pending authorizations.")
            if method != "device":
                relay, _ = STREMIO_SOCIAL[method]
                code = token_hex(16)
                url = f"{STREMIO_WEB}/login-{relay}/{code}"
                login = PendingAuthorization(
                    provider, alias, code, now + DEVICE_TTL, 3, method=method
                )
                host = "www.strem.io"
            elif provider == "stremio":
                row = self._stremio_link("create")
                url, code = row.get("link"), row.get("code")
                login = PendingAuthorization(provider, alias, code, now + DEVICE_TTL, 3)
                host = "link.stremio.com"
            else:
                nonce = str(uuid4())
                anonymous = self._nuvio("auth/v1/signup", {"data": {"tv_client": "streampilot"}})
                token = as_object(anonymous, "Nuvio").get("access_token")
                if not isinstance(token, str) or not token:
                    raise UserError("Nuvio did not return a temporary authorization.")
                rows = self._nuvio(
                    "rest/v1/rpc/start_tv_login_session",
                    {
                        "p_device_nonce": nonce,
                        "p_device_name": "StreamPilot",
                        "p_redirect_base_url": "https://nuvio.tv/tv-login",
                    },
                    token,
                )
                row = self._nuvio_row(rows)
                url, code = row.get("web_url"), row.get("code")
                try:
                    expires = datetime.fromisoformat(row["expires_at"]).timestamp()
                    interval = max(3, int(row.get("poll_interval_seconds") or 5))
                except (KeyError, ValueError, TypeError, OverflowError):
                    raise UserError("Nuvio returned an invalid authorization expiration.") from None
                login = PendingAuthorization(
                    provider, alias, code, min(now + DEVICE_TTL, expires), interval, nonce, token
                )
                host = "nuvio.tv"
            if (
                not isinstance(code, str)
                or not code.isascii()
                or not code.replace("-", "").isalnum()
            ):
                raise UserError("The provider did not return a valid device code.")
            parts = urlsplit(url) if isinstance(url, str) else None
            if parts is None or parts.scheme != "https" or parts.netloc != host:
                raise UserError("The provider did not return an official authorization URL.")
            if login.expires <= time.time():
                raise UserError("The provider authorization has already expired.")
            uid = uuid4().hex
            self.pending[uid] = login
            return {
                "authorization_id": uid,
                "account": f"{provider}/{alias}",
                "verification_url": url,
                **({"device_code": code} if method == "device" else {}),
                "expires_at": login.expires,
                "poll_interval_seconds": login.interval,
            }

    def finish(self, authorization_id: str) -> dict:
        with self.lock:
            login = self.pending.get(authorization_id)
            if login is None or time.time() >= login.expires:
                self.pending.pop(authorization_id, None)
                return {"status": "expired"}
            now = time.monotonic()
            if now < login.poll_after:
                return {"status": "pending", "retry_after": login.interval}
            login.poll_after = now + login.interval
            try:
                result = self._complete(login)
            except RemoteError as error:
                if error.status not in ({404, 410} if login.provider == "stremio" else {400, 410}):
                    raise
                result = {"status": "expired"}
            if result["status"] != "pending":
                self.pending.pop(authorization_id)
            return result

    def _complete(self, login: PendingAuthorization) -> dict:
        if login.method != "device":
            if key := self._stremio_social(login):
                return self.core.link_stremio(login.alias, key) | {"status": "linked"}
        elif login.provider == "stremio":
            row = self._stremio_link("read", code=login.code)
            if row.get("expired"):
                return {"status": "expired"}
            if key := row.get("authKey"):
                return self.core.link_stremio(login.alias, key) | {"status": "linked"}
        else:
            row = self._nuvio_row(
                self._nuvio(
                    "rest/v1/rpc/poll_tv_login_session",
                    {"p_code": login.code, "p_device_nonce": login.nonce},
                    login.anonymous,
                )
            )
            status = row.get("status")
            if status in {"expired", "used", "cancelled"}:
                return {"status": "expired"}
            if status == "approved":
                payload = as_object(
                    self._nuvio(
                        "functions/v1/tv-logins-exchange",
                        {"code": login.code, "device_nonce": login.nonce},
                    ),
                    "Nuvio",
                )
                session = token_set(payload)
                user = payload.get("user")
                if not isinstance(user, dict):
                    user = self.core.api.nuvio_identity(NUVIO, NUVIO_PUBLIC_KEY, session)
                saved = self.core.save_nuvio_session(
                    login.alias, NUVIO, NUVIO_PUBLIC_KEY, session, user
                )
                return saved | {"status": "linked"}
        return {"status": "pending", "retry_after": login.interval}

    def _stremio_social(self, login: PendingAuthorization) -> str | None:
        relay, operation = STREMIO_SOCIAL[login.method]
        try:
            data = as_object(
                self.core.api.request(
                    "Stremio social authorization",
                    "GET",
                    f"{STREMIO_WEB}/login-{relay}-get-acc/{login.code}",
                ),
                "Stremio",
            )
        except RemoteError as error:
            if error.status == 404:
                return None
            raise
        user = data.get("user")
        if not isinstance(user, dict):
            return None
        if login.method == "facebook":
            credentials = {"token": user.get("fbLoginToken")}
        else:
            credentials = {field: user.get(field) for field in ("token", "sub", "email")}
        if any(not isinstance(value, str) or not value for value in credentials.values()):
            return None
        if login.method == "apple":
            credentials["name"] = user["name"] if isinstance(user.get("name"), str) else ""
        response = as_object(
            self.core.api.request(
                "Stremio social authorization", "POST", f"{STREMIO}/{operation}", json=credentials
            ),
            "Stremio",
        )
        result = as_object(response.get("result") or {}, "Stremio")
        key = result.get("authKey")
        if response.get("error") or not isinstance(key, str) or not key:
            raise UserError("Stremio rejected the social authorization.")
        return key

    def _stremio_link(self, operation: str, **params: str) -> dict:
        data = as_object(
            self.core.api.request(
                "Stremio authorization",
                "GET",
                f"{STREMIO_LINK}/{operation}",
                params={"type": operation.capitalize(), **params},
            ),
            "Stremio",
        )
        if error := data.get("error"):
            error = as_object(error, "Stremio")
            if operation == "read":
                if error.get("code") == 101:
                    return {}
                if error.get("code") in {404, 410}:
                    return {"expired": True}
            raise UserError("Stremio rejected the device authorization.")
        return as_object(data.get("result") or {}, "Stremio")

    def _nuvio(self, path: str, body: dict, token: str | None = None):
        headers = {"apikey": NUVIO_PUBLIC_KEY}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.core.api.request(
            "Nuvio authorization", "POST", f"{NUVIO}/{path}", headers=headers, json=body
        )

    @staticmethod
    def _nuvio_row(data) -> dict:
        if isinstance(data, dict):
            return data
        rows = as_rows(data, "Nuvio")
        return rows[0] if rows else {}
