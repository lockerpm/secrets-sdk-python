"""Fail-closed release verification for the Locker Python SDK."""

from __future__ import annotations

import argparse
import base64
import csv
import datetime
import email.policy
import hashlib
import hmac
import io
import json
import os
import re
import stat
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Any

import tomllib
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

RELEASE_TAG_PATTERN = re.compile(
    r"^v(?P<version>(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))$"
)
COMMIT_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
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
ARCHIVE_TEMPLATE = {
    "node": "$Format:%H$",
    "node-date": "$Format:%cI$",
    "describe-name": "$Format:%(describe:tags=true,match=v[0-9]*.[0-9]*.[0-9]*)$",
}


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
    try:
        manifest = _read_regular_bytes(
            root / "MANIFEST.in",
            MAX_LICENSE_BYTES,
            "MANIFEST.in",
        ).decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise VerificationError("MANIFEST.in must be UTF-8 text") from error
    lines = {line.strip() for line in manifest.splitlines()}
    if "include LICENSE" not in lines:
        raise VerificationError("MANIFEST.in must include LICENSE")
    return license_bytes


def _validate_scm_archive_contract(root: Path) -> None:
    try:
        attributes = _read_regular_bytes(
            root / ".gitattributes",
            MAX_LICENSE_BYTES,
            ".gitattributes",
        ).decode("utf-8", errors="strict")
        archival = _read_regular_bytes(
            root / ".git_archival.txt",
            MAX_LICENSE_BYTES,
            ".git_archival.txt",
        ).decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise VerificationError("setuptools-scm archive metadata must be UTF-8") from error

    attribute_lines = [
        line.strip()
        for line in attributes.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    archive_rules = [
        line for line in attribute_lines if line.split(maxsplit=1)[0] == ".git_archival.txt"
    ]
    if archive_rules != [".git_archival.txt export-subst"]:
        raise VerificationError(".gitattributes must export-substitute .git_archival.txt")

    fields: dict[str, str] = {}
    for line in archival.splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(": ")
        if not separator or key in fields:
            raise VerificationError(".git_archival.txt fields are invalid")
        fields[key] = value
    if set(fields) != set(ARCHIVE_TEMPLATE):
        raise VerificationError(".git_archival.txt fields are invalid")
    if fields == ARCHIVE_TEMPLATE:
        return
    if any("$Format:" in value for value in fields.values()):
        raise VerificationError(".git_archival.txt is only partially substituted")
    if COMMIT_PATTERN.fullmatch(fields["node"]) is None:
        raise VerificationError(".git_archival.txt commit is invalid")
    try:
        archived_at = datetime.datetime.fromisoformat(fields["node-date"].replace("Z", "+00:00"))
    except ValueError as error:
        raise VerificationError(".git_archival.txt commit date is invalid") from error
    if archived_at.tzinfo is None:
        raise VerificationError(".git_archival.txt commit date requires a timezone")
    if RELEASE_TAG_PATTERN.fullmatch(fields["describe-name"]) is None:
        raise VerificationError(".git_archival.txt tag description is invalid")


def _safe_archive_name(name: str) -> PurePosixPath:
    if not name or "\\" in name or "\x00" in name:
        raise VerificationError(f"release artifact contains unsafe path {name!r}")
    normalized = name[:-1] if name.endswith("/") else name
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != normalized
    ):
        raise VerificationError(f"release artifact contains unsafe path {name!r}")
    return path


def _canonical_requirements(values: Any, label: str) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise VerificationError(f"{label} must be a list of requirement strings")
    try:
        canonical = [str(Requirement(value)) for value in values]
    except InvalidRequirement as error:
        raise VerificationError(f"{label} contains an invalid requirement") from error
    if len(canonical) != len(set(canonical)):
        raise VerificationError(f"{label} contains duplicate requirements")
    return sorted(canonical)


def _validate_core_metadata(
    raw: bytes,
    version: str,
    label: str,
    project: dict[str, Any],
) -> None:
    try:
        message = BytesParser(policy=email.policy.default).parsebytes(raw)
    except (TypeError, ValueError) as error:
        raise VerificationError(f"{label} is invalid") from error
    expected = {
        "Name": "lockersm",
        "Version": version,
        "License-Expression": EXPECTED_LICENSE,
    }
    for field, value in expected.items():
        values = message.get_all(field, [])
        if values != [value]:
            raise VerificationError(f"{label} {field} is invalid")
    requires_python = project.get("requires-python")
    actual_python = message.get_all("Requires-Python", [])
    if not isinstance(requires_python, str) or len(actual_python) != 1:
        raise VerificationError(f"{label} Requires-Python is invalid")
    try:
        if str(SpecifierSet(actual_python[0])) != str(SpecifierSet(requires_python)):
            raise VerificationError(f"{label} Requires-Python differs from pyproject.toml")
    except InvalidSpecifier as error:
        raise VerificationError(f"{label} Requires-Python is invalid") from error
    expected_dependencies = _canonical_requirements(
        project.get("dependencies"),
        "pyproject.toml dependencies",
    )
    actual_dependencies = _canonical_requirements(
        message.get_all("Requires-Dist", []),
        f"{label} Requires-Dist",
    )
    if actual_dependencies != expected_dependencies:
        raise VerificationError(f"{label} Requires-Dist differs from pyproject.toml")


def _validate_wheel_metadata(raw: bytes, label: str) -> None:
    try:
        message = BytesParser(policy=email.policy.default).parsebytes(raw)
    except (TypeError, ValueError) as error:
        raise VerificationError(f"{label} is invalid") from error
    expected = {
        "Wheel-Version": "1.0",
        "Root-Is-Purelib": "true",
        "Tag": "py3-none-any",
    }
    for field, value in expected.items():
        if message.get_all(field, []) != [value]:
            raise VerificationError(f"{label} {field} is invalid")


def _validate_wheel_record(
    raw: bytes,
    files: dict[str, bytes],
    record_name: str,
) -> None:
    try:
        text = raw.decode("utf-8", errors="strict")
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except (UnicodeDecodeError, csv.Error) as error:
        raise VerificationError("wheel RECORD is invalid") from error
    records: dict[str, tuple[str, str]] = {}
    for row in rows:
        if len(row) != 3:
            raise VerificationError("wheel RECORD row is invalid")
        name = _safe_archive_name(row[0]).as_posix()
        if name in records:
            raise VerificationError("wheel RECORD contains duplicate paths")
        records[name] = (row[1], row[2])
    if set(records) != set(files):
        raise VerificationError("wheel RECORD does not cover every wheel file")

    for name, data in files.items():
        digest, size = records[name]
        if name == record_name:
            if digest or size:
                raise VerificationError("wheel RECORD must not hash itself")
            continue
        encoded_digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
        expected_digest = f"sha256={encoded_digest.decode('ascii')}"
        if digest != expected_digest or size != str(len(data)):
            raise VerificationError(f"wheel RECORD integrity differs for {name}")


def _validate_generated_version(raw: bytes, version: str, label: str) -> None:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise VerificationError(f"{label} is not UTF-8") from error
    matches = re.findall(
        r"(?m)^__version__(?:\s*:\s*[^=]+)?\s*=\s*(?:version\s*=\s*)?"
        r"['\"]([^'\"]+)['\"]\s*$",
        text,
    )
    if matches != [version]:
        raise VerificationError(f"{label} does not contain the exact release version")


def _verify_wheel(
    wheel: Path,
    version: str,
    about: dict[str, Any],
    trust_bytes: bytes,
    license_bytes: bytes,
    project: dict[str, Any],
) -> None:
    if wheel.stat().st_size > MAX_ARTIFACT_BYTES:
        raise VerificationError("wheel exceeds the release artifact size limit")
    try:
        with zipfile.ZipFile(wheel) as archive:
            members = archive.infolist()
            if sum(member.file_size for member in members) > MAX_ARTIFACT_BYTES:
                raise VerificationError("expanded wheel exceeds the size limit")
            if any(
                member.flag_bits & 0x1 or stat.S_ISLNK(member.external_attr >> 16)
                for member in members
            ):
                raise VerificationError("wheel contains an encrypted or linked member")
            names = [_safe_archive_name(member.filename).as_posix() for member in members]
            if len(names) != len(set(names)):
                raise VerificationError("wheel contains duplicate paths")
            files = {
                name: archive.read(member)
                for member, name in zip(members, names, strict=True)
                if not member.is_dir()
            }
            about_name = "locker/__about__.json"
            trust_name = "locker/locker-cli-release.json"
            version_name = "locker/_version.py"
            dist_info = f"lockersm-{version}.dist-info"
            metadata_name = f"{dist_info}/METADATA"
            wheel_name = f"{dist_info}/WHEEL"
            record_name = f"{dist_info}/RECORD"
            license_names = [
                name
                for name in names
                if name == f"{dist_info}/licenses/LICENSE" or name == f"{dist_info}/LICENSE"
            ]
            required = {
                about_name,
                trust_name,
                version_name,
                metadata_name,
                wheel_name,
                record_name,
            }
            if not required.issubset(names) or len(license_names) != 1:
                raise VerificationError(
                    "wheel is missing package metadata, release metadata, trust root, or LICENSE"
                )
            bundled_about = json.loads(
                files[about_name].decode("utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_fields,
            )
            if bundled_about != about:
                raise VerificationError("wheel release metadata differs from source")
            if files[trust_name] != trust_bytes:
                raise VerificationError("wheel release trust differs from source")
            if files[license_names[0]] != license_bytes:
                raise VerificationError("wheel LICENSE differs from source")
            _validate_core_metadata(
                files[metadata_name],
                version,
                "wheel METADATA",
                project,
            )
            _validate_wheel_metadata(files[wheel_name], "wheel WHEEL")
            _validate_wheel_record(files[record_name], files, record_name)
            _validate_generated_version(
                files[version_name],
                version,
                "wheel generated version",
            )
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError(f"cannot verify wheel {wheel.name}") from error


def _verify_sdist(
    sdist: Path,
    version: str,
    about: dict[str, Any],
    trust_bytes: bytes,
    license_bytes: bytes,
    project: dict[str, Any],
) -> None:
    if sdist.stat().st_size > MAX_ARTIFACT_BYTES:
        raise VerificationError("sdist exceeds the release artifact size limit")
    try:
        with tarfile.open(sdist, mode="r:gz") as archive:
            members = archive.getmembers()
            if sum(member.size for member in members) > MAX_ARTIFACT_BYTES:
                raise VerificationError("expanded sdist exceeds the size limit")
            if any(not (member.isfile() or member.isdir()) for member in members):
                raise VerificationError("sdist contains a link, device, or special member")
            names = [_safe_archive_name(member.name).as_posix() for member in members]
            if len(names) != len(set(names)):
                raise VerificationError("sdist contains duplicate paths")
            root_name = f"lockersm-{version}"
            if any(
                not path.parts or path.parts[0] != root_name for path in map(PurePosixPath, names)
            ):
                raise VerificationError("sdist must contain one canonical top-level directory")
            about_members = [
                member
                for member in members
                if member.isfile() and member.name == f"{root_name}/locker/__about__.json"
            ]
            trust_members = [
                member
                for member in members
                if member.isfile() and member.name == f"{root_name}/locker/locker-cli-release.json"
            ]
            license_members = [
                member
                for member in members
                if member.isfile() and member.name == f"{root_name}/LICENSE"
            ]
            version_members = [
                member
                for member in members
                if member.isfile() and member.name == f"{root_name}/locker/_version.py"
            ]
            metadata_members = [
                member
                for member in members
                if member.isfile() and member.name == f"{root_name}/PKG-INFO"
            ]
            if (
                len(about_members) != 1
                or len(trust_members) != 1
                or len(license_members) != 1
                or len(version_members) != 1
                or len(metadata_members) != 1
            ):
                raise VerificationError(
                    "sdist is missing package metadata, release metadata, trust root, or LICENSE"
                )
            about_file = archive.extractfile(about_members[0])
            trust_file = archive.extractfile(trust_members[0])
            license_file = archive.extractfile(license_members[0])
            version_file = archive.extractfile(version_members[0])
            metadata_file = archive.extractfile(metadata_members[0])
            if (
                about_file is None
                or trust_file is None
                or license_file is None
                or version_file is None
                or metadata_file is None
            ):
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
            _validate_core_metadata(
                metadata_file.read(),
                version,
                "sdist PKG-INFO",
                project,
            )
            _validate_generated_version(
                version_file.read(),
                version,
                "sdist generated version",
            )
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
    project: dict[str, Any],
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
    _verify_wheel(wheels[0], version, about, trust_bytes, license_bytes, project)
    _verify_sdist(sdists[0], version, about, trust_bytes, license_bytes, project)


def verify_release(
    root: Path,
    tag: str,
    independent_public_key: str,
    artifact_directory: Path | None = None,
) -> None:
    root = root.resolve(strict=True)
    tag_match = RELEASE_TAG_PATTERN.fullmatch(tag)
    if tag_match is None:
        raise VerificationError("release tag must be canonical vMAJOR.MINOR.PATCH")
    tag_version = tag_match.group("version")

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
    base_match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)",
        version,
    )
    if base_match is None:
        raise VerificationError("package release-line base must be stable SemVer")
    base_parts = tuple(int(part) for part in base_match.groups())
    tag_parts = tuple(int(part) for part in tag_version.split("."))
    if base_parts[:2] != tag_parts[:2] or base_parts[2] > tag_parts[2]:
        raise VerificationError("release tag does not belong to the configured release line")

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
        raise VerificationError("pyproject.toml must declare a dynamic version")
    build_system = pyproject.get("build-system")
    build_requires = build_system.get("requires") if isinstance(build_system, dict) else None
    if not isinstance(build_requires, list) or not any(
        isinstance(requirement, str) and requirement.startswith("setuptools-scm")
        for requirement in build_requires
    ):
        raise VerificationError("pyproject.toml must build with setuptools-scm")
    tool = pyproject.get("tool")
    scm = tool.get("setuptools_scm") if isinstance(tool, dict) else None
    if (
        not isinstance(scm, dict)
        or scm.get("fallback_version") != version
        or scm.get("version_file") != "locker/_version.py"
        or scm.get("version_scheme") != "no-guess-dev"
        or scm.get("local_scheme") != "no-local-version"
        or scm.get("tag_regex") != RELEASE_TAG_PATTERN.pattern
    ):
        raise VerificationError("pyproject.toml setuptools-scm release contract is invalid")
    _validate_scm_archive_contract(root)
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
            tag_version,
            about,
            trust_bytes,
            license_bytes,
            project,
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
