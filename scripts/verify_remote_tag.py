"""Fail before PyPI publication if the intended remote tag points elsewhere."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

COMMIT_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
TAG_PATTERN = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
REMOTE_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


class RemoteTagError(RuntimeError):
    """The remote release-tag state is unsafe."""


def parse_remote_tag(output: str, tag: str) -> str | None:
    direct_ref = f"refs/tags/{tag}"
    peeled_ref = f"{direct_ref}^{{}}"
    values: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[1] not in {direct_ref, peeled_ref}:
            raise RemoteTagError("git returned invalid remote tag data")
        object_id, reference = parts
        if COMMIT_PATTERN.fullmatch(object_id) is None or reference in values:
            raise RemoteTagError("git returned invalid remote tag data")
        values[reference] = object_id
    if not values:
        return None
    if direct_ref not in values:
        raise RemoteTagError("git returned incomplete remote tag data")
    return values.get(peeled_ref, values[direct_ref])


def verify_remote_tag(repository: Path, remote: str, tag: str, commit: str) -> None:
    if (
        TAG_PATTERN.fullmatch(tag) is None
        or COMMIT_PATTERN.fullmatch(commit) is None
        or REMOTE_PATTERN.fullmatch(remote) is None
    ):
        raise RemoteTagError("remote tag verification input is invalid")
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    process = subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "ls-remote",
            "--tags",
            remote,
            f"refs/tags/{tag}",
            f"refs/tags/{tag}^{{}}",
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="strict",
        env=environment,
    )
    if process.returncode != 0:
        raise RemoteTagError("cannot query the remote release tag safely")
    existing = parse_remote_tag(process.stdout, tag)
    if existing is not None and existing != commit:
        raise RemoteTagError(f"remote tag {tag} already points to another commit")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        verify_remote_tag(
            arguments.repository,
            arguments.remote,
            arguments.tag,
            arguments.commit,
        )
    except (OSError, RemoteTagError) as error:
        print(f"remote tag verification failed: {error}", file=sys.stderr)
        return 1
    print(f"remote tag preflight passed for {arguments.tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
