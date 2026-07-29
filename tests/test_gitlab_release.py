from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest

COMMIT = "a" * 40


def load_creator() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "create_gitlab_release.py"
    spec = importlib.util.spec_from_file_location("locker_create_gitlab_release", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load GitLab release creator")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CREATOR = load_creator()


class Response:
    def __init__(self, value):
        self._raw = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self, maximum):
        return self._raw[:maximum]


def release_document(commit: str = COMMIT):
    return {
        "tag_name": "v2.0.0",
        "commit": {"id": commit},
    }


def release_arguments(opener):
    return {
        "api_url": "https://git.example.test/api/v4",
        "project_id": "123",
        "project_url": "https://git.example.test/locker/python",
        "job_token": "ephemeral-job-token",  # locker:allow-secret -- synthetic test token
        "version": "2.0.0",
        "tag": "v2.0.0",
        "commit": COMMIT,
        "released_at": "2026-07-29T01:02:03+00:00",
        "release_title": "Add automatic Locker SDK releases",
        "opener": opener,
    }


def test_create_release_accepts_exact_created_release():
    requests = []

    def opener(request, timeout):
        requests.append((request, timeout))
        return Response(release_document())

    CREATOR.create_release(**release_arguments(opener))

    assert len(requests) == 1
    assert requests[0][0].method == "POST"
    payload = json.loads(requests[0][0].data)
    assert payload["tag_name"] == "v2.0.0"
    assert payload["ref"] == COMMIT
    assert payload["released_at"] == "2026-07-29T01:02:03+00:00"
    assert "Add automatic Locker SDK releases" in payload["description"]


def test_existing_release_is_reconciled_to_the_same_commit():
    calls = 0

    def opener(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                409,
                "exists",
                {},
                io.BytesIO(),
            )
        return Response(release_document())

    CREATOR.create_release(**release_arguments(opener))

    assert calls == 2


def test_existing_release_for_another_commit_fails_closed():
    def opener(request, timeout):
        return Response(release_document("b" * 40))

    with pytest.raises(CREATOR.GitLabReleaseError, match="does not match"):
        CREATOR.create_release(**release_arguments(opener))


def test_multiline_release_title_fails_closed():
    arguments = release_arguments(lambda request, timeout: Response(release_document()))
    arguments["release_title"] = "unsafe\nextra section"

    with pytest.raises(CREATOR.GitLabReleaseError, match="one trimmed printable line"):
        CREATOR.create_release(**arguments)
