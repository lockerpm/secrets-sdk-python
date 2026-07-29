"""Derive one deterministic Locker SDK release version.

The release version is based on the first-parent position of a commit on the
protected default branch.  It is therefore stable across job retries and
independent of pipeline scheduling order.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
VERSION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
COMMIT_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
MAX_JSON_BYTES = 1 << 20


class ReleaseVersionError(RuntimeError):
    """The release version cannot be derived safely."""


@dataclass(frozen=True)
class ReleasePolicy:
    baseline_commit: str
    first_release_distance: int
    mainline_mode: str


@dataclass(frozen=True)
class ReleaseVersion:
    package_version: str
    tag: str
    first_parent_distance: int


def _reject_duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseVersionError(f"JSON object contains duplicate field {key!r}")
        result[key] = value
    return result


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        info = path.lstat()
        raw = path.read_bytes()
    except OSError as error:
        raise ReleaseVersionError(f"{label} is unavailable: {path}") from error
    if path.is_symlink() or not path.is_file():
        raise ReleaseVersionError(f"{label} must be a regular non-symlink file")
    if info.st_size < 1 or info.st_size > MAX_JSON_BYTES:
        raise ReleaseVersionError(f"{label} has an invalid size")
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_fields,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReleaseVersionError(f"{label} must be strict UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise ReleaseVersionError(f"{label} must be a JSON object")
    return value


def load_policy(path: Path) -> ReleasePolicy:
    value = _read_json(path, "release policy")
    expected = {
        "baseline_commit",
        "first_release_distance",
        "mainline_mode",
        "schema_version",
    }
    if set(value) != expected or value.get("schema_version") != 1:
        raise ReleaseVersionError("release policy fields or schema are invalid")

    baseline_commit = value.get("baseline_commit")
    first_release_distance = value.get("first_release_distance")
    mainline_mode = value.get("mainline_mode")
    if not isinstance(baseline_commit, str) or COMMIT_PATTERN.fullmatch(baseline_commit) is None:
        raise ReleaseVersionError("release policy baseline_commit is invalid")
    if (
        not isinstance(first_release_distance, int)
        or isinstance(first_release_distance, bool)
        or first_release_distance != 1
    ):
        raise ReleaseVersionError("release policy first_release_distance must equal 1")
    if mainline_mode != "merge_commit":
        raise ReleaseVersionError("release policy mainline_mode must be merge_commit")
    return ReleasePolicy(
        baseline_commit=baseline_commit,
        first_release_distance=first_release_distance,
        mainline_mode=mainline_mode,
    )


def _git(repository: Path, *arguments: str, check: bool = True) -> str:
    process = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="strict",
    )
    if check and process.returncode != 0:
        detail = process.stderr.strip() or process.stdout.strip() or "git command failed"
        raise ReleaseVersionError(detail)
    return process.stdout.strip()


def first_parent_distance(repository: Path, baseline_commit: str, commit: str) -> int:
    if COMMIT_PATTERN.fullmatch(commit) is None:
        raise ReleaseVersionError("release commit must be a full hexadecimal object ID")
    _git(repository, "cat-file", "-e", f"{baseline_commit}^{{commit}}")
    _git(repository, "cat-file", "-e", f"{commit}^{{commit}}")
    ancestor = subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "merge-base",
            "--is-ancestor",
            baseline_commit,
            commit,
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="strict",
    )
    if ancestor.returncode == 1:
        raise ReleaseVersionError("release commit is not descended from the policy baseline")
    if ancestor.returncode != 0:
        raise ReleaseVersionError(
            ancestor.stderr.strip() or "cannot validate release commit ancestry"
        )
    value = _git(
        repository,
        "rev-list",
        "--first-parent",
        "--count",
        f"{baseline_commit}..{commit}",
    )
    try:
        distance = int(value)
    except ValueError as error:
        raise ReleaseVersionError("git returned an invalid first-parent distance") from error
    if distance < 0:
        raise ReleaseVersionError("git returned a negative first-parent distance")
    return distance


def validate_release_checkout(repository: Path, commit: str) -> None:
    head = _git(repository, "rev-parse", "--verify", "HEAD")
    if head != commit:
        raise ReleaseVersionError("release commit must exactly match the checked-out HEAD")
    tracked_changes = _git(
        repository,
        "status",
        "--porcelain=v1",
        "--untracked-files=no",
    )
    if tracked_changes:
        raise ReleaseVersionError("release checkout contains tracked changes")


def validate_mainline_history(
    repository: Path,
    policy: ReleasePolicy,
    commit: str,
    distance: int,
) -> None:
    if policy.mainline_mode != "merge_commit":
        raise ReleaseVersionError("unsupported mainline release mode")
    history = _git(
        repository,
        "rev-list",
        "--first-parent",
        "--parents",
        f"{policy.baseline_commit}..{commit}",
    )
    lines = [line.split() for line in history.splitlines() if line]
    if len(lines) != distance:
        raise ReleaseVersionError("first-parent release history is inconsistent")
    if any(len(parts) != 3 for parts in lines):
        raise ReleaseVersionError(
            "every release-line commit must be a two-parent merge commit; "
            "disable direct, rebase, and fast-forward updates to main"
        )


def derive_version(
    policy: ReleasePolicy,
    distance: int,
    base_version: str,
) -> ReleaseVersion:
    if distance < policy.first_release_distance:
        raise ReleaseVersionError(
            "release commit predates the first releasable commit in the policy"
        )
    match = VERSION_PATTERN.fullmatch(base_version)
    if match is None:
        raise ReleaseVersionError("package metadata version must be stable SemVer")
    major, minor, base_patch = (int(part) for part in match.groups())
    patch = base_patch + distance - policy.first_release_distance
    package_version = f"{major}.{minor}.{patch}"
    return ReleaseVersion(
        package_version=package_version,
        tag=f"v{package_version}",
        first_parent_distance=distance,
    )


def source_date_epoch(repository: Path, commit: str) -> int:
    """Return the source commit timestamp used for reproducible distributions."""

    value = _git(repository, "show", "-s", "--format=%ct", commit)
    try:
        timestamp = int(value)
    except ValueError as error:
        raise ReleaseVersionError("git returned an invalid source commit timestamp") from error
    if timestamp < 1:
        raise ReleaseVersionError("git returned an invalid source commit timestamp")
    return timestamp


def _write_atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
            temporary = Path(handle.name)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def package_base_version(path: Path) -> str:
    metadata = _read_json(path, "package metadata")
    expected = {"author", "copyright", "license", "version"}
    if set(metadata) != expected:
        raise ReleaseVersionError("package metadata fields are invalid")
    current = metadata.get("version")
    if not isinstance(current, str) or VERSION_PATTERN.fullmatch(current) is None:
        raise ReleaseVersionError("package metadata version must be stable SemVer")
    return current


def validate_release_line_base(
    repository: Path,
    policy: ReleasePolicy,
    commit: str,
    distance: int,
    base_version: str,
) -> None:
    if distance < policy.first_release_distance:
        raise ReleaseVersionError(
            "release commit predates the first releasable commit in the policy"
        )
    history = _git(
        repository,
        "rev-list",
        "--first-parent",
        "--reverse",
        f"{policy.baseline_commit}..{commit}",
    ).splitlines()
    if len(history) != distance or not history:
        raise ReleaseVersionError("release-line history is inconsistent")
    base_tag = f"v{base_version}"
    tagged = subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/tags/{base_tag}^{{commit}}",
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="strict",
    )
    if tagged.returncode not in {0, 1}:
        raise ReleaseVersionError(f"cannot validate release-line base tag {base_tag}")
    tagged_commit = tagged.stdout.strip() if tagged.returncode == 0 else None
    if tagged_commit is not None and COMMIT_PATTERN.fullmatch(tagged_commit) is None:
        raise ReleaseVersionError(f"release-line base tag {base_tag} is invalid")
    first_release_commit = history[0]
    if tagged_commit is None and distance != policy.first_release_distance:
        raise ReleaseVersionError(
            f"release-line base tag {base_tag} is missing; the policy baseline "
            "must be the first release merge's immediate parent"
        )
    if tagged_commit is not None and tagged_commit != first_release_commit:
        raise ReleaseVersionError(
            f"release-line base tag {base_tag} does not point to the first release commit"
        )


def write_dotenv(path: Path, release: ReleaseVersion, build_epoch: int) -> None:
    if build_epoch < 1:
        raise ReleaseVersionError("SOURCE_DATE_EPOCH must be positive")
    _write_atomic_text(
        path,
        (
            f"LOCKER_SDK_VERSION={release.package_version}\n"
            f"LOCKER_RELEASE_TAG={release.tag}\n"
            f"SOURCE_DATE_EPOCH={build_epoch}\n"
            "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LOCKERSM="
            f"{release.package_version}\n"
        ),
    )


def prepare_release(
    repository: Path,
    commit: str,
    policy_path: Path,
    metadata_path: Path,
    dotenv_path: Path,
) -> ReleaseVersion:
    repository = repository.resolve(strict=True)
    policy = load_policy(policy_path.resolve(strict=True))
    validate_release_checkout(repository, commit)
    distance = first_parent_distance(repository, policy.baseline_commit, commit)
    validate_mainline_history(repository, policy, commit, distance)
    build_epoch = source_date_epoch(repository, commit)
    base_version = package_base_version(metadata_path)
    validate_release_line_base(
        repository,
        policy,
        commit,
        distance,
        base_version,
    )
    release = derive_version(policy, distance, base_version)
    write_dotenv(dotenv_path, release, build_epoch)
    return release


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=ROOT)
    parser.add_argument(
        "--commit",
        default=os.environ.get("CI_COMMIT_SHA", ""),
        help="full release commit SHA (defaults to CI_COMMIT_SHA)",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=ROOT / "scripts" / "release_policy.json",
    )
    parser.add_argument(
        "--metadata",
        type=Path,
        default=ROOT / "locker" / "__about__.json",
    )
    parser.add_argument("--dotenv", type=Path, default=ROOT / "release.env")
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        release = prepare_release(
            arguments.repository,
            arguments.commit,
            arguments.policy,
            arguments.metadata,
            arguments.dotenv,
        )
    except (OSError, ReleaseVersionError) as error:
        print(f"release version error: {error}", file=sys.stderr)
        return 1
    print(
        f"prepared lockersm {release.package_version} "
        f"({release.tag}, first-parent distance {release.first_parent_distance})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
