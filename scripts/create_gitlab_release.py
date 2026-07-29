"""Create or reconcile the GitLab release for a published Locker SDK."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

VERSION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
COMMIT_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
MAX_RESPONSE_BYTES = 8 << 20
MAX_RELEASE_TITLE_CHARS = 200


class GitLabReleaseError(RuntimeError):
    """The GitLab release cannot be created or reconciled safely."""


def _decode_response(response: Any) -> Mapping[str, Any]:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise GitLabReleaseError("GitLab response exceeds the size limit")
    try:
        value = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GitLabReleaseError("GitLab returned invalid JSON") from error
    if not isinstance(value, Mapping):
        raise GitLabReleaseError("GitLab returned an invalid release document")
    return value


def _request(
    url: str,
    job_token: str,
    *,
    method: str,
    payload: Mapping[str, Any] | None = None,
    opener: Any = urllib.request.urlopen,
) -> Mapping[str, Any]:
    body = None
    headers = {
        "Accept": "application/json",
        "JOB-TOKEN": job_token,
        "User-Agent": "locker-python-sdk-release/1",
    }
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method,
    )
    with opener(request, timeout=20) as response:
        return _decode_response(response)


def _verify_release(
    release: Mapping[str, Any],
    *,
    tag: str,
    commit: str,
) -> None:
    release_commit = release.get("commit")
    if (
        release.get("tag_name") != tag
        or not isinstance(release_commit, Mapping)
        or release_commit.get("id") != commit
    ):
        raise GitLabReleaseError("existing GitLab release does not match this source commit")


def _validated_release_title(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or len(value) > MAX_RELEASE_TITLE_CHARS
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise GitLabReleaseError("release title must be one trimmed printable line")
    return value


def create_release(
    *,
    api_url: str,
    project_id: str,
    project_url: str,
    job_token: str,
    version: str,
    tag: str,
    commit: str,
    released_at: str,
    release_title: str,
    opener: Any = urllib.request.urlopen,
) -> None:
    if VERSION_PATTERN.fullmatch(version) is None or tag != f"v{version}":
        raise GitLabReleaseError("release version or tag is not canonical")
    if COMMIT_PATTERN.fullmatch(commit) is None:
        raise GitLabReleaseError("release commit is invalid")
    if not api_url.startswith("https://") or not project_url.startswith("https://"):
        raise GitLabReleaseError("GitLab URLs must use HTTPS")
    if not project_id or not job_token:
        raise GitLabReleaseError("GitLab project identity or CI job token is missing")
    try:
        release_time = datetime.datetime.fromisoformat(released_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise GitLabReleaseError("release timestamp is invalid") from error
    if release_time.tzinfo is None:
        raise GitLabReleaseError("release timestamp must include a timezone")
    release_title = _validated_release_title(release_title)

    endpoint = f"{api_url.rstrip('/')}/projects/{urllib.parse.quote(project_id, safe='')}/releases"
    major, minor, patch = (int(part) for part in version.split("."))
    compare = ""
    if patch > 0:
        previous_tag = f"v{major}.{minor}.{patch - 1}"
        compare = (
            f"- [Changes since {previous_tag}]"
            f"({project_url.rstrip('/')}/-/compare/{previous_tag}...{tag})\n"
        )
    payload = {
        "name": f"Locker Secrets Python SDK {tag}",
        "tag_name": tag,
        "tag_message": f"Locker Secrets Python SDK {tag}",
        "ref": commit,
        # Keep "latest release" ordered by source commits when release jobs overlap.
        "released_at": released_at,
        "description": (
            f"Locker Secrets Python SDK `{version}`.\n\n"
            f"### Changes\n\n{release_title}\n\n"
            f"- [PyPI](https://pypi.org/project/lockersm/{version}/)\n"
            f"{compare}"
            f"- [Source commit]({project_url.rstrip('/')}/-/commit/{commit})"
        ),
    }
    try:
        release = _request(
            endpoint,
            job_token,
            method="POST",
            payload=payload,
            opener=opener,
        )
    except urllib.error.HTTPError as error:
        if error.code not in {400, 409}:
            raise GitLabReleaseError(
                f"GitLab release request failed with HTTP {error.code}"
            ) from error
        existing_url = f"{endpoint}/{urllib.parse.quote(tag, safe='')}"
        try:
            release = _request(
                existing_url,
                job_token,
                method="GET",
                opener=opener,
            )
        except (OSError, urllib.error.URLError) as lookup_error:
            raise GitLabReleaseError(
                "cannot reconcile the existing GitLab release"
            ) from lookup_error
    except (OSError, urllib.error.URLError) as error:
        raise GitLabReleaseError("GitLab release request failed") from error

    _verify_release(release, tag=tag, commit=commit)
    print(f"GitLab release {tag} points to {commit}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=os.environ.get("CI_API_V4_URL", ""))
    parser.add_argument("--project-id", default=os.environ.get("CI_PROJECT_ID", ""))
    parser.add_argument("--project-url", default=os.environ.get("CI_PROJECT_URL", ""))
    parser.add_argument("--job-token", default=os.environ.get("CI_JOB_TOKEN", ""))
    parser.add_argument("--version", default=os.environ.get("LOCKER_SDK_VERSION", ""))
    parser.add_argument("--tag", default=os.environ.get("LOCKER_RELEASE_TAG", ""))
    parser.add_argument("--commit", default=os.environ.get("CI_COMMIT_SHA", ""))
    parser.add_argument(
        "--released-at",
        default=os.environ.get("CI_COMMIT_TIMESTAMP", ""),
    )
    parser.add_argument(
        "--release-title",
        default=os.environ.get("CI_COMMIT_TITLE", ""),
    )
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        create_release(
            api_url=arguments.api_url,
            project_id=arguments.project_id,
            project_url=arguments.project_url,
            job_token=arguments.job_token,
            version=arguments.version,
            tag=arguments.tag,
            commit=arguments.commit,
            released_at=arguments.released_at,
            release_title=arguments.release_title,
        )
    except GitLabReleaseError as error:
        print(f"GitLab release error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
