"""Fail-closed release verification for the Locker Python SDK."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import tomllib

SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)
BASE64URL_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_JSON_BYTES = 1 << 20
MAX_LICENSE_BYTES = 1 << 16
MAX_ARTIFACT_BYTES = 128 << 20
TRUST_FIELDS = frozenset(
    {
        "base_url",
        "check_interval_seconds",
        "key_id",
        "public_key",
        "schema_version",
    }
)
EXPECTED_LICENSE = "Apache-2.0"
LICENSE_MARKERS = ("Apache License", "Version 2.0")


class VerificationError(RuntimeError):
    """Raised when release inputs are not safe to publish."""


def _reject_duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VerificationError(f"JSON object contains duplicate field {key!r}")
        result[key] = value
    return result


def _read_regular_bytes(path: Path, maximum: int, label: str) -> bytes:
    try:
        info = path.lstat()
    except OSError as error:
        raise VerificationError(f"{label} is unavailable: {path}") from error
    if path.is_symlink() or not path.is_file():
        raise VerificationError(f"{label} must be a regular non-symlink file: {path}")
    if info.st_size < 1 or info.st_size > maximum:
        raise VerificationError(f"{label} has an invalid size: {path}")
    try:
        return path.read_bytes()
    except OSError as error:
        raise VerificationError(f"cannot read {label}: {path}") from error


def _read_json(path: Path, fields: frozenset[str], label: str) -> dict[str, Any]:
    raw = _read_regular_bytes(path, MAX_JSON_BYTES, label)
    try:
        text = raw.decode("utf-8", errors="strict")
        value = json.loads(text, object_pairs_hook=_reject_duplicate_fields)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError(f"{label} is not strict UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise VerificationError(f"{label} must be a JSON object")
    if frozenset(value) != fields:
        raise VerificationError(f"{label} fields do not match the release contract")
    return value


def _require_nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise VerificationError(f"{label} must be a nonempty trimmed string")
    return value


def _validate_release_trust(
    trust: dict[str, Any],
    independent_public_key: str,
) -> None:
    if (
        trust.get("schema_version") != 2
        or trust.get("base_url") != "https://files.locker.io/cli/releases/"
        or trust.get("key_id") != "locker-cli-release-v1"
        or trust.get("check_interval_seconds") != 21_600
    ):
        raise VerificationError("Locker CLI release trust metadata is invalid")
    embedded = _require_nonempty_string(
        trust.get("public_key"),
        "embedded Locker CLI release public key",
    )
    independent = _require_nonempty_string(
        independent_public_key,
        "protected LOCKER_CLI_RELEASE_PUBLIC_KEY",
    )
    if not hmac.compare_digest(embedded, independent):
        raise VerificationError("embedded Locker CLI release key does not match the protected key")
    if not BASE64URL_PATTERN.fullmatch(embedded) or "=" in embedded:
        raise VerificationError("Locker CLI release public key encoding is invalid")
    try:
        decoded = base64.urlsafe_b64decode(embedded + ("=" * (-len(embedded) % 4)))
    except (ValueError, TypeError) as error:
        raise VerificationError("Locker CLI release public key encoding is invalid") from error
    if (
        len(decoded) != 32
        or base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != embedded
    ):
        raise VerificationError("Locker CLI release public key is not canonical")


def _validate_license(root: Path, metadata_license: Any, project: dict[str, Any]) -> bytes:
    license_name = _require_nonempty_string(metadata_license, "package license metadata")
    if license_name != EXPECTED_LICENSE:
        raise VerificationError(f"package license metadata must be {EXPECTED_LICENSE}")
    project_license = project.get("license")
    if not isinstance(project_license, str) or project_license.strip() != license_name:
        raise VerificationError(
            "pyproject.toml project.license must equal locker/__about__.json license"
        )
    license_bytes = _read_regular_bytes(
        root / "LICENSE",
        MAX_LICENSE_BYTES,
        "LICENSE",
    )
    try:
        license_text = license_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise VerificationError("LICENSE must be UTF-8 text") from error
    if not license_text.strip():
        raise VerificationError("LICENSE must not be empty")
    if any(marker.casefold() not in license_text.casefold() for marker in LICENSE_MARKERS):
        raise VerificationError("LICENSE content is inconsistent with package license metadata")
    manifest = _read_regular_bytes(
        root / "MANIFEST.in",
        MAX_LICENSE_BYTES,
        "MANIFEST.in",
    ).decode("utf-8", errors="strict")
    lines = {line.strip() for line in manifest.splitlines()}
    if "include LICENSE" not in lines:
        raise VerificationError("MANIFEST.in must include LICENSE")
    return license_bytes


def _safe_archive_name(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise VerificationError(f"release artifact contains unsafe path {name!r}")
    return path


def _verify_wheel(
    wheel: Path,
    about: dict[str, Any],
    trust_bytes: bytes,
    license_bytes: bytes,
) -> None:
    if wheel.stat().st_size > MAX_ARTIFACT_BYTES:
        raise VerificationError("wheel exceeds the release artifact size limit")
    try:
        with zipfile.ZipFile(wheel) as archive:
            members = archive.infolist()
            if sum(member.file_size for member in members) > MAX_ARTIFACT_BYTES:
                raise VerificationError("expanded wheel exceeds the size limit")
            names = [_safe_archive_name(member.filename).as_posix() for member in members]
            if len(names) != len(set(names)):
                raise VerificationError("wheel contains duplicate paths")
            about_name = "locker/__about__.json"
            trust_name = "locker/locker-cli-release.json"
            license_names = [
                name
                for name in names
                if name.endswith(".dist-info/licenses/LICENSE")
                or name.endswith(".dist-info/LICENSE")
            ]
            if about_name not in names or trust_name not in names or len(license_names) != 1:
                raise VerificationError("wheel is missing release metadata, trust root, or LICENSE")
            bundled_about = json.loads(
                archive.read(about_name).decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_fields,
            )
            if bundled_about != about:
                raise VerificationError("wheel release metadata differs from source")
            if archive.read(trust_name) != trust_bytes:
                raise VerificationError("wheel release trust differs from source")
            if archive.read(license_names[0]) != license_bytes:
                raise VerificationError("wheel LICENSE differs from source")
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError(f"cannot verify wheel {wheel.name}") from error


def _verify_sdist(
    sdist: Path,
    about: dict[str, Any],
    trust_bytes: bytes,
    license_bytes: bytes,
) -> None:
    if sdist.stat().st_size > MAX_ARTIFACT_BYTES:
        raise VerificationError("sdist exceeds the release artifact size limit")
    try:
        with tarfile.open(sdist, mode="r:gz") as archive:
            members = archive.getmembers()
            if sum(member.size for member in members) > MAX_ARTIFACT_BYTES:
                raise VerificationError("expanded sdist exceeds the size limit")
            names = [_safe_archive_name(member.name).as_posix() for member in members]
            if len(names) != len(set(names)):
                raise VerificationError("sdist contains duplicate paths")
            about_members = [
                member
                for member in members
                if member.isfile() and member.name.endswith("/locker/__about__.json")
            ]
            trust_members = [
                member
                for member in members
                if member.isfile() and member.name.endswith("/locker/locker-cli-release.json")
            ]
            license_members = [
                member
                for member in members
                if member.isfile()
                and PurePosixPath(member.name).name == "LICENSE"
                and len(PurePosixPath(member.name).parts) == 2
            ]
            if len(about_members) != 1 or len(trust_members) != 1 or len(license_members) != 1:
                raise VerificationError("sdist is missing release metadata, trust root, or LICENSE")
            about_file = archive.extractfile(about_members[0])
            trust_file = archive.extractfile(trust_members[0])
            license_file = archive.extractfile(license_members[0])
            if about_file is None or trust_file is None or license_file is None:
                raise VerificationError("sdist release files are unreadable")
            bundled_about = json.loads(
                about_file.read().decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_fields,
            )
            if bundled_about != about:
                raise VerificationError("sdist release metadata differs from source")
            if trust_file.read() != trust_bytes:
                raise VerificationError("sdist release trust differs from source")
            if license_file.read() != license_bytes:
                raise VerificationError("sdist LICENSE differs from source")
    except (
        OSError,
        tarfile.TarError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as error:
        raise VerificationError(f"cannot verify sdist {sdist.name}") from error


def _verify_artifacts(
    artifact_directory: Path,
    version: str,
    about: dict[str, Any],
    trust_bytes: bytes,
    license_bytes: bytes,
) -> None:
    try:
        entries = list(artifact_directory.iterdir())
    except OSError as error:
        raise VerificationError("release artifact directory is unavailable") from error
    if any(entry.is_symlink() or not entry.is_file() for entry in entries):
        raise VerificationError("release artifact directory must contain regular files only")
    wheels = [entry for entry in entries if entry.suffix == ".whl"]
    sdists = [entry for entry in entries if entry.name.endswith(".tar.gz")]
    if len(entries) != 2 or len(wheels) != 1 or len(sdists) != 1:
        raise VerificationError("release must contain exactly one wheel and one sdist")
    if (
        wheels[0].name != f"lockersm-{version}-py3-none-any.whl"
        or sdists[0].name != f"lockersm-{version}.tar.gz"
    ):
        raise VerificationError("release artifact filenames are not canonical")
    _verify_wheel(wheels[0], about, trust_bytes, license_bytes)
    _verify_sdist(sdists[0], about, trust_bytes, license_bytes)


def verify_release(
    root: Path,
    tag: str,
    independent_public_key: str,
    artifact_directory: Path | None = None,
) -> None:
    root = root.resolve(strict=True)
    if not SEMVER_PATTERN.fullmatch(tag):
        raise VerificationError("release tag is not strict SemVer")

    about = _read_json(
        root / "locker" / "__about__.json",
        frozenset(
            {
                "author",
                "copyright",
                "license",
                "version",
            }
        ),
        "locker/__about__.json",
    )
    version = _require_nonempty_string(about.get("version"), "package version")
    if version != tag:
        raise VerificationError("release tag must exactly equal the package version")

    try:
        pyproject = tomllib.loads(
            _read_regular_bytes(
                root / "pyproject.toml",
                MAX_JSON_BYTES,
                "pyproject.toml",
            ).decode("utf-8", errors="strict")
        )
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise VerificationError("pyproject.toml is invalid") from error
    project = pyproject.get("project")
    if not isinstance(project, dict) or project.get("name") != "lockersm":
        raise VerificationError("pyproject.toml project identity is invalid")
    dynamic = project.get("dynamic")
    if not isinstance(dynamic, list) or "version" not in dynamic:
        raise VerificationError("pyproject.toml must source its version from package metadata")
    license_bytes = _validate_license(root, about.get("license"), project)

    trust_path = root / "locker" / "locker-cli-release.json"
    trust = _read_json(
        trust_path,
        TRUST_FIELDS,
        "Locker CLI release trust",
    )
    _validate_release_trust(trust, independent_public_key)
    trust_bytes = _read_regular_bytes(
        trust_path,
        MAX_JSON_BYTES,
        "Locker CLI release trust",
    )

    if artifact_directory is not None:
        _verify_artifacts(
            artifact_directory,
            version,
            about,
            trust_bytes,
            license_bytes,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument("--tag", default=os.environ.get("CI_COMMIT_TAG", ""))
    parser.add_argument(
        "--release-public-key",
        default=os.environ.get("LOCKER_CLI_RELEASE_PUBLIC_KEY", ""),
    )
    parser.add_argument("--artifact-dir", type=Path)
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        verify_release(
            arguments.root,
            arguments.tag,
            arguments.release_public_key,
            arguments.artifact_dir,
        )
    except VerificationError as error:
        print(f"release verification failed: {error}", file=sys.stderr)
        return 1
    print(f"release verification passed for lockersm {arguments.tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
