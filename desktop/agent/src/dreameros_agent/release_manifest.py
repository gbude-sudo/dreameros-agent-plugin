"""Signed DreamerOS release manifest verification."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class ManifestVerificationError(ValueError):
    pass


REQUIRED_FIELDS = {
    "schema_version",
    "release_id",
    "channel",
    "published_at",
    "expires_at",
    "signing_key_id",
    "minimum_agent_version",
    "agent",
    "bootpack",
}


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ManifestVerificationError("manifest timestamp is invalid") from exc
    if parsed.tzinfo is None:
        raise ManifestVerificationError("manifest timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def verify_manifest(
    manifest_bytes: bytes,
    signature_b64: str,
    pinned_keys: Mapping[str, str],
    *,
    now: datetime | None = None,
) -> dict:
    try:
        payload = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestVerificationError("manifest is not valid UTF-8 JSON") from exc
    missing = REQUIRED_FIELDS - set(payload)
    if missing:
        raise ManifestVerificationError(f"manifest missing fields: {sorted(missing)}")
    if payload["schema_version"] != "1.0":
        raise ManifestVerificationError("unsupported manifest schema")
    if payload.get("channel") not in {"stable", "beta"}:
        raise ManifestVerificationError("unsupported release channel")
    key_b64 = pinned_keys.get(payload["signing_key_id"])
    if not key_b64:
        raise ManifestVerificationError("manifest signing key is not pinned")
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64, validate=True))
        key.verify(base64.b64decode(signature_b64, validate=True), manifest_bytes)
    except Exception as exc:
        raise ManifestVerificationError("manifest signature is invalid") from exc
    current = now or datetime.now(timezone.utc)
    if _parse_time(payload["published_at"]) > current:
        raise ManifestVerificationError("manifest publication time is in the future")
    if _parse_time(payload["expires_at"]) <= current:
        raise ManifestVerificationError("manifest has expired")
    return payload


def _version_tuple(value) -> tuple[int, ...]:
    """Parse "1.2.3" into (1, 2, 3). Anything else is refused, not guessed."""
    parts = str(value).strip().split(".")
    if not 1 <= len(parts) <= 4 or not all(part.isdigit() for part in parts):
        raise ManifestVerificationError("manifest version is not a plain dotted number")
    numbers = tuple(int(part) for part in parts)
    return numbers + (0,) * (4 - len(numbers))


def check_version_floor(manifest: dict, installed_version: str) -> None:
    """Refuse a signed manifest that would move this install backwards.

    A valid signature proves who published a release. It does not prove the
    release is newer than the one installed. Without this check, an older
    signed manifest that is still inside its expiry window installs an older
    build.
    """
    installed = _version_tuple(installed_version)
    offered = _version_tuple((manifest.get("agent") or {}).get("version"))
    if offered < installed:
        raise ManifestVerificationError("manifest offers an older agent version than the one installed")
    if installed < _version_tuple(manifest.get("minimum_agent_version")):
        raise ManifestVerificationError("installed agent is older than this manifest supports")


def verify_artifact(path: Path, expected_sha256: str) -> None:
    if len(expected_sha256) != 64 or any(c not in "0123456789abcdef" for c in expected_sha256):
        raise ManifestVerificationError("artifact SHA-256 is malformed")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if not secrets.compare_digest(actual, expected_sha256):
        raise ManifestVerificationError("artifact SHA-256 does not match")
