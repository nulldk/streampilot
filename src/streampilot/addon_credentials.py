"""Recognize explicit credential fields in addon URLs without contacting addons."""

import base64
import binascii
import json
import re
import zlib
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

MAX_CONFIG = 256 * 1024
DEBRID_PROVIDERS = {
    "alldebrid": "debrid:alldebrid",
    "realdebrid": "debrid:realdebrid",
    "premiumize": "debrid:premiumize",
    "torbox": "debrid:torbox",
    "debridlink": "debrid:debridlink",
    "easydebrid": "debrid:easydebrid",
    "offcloud": "debrid:offcloud",
}
OTHER_PROVIDERS = {
    "tmdb": "tmdb",
    "rpdb": "rpdb",
    "mdblist": "mdblist",
    "tvdb": "tvdb",
    "fanart": "fanart",
    "opensubtitles": "opensubtitles",
    "introdb": "introdb",
}
PROVIDERS = DEBRID_PROVIDERS | OTHER_PROVIDERS
LABELS = {
    "debrid:alldebrid": "all-debrid",
    "debrid:realdebrid": "real-debrid",
    "debrid:debridlink": "debrid-link",
}
CREDENTIAL_SUFFIXES = ("apikey", "api", "key", "accesstoken", "token")
KEY_FIELDS = {
    f"{key}{suffix}": provider
    for key, provider in PROVIDERS.items()
    for suffix in CREDENTIAL_SUFFIXES
}
NESTED_FIELDS = {"apikey", "key", "token", "accesstoken", "debridkey", "debridapikey"}
CONTEXT_FIELDS = {"provider", "service", "debridprovider", "debridservice", "debrid"}

SEGMENT = re.compile(r"[A-Za-z0-9_+/=-]{12,}")
INLINE = re.compile(r"(?:^|[|;,?&])([A-Za-z][A-Za-z0-9_-]{0,40})=([^|;,?&]+)")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def normalize_field(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def credential_alias_base(provider: str) -> str:
    return f"aio-{LABELS.get(provider, provider.removeprefix('debrid:'))}"


def plausible(provider: str, candidate: Any) -> str | None:
    if not isinstance(candidate, str):
        return None
    token = candidate.strip()
    if provider == "tmdb" and token.casefold().startswith("bearer "):
        token = token[7:].strip()
    if normalize_field(token) in {"null", "none", "undefined", "false", "true", "default"}:
        return None
    if not 12 <= len(token) <= 4096:
        return None
    if provider == "tmdb":
        return token if re.fullmatch(r"[a-fA-F0-9]{32}", token) or JWT.fullmatch(token) else None
    if provider == "rpdb":
        return token if re.fullmatch(r"t[0-9]+-[A-Za-z0-9_-]+", token) else None
    return token if re.fullmatch(r"[A-Za-z0-9._~+=/-]+", token) else None


def decoded_payload(chunk: str) -> Any:
    if len(chunk) > MAX_CONFIG:
        return None
    decoded = unquote(unquote(chunk))
    options: list[str | bytes] = [chunk, decoded]
    if SEGMENT.fullmatch(decoded):
        try:
            raw = base64.urlsafe_b64decode(decoded + "=" * (-len(decoded) % 4))
        except (binascii.Error, ValueError):
            raw = b""
        if raw:
            options.append(raw)
            for mode in (zlib.MAX_WBITS, -zlib.MAX_WBITS, 16 + zlib.MAX_WBITS):
                try:
                    options.append(zlib.decompressobj(mode).decompress(raw, MAX_CONFIG))
                except zlib.error:
                    continue
    for option in options:
        try:
            data = json.loads(option)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, (dict, list)):
            return data
    return None


def in_field(provider: str | None, value: Any) -> Iterator[tuple[str, str]]:
    if provider and (token := plausible(provider, value)):
        yield provider, token


def in_object(
    value: Any,
    context: str | None = None,
    typed_keys: bool = False,
    depth: int = 0,
) -> Iterator[tuple[str, str]]:
    if depth > 16:
        return
    if isinstance(value, list):
        for item in value:
            yield from in_object(item, context, typed_keys, depth + 1)
    if not isinstance(value, dict):
        return

    fields = {normalize_field(key): item for key, item in value.items()}
    explicit_providers = {
        PROVIDERS[normalize_field(item)]
        for field, item in fields.items()
        if field in CONTEXT_FIELDS and isinstance(item, str) and normalize_field(item) in PROVIDERS
    }
    selected = (
        next(iter(explicit_providers))
        if len(explicit_providers) == 1
        else None
        if explicit_providers
        else context
    )
    for field, item in fields.items():
        provider = PROVIDERS.get(field)
        yield from in_field(KEY_FIELDS.get(field), item)
        if provider and (typed_keys or provider.startswith("debrid:")):
            yield from in_field(provider, item)
        if field in NESTED_FIELDS:
            yield from in_field(selected, item)
        child_context = provider or (selected if field in {"credentials", "auth"} else None)
        yield from in_object(
            item,
            child_context,
            field in {"apikeys", "credentials", "keys"},
            depth + 1,
        )


def from_addon_url(url: str) -> set[tuple[str, str]]:
    """Return provider/value pairs with a recognized field and format."""
    parts = urlsplit(url)
    found: set[tuple[str, str]] = set()
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    found.update(in_object(dict(pairs)))
    for chunk in parts.path.strip("/").split("/") + [value for _, value in pairs]:
        if len(chunk) > MAX_CONFIG:
            continue
        decoded = unquote(unquote(chunk))
        fields = {match[1]: match[2] for match in INLINE.finditer(decoded)}
        found.update(in_object(fields))
        payload = decoded_payload(chunk)
        if payload is not None:
            found.update(in_object(payload))
    return found
