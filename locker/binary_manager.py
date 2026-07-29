"""Fail-closed Locker CLI discovery and signed managed updates.

An explicit ``binary_path`` or ``LOCKER_CLI_PATH`` is always used as-is after
local executable validation and never performs update-channel network I/O.
Otherwise the SDK checks Locker's signed latest channel on first managed use
and at most once per exact six-hour successful-check interval.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import mmap
import os
import platform
import re
import shutil
import stat
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Optional, Tuple, cast

import requests

from locker.error import BinaryInstallationError, CliRunError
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


def _raise_if_cancelled(cancel_event: Any) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CliRunError(
            "Locker SDK request was cancelled",
            should_retry=False,
            kind="cancelled",
        )


def _validate_cancel_event(cancel_event: Any) -> None:
    if cancel_event is not None and (
        not callable(getattr(cancel_event, "is_set", None))
        or not callable(getattr(cancel_event, "wait", None))
    ):
        raise ValueError("cancel_event must provide is_set() and wait(timeout)")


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
    def __init__(
        self,
        path: Path,
        timeout: float = LOCK_TIMEOUT,
        cancel_event: Any = None,
    ) -> None:
        self.path = path
        self.timeout = timeout
        self.cancel_event = cancel_event
        self._file: Optional[BinaryIO] = None

    def __enter__(self) -> "_FileLock":
        _raise_if_cancelled(self.cancel_event)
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
        try:
            while True:
                _raise_if_cancelled(self.cancel_event)
                try:
                    self._lock()
                    return self
                except (BlockingIOError, OSError) as error:
                    if time.monotonic() >= deadline:
                        raise BinaryInstallationError(
                            "Timed out waiting for the Locker CLI updater lock"
                        ) from error
                    wait = min(0.05, max(0.0, deadline - time.monotonic()))
                    if self.cancel_event is None:
                        time.sleep(wait)
                    elif self.cancel_event.wait(wait):
                        _raise_if_cancelled(self.cancel_event)
        except BaseException:
            assert self._file is not None
            self._file.close()
            self._file = None
            raise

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
        # One manager performs a release check as a short sequence of
        # dependent HTTPS requests (latest, manifest, artifact, signature).
        # Keep one Session so those requests reuse the same bounded connection
        # pool instead of paying for a fresh TCP/TLS handshake each time.
        self._http_session = requests.Session()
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

    def resolve(
        self,
        timeout: Optional[float] = None,
        *,
        cancel_event: Any = None,
    ) -> str:
        """Resolve a CLI, checking the signed channel when the interval is due."""

        _validate_cancel_event(cancel_event)
        _raise_if_cancelled(cancel_event)
        deadline = self._operation_deadline(timeout)
        if self.explicit_path is not None:
            resolved = self._resolve_external(self.explicit_path, "explicit")
            self._remaining_budget(deadline, cancel_event=cancel_event)
            return str(resolved)

        if self._can_reuse_managed_resolution():
            assert self._resolved is not None
            self._remaining_budget(deadline, cancel_event=cancel_event)
            return str(self._resolved)

        trust = self._configured_trust or load_release_trust()
        self._remaining_budget(deadline, cancel_event=cancel_event)
        return str(
            self._resolve_managed(
                trust,
                force=False,
                deadline=deadline,
                cancel_event=cancel_event,
            )
        )

    def install(
        self,
        timeout: Optional[float] = None,
        *,
        cancel_event: Any = None,
    ) -> str:
        """Force a signed latest check and atomically install when newer."""

        _validate_cancel_event(cancel_event)
        _raise_if_cancelled(cancel_event)
        deadline = self._operation_deadline(timeout)
        if self.explicit_path is not None:
            resolved = self._resolve_external(self.explicit_path, "explicit")
            self._remaining_budget(deadline, cancel_event=cancel_event)
            return str(resolved)
        trust = self._configured_trust or load_release_trust()
        self._remaining_budget(deadline, cancel_event=cancel_event)
        return str(
            self._resolve_managed(
                trust,
                force=True,
                deadline=deadline,
                cancel_event=cancel_event,
            )
        )

    def rebind_for_execution(
        self,
        binary_path: str | os.PathLike[Any],
        timeout: Optional[float] = None,
        *,
        cancel_event: Any = None,
    ) -> str:
        """Fail closed unless ``binary_path`` is still the trusted executable.

        Managed releases are cryptographically reverified immediately before
        each process launch. The ordinary resolution fast path intentionally
        uses file identity for performance, but identity metadata alone is not
        a trust proof: an in-place same-size write can restore its mtime.
        """

        _validate_cancel_event(cancel_event)
        _raise_if_cancelled(cancel_event)
        deadline = self._operation_deadline(timeout)
        requested = Path(binary_path)
        if self.explicit_path is not None:
            resolved = self._resolve_external(self.explicit_path, "explicit")
            if os.path.normcase(str(resolved)) != os.path.normcase(
                str(requested.resolve(strict=False))
            ):
                raise BinaryInstallationError(
                    "Locker CLI executable differs from the configured explicit path"
                )
            self._remaining_budget(deadline, cancel_event=cancel_event)
            return str(resolved)

        trust = self._configured_trust or load_release_trust()
        target = current_platform()
        self._remaining_budget(deadline, cancel_event=cancel_event)
        current = self._load_current_release(
            trust,
            target,
            deadline=deadline,
            cancel_event=cancel_event,
            verify_detached_artifact=False,
        )
        if current is None:
            raise BinaryInstallationError("Cached Locker CLI current release is unavailable")
        self._remaining_budget(deadline, cancel_event=cancel_event)
        if os.path.normcase(str(current.binary_path)) != os.path.normcase(
            str(requested.resolve(strict=False))
        ):
            raise BinaryInstallationError(
                "Locker CLI executable differs from the signed current release"
            )
        return str(
            self._remember(
                current.binary_path,
                "managed",
                current.binary_identity,
            )
        )

    @staticmethod
    def _operation_deadline(timeout: Optional[float]) -> Optional[float]:
        if timeout is None:
            return None
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be positive")
        return time.monotonic() + float(timeout)

    @staticmethod
    def _remaining_budget(
        deadline: Optional[float],
        maximum: Optional[float] = None,
        *,
        cancel_event: Any = None,
    ) -> float:
        _raise_if_cancelled(cancel_event)
        remaining = maximum
        if deadline is not None:
            operation_remaining = deadline - time.monotonic()
            if operation_remaining <= 0:
                raise UpdateNetworkError("Locker CLI resolution exceeded its total timeout budget")
            remaining = (
                operation_remaining if remaining is None else min(remaining, operation_remaining)
            )
        if remaining is None:
            return float("inf")
        return remaining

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

    def _resolve_managed(
        self,
        trust: ReleaseTrust,
        *,
        force: bool,
        deadline: Optional[float],
        cancel_event: Any,
    ) -> Path:
        target = current_platform()
        for directory in self._managed_cache_directories:
            _raise_if_cancelled(cancel_event)
            self._ensure_private_directory(directory)
        self._ensure_private_directory(self._bin_root)
        self._ensure_private_directory(self._releases_root)
        lock_timeout = self._remaining_budget(
            deadline,
            float(LOCK_TIMEOUT),
            cancel_event=cancel_event,
        )
        with _FileLock(
            self.cache_root / ".locker-cli-update.lock",
            timeout=lock_timeout,
            cancel_event=cancel_event,
        ):
            self._remaining_budget(deadline, cancel_event=cancel_event)
            current = self._load_current_release(
                trust,
                target,
                deadline=deadline,
                cancel_event=cancel_event,
                verify_detached_artifact=True,
            )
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
                self._remaining_budget(deadline, cancel_event=cancel_event)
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
                    deadline,
                    cancel_event,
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
                self._remaining_budget(deadline, cancel_event=cancel_event)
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
            self._remaining_budget(deadline, cancel_event=cancel_event)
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
        deadline: Optional[float],
        cancel_event: Any,
    ) -> _VerifiedRelease:
        latest_url = self._channel_url(trust, "latest.json")
        latest_bytes = self._download_bytes(
            latest_url,
            maximum_size=MAX_LATEST_BYTES,
            expected_size=None,
            subject="Locker CLI latest metadata",
            deadline=deadline,
            cancel_event=cancel_event,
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
            deadline=deadline,
            cancel_event=cancel_event,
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
            deadline=deadline,
            cancel_event=cancel_event,
        )
        signature = self._download_bytes(
            self._channel_url(trust, artifact.signature_path),
            maximum_size=SIGNATURE_BYTES,
            expected_size=SIGNATURE_BYTES,
            subject="Locker CLI artifact signature",
            deadline=deadline,
            cancel_event=cancel_event,
        )
        self._remaining_budget(deadline, cancel_event=cancel_event)
        self._verify_artifact(binary, signature, artifact, trust)
        self._remaining_budget(deadline, cancel_event=cancel_event)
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
        *,
        deadline: Optional[float] = None,
        cancel_event: Any = None,
        verify_detached_artifact: bool = True,
    ) -> Optional[_VerifiedRelease]:
        self._remaining_budget(deadline, cancel_event=cancel_event)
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
            deadline=deadline,
            cancel_event=cancel_event,
            verify_detached_artifact=verify_detached_artifact,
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
        *,
        deadline: Optional[float] = None,
        cancel_event: Any = None,
        verify_detached_artifact: bool = True,
    ) -> _VerifiedRelease:
        self._remaining_budget(deadline, cancel_event=cancel_event)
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
        signature = self._read_regular_file_bounded(
            signature_path,
            SIGNATURE_BYTES,
        )
        if signature is None or len(signature) != SIGNATURE_BYTES:
            raise BinaryInstallationError("Cached Locker CLI artifact is unavailable")
        binary_identity = self._verify_binary_file_with_identity(
            binary_path,
            artifact,
            trust,
            signature,
            verify_detached_artifact=verify_detached_artifact,
            deadline=deadline,
            cancel_event=cancel_event,
        )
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
        deadline: Optional[float] = None,
        cancel_event: Any = None,
    ) -> bytes:
        _raise_if_cancelled(cancel_event)
        started = time.monotonic()
        download_deadline = started + DOWNLOAD_TOTAL_TIMEOUT
        if deadline is not None:
            download_deadline = min(download_deadline, deadline)
        try:
            remaining = download_deadline - started
            if remaining <= 0:
                raise UpdateNetworkError(f"{subject} download exceeded its absolute deadline")
            response = self._http_session.get(
                url,
                stream=True,
                allow_redirects=False,
                timeout=(
                    min(float(DOWNLOAD_CONNECT_TIMEOUT), remaining),
                    min(float(DOWNLOAD_READ_TIMEOUT), remaining),
                ),
            )
            _raise_if_cancelled(cancel_event)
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
                    _raise_if_cancelled(cancel_event)
                    remaining = download_deadline - time.monotonic()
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
    def _verify_binary_file_with_identity(
        cls,
        path: Path,
        artifact: Artifact,
        trust: ReleaseTrust,
        signature: bytes,
        *,
        verify_detached_artifact: bool,
        deadline: Optional[float],
        cancel_event: Any,
    ) -> Tuple[int, int, int, int]:
        """Stream-verify one cached executable without retaining its contents.

        The signed manifest authenticates the expected SHA-256 and size. A
        detached Ed25519 verification is additionally performed when loading a
        cache/release, using a read-only mapping so even a maximum-size artifact
        does not create a second Python heap copy. The per-execution hot path
        verifies the signed manifest plus streamed digest and header.
        """

        descriptor: Optional[int] = None
        try:
            cls._remaining_budget(deadline, cancel_event=cancel_event)
            if _is_link_or_reparse(path):
                raise BinaryInstallationError("Cached Locker CLI artifact is unavailable")
            flags = os.O_RDONLY
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(str(path), flags)
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_size != artifact.size
                or before.st_size < 1
                or before.st_size > MAX_BINARY_BYTES
            ):
                raise BinaryInstallationError(
                    "Cached Locker CLI artifact checksum or size verification failed"
                )
            cls._verify_binary_descriptor_header(
                descriptor,
                before.st_size,
                artifact,
            )
            os.lseek(descriptor, 0, os.SEEK_SET)
            digest = hashlib.sha256()
            total = 0
            while True:
                cls._remaining_budget(deadline, cancel_event=cancel_event)
                chunk = os.read(
                    descriptor,
                    min(1 << 16, MAX_BINARY_BYTES + 1 - total),
                )
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BINARY_BYTES:
                    raise BinaryInstallationError(
                        "Cached Locker CLI artifact exceeds the size limit"
                    )
                digest.update(chunk)
            if total != artifact.size or not hmac.compare_digest(
                digest.hexdigest(), artifact.sha256
            ):
                raise BinaryInstallationError(
                    "Cached Locker CLI artifact checksum or size verification failed"
                )

            if verify_detached_artifact:
                cls._remaining_budget(deadline, cancel_event=cancel_event)
                with mmap.mmap(
                    descriptor,
                    length=0,
                    access=mmap.ACCESS_READ,
                ) as mapped_binary:
                    verify_detached_signature(
                        cast(Any, mapped_binary),
                        signature,
                        trust,
                    )
                cls._remaining_budget(deadline, cancel_event=cancel_event)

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
                raise BinaryInstallationError(
                    "Cached Locker CLI artifact changed during verification"
                )
            if cls._file_identity(path) != after_identity:
                raise BinaryInstallationError(
                    "Cached Locker CLI artifact changed during verification"
                )
            return after_identity
        except BinaryInstallationError:
            raise
        except (OSError, ValueError) as verification_error:
            raise BinaryInstallationError(
                "Cached Locker CLI artifact is unavailable"
            ) from verification_error
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _verify_binary_descriptor_header(
        descriptor: int,
        size: int,
        artifact: Artifact,
    ) -> None:
        def read_at(offset: int, length: int) -> bytes:
            os.lseek(descriptor, offset, os.SEEK_SET)
            return os.read(descriptor, length)

        prefix = read_at(0, min(64, size))
        valid = False
        if artifact.operating_system == "linux" and artifact.architecture in {
            "amd64",
            "arm64",
        }:
            expected_machine = 0x3E if artifact.architecture == "amd64" else 0xB7
            valid = (
                len(prefix) >= 20
                and prefix[:4] == b"\x7fELF"
                and prefix[4] == 2
                and prefix[5] == 1
                and struct.unpack_from("<H", prefix, 18)[0] == expected_machine
            )
        elif artifact.operating_system == "darwin" and artifact.architecture in {
            "amd64",
            "arm64",
        }:
            expected_cpu = 0x01000007 if artifact.architecture == "amd64" else 0x0100000C
            if len(prefix) >= 8 and prefix[:4] in {
                b"\xcf\xfa\xed\xfe",
                b"\xfe\xed\xfa\xcf",
            }:
                endian = "<" if prefix[:4] == b"\xcf\xfa\xed\xfe" else ">"
                valid = struct.unpack_from(f"{endian}I", prefix, 4)[0] == expected_cpu
        elif artifact.operating_system == "windows" and artifact.architecture == "amd64":
            if len(prefix) >= 0x40 and prefix[:2] == b"MZ":
                pe_offset = struct.unpack_from("<I", prefix, 0x3C)[0]
                if pe_offset <= size - 6:
                    pe_header = read_at(pe_offset, 6)
                    valid = (
                        len(pe_header) == 6
                        and pe_header[:4] == b"PE\0\0"
                        and struct.unpack_from("<H", pe_header, 4)[0] == 0x8664
                    )
        if not valid:
            raise BinaryInstallationError(
                "Cached Locker CLI artifact executable header does not match "
                f"{artifact.operating_system}/{artifact.architecture}"
            )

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
            # Avoid a no-op chmod: on POSIX it can still advance ctime and make
            # the adapter correctly suspect that the executable changed
            # between capability negotiation and the operation.
            if stat.S_IMODE(path.stat().st_mode) != 0o700:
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
