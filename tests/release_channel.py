from __future__ import annotations

import base64
import hashlib
import struct
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from locker.update_contract import BASE_URL, KEY_ID, ReleaseTrust, canonical_json

TARGETS = (
    ("linux", "amd64", "locker-linux-amd64"),
    ("linux", "arm64", "locker-linux-arm64"),
    ("darwin", "amd64", "locker-darwin-amd64"),
    ("darwin", "arm64", "locker-darwin-arm64"),
    ("windows", "amd64", "locker-windows-amd64.exe"),
)


def base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def executable_header(
    operating_system: str,
    architecture: str,
    marker: bytes = b"",
) -> bytes:
    if operating_system == "linux":
        value = bytearray(128)
        value[:6] = b"\x7fELF\x02\x01"
        struct.pack_into(
            "<H",
            value,
            18,
            0x3E if architecture == "amd64" else 0xB7,
        )
    elif operating_system == "darwin":
        value = bytearray(128)
        value[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into(
            "<I",
            value,
            4,
            0x01000007 if architecture == "amd64" else 0x0100000C,
        )
    else:
        value = bytearray(256)
        value[:2] = b"MZ"
        struct.pack_into("<I", value, 0x3C, 0x80)
        value[0x80:0x84] = b"PE\0\0"
        struct.pack_into("<H", value, 0x84, 0x8664)
    if marker:
        value[-len(marker) :] = marker
    return bytes(value)


def signed_envelope(
    private_key: Ed25519PrivateKey,
    payload: dict,
) -> bytes:
    payload_bytes = canonical_json(payload)
    envelope = {
        "algorithm": "Ed25519",
        "key_id": KEY_ID,
        "payload": base64url(payload_bytes),
        "schema": "io.locker.cli.signed-envelope",
        "schema_version": 2,
        "signature": base64url(private_key.sign(payload_bytes)),
    }
    return canonical_json(envelope) + b"\n"


@dataclass
class SignedChannel:
    signer: Ed25519PrivateKey
    trust: ReleaseTrust
    version: str
    source_commit: str
    latest: bytes
    manifest: bytes
    files: Dict[str, bytes]

    @classmethod
    def build(
        cls,
        version: str = "2.0.7",
        *,
        private_key: Optional[Ed25519PrivateKey] = None,
        source_commit: str = "a" * 40,
        marker: bytes = b"release",
    ) -> "SignedChannel":
        key = private_key or Ed25519PrivateKey.generate()
        public_key = key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        trust = ReleaseTrust(BASE_URL, KEY_ID, public_key, 21_600)
        artifacts = []
        files: Dict[str, bytes] = {}
        for operating_system, architecture, filename in TARGETS:
            content = executable_header(
                operating_system,
                architecture,
                marker,
            )
            path = f"{version}/{filename}"
            signature_path = f"{path}.sig"
            artifacts.append(
                {
                    "arch": architecture,
                    "filename": filename,
                    "os": operating_system,
                    "path": path,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "signature_path": signature_path,
                    "size": len(content),
                }
            )
            files[BASE_URL + path] = content
            files[BASE_URL + signature_path] = key.sign(content)
        manifest_payload = {
            "artifacts": artifacts,
            "product": "locker-cli",
            "protocol": {
                "max_version": 1,
                "min_version": 1,
                "name": "locker.sdk",
                "transport": "json-rpc-2.0-stdio",
            },
            "schema": "io.locker.cli.update-manifest",
            "schema_version": 2,
            "source_commit": source_commit,
            "version": version,
        }
        manifest = signed_envelope(key, manifest_payload)
        manifest_path = f"{version}/manifest.json"
        latest_payload = {
            "manifest": {
                "path": manifest_path,
                "sha256": hashlib.sha256(manifest).hexdigest(),
                "size": len(manifest),
            },
            "product": "locker-cli",
            "schema": "io.locker.cli.update-latest",
            "schema_version": 2,
            "source_commit": source_commit,
            "version": version,
        }
        latest = signed_envelope(key, latest_payload)
        files[BASE_URL + "latest.json"] = latest
        files[BASE_URL + manifest_path] = manifest
        return cls(key, trust, version, source_commit, latest, manifest, files)

    def response_map(self) -> Dict[str, bytes]:
        return dict(self.files)


class FakeResponse:
    def __init__(
        self,
        url: str,
        content: bytes,
        *,
        status_code: int = 200,
        response_url: Optional[str] = None,
        content_length: Optional[int] = None,
    ) -> None:
        self.url = response_url or url
        self.status_code = status_code
        self.content = content
        size = len(content) if content_length is None else content_length
        self.headers = {"Content-Length": str(size)}

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def iter_content(self, chunk_size: int):
        for offset in range(0, len(self.content), max(1, chunk_size // 2)):
            yield self.content[offset : offset + max(1, chunk_size // 2)]

    def close(self) -> None:
        return None


def install_fake_channel(monkeypatch, files: Dict[str, bytes]):
    calls = []

    def fake_get(_session: object, url: str, **kwargs: object) -> FakeResponse:
        calls.append((url, kwargs, _session))
        if url not in files:
            raise AssertionError(f"unexpected channel request: {url}")
        return FakeResponse(url, files[url])

    monkeypatch.setattr("locker.binary_manager.requests.Session.get", fake_get)
    return calls


def selected_target() -> Tuple[str, str, str]:
    from locker.binary_manager import current_platform

    target = current_platform()
    for operating_system, architecture, filename in TARGETS:
        if target.operating_system == operating_system and target.architecture == architecture:
            return operating_system, architecture, filename
    raise AssertionError("test host is not a supported Locker target")
