"""Readable, redacted view of the configuration embedded in addon URLs."""

import base64
import json
import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

HIDDEN = "<redacted>"
SECRET_KEY = re.compile(
    r"(api_?key|apikey|token|passw|password|secret|auth|session|cookie|credential|"
    r"^(realdebrid|alldebrid|premiumize|torbox|offcloud|putio|easydebrid|debridlink|"
    r"debridkey|rpdbkey|tmdbapi|pass|pw|pwd)$)",
    re.IGNORECASE,
)
TOKEN = re.compile(r"[A-Za-z0-9_\-.~+/=]{20,}")
CREDENTIAL_URL = re.compile(r"^([a-z][a-z0-9+.-]*://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
PATH_WORDS = {"manifest.json", "configure", "stremio", "v1"}


def _looks_secret(value: str) -> bool:
    """Long single tokens mixing letters and digits are usually keys, not options."""
    if not TOKEN.fullmatch(value) or "," in value:
        return False
    return bool(re.search(r"[A-Za-z]", value)) and bool(re.search(r"\d", value))


def _redact(key: str, value: Any, secrets: set[str]) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, int | float):
        return HIDDEN if SECRET_KEY.search(key) and value not in (None, "") else value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if not text:
        return text
    if SECRET_KEY.search(key) or any(secret in text for secret in secrets):
        return HIDDEN
    if CREDENTIAL_URL.match(text):
        return CREDENTIAL_URL.sub(lambda m: f"{m[1]}{m[2]}:{HIDDEN}@", text)
    if _looks_secret(text):
        return HIDDEN
    return text if len(text) <= 160 else text[:157] + "…"


def _flatten(prefix: str, value: Any, out: dict) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten(f"{prefix}.{key}" if prefix else str(key), item, out)
    elif isinstance(value, list) and any(isinstance(item, dict | list) for item in value):
        for index, item in enumerate(value):
            _flatten(f"{prefix}[{index}]", item, out)
    elif isinstance(value, list):
        out[prefix] = ",".join(str(item) for item in value)
    else:
        out[prefix] = value


def _pairs(text: str) -> dict | None:
    if "=" not in text:
        return None
    parts = [part for part in re.split(r"[|&]", text) if part]
    if not parts or not all("=" in part for part in parts):
        return None
    return {key: value for key, value in (part.split("=", 1) for part in parts)}


def _decode_segment(segment: str) -> dict | None:
    raw = unquote(segment)
    candidates = [raw]
    try:
        padded = raw + "=" * (-len(raw) % 4)
        candidates.append(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeError):
        pass
    for text in candidates:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        pairs = _pairs(text)
        if pairs:
            return pairs
    return None


def _parse(url: str, secrets: set[str] | frozenset) -> tuple[dict, str, list[str]]:
    parts = urlsplit(url)
    options: dict = {}
    opaque = []
    path = []
    for segment in [part for part in parts.path.split("/") if part]:
        if segment in PATH_WORDS:
            path.append(segment)
            continue
        decoded = _decode_segment(segment)
        if decoded is not None:
            _flatten("", decoded, options)
            path.append("{config}")
        elif len(segment) >= 16 or any(secret in segment for secret in secrets):
            opaque.append(segment)
            path.append("{opaque}")
        else:
            path.append(segment)
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        options[f"?{key}"] = value
    if parts.username or parts.password:
        options["@user"] = f"{parts.username}:{parts.password}"
    return options, "/" + "/".join(path), opaque


def describe_config(url: str, secrets: set[str] | frozenset = frozenset()) -> dict:
    """Decoded options of an addon URL. Secrets and opaque blobs never leave this function."""
    options, path, opaque = _parse(url, secrets)
    return {
        "host": urlsplit(url).hostname,
        "path": path,
        "options": {key: _redact(key, value, secrets) for key, value in sorted(options.items())},
        "opaque_segments": [len(segment) for segment in opaque],
    }


def config_differences(
    source_url: str, target_url: str, secrets: set[str] | frozenset = frozenset()
) -> list[dict]:
    left, left_path, left_opaque = _parse(source_url, secrets)
    right, right_path, right_opaque = _parse(target_url, secrets)
    differences = []
    for key in sorted(set(left) | set(right)):
        if left.get(key) == right.get(key):
            continue
        row = {
            "key": key,
            "source": _redact(key, left[key], secrets) if key in left else None,
            "target": _redact(key, right[key], secrets) if key in right else None,
        }
        if row["source"] == row["target"]:
            row["note"] = "different secret value"
        differences.append(row)
    if left_path != right_path or left_opaque != right_opaque:
        differences.append(
            {
                "key": "@path",
                "source": left_path,
                "target": right_path,
                "note": "different opaque or encrypted configuration"
                if left_opaque or right_opaque
                else "different path",
            }
        )
    return differences
