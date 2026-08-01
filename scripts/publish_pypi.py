"""Publish Locker SDK artifacts to PyPI with retry-safe hash reconciliation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

PACKAGE_NAME = "lockersm"
DEFAULT_JSON_BASE = "https://pypi.org/pypi"
PYPI_UPLOAD_URL = "https://upload.pypi.org/legacy/"
# PyPI serves its JSON API from a CDN, so a fresh upload stays invisible
# there for far longer than it takes twine to return. Back off quickly at
# first, then poll every 30s for roughly eight minutes in total.
DEFAULT_RECONCILE_DELAYS: tuple[float, ...] = (0, 2, 4, 8, 15) + (30,) * 15
MAX_RESPONSE_BYTES = 8 << 20
VERSION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


class PublishError(RuntimeError):
    """The PyPI release cannot be published or reconciled safely."""


class TransientPublishError(PublishError):
    """A temporary PyPI transport failure that may be retried."""


def local_artifacts(directory: Path, version: str) -> dict[str, tuple[Path, str]]:
    if VERSION_PATTERN.fullmatch(version) is None:
        raise PublishError("release version must be canonical MAJOR.MINOR.PATCH")
    expected = {
        f"{PACKAGE_NAME}-{version}-py3-none-any.whl",
        f"{PACKAGE_NAME}-{version}.tar.gz",
    }
    try:
        entries = list(directory.iterdir())
    except OSError as error:
        raise PublishError("release artifact directory is unavailable") from error
    if any(entry.is_symlink() or not entry.is_file() for entry in entries):
        raise PublishError("release artifact directory must contain regular files only")
    if {entry.name for entry in entries} != expected:
        raise PublishError("release artifact filenames are not canonical")

    result: dict[str, tuple[Path, str]] = {}
    for entry in entries:
        digest = hashlib.sha256()
        try:
            with entry.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
        except OSError as error:
            raise PublishError(f"cannot hash release artifact {entry.name}") from error
        result[entry.name] = (entry, digest.hexdigest())
    return result


def _read_response(response: Any) -> bytes:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise PublishError("PyPI JSON response exceeds the size limit")
    return raw


def fetch_release(
    json_base: str,
    version: str,
    *,
    opener: Any = urllib.request.urlopen,
) -> Mapping[str, Any] | None:
    if json_base != DEFAULT_JSON_BASE:
        raise PublishError("PyPI release reconciliation endpoint is not trusted")
    url = (
        f"{json_base.rstrip('/')}/"
        f"{urllib.parse.quote(PACKAGE_NAME, safe='')}/"
        f"{urllib.parse.quote(version, safe='')}/json"
    )
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "locker-python-sdk-release/1"},
        method="GET",
    )
    try:
        with opener(request, timeout=20) as response:
            raw = _read_response(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        if error.code == 429 or error.code >= 500:
            raise TransientPublishError(
                f"PyPI JSON request failed with HTTP {error.code}"
            ) from error
        raise PublishError(f"PyPI JSON request failed with HTTP {error.code}") from error
    except (OSError, urllib.error.URLError) as error:
        raise TransientPublishError("PyPI JSON request failed") from error
    try:
        value = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PublishError("PyPI returned invalid JSON") from error
    if not isinstance(value, Mapping):
        raise PublishError("PyPI returned an invalid release document")
    return value


def missing_artifacts(
    remote: Mapping[str, Any] | None,
    local: Mapping[str, tuple[Path, str]],
    version: str,
) -> list[Path]:
    if remote is None:
        return [local[name][0] for name in sorted(local)]
    info = remote.get("info")
    urls = remote.get("urls")
    if (
        not isinstance(info, Mapping)
        or info.get("name") != PACKAGE_NAME
        or info.get("version") != version
        or not isinstance(urls, list)
    ):
        raise PublishError("PyPI release identity is invalid")

    remote_hashes: dict[str, str] = {}
    for item in urls:
        if not isinstance(item, Mapping):
            raise PublishError("PyPI release file metadata is invalid")
        filename = item.get("filename")
        digests = item.get("digests")
        digest = digests.get("sha256") if isinstance(digests, Mapping) else None
        if (
            not isinstance(filename, str)
            or filename in remote_hashes
            or not isinstance(digest, str)
        ):
            raise PublishError("PyPI release file metadata is invalid")
        remote_hashes[filename] = digest

    unexpected = set(remote_hashes).difference(local)
    if unexpected:
        raise PublishError("PyPI release contains unexpected distribution files")
    for filename, remote_digest in remote_hashes.items():
        if remote_digest != local[filename][1]:
            raise PublishError(f"PyPI artifact hash differs for {filename}")
    return [local[filename][0] for filename in sorted(set(local).difference(remote_hashes))]


def _upload(paths: Sequence[Path]) -> int:
    command = [
        sys.executable,
        "-m",
        "twine",
        "upload",
        "--non-interactive",
        "--disable-progress-bar",
        "--repository-url",
        PYPI_UPLOAD_URL,
        *(str(path) for path in paths),
    ]
    return subprocess.run(command, check=False).returncode


def publish(
    artifact_directory: Path,
    version: str,
    json_base: str,
    *,
    delays: Sequence[float] = DEFAULT_RECONCILE_DELAYS,
) -> None:
    local = local_artifacts(artifact_directory, version)
    remote = fetch_release(json_base, version)
    pending = missing_artifacts(remote, local, version)
    if not pending:
        print(f"PyPI already contains the exact lockersm {version} artifacts")
        return

    upload_status = _upload(pending)
    last_error: PublishError | None = None
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            remote = fetch_release(json_base, version)
            last_error = None
            if remote is not None and not missing_artifacts(remote, local, version):
                print(f"published and verified lockersm {version} on PyPI")
                return
        except TransientPublishError as error:
            last_error = error
            continue
    if last_error is not None:
        raise last_error
    if upload_status != 0:
        raise PublishError(f"twine upload failed with exit status {upload_status}")
    raise PublishError("PyPI did not expose the complete release before the retry limit")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument(
        "--version",
        default=os.environ.get("LOCKER_SDK_VERSION", ""),
    )
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        publish(
            arguments.artifact_dir,
            arguments.version,
            DEFAULT_JSON_BASE,
        )
    except PublishError as error:
        print(f"release publish error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
