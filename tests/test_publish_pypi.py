from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


def load_publisher() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "publish_pypi.py"
    spec = importlib.util.spec_from_file_location("locker_publish_pypi", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load PyPI publisher")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PUBLISHER = load_publisher()


def artifacts(tmp_path: Path, version: str = "2.0.0"):
    wheel = tmp_path / f"lockersm-{version}-py3-none-any.whl"
    sdist = tmp_path / f"lockersm-{version}.tar.gz"
    wheel.write_bytes(b"wheel")
    sdist.write_bytes(b"sdist")
    return PUBLISHER.local_artifacts(tmp_path, version)


def remote_release(local, version: str = "2.0.0"):
    return {
        "info": {"name": "lockersm", "version": version},
        "urls": [
            {"filename": filename, "digests": {"sha256": digest}}
            for filename, (_, digest) in sorted(local.items())
        ],
    }


def test_exact_remote_release_is_retry_safe(tmp_path):
    local = artifacts(tmp_path)

    assert PUBLISHER.missing_artifacts(remote_release(local), local, "2.0.0") == []


def test_partial_matching_release_uploads_only_missing_artifact(tmp_path):
    local = artifacts(tmp_path)
    remote = remote_release(local)
    remote["urls"] = remote["urls"][:1]

    missing = PUBLISHER.missing_artifacts(remote, local, "2.0.0")

    assert len(missing) == 1
    assert missing[0].name in set(local)
    assert missing[0].name != remote["urls"][0]["filename"]


def test_remote_hash_mismatch_fails_closed(tmp_path):
    local = artifacts(tmp_path)
    remote = remote_release(local)
    remote["urls"][0]["digests"]["sha256"] = "0" * 64

    with pytest.raises(PUBLISHER.PublishError, match="hash differs"):
        PUBLISHER.missing_artifacts(remote, local, "2.0.0")


def test_unexpected_remote_distribution_fails_closed(tmp_path):
    local = artifacts(tmp_path)
    remote = remote_release(local)
    remote["urls"].append(
        {
            "filename": "lockersm-2.0.0.zip",
            "digests": {"sha256": "0" * 64},
        }
    )

    with pytest.raises(PUBLISHER.PublishError, match="unexpected"):
        PUBLISHER.missing_artifacts(remote, local, "2.0.0")


@pytest.mark.parametrize("version", ["", "v2.0.0", "2.0", "2.0.0rc1", "02.0.0"])
def test_noncanonical_publish_version_fails_closed(tmp_path, version):
    with pytest.raises(PUBLISHER.PublishError, match="canonical"):
        PUBLISHER.local_artifacts(tmp_path, version)


def test_exact_remote_release_skips_upload(tmp_path, monkeypatch):
    local = artifacts(tmp_path)
    monkeypatch.setattr(
        PUBLISHER,
        "fetch_release",
        lambda json_base, version: remote_release(local, version),
    )
    monkeypatch.setattr(
        PUBLISHER,
        "_upload",
        lambda paths: pytest.fail("exact remote release must not upload"),
    )

    PUBLISHER.publish(tmp_path, "2.0.0", PUBLISHER.DEFAULT_JSON_BASE, delays=())


def test_absent_release_uploads_and_reconciles_exact_artifacts(tmp_path, monkeypatch):
    local = artifacts(tmp_path)
    responses = iter([None, remote_release(local)])
    uploaded = []
    monkeypatch.setattr(PUBLISHER, "fetch_release", lambda json_base, version: next(responses))
    monkeypatch.setattr(
        PUBLISHER,
        "_upload",
        lambda paths: uploaded.extend(path.name for path in paths) or 0,
    )

    PUBLISHER.publish(tmp_path, "2.0.0", PUBLISHER.DEFAULT_JSON_BASE, delays=(0,))

    assert set(uploaded) == set(local)


def test_lost_upload_response_succeeds_when_remote_hashes_match(tmp_path, monkeypatch):
    local = artifacts(tmp_path)
    responses = iter([None, remote_release(local)])
    monkeypatch.setattr(PUBLISHER, "fetch_release", lambda json_base, version: next(responses))
    monkeypatch.setattr(PUBLISHER, "_upload", lambda paths: 1)

    PUBLISHER.publish(tmp_path, "2.0.0", PUBLISHER.DEFAULT_JSON_BASE, delays=(0,))


def test_transient_poll_failure_is_retried(tmp_path, monkeypatch):
    local = artifacts(tmp_path)
    calls = 0

    def fetch(json_base, version):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        if calls == 2:
            raise PUBLISHER.TransientPublishError("temporary")
        return remote_release(local)

    monkeypatch.setattr(PUBLISHER, "fetch_release", fetch)
    monkeypatch.setattr(PUBLISHER, "_upload", lambda paths: 0)

    PUBLISHER.publish(tmp_path, "2.0.0", PUBLISHER.DEFAULT_JSON_BASE, delays=(0, 0))

    assert calls == 3


def test_hash_mismatch_after_upload_fails_immediately(tmp_path, monkeypatch):
    local = artifacts(tmp_path)
    mismatch = remote_release(local)
    mismatch["urls"][0]["digests"]["sha256"] = "0" * 64
    responses = iter([None, mismatch])
    monkeypatch.setattr(PUBLISHER, "fetch_release", lambda json_base, version: next(responses))
    monkeypatch.setattr(PUBLISHER, "_upload", lambda paths: 0)

    with pytest.raises(PUBLISHER.PublishError, match="hash differs"):
        PUBLISHER.publish(tmp_path, "2.0.0", PUBLISHER.DEFAULT_JSON_BASE, delays=(0,))


def test_twine_upload_is_pinned_to_public_pypi(monkeypatch, tmp_path):
    captured = {}

    def run(command, check):
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(PUBLISHER.subprocess, "run", run)

    assert PUBLISHER._upload([tmp_path / "artifact.whl"]) == 0
    command = captured["command"]
    assert command[command.index("--repository-url") + 1] == PUBLISHER.PYPI_UPLOAD_URL
