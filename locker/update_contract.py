"""Strict Locker CLI signed update-channel v2 verification.

The public key in ``locker-cli-release.json`` is the SDK trust root. Server
metadata is never allowed to replace it. The reviewed production key is
committed with the SDK, while release CI compares it with an independently
protected value.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from locker.error import BinaryInstallationError

BASE_URL = "https://files.locker.io/cli/releases/"
KEY_ID = "locker-cli-release-v1"
CHECK_INTERVAL_SECONDS = 21_600
MAX_LATEST_BYTES = 64 << 10
MAX_MANIFEST_BYTES = 1 << 20
MAX_BINARY_BYTES = 256 << 20
MAX_JSON_DEPTH = 64
SIGNATURE_BYTES = 64

_ENVELOPE_SCHEMA = "io.locker.cli.signed-envelope"
_LATEST_SCHEMA = "io.locker.cli.update-latest"
_MANIFEST_SCHEMA = "io.locker.cli.update-manifest"
_PRODUCT = "locker-cli"
_ALGORITHM = "Ed25519"
_PROTOCOL_NAME = "locker.sdk"
_PROTOCOL_TRANSPORT = "json-rpc-2.0-stdio"
_SCHEMA_VERSION = 2
_PROTOCOL_VERSION = 1
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_VERSION_PATTERN = re.compile(r"2\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
_COMMIT_PATTERN = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_BASE64URL_PATTERN = re.compile(r"[A-Za-z0-9_-]+\Z")
_CANONICAL_INTEGER_PATTERN = re.compile(r"(?:0|-[1-9][0-9]*|[1-9][0-9]*)\Z")

_TARGETS = (
    ("linux", "amd64", "locker-linux-amd64"),
    ("linux", "arm64", "locker-linux-arm64"),
    ("darwin", "amd64", "locker-darwin-amd64"),
    ("darwin", "arm64", "locker-darwin-arm64"),
    ("windows", "amd64", "locker-windows-amd64.exe"),
)


class ManagedInstallUnavailable(BinaryInstallationError):
    """The bundled release trust configuration cannot enable managed installs."""


class UpdateNetworkError(BinaryInstallationError):
    """The signed channel could not be reached due to a transport failure."""

    def __init__(self, message: str, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("should_retry", True)
        super().__init__(message, *args, **kwargs)


@dataclass(frozen=True)
class ReleaseTrust:
    base_url: str
    key_id: str
    public_key: bytes
    check_interval_seconds: int


@dataclass(frozen=True)
class ManifestPointer:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class LatestRelease:
    version: str
    source_commit: str
    manifest: ManifestPointer


@dataclass(frozen=True)
class Artifact:
    operating_system: str
    architecture: str
    filename: str
    path: str
    signature_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class ReleaseManifest:
    version: str
    source_commit: str
    artifacts: Tuple[Artifact, ...]


@dataclass(frozen=True)
class VerifiedEnvelope:
    payload: Mapping[str, Any]
    payload_bytes: bytes
    envelope_bytes: bytes


def _fail(message: str) -> BinaryInstallationError:
    return BinaryInstallationError(f"Locker CLI update metadata {message}")


def _is_ascii(value: str) -> bool:
    return all(ord(character) <= 0x7F for character in value)


def _decode_base64url(value: Any, *, size: int, label: str) -> bytes:
    if not isinstance(value, str) or not _BASE64URL_PATTERN.fullmatch(value) or "=" in value:
        raise _fail(f"contains an invalid {label}")
    try:
        decoded = base64.urlsafe_b64decode(value + ("=" * (-len(value) % 4)))
    except (ValueError, TypeError) as error:
        raise _fail(f"contains an invalid {label}") from error
    if (
        len(decoded) != size
        or base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != value
    ):
        raise _fail(f"contains a non-canonical {label}")
    return decoded


def _reject_duplicate_fields(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _fail(f"contains duplicate field {key!r}")
        result[key] = value
    return result


def _parse_integer(value: str) -> int:
    if not _CANONICAL_INTEGER_PATTERN.fullmatch(value):
        raise _fail("contains a non-canonical integer")
    parsed = int(value)
    if parsed < _INT64_MIN or parsed > _INT64_MAX:
        raise _fail("contains an integer outside signed int64")
    return parsed


def _reject_non_integer(value: str) -> None:
    raise _fail(f"contains forbidden non-integer number {value!r}")


def _scan_json_depth(data: bytes) -> None:
    depth = 0
    in_string = False
    escaped = False
    for value in data:
        if in_string:
            if escaped:
                escaped = False
            elif value == 0x5C:
                escaped = True
            elif value == 0x22:
                in_string = False
            continue
        if value == 0x22:
            in_string = True
        elif value in (0x7B, 0x5B):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise _fail("exceeds the JSON nesting limit")
        elif value in (0x7D, 0x5D):
            depth -= 1
            if depth < 0:
                raise _fail("contains unbalanced JSON")
    if in_string or escaped or depth != 0:
        raise _fail("contains unbalanced JSON")


def _validate_json_value(value: Any, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise _fail("exceeds the JSON nesting limit")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if value < _INT64_MIN or value > _INT64_MAX:
            raise _fail("contains an integer outside signed int64")
        return
    if isinstance(value, str):
        if not _is_ascii(value):
            raise _fail("contains a non-ASCII string")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not _is_ascii(key):
                raise _fail("contains a non-ASCII object key")
            _validate_json_value(item, depth + 1)
        return
    raise _fail("contains an unsupported JSON value")


def parse_strict_json(data: bytes, *, maximum: int) -> Any:
    if (
        not isinstance(data, bytes)
        or len(data) < 1
        or len(data) > maximum
        or data.startswith(b"\xef\xbb\xbf")
    ):
        raise _fail("has an invalid byte length or BOM")
    _scan_json_depth(data)
    try:
        text = data.decode("utf-8", errors="strict")
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_fields,
            parse_int=_parse_integer,
            parse_float=_reject_non_integer,
            parse_constant=_reject_non_integer,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _fail("is not strict UTF-8 JSON") from error
    _validate_json_value(value)
    return value


def canonical_json(value: Any) -> bytes:
    _validate_json_value(value)
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError) as error:
        raise _fail("cannot be canonicalized") from error


def _exact_fields(
    value: Any,
    fields: frozenset[str],
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(value, dict) or frozenset(value) != fields:
        raise _fail(f"has an invalid {label} shape")
    return value


def load_release_trust(path: Path | None = None) -> ReleaseTrust:
    resource = path or Path(__file__).with_name("locker-cli-release.json")
    try:
        raw = resource.read_bytes()
    except OSError as error:
        raise ManagedInstallUnavailable(
            "Locker CLI managed installation trust metadata is unavailable"
        ) from error
    value = parse_strict_json(raw, maximum=16 << 10)
    config = _exact_fields(
        value,
        frozenset(
            {
                "base_url",
                "check_interval_seconds",
                "key_id",
                "public_key",
                "schema_version",
            }
        ),
        "release trust resource",
    )
    if (
        config["schema_version"] != _SCHEMA_VERSION
        or config["base_url"] != BASE_URL
        or config["key_id"] != KEY_ID
        or config["check_interval_seconds"] != CHECK_INTERVAL_SECONDS
    ):
        raise ManagedInstallUnavailable("Locker CLI managed installation trust metadata is invalid")
    public_key_text = config["public_key"]
    if public_key_text == "":
        raise ManagedInstallUnavailable(
            "Locker CLI managed installation has no production trust root"
        )
    try:
        public_key = _decode_base64url(
            public_key_text,
            size=32,
            label="release public key",
        )
    except BinaryInstallationError as error:
        raise ManagedInstallUnavailable(
            "Locker CLI managed installation trust root is invalid"
        ) from error
    return ReleaseTrust(
        base_url=BASE_URL,
        key_id=KEY_ID,
        public_key=public_key,
        check_interval_seconds=CHECK_INTERVAL_SECONDS,
    )


def verify_envelope(
    data: bytes,
    trust: ReleaseTrust,
    *,
    payload_schema: str,
    maximum: int,
) -> VerifiedEnvelope:
    envelope = _exact_fields(
        parse_strict_json(data, maximum=maximum),
        frozenset(
            {
                "algorithm",
                "key_id",
                "payload",
                "schema",
                "schema_version",
                "signature",
            }
        ),
        "signed envelope",
    )
    if not hmac.compare_digest(canonical_json(envelope) + b"\n", data):
        raise _fail("signed envelope is not canonical JSON plus one LF")
    if (
        envelope["algorithm"] != _ALGORITHM
        or envelope["key_id"] != trust.key_id
        or envelope["schema"] != _ENVELOPE_SCHEMA
        or envelope["schema_version"] != _SCHEMA_VERSION
    ):
        raise _fail("signed envelope identity is invalid")
    payload_text = envelope["payload"]
    if not isinstance(payload_text, str):
        raise _fail("signed envelope payload encoding is invalid")
    if not _BASE64URL_PATTERN.fullmatch(payload_text) or "=" in payload_text:
        raise _fail("signed envelope payload encoding is invalid")
    try:
        payload_bytes = base64.urlsafe_b64decode(payload_text + ("=" * (-len(payload_text) % 4)))
    except (ValueError, TypeError) as error:
        raise _fail("signed envelope payload encoding is invalid") from error
    if (
        len(payload_bytes) < 1
        or len(payload_bytes) > maximum
        or base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode("ascii") != payload_text
    ):
        raise _fail("signed envelope payload encoding is non-canonical")
    payload = _exact_fields(
        parse_strict_json(payload_bytes, maximum=maximum),
        (
            frozenset(
                {
                    "manifest",
                    "product",
                    "schema",
                    "schema_version",
                    "source_commit",
                    "version",
                }
            )
            if payload_schema == _LATEST_SCHEMA
            else frozenset(
                {
                    "artifacts",
                    "product",
                    "protocol",
                    "schema",
                    "schema_version",
                    "source_commit",
                    "version",
                }
            )
        ),
        "signed payload",
    )
    if not hmac.compare_digest(canonical_json(payload), payload_bytes):
        raise _fail("signed payload is not canonical JSON")
    if payload["schema"] != payload_schema or payload["schema_version"] != _SCHEMA_VERSION:
        raise _fail("signed payload schema is invalid")
    signature = _decode_base64url(
        envelope["signature"],
        size=SIGNATURE_BYTES,
        label="envelope signature",
    )
    try:
        Ed25519PublicKey.from_public_bytes(trust.public_key).verify(
            signature,
            payload_bytes,
        )
    except (InvalidSignature, ValueError) as error:
        raise _fail("signature verification failed") from error
    return VerifiedEnvelope(payload, payload_bytes, data)


def parse_latest(data: bytes, trust: ReleaseTrust) -> LatestRelease:
    payload = verify_envelope(
        data,
        trust,
        payload_schema=_LATEST_SCHEMA,
        maximum=MAX_LATEST_BYTES,
    ).payload
    if payload["product"] != _PRODUCT:
        raise _fail("latest payload product is invalid")
    version = payload["version"]
    commit = payload["source_commit"]
    if (
        not isinstance(version, str)
        or not _VERSION_PATTERN.fullmatch(version)
        or not isinstance(commit, str)
        or not _COMMIT_PATTERN.fullmatch(commit)
    ):
        raise _fail("latest payload provenance is invalid")
    pointer = _exact_fields(
        payload["manifest"],
        frozenset({"path", "sha256", "size"}),
        "manifest pointer",
    )
    expected_path = f"{version}/manifest.json"
    if (
        pointer["path"] != expected_path
        or not isinstance(pointer["sha256"], str)
        or not _SHA256_PATTERN.fullmatch(pointer["sha256"])
        or not isinstance(pointer["size"], int)
        or isinstance(pointer["size"], bool)
        or pointer["size"] < 1
        or pointer["size"] > MAX_MANIFEST_BYTES
    ):
        raise _fail("latest manifest pointer is invalid")
    return LatestRelease(
        version,
        commit,
        ManifestPointer(pointer["path"], pointer["sha256"], pointer["size"]),
    )


def parse_manifest(data: bytes, trust: ReleaseTrust) -> ReleaseManifest:
    payload = verify_envelope(
        data,
        trust,
        payload_schema=_MANIFEST_SCHEMA,
        maximum=MAX_MANIFEST_BYTES,
    ).payload
    if payload["product"] != _PRODUCT:
        raise _fail("manifest product is invalid")
    version = payload["version"]
    commit = payload["source_commit"]
    if (
        not isinstance(version, str)
        or not _VERSION_PATTERN.fullmatch(version)
        or not isinstance(commit, str)
        or not _COMMIT_PATTERN.fullmatch(commit)
    ):
        raise _fail("manifest provenance is invalid")
    protocol = _exact_fields(
        payload["protocol"],
        frozenset({"max_version", "min_version", "name", "transport"}),
        "protocol declaration",
    )
    if (
        type(protocol["max_version"]) is not int
        or type(protocol["min_version"]) is not int
        or protocol["max_version"] != _PROTOCOL_VERSION
        or protocol["min_version"] != _PROTOCOL_VERSION
        or protocol["name"] != _PROTOCOL_NAME
        or protocol["transport"] != _PROTOCOL_TRANSPORT
    ):
        raise _fail("manifest protocol declaration is incompatible")
    raw_artifacts = payload["artifacts"]
    if not isinstance(raw_artifacts, list) or len(raw_artifacts) != len(_TARGETS):
        raise _fail("manifest must contain exactly five artifacts")
    expected = {
        filename: (operating_system, architecture)
        for operating_system, architecture, filename in _TARGETS
    }
    seen = set()
    artifacts = []
    for raw_artifact in raw_artifacts:
        artifact = _exact_fields(
            raw_artifact,
            frozenset(
                {
                    "arch",
                    "filename",
                    "os",
                    "path",
                    "sha256",
                    "signature_path",
                    "size",
                }
            ),
            "artifact",
        )
        filename = artifact["filename"]
        target = expected.get(filename) if isinstance(filename, str) else None
        if target is None or filename in seen:
            raise _fail("manifest contains an unknown or duplicate artifact")
        operating_system, architecture = target
        if (
            artifact["os"] != operating_system
            or artifact["arch"] != architecture
            or artifact["path"] != f"{version}/{filename}"
            or artifact["signature_path"] != f"{version}/{filename}.sig"
            or not isinstance(artifact["sha256"], str)
            or not _SHA256_PATTERN.fullmatch(artifact["sha256"])
            or not isinstance(artifact["size"], int)
            or isinstance(artifact["size"], bool)
            or artifact["size"] < 1
            or artifact["size"] > MAX_BINARY_BYTES
        ):
            raise _fail("manifest artifact declaration is invalid")
        seen.add(filename)
        artifacts.append(
            Artifact(
                operating_system,
                architecture,
                filename,
                artifact["path"],
                artifact["signature_path"],
                artifact["sha256"],
                artifact["size"],
            )
        )
    if seen != set(expected):
        raise _fail("manifest platform set is incomplete")
    return ReleaseManifest(version, commit, tuple(artifacts))


def select_artifact(
    manifest: ReleaseManifest,
    operating_system: str,
    architecture: str,
) -> Artifact:
    for artifact in manifest.artifacts:
        if artifact.operating_system == operating_system and artifact.architecture == architecture:
            return artifact
    raise BinaryInstallationError(
        f"Locker CLI does not support platform {operating_system!r}/{architecture!r}"
    )


def verify_detached_signature(
    content: bytes,
    signature: bytes,
    trust: ReleaseTrust,
) -> None:
    if len(signature) != SIGNATURE_BYTES:
        raise BinaryInstallationError(
            "Locker CLI artifact signature must contain exactly 64 raw bytes"
        )
    try:
        Ed25519PublicKey.from_public_bytes(trust.public_key).verify(
            signature,
            content,
        )
    except (InvalidSignature, ValueError) as error:
        raise BinaryInstallationError(
            "Locker CLI artifact signature verification failed"
        ) from error


def verify_binary_header(
    content: bytes,
    operating_system: str,
    architecture: str,
) -> None:
    """Reject an artifact whose executable header does not match its target."""

    valid = False
    if operating_system == "linux" and architecture in {"amd64", "arm64"}:
        expected_machine = 0x3E if architecture == "amd64" else 0xB7
        valid = (
            len(content) >= 20
            and content[:4] == b"\x7fELF"
            and content[4] == 2
            and content[5] == 1
            and struct.unpack_from("<H", content, 18)[0] == expected_machine
        )
    elif operating_system == "darwin" and architecture in {"amd64", "arm64"}:
        expected_cpu = 0x01000007 if architecture == "amd64" else 0x0100000C
        if len(content) >= 8 and content[:4] in {
            b"\xcf\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
        }:
            endian = "<" if content[:4] == b"\xcf\xfa\xed\xfe" else ">"
            valid = struct.unpack_from(f"{endian}I", content, 4)[0] == expected_cpu
    elif operating_system == "windows" and architecture == "amd64":
        if len(content) >= 0x40 and content[:2] == b"MZ":
            pe_offset = struct.unpack_from("<I", content, 0x3C)[0]
            valid = (
                pe_offset <= len(content) - 6
                and content[pe_offset : pe_offset + 4] == b"PE\0\0"
                and struct.unpack_from("<H", content, pe_offset + 4)[0] == 0x8664
            )
    if not valid:
        raise BinaryInstallationError(
            "Locker CLI artifact executable header does not match "
            f"{operating_system}/{architecture}"
        )


def verify_latest_manifest_binding(
    latest: LatestRelease,
    manifest: ReleaseManifest,
    manifest_bytes: bytes,
) -> None:
    if (
        latest.version != manifest.version
        or latest.source_commit != manifest.source_commit
        or len(manifest_bytes) != latest.manifest.size
        or not hmac.compare_digest(
            hashlib.sha256(manifest_bytes).hexdigest(),
            latest.manifest.sha256,
        )
    ):
        raise BinaryInstallationError(
            "Locker CLI latest metadata does not bind the signed manifest"
        )


def compare_versions(left: str, right: str) -> int:
    if not _VERSION_PATTERN.fullmatch(left) or not _VERSION_PATTERN.fullmatch(right):
        raise BinaryInstallationError("Locker CLI update version is invalid")
    for left_component, right_component in zip(
        left.split(".")[1:],
        right.split(".")[1:],
        strict=True,
    ):
        if len(left_component) != len(right_component):
            return -1 if len(left_component) < len(right_component) else 1
        if left_component != right_component:
            return -1 if left_component < right_component else 1
    return 0


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


__all__ = (
    "Artifact",
    "BASE_URL",
    "CHECK_INTERVAL_SECONDS",
    "LatestRelease",
    "MAX_BINARY_BYTES",
    "MAX_LATEST_BYTES",
    "MAX_MANIFEST_BYTES",
    "ManagedInstallUnavailable",
    "ReleaseManifest",
    "ReleaseTrust",
    "SIGNATURE_BYTES",
    "UpdateNetworkError",
    "canonical_json",
    "compare_versions",
    "load_release_trust",
    "parse_latest",
    "parse_manifest",
    "parse_strict_json",
    "select_artifact",
    "sha256_bytes",
    "verify_detached_signature",
    "verify_binary_header",
    "verify_latest_manifest_binding",
)
