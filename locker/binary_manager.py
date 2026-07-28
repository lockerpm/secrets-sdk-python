"""Fail-closed Locker CLI discovery and signed managed updates.

An explicit ``binary_path`` or ``LOCKER_CLI_PATH`` is always used as-is after
local executable validation and never performs update-channel network I/O.
Otherwise the SDK checks Locker's signed latest channel on first managed use
and at most once per exact six-hour successful-check interval.
"""

from __future__ import annotations

import hmac
import logging
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Optional, Tuple

import requests

from locker.error import BinaryInstallationError
from locker.update_contract import (
    CHECK_INTERVAL_SECONDS,
    MAX_BINARY_BYTES,
    MAX_LATEST_BYTES,
    MAX_MANIFEST_BYTES,
    SIGNATURE_BYTES,
    Artifact,
    ReleaseManifest,
    ReleaseTrust,
    UpdateNetworkError,
    canonical_json,
    compare_versions,
    load_release_trust,
    parse_latest,
    parse_manifest,
    parse_strict_json,
    select_artifact,
    sha256_bytes,
    verify_binary_header,
    verify_detached_signature,
    verify_latest_manifest_binding,
)

DOWNLOAD_CONNECT_TIMEOUT = 10
DOWNLOAD_READ_TIMEOUT = 60
DOWNLOAD_TOTAL_TIMEOUT = 120
LOCK_TIMEOUT = 30
UPDATE_RETRY_SECONDS = 60
LOCAL_METADATA_MAX_BYTES = 16 << 10

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT_PATTERN = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_CURRENT_FIELDS = frozenset(
    {
        "manifest_sha256",
        "manifest_size",
        "schema_version",
        "source_commit",
        "version",
    }
)
_ACCEPTED_FIELDS = _CURRENT_FIELDS
_CHECK_FIELDS = frozenset(
    {
        "checked_at",
        "manifest_sha256",
        "retry_after",
        "schema_version",
        "version",
    }
)


def _is_link_or_reparse(path: Path) -> bool:
    """Reject POSIX links and every Windows name-surrogate/reparse object."""

    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    if os.name != "nt":
        return False
    attributes = int(getattr(info, "st_file_attributes", 0))
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return attributes & reparse_flag != 0


@dataclass(frozen=True)
class PlatformTarget:
    operating_system: str
    architecture: str
    platform: str


@dataclass(frozen=True)
class _CurrentReference:
    version: str
    source_commit: str
    manifest_sha256: str
    manifest_size: int


@dataclass(frozen=True)
class _VerifiedRelease:
    reference: _CurrentReference
    manifest: ReleaseManifest
    artifact: Artifact
    binary_path: Path
    binary_identity: Tuple[int, int, int, int]


@dataclass(frozen=True)
class _CheckState:
    checked_at: Optional[int]
    retry_after: int


def _normalized_machine() -> str:
    return (platform.machine() or platform.processor() or "").strip().lower()


def current_platform() -> PlatformTarget:
    machine = _normalized_machine()
    is_arm64 = machine in {"arm64", "aarch64"}
    is_amd64 = machine in {"amd64", "x86_64", "x64"}

    if sys.platform == "darwin":
        if is_arm64:
            return PlatformTarget("darwin", "arm64", "darwin-arm64")
        if is_amd64:
            return PlatformTarget("darwin", "amd64", "darwin-amd64")
    elif sys.platform == "win32" and is_amd64:
        return PlatformTarget("windows", "amd64", "windows-amd64")
    elif sys.platform.startswith("linux"):
        if is_arm64:
            return PlatformTarget("linux", "arm64", "linux-arm64")
        if is_amd64:
            return PlatformTarget("linux", "amd64", "linux-amd64")

    raise BinaryInstallationError(
        f"Locker CLI does not support platform {sys.platform!r} "
        f"with architecture {machine or 'unknown'!r}"
    )


def platform_key() -> str:
    """Return the canonical ``os-architecture`` distribution target."""

    return current_platform().platform


class _FileLock:
    def __init__(self, path: Path, timeout: float = LOCK_TIMEOUT) -> None:
        self.path = path
        self.timeout = timeout
        self._file: Optional[BinaryIO] = None

    def __enter__(self) -> "_FileLock":
        flags = os.O_RDWR | os.O_CREAT
        descriptor: Optional[int] = None
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            if _is_link_or_reparse(self.path):
                raise OSError("updater lock must not be a symbolic link")
            descriptor = os.open(str(self.path), flags, 0o600)
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(descriptor, 0o600)
            self._file = os.fdopen(descriptor, "r+b")
            descriptor = None
            self._ensure_lock_byte()
        except OSError as error:
            if self._file is not None:
                self._file.close()
                self._file = None
            elif descriptor is not None:
                os.close(descriptor)
            raise BinaryInstallationError("Unable to open the Locker CLI updater lock") from error

        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._lock()
                return self
            except (BlockingIOError, OSError) as error:
                if time.monotonic() >= deadline:
                    self._file.close()
                    self._file = None
                    raise BinaryInstallationError(
                        "Timed out waiting for the Locker CLI updater lock"
                    ) from error
                time.sleep(0.05)

    def _ensure_lock_byte(self) -> None:
        assert self._file is not None
        self._file.seek(0, os.SEEK_END)
        if self._file.tell() == 0:
            self._file.write(b"\0")
            self._file.flush()
            os.fsync(self._file.fileno())

    def _lock(self) -> None:
        assert self._file is not None
        self._file.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(
                self._file.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )

    def _unlock(self) -> None:
        assert self._file is not None
        self._file.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(
                self._file.fileno(),
                fcntl.LOCK_UN,
            )

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._file is None:
            return
        try:
            self._unlock()
        finally:
            self._file.close()
            self._file = None


class BinaryManager:
    """Resolve an explicit CLI or maintain the latest signed managed CLI."""

    def __init__(
        self,
        binary_path: Optional[os.PathLike[Any]] = None,
        *,
        cache_dir: Optional[os.PathLike[Any]] = None,
        logger: Optional[logging.Logger] = None,
        release_trust: Optional[ReleaseTrust] = None,
    ) -> None:
        environment_path = os.environ.get("LOCKER_CLI_PATH")
        if environment_path is not None and not environment_path.strip():
            environment_path = None
        selected = binary_path if binary_path is not None else environment_path
        self.explicit_path = Path(selected).expanduser() if selected is not None else None
        self._managed_cache_directories: Tuple[Path, ...]
        if cache_dir is not None:
            self.cache_root = Path(cache_dir).expanduser()
            self._managed_cache_directories = (self.cache_root,)
        else:
            locker_root = Path.home() / ".locker"
            sdk_root = locker_root / "sdk-cli"
            self.cache_root = sdk_root / "python"
            self._managed_cache_directories = (
                locker_root,
                sdk_root,
                self.cache_root,
            )
        self.logger = logger or logging.getLogger("locker")
        self._configured_trust = release_trust
        self._resolved: Optional[Path] = None
        self._resolved_identity: Optional[Tuple[int, int, int, int]] = None
        self._resolved_kind: Optional[str] = None
        self._successful_check_at: Optional[int] = None
        self._retry_after: Optional[int] = None

    @property
    def _bin_root(self) -> Path:
        return self.cache_root / "bin"

    @property
    def _releases_root(self) -> Path:
        return self._bin_root / "releases"

    @property
    def _current_path(self) -> Path:
        return self._bin_root / "locker.current.json"

    @property
    def _check_path(self) -> Path:
        return self._bin_root / "locker.update-check.json"

    @property
    def _accepted_path(self) -> Path:
        return self._bin_root / "locker.accepted.json"

    def resolve(self) -> str:
        """Resolve a CLI, checking the signed channel when the interval is due."""

        if self.explicit_path is not None:
            return str(self._resolve_external(self.explicit_path, "explicit"))

        if self._can_reuse_managed_resolution():
            assert self._resolved is not None
            return str(self._resolved)

        trust = self._configured_trust or load_release_trust()
        return str(self._resolve_managed(trust, force=False))

    def install(self) -> str:
        """Force a signed latest check and atomically install when newer."""

        if self.explicit_path is not None:
            return str(self._resolve_external(self.explicit_path, "explicit"))
        trust = self._configured_trust or load_release_trust()
        return str(self._resolve_managed(trust, force=True))

    def _resolve_external(self, path: Path, kind: str) -> Path:
        if (
            self._resolved is not None
            and self._resolved_kind == kind
            and self._resolved_identity == self._file_identity(self._resolved)
        ):
            return self._resolved
        return self._remember(self._validate_explicit(path), kind)

    def _can_reuse_managed_resolution(self) -> bool:
        if (
            self._resolved is None
            or self._resolved_kind != "managed"
            or self._resolved_identity != self._file_identity(self._resolved)
        ):
            return False
        now = int(time.time())
        if self._retry_after is not None and now < self._retry_after:
            return True
        if self._successful_check_at is None:
            return False
        return (
            now >= self._successful_check_at
            and now - self._successful_check_at < CHECK_INTERVAL_SECONDS
        )

    def _resolve_managed(self, trust: ReleaseTrust, *, force: bool) -> Path:
        target = current_platform()
        for directory in self._managed_cache_directories:
            self._ensure_private_directory(directory)
        self._ensure_private_directory(self._bin_root)
        self._ensure_private_directory(self._releases_root)
        with _FileLock(self.cache_root / ".locker-cli-update.lock"):
            current = self._load_current_release(trust, target)
            accepted = self._load_accepted_reference(current)
            check_state = self._load_check_state(current)
            checked_at = check_state.checked_at if check_state is not None else None
            now = int(time.time())
            retry_after = check_state.retry_after if check_state is not None else 0
            retry_waiting = (
                not force and retry_after > now and retry_after - now <= UPDATE_RETRY_SECONDS
            )
            pending_acceptance = (
                current is not None
                and accepted is not None
                and compare_versions(
                    accepted.version,
                    current.reference.version,
                )
                > 0
            )
            due = not retry_waiting and (
                force
                or current is None
                or pending_acceptance
                or checked_at is None
                or retry_after > 0
                or now < checked_at
                or now - checked_at >= trust.check_interval_seconds
            )
            if not due:
                assert current is not None
                self._successful_check_at = checked_at
                self._retry_after = retry_after or None
                return self._remember(
                    current.binary_path,
                    "managed",
                    current.binary_identity,
                )

            try:
                resolved = self._check_latest(
                    trust,
                    target,
                    current,
                    accepted,
                )
            except UpdateNetworkError:
                if current is None:
                    raise
                # The fallback was fully reverified from signed cached metadata
                # above. Keep the last successful check separate from a short
                # persisted retry deadline so a failing channel cannot turn
                # into either a hot loop or a successful six-hour check.
                retry_after = now + UPDATE_RETRY_SECONDS
                self._write_check_state(
                    current.reference,
                    checked_at,
                    retry_after=retry_after,
                )
                self._successful_check_at = checked_at
                self._retry_after = retry_after
                return self._remember(
                    current.binary_path,
                    "managed",
                    current.binary_identity,
                )

            checked_at = int(time.time())
            self._write_check_state(
                resolved.reference,
                checked_at,
                retry_after=0,
            )
            self._successful_check_at = checked_at
            self._retry_after = None
            return self._remember(
                resolved.binary_path,
                "managed",
                resolved.binary_identity,
            )

    def _check_latest(
        self,
        trust: ReleaseTrust,
        target: PlatformTarget,
        current: Optional[_VerifiedRelease],
        accepted: Optional[_CurrentReference],
    ) -> _VerifiedRelease:
        latest_url = self._channel_url(trust, "latest.json")
        latest_bytes = self._download_bytes(
            latest_url,
            maximum_size=MAX_LATEST_BYTES,
            expected_size=None,
            subject="Locker CLI latest metadata",
        )
        latest = parse_latest(latest_bytes, trust)
        reference = _CurrentReference(
            latest.version,
            latest.source_commit,
            latest.manifest.sha256,
            latest.manifest.size,
        )

        if accepted is not None:
            accepted_comparison = compare_versions(
                reference.version,
                accepted.version,
            )
            if accepted_comparison < 0:
                raise BinaryInstallationError(
                    "Locker CLI update channel attempted a version rollback"
                )
            if accepted_comparison == 0 and (
                reference.source_commit != accepted.source_commit
                or not hmac.compare_digest(
                    reference.manifest_sha256,
                    accepted.manifest_sha256,
                )
                or reference.manifest_size != accepted.manifest_size
            ):
                raise BinaryInstallationError(
                    "Locker CLI update channel mutated an accepted version"
                )
        if accepted is None or compare_versions(reference.version, accepted.version) > 0:
            # Persist the signed high-water tuple before any downstream
            # manifest or artifact request. A transient failure must not let a
            # later channel response roll back or equivocate this acceptance.
            self._write_accepted_reference(reference)

        comparison: Optional[int] = None
        if current is not None:
            comparison = compare_versions(
                latest.version,
                current.reference.version,
            )
            if comparison < 0:
                raise BinaryInstallationError(
                    "Locker CLI update channel attempted a version rollback"
                )
            if comparison == 0:
                if (
                    latest.source_commit != current.reference.source_commit
                    or not hmac.compare_digest(
                        latest.manifest.sha256,
                        current.reference.manifest_sha256,
                    )
                    or latest.manifest.size != current.reference.manifest_size
                ):
                    raise BinaryInstallationError(
                        "Locker CLI update channel mutated an existing version"
                    )

        manifest_url = self._channel_url(trust, latest.manifest.path)
        manifest_bytes = self._download_bytes(
            manifest_url,
            maximum_size=MAX_MANIFEST_BYTES,
            expected_size=latest.manifest.size,
            subject="Locker CLI signed manifest",
        )
        if not hmac.compare_digest(
            sha256_bytes(manifest_bytes),
            latest.manifest.sha256,
        ):
            raise BinaryInstallationError("Locker CLI signed manifest checksum verification failed")
        manifest = parse_manifest(manifest_bytes, trust)
        verify_latest_manifest_binding(latest, manifest, manifest_bytes)
        if current is not None and comparison == 0:
            return current
        artifact = select_artifact(
            manifest,
            target.operating_system,
            target.architecture,
        )

        binary = self._download_bytes(
            self._channel_url(trust, artifact.path),
            maximum_size=MAX_BINARY_BYTES,
            expected_size=artifact.size,
            subject="Locker CLI artifact",
        )
        signature = self._download_bytes(
            self._channel_url(trust, artifact.signature_path),
            maximum_size=SIGNATURE_BYTES,
            expected_size=SIGNATURE_BYTES,
            subject="Locker CLI artifact signature",
        )
        self._verify_artifact(binary, signature, artifact, trust)
        release = self._publish_release(
            reference,
            manifest,
            artifact,
            manifest_bytes,
            binary,
            signature,
            trust,
            target,
        )
        self._write_current_reference(reference)
        return release

    def _publish_release(
        self,
        reference: _CurrentReference,
        manifest: ReleaseManifest,
        artifact: Artifact,
        manifest_bytes: bytes,
        binary: bytes,
        signature: bytes,
        trust: ReleaseTrust,
        target: PlatformTarget,
    ) -> _VerifiedRelease:
        destination = self._releases_root / reference.version
        if destination.exists():
            return self._verify_release_directory(
                destination,
                reference,
                trust,
                target,
            )

        staging = Path(
            tempfile.mkdtemp(
                prefix=f".{reference.version}.",
                suffix=".tmp",
                dir=str(self._releases_root),
            )
        )
        try:
            self._ensure_private_directory(staging)
            self._write_atomic(
                staging / "manifest.json",
                manifest_bytes,
                executable=False,
            )
            self._write_atomic(
                staging / artifact.filename,
                binary,
                executable=True,
            )
            self._write_atomic(
                staging / f"{artifact.filename}.sig",
                signature,
                executable=False,
            )
            self._sync_directory(staging)
            try:
                os.rename(str(staging), str(destination))
                staging = Path()
                self._sync_directory(self._releases_root)
            except FileExistsError:
                pass
            return self._verify_release_directory(
                destination,
                reference,
                trust,
                target,
            )
        except BinaryInstallationError:
            raise
        except OSError as error:
            raise BinaryInstallationError("Unable to publish the Locker CLI release") from error
        finally:
            if staging and staging.parent == self._releases_root and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    def _load_current_release(
        self,
        trust: ReleaseTrust,
        target: PlatformTarget,
    ) -> Optional[_VerifiedRelease]:
        raw = self._read_regular_file_bounded(
            self._current_path,
            LOCAL_METADATA_MAX_BYTES,
        )
        if raw is None:
            if self._current_path.exists() or _is_link_or_reparse(self._current_path):
                raise BinaryInstallationError("Cached Locker CLI current pointer is invalid")
            return None
        value = self._parse_local_metadata(raw, _CURRENT_FIELDS, "current pointer")
        if (
            value["schema_version"] != 2
            or not isinstance(value["version"], str)
            or not isinstance(value["source_commit"], str)
            or not _COMMIT_PATTERN.fullmatch(value["source_commit"])
            or not isinstance(value["manifest_sha256"], str)
            or not _SHA256_PATTERN.fullmatch(value["manifest_sha256"])
            or not isinstance(value["manifest_size"], int)
            or isinstance(value["manifest_size"], bool)
            or value["manifest_size"] < 1
            or value["manifest_size"] > MAX_MANIFEST_BYTES
        ):
            raise BinaryInstallationError("Cached Locker CLI current pointer is invalid")
        compare_versions(value["version"], value["version"])
        reference = _CurrentReference(
            value["version"],
            value["source_commit"],
            value["manifest_sha256"],
            value["manifest_size"],
        )
        return self._verify_release_directory(
            self._releases_root / reference.version,
            reference,
            trust,
            target,
        )

    def _load_accepted_reference(
        self,
        current: Optional[_VerifiedRelease],
    ) -> Optional[_CurrentReference]:
        raw = self._read_regular_file_bounded(
            self._accepted_path,
            LOCAL_METADATA_MAX_BYTES,
        )
        if raw is None:
            if self._accepted_path.exists() or _is_link_or_reparse(self._accepted_path):
                raise BinaryInstallationError("Cached Locker CLI accepted release state is invalid")
            return current.reference if current is not None else None
        value = self._parse_local_metadata(
            raw,
            _ACCEPTED_FIELDS,
            "accepted release state",
        )
        if (
            value["schema_version"] != 2
            or not isinstance(value["version"], str)
            or not isinstance(value["source_commit"], str)
            or not _COMMIT_PATTERN.fullmatch(value["source_commit"])
            or not isinstance(value["manifest_sha256"], str)
            or not _SHA256_PATTERN.fullmatch(value["manifest_sha256"])
            or not isinstance(value["manifest_size"], int)
            or isinstance(value["manifest_size"], bool)
            or value["manifest_size"] < 1
            or value["manifest_size"] > MAX_MANIFEST_BYTES
        ):
            raise BinaryInstallationError("Cached Locker CLI accepted release state is invalid")
        compare_versions(value["version"], value["version"])
        reference = _CurrentReference(
            value["version"],
            value["source_commit"],
            value["manifest_sha256"],
            value["manifest_size"],
        )
        if current is not None:
            comparison = compare_versions(reference.version, current.reference.version)
            if comparison < 0 or (comparison == 0 and reference != current.reference):
                raise BinaryInstallationError(
                    "Cached Locker CLI accepted release state contradicts current release"
                )
        return reference

    def _verify_release_directory(
        self,
        release_directory: Path,
        reference: _CurrentReference,
        trust: ReleaseTrust,
        target: PlatformTarget,
    ) -> _VerifiedRelease:
        if _is_link_or_reparse(release_directory) or not release_directory.is_dir():
            raise BinaryInstallationError("Cached Locker CLI release directory is invalid")
        manifest_bytes = self._read_regular_file_bounded(
            release_directory / "manifest.json",
            MAX_MANIFEST_BYTES,
        )
        if (
            manifest_bytes is None
            or len(manifest_bytes) != reference.manifest_size
            or not hmac.compare_digest(
                sha256_bytes(manifest_bytes),
                reference.manifest_sha256,
            )
        ):
            raise BinaryInstallationError("Cached Locker CLI signed manifest failed verification")
        manifest = parse_manifest(manifest_bytes, trust)
        if (
            manifest.version != reference.version
            or manifest.source_commit != reference.source_commit
        ):
            raise BinaryInstallationError("Cached Locker CLI release provenance does not match")
        artifact = select_artifact(
            manifest,
            target.operating_system,
            target.architecture,
        )
        binary_path = release_directory / artifact.filename
        signature_path = release_directory / f"{artifact.filename}.sig"
        binary_result = self._read_regular_file_with_identity(
            binary_path,
            MAX_BINARY_BYTES,
        )
        signature = self._read_regular_file_bounded(
            signature_path,
            SIGNATURE_BYTES,
        )
        if binary_result is None or signature is None:
            raise BinaryInstallationError("Cached Locker CLI artifact is unavailable")
        binary, binary_identity = binary_result
        self._verify_artifact(binary, signature, artifact, trust)
        self._make_executable(binary_path)
        if self._file_identity(binary_path) != binary_identity:
            raise BinaryInstallationError("Cached Locker CLI artifact changed during verification")
        return _VerifiedRelease(
            reference,
            manifest,
            artifact,
            binary_path,
            binary_identity,
        )

    @staticmethod
    def _verify_artifact(
        binary: bytes,
        signature: bytes,
        artifact: Artifact,
        trust: ReleaseTrust,
    ) -> None:
        if len(binary) != artifact.size or not hmac.compare_digest(
            sha256_bytes(binary), artifact.sha256
        ):
            raise BinaryInstallationError(
                "Locker CLI artifact checksum or size verification failed"
            )
        verify_detached_signature(binary, signature, trust)
        verify_binary_header(
            binary,
            artifact.operating_system,
            artifact.architecture,
        )

    def _load_check_state(
        self,
        current: Optional[_VerifiedRelease],
    ) -> Optional[_CheckState]:
        if current is None:
            return None
        raw = self._read_regular_file_bounded(
            self._check_path,
            LOCAL_METADATA_MAX_BYTES,
        )
        if raw is None:
            return None
        try:
            value = self._parse_local_metadata(
                raw,
                _CHECK_FIELDS,
                "update check",
            )
        except BinaryInstallationError:
            return None
        checked_at = value.get("checked_at")
        retry_after = value.get("retry_after")
        if (
            value.get("schema_version") != 2
            or value.get("version") != current.reference.version
            or value.get("manifest_sha256") != current.reference.manifest_sha256
            or (
                checked_at is not None
                and (
                    not isinstance(checked_at, int)
                    or isinstance(checked_at, bool)
                    or checked_at < 0
                )
            )
            or not isinstance(retry_after, int)
            or isinstance(retry_after, bool)
            or retry_after < 0
        ):
            return None
        return _CheckState(checked_at, retry_after)

    def _write_current_reference(self, reference: _CurrentReference) -> None:
        self._write_local_metadata(
            self._current_path,
            {
                "manifest_sha256": reference.manifest_sha256,
                "manifest_size": reference.manifest_size,
                "schema_version": 2,
                "source_commit": reference.source_commit,
                "version": reference.version,
            },
        )

    def _write_accepted_reference(self, reference: _CurrentReference) -> None:
        self._write_local_metadata(
            self._accepted_path,
            {
                "manifest_sha256": reference.manifest_sha256,
                "manifest_size": reference.manifest_size,
                "schema_version": 2,
                "source_commit": reference.source_commit,
                "version": reference.version,
            },
        )

    def _write_check_state(
        self,
        reference: _CurrentReference,
        checked_at: Optional[int],
        *,
        retry_after: int,
    ) -> None:
        self._write_local_metadata(
            self._check_path,
            {
                "checked_at": checked_at,
                "manifest_sha256": reference.manifest_sha256,
                "retry_after": retry_after,
                "schema_version": 2,
                "version": reference.version,
            },
        )

    @staticmethod
    def _parse_local_metadata(
        raw: bytes,
        fields: frozenset[str],
        label: str,
    ) -> Mapping[str, Any]:
        value = parse_strict_json(raw, maximum=LOCAL_METADATA_MAX_BYTES)
        if (
            not isinstance(value, dict)
            or frozenset(value) != fields
            or not hmac.compare_digest(canonical_json(value) + b"\n", raw)
        ):
            raise BinaryInstallationError(f"Cached Locker CLI {label} is invalid")
        return value

    def _write_local_metadata(
        self,
        path: Path,
        value: Mapping[str, Any],
    ) -> None:
        self._write_atomic(
            path,
            canonical_json(dict(value)) + b"\n",
            executable=False,
        )

    @staticmethod
    def _channel_url(trust: ReleaseTrust, relative_path: str) -> str:
        if (
            not relative_path
            or relative_path.startswith(("/", "\\"))
            or "\\" in relative_path
            or "?" in relative_path
            or "#" in relative_path
            or any(part in {"", ".", ".."} for part in relative_path.split("/"))
        ):
            raise BinaryInstallationError("Locker CLI update channel path is unsafe")
        return trust.base_url + relative_path

    def _download_bytes(
        self,
        url: str,
        *,
        maximum_size: int,
        expected_size: Optional[int],
        subject: str,
    ) -> bytes:
        deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
        try:
            response = requests.get(
                url,
                stream=True,
                allow_redirects=False,
                timeout=(DOWNLOAD_CONNECT_TIMEOUT, DOWNLOAD_READ_TIMEOUT),
            )
            chunks = []
            total = 0
            with response:
                self._validate_response(
                    response,
                    url,
                    expected_size,
                    maximum_size,
                )
                chunks_iterator = response.iter_content(chunk_size=min(1 << 16, maximum_size))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise UpdateNetworkError(
                            f"{subject} download exceeded its absolute deadline"
                        )
                    self._set_response_read_timeout(response, remaining)
                    try:
                        chunk = next(chunks_iterator)
                    except StopIteration:
                        break
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > maximum_size:
                        raise BinaryInstallationError(f"{subject} download exceeds the size limit")
                    chunks.append(chunk)
        except requests.exceptions.SSLError as error:
            raise BinaryInstallationError(f"{subject} TLS verification failed") from error
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ) as error:
            raise UpdateNetworkError(f"Unable to download the {subject}") from error
        except requests.RequestException as error:
            raise BinaryInstallationError(f"Unable to download the {subject}") from error
        if total < 1:
            raise BinaryInstallationError(f"{subject} download is empty")
        if expected_size is not None and total != expected_size:
            raise BinaryInstallationError(f"{subject} download size does not match signed metadata")
        return b"".join(chunks)

    @staticmethod
    def _set_response_read_timeout(
        response: requests.Response,
        remaining_seconds: float,
    ) -> None:
        """Bound each blocking body read by the remaining absolute deadline.

        Requests exposes no public per-chunk timeout control. Its streamed
        response is backed by urllib3, so update the live TLS socket before
        advancing ``iter_content``. A real response whose socket cannot be
        located fails closed instead of silently weakening the total timeout.
        Test transports intentionally omit ``raw`` and retain the ordinary
        iterator behavior.
        """

        raw = getattr(response, "raw", None)
        if raw is None or getattr(raw, "closed", False):
            return
        connection = getattr(raw, "_connection", None)
        network_socket = getattr(connection, "sock", None)
        if network_socket is None:
            http_response = getattr(raw, "_fp", None)
            buffered_reader = getattr(http_response, "fp", None)
            socket_io = getattr(buffered_reader, "raw", None)
            network_socket = getattr(socket_io, "_sock", None)
        set_timeout = getattr(network_socket, "settimeout", None)
        if not callable(set_timeout):
            raise BinaryInstallationError("Unable to enforce the Locker CLI download deadline")
        try:
            set_timeout(min(float(DOWNLOAD_READ_TIMEOUT), remaining_seconds))
        except (OSError, ValueError) as error:
            raise UpdateNetworkError("Unable to apply the Locker CLI download deadline") from error

    @staticmethod
    def _validate_response(
        response: requests.Response,
        requested_url: str,
        expected_size: Optional[int],
        maximum_size: int,
    ) -> None:
        if response.status_code != 200:
            if 300 <= response.status_code < 400:
                raise BinaryInstallationError(
                    "Locker CLI update channel redirects are not permitted"
                )
            if response.status_code in {408, 425, 429} or 500 <= response.status_code <= 599:
                raise UpdateNetworkError(
                    f"Locker CLI update channel returned transient HTTP {response.status_code}"
                )
            raise BinaryInstallationError(
                f"Locker CLI update channel returned HTTP {response.status_code}"
            )
        if response.url != requested_url:
            raise BinaryInstallationError(
                "Locker CLI update channel response URL changed unexpectedly"
            )
        declared = response.headers.get("Content-Length")
        if declared is None:
            return
        try:
            declared_size = int(declared)
        except ValueError as error:
            raise BinaryInstallationError(
                "Locker CLI update channel has an invalid Content-Length"
            ) from error
        if declared_size < 1 or declared_size > maximum_size:
            raise BinaryInstallationError("Locker CLI update channel Content-Length is invalid")
        if expected_size is not None and declared_size != expected_size:
            raise BinaryInstallationError(
                "Locker CLI update channel Content-Length does not match signed metadata"
            )

    def _remember(
        self,
        path: Path,
        kind: str,
        expected_identity: Optional[Tuple[int, int, int, int]] = None,
    ) -> Path:
        identity = self._file_identity(path)
        if identity is None or (expected_identity is not None and identity != expected_identity):
            raise BinaryInstallationError("Locker CLI binary changed while it was being resolved")
        self._resolved = path
        self._resolved_identity = identity
        self._resolved_kind = kind
        if kind != "managed":
            self._successful_check_at = None
        return path

    @staticmethod
    def _file_identity(path: Path) -> Optional[Tuple[int, int, int, int]]:
        if _is_link_or_reparse(path):
            return None
        try:
            info = path.stat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    @staticmethod
    def _validate_explicit(path: Path) -> Path:
        if not path.is_absolute():
            raise BinaryInstallationError(
                "Locker CLI binary_path and LOCKER_CLI_PATH must be absolute"
            )
        if _is_link_or_reparse(path):
            raise BinaryInstallationError(
                f"Locker CLI binary must not be a symbolic link or reparse point at {path}"
            )
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise BinaryInstallationError(f"Locker CLI binary was not found at {path}") from error
        if _is_link_or_reparse(resolved) or not resolved.is_file():
            raise BinaryInstallationError(f"Locker CLI binary was not found at {resolved}")
        if os.name != "nt" and not os.access(resolved, os.X_OK):
            raise BinaryInstallationError(f"Locker CLI binary is not executable at {resolved}")
        return resolved

    @staticmethod
    def _read_regular_file_bounded(
        path: Path,
        maximum_size: int,
    ) -> Optional[bytes]:
        descriptor: Optional[int] = None
        try:
            if _is_link_or_reparse(path):
                return None
            flags = os.O_RDONLY
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(str(path), flags)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size < 1 or info.st_size > maximum_size:
                return None
            chunks = []
            total = 0
            while True:
                chunk = os.read(
                    descriptor,
                    min(1 << 16, maximum_size + 1 - total),
                )
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum_size:
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
        except OSError:
            return None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @classmethod
    def _read_regular_file_with_identity(
        cls,
        path: Path,
        maximum_size: int,
    ) -> Optional[Tuple[bytes, Tuple[int, int, int, int]]]:
        descriptor: Optional[int] = None
        try:
            if _is_link_or_reparse(path):
                return None
            flags = os.O_RDONLY
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(str(path), flags)
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_size < 1
                or before.st_size > maximum_size
            ):
                return None
            chunks = []
            total = 0
            while True:
                chunk = os.read(
                    descriptor,
                    min(1 << 16, maximum_size + 1 - total),
                )
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum_size:
                    return None
                chunks.append(chunk)
            after = os.fstat(descriptor)
            before_identity = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
            )
            after_identity = (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
            )
            if before_identity != after_identity or total != before.st_size:
                return None
            if cls._file_identity(path) != after_identity:
                return None
            return b"".join(chunks), after_identity
        except OSError:
            return None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @classmethod
    def _write_atomic(
        cls,
        path: Path,
        content: bytes,
        *,
        executable: bool,
    ) -> None:
        temporary_path: Optional[Path] = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=str(path.parent),
            )
            temporary_path = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            if executable:
                cls._make_executable(temporary_path)
            os.replace(str(temporary_path), str(path))
            temporary_path = None
            cls._sync_directory(path.parent)
        except OSError as error:
            raise BinaryInstallationError("Unable to publish Locker CLI updater data") from error
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except FileNotFoundError:
                    pass

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if _is_link_or_reparse(path) or not path.is_dir():
                raise BinaryInstallationError("Locker CLI cache path is not a private directory")
            if os.name != "nt":
                get_effective_user_id = getattr(os, "geteuid", None)
                if not callable(get_effective_user_id):
                    raise BinaryInstallationError("Unable to determine the Locker CLI cache owner")
                effective_user_id = int(get_effective_user_id())
                before = path.lstat()
                if before.st_uid != effective_user_id:
                    raise BinaryInstallationError(
                        "Locker CLI cache directory has an unexpected owner"
                    )
                path.chmod(0o700)
                after = path.lstat()
                if after.st_uid != effective_user_id or stat.S_IMODE(after.st_mode) != 0o700:
                    raise BinaryInstallationError("Unable to secure the Locker CLI cache directory")
        except BinaryInstallationError:
            raise
        except OSError as error:
            raise BinaryInstallationError(
                "Unable to secure the Locker CLI cache directory"
            ) from error

    @staticmethod
    def _make_executable(path: Path) -> None:
        if os.name != "nt":
            path.chmod(0o700)

    @staticmethod
    def _sync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


__all__ = (
    "BinaryManager",
    "PlatformTarget",
    "current_platform",
    "platform_key",
)
