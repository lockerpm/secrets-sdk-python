from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import tracemalloc
from pathlib import Path

import pytest
import requests

from locker import __version__
from locker.binary_manager import (
    BinaryManager,
    _FileLock,
    _is_link_or_reparse,
    platform_key,
)
from locker.error import BinaryInstallationError, CliRunError
from locker.update_contract import (
    BASE_URL,
    Artifact,
    ManagedInstallUnavailable,
    UpdateNetworkError,
    load_release_trust,
)
from tests.release_channel import (
    FakeResponse,
    SignedChannel,
    executable_header,
    install_fake_channel,
    selected_target,
)


def _blank_trust_resource(tmp_path: Path) -> Path:
    resource = tmp_path / "blank-locker-cli-release.json"
    resource.write_text(
        json.dumps(
            {
                "base_url": BASE_URL,
                "check_interval_seconds": 21_600,
                "key_id": "locker-cli-release-v1",
                "public_key": "",
                "schema_version": 2,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="ascii",
    )
    return resource


def test_update_network_errors_are_retryable():
    failure = UpdateNetworkError("temporary update-channel outage")

    assert failure.retryable is True
    assert failure.should_retry is True


def test_explicit_binary_path_bypasses_update_channel(tmp_path, monkeypatch):
    binary = tmp_path / ("locker.exe" if os.name == "nt" else "locker")
    binary.write_bytes(b"operator-owned")
    if os.name != "nt":
        binary.chmod(0o700)
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: pytest.fail("explicit path must not use network"),
    )

    assert BinaryManager(binary).resolve() == str(binary.resolve())


def test_constructor_path_precedes_environment(tmp_path, monkeypatch):
    explicit = tmp_path / ("explicit.exe" if os.name == "nt" else "explicit")
    environment = tmp_path / ("environment.exe" if os.name == "nt" else "environment")
    explicit.write_bytes(b"explicit")
    environment.write_bytes(b"environment")
    if os.name != "nt":
        explicit.chmod(0o700)
        environment.chmod(0o700)
    monkeypatch.setenv("LOCKER_CLI_PATH", str(environment))

    assert BinaryManager(explicit).resolve() == str(explicit.resolve())
    assert BinaryManager().resolve() == str(environment.resolve())


def test_explicit_cli_path_must_be_absolute(monkeypatch):
    monkeypatch.setenv("LOCKER_CLI_PATH", "locker")

    with pytest.raises(BinaryInstallationError, match="must be absolute"):
        BinaryManager().resolve()
    with pytest.raises(BinaryInstallationError, match="must be absolute"):
        BinaryManager(Path(".") / "locker").resolve()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation may require privileges")
def test_explicit_cli_path_rejects_symbolic_link(tmp_path):
    binary = tmp_path / "locker-real"
    binary.write_bytes(b"operator-owned")
    binary.chmod(0o700)
    link = tmp_path / "locker"
    link.symlink_to(binary)

    with pytest.raises(BinaryInstallationError, match="symbolic link"):
        BinaryManager(link).resolve()


def test_default_cache_root_is_namespaced_for_python(tmp_path, monkeypatch):
    monkeypatch.setattr("locker.binary_manager.Path.home", lambda: tmp_path)

    assert BinaryManager().cache_root == (tmp_path / ".locker" / "sdk-cli" / "python")


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership check")
def test_private_cache_directory_rejects_unexpected_owner(tmp_path, monkeypatch):
    directory = tmp_path / "managed"
    directory.mkdir()
    actual_owner = directory.lstat().st_uid
    monkeypatch.setattr("locker.binary_manager.os.geteuid", lambda: actual_owner + 1)

    with pytest.raises(BinaryInstallationError, match="unexpected owner"):
        BinaryManager._ensure_private_directory(directory)


def test_updater_lock_cancellation_closes_open_lock_descriptor(
    tmp_path,
    monkeypatch,
):
    cancel_event = threading.Event()
    subject = _FileLock(
        tmp_path / "update.lock",
        timeout=1,
        cancel_event=cancel_event,
    )
    monkeypatch.setattr(
        subject,
        "_lock",
        lambda: (_ for _ in ()).throw(BlockingIOError()),
    )
    monkeypatch.setattr(
        cancel_event,
        "wait",
        lambda _timeout: cancel_event.set() or True,
    )

    with pytest.raises(CliRunError, match="cancelled"):
        subject.__enter__()

    assert subject._file is None


def test_windows_reparse_points_are_rejected(monkeypatch):
    class Candidate:
        @staticmethod
        def lstat():
            return type(
                "Metadata",
                (),
                {"st_file_attributes": 0x400, "st_mode": 0},
            )()

    monkeypatch.setattr("locker.binary_manager.os.name", "nt")

    assert _is_link_or_reparse(Candidate())


def test_blank_trust_fixture_fails_managed_install(tmp_path, monkeypatch):
    blank_trust = _blank_trust_resource(tmp_path)
    monkeypatch.delenv("LOCKER_CLI_PATH", raising=False)
    monkeypatch.setattr(
        "locker.binary_manager.load_release_trust",
        lambda: load_release_trust(blank_trust),
    )
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: pytest.fail("blank trust must not use network"),
    )

    with pytest.raises(ManagedInstallUnavailable, match="no production trust root"):
        BinaryManager(cache_dir=tmp_path).resolve()
    with pytest.raises(ManagedInstallUnavailable, match="no production trust root"):
        BinaryManager(cache_dir=tmp_path).install()


def test_ambient_path_never_bypasses_missing_release_trust(tmp_path, monkeypatch):
    blank_trust = _blank_trust_resource(tmp_path)
    binary = tmp_path / ("locker.exe" if os.name == "nt" else "locker")
    binary.write_bytes(b"path-owned")
    if os.name != "nt":
        binary.chmod(0o700)
    monkeypatch.delenv("LOCKER_CLI_PATH", raising=False)
    monkeypatch.setenv(
        "PATH",
        str(binary.parent) + os.pathsep + os.environ.get("PATH", ""),
    )
    monkeypatch.setattr(
        "locker.binary_manager.load_release_trust",
        lambda: load_release_trust(blank_trust),
    )

    with pytest.raises(ManagedInstallUnavailable, match="no production trust root"):
        BinaryManager(cache_dir=tmp_path / "cache").resolve()


def test_first_managed_use_installs_fully_verified_immutable_release(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    calls = install_fake_channel(monkeypatch, channel.response_map())
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: 1_000)
    manager = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)

    installed = Path(manager.resolve())
    _, _, filename = selected_target()

    assert installed == tmp_path / "bin" / "releases" / channel.version / filename
    assert installed.read_bytes() == channel.files[BASE_URL + f"{channel.version}/{filename}"]
    assert [call[0] for call in calls] == [
        BASE_URL + "latest.json",
        BASE_URL + f"{channel.version}/manifest.json",
        BASE_URL + f"{channel.version}/{filename}",
        BASE_URL + f"{channel.version}/{filename}.sig",
    ]
    assert all(call[1]["allow_redirects"] is False for call in calls)
    assert len({id(call[2]) for call in calls}) == 1
    current = json.loads((tmp_path / "bin" / "locker.current.json").read_text())
    assert current["version"] == channel.version
    assert not list(tmp_path.rglob("*.tmp"))


def test_persisted_check_suppresses_network_for_exact_six_hours(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    now = {"value": 5_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    first = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)
    installed = first.resolve()

    now["value"] += 21_599
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: pytest.fail("check interval has not elapsed"),
    )
    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed

    now["value"] += 1
    calls = install_fake_channel(
        monkeypatch,
        {
            BASE_URL + "latest.json": channel.latest,
            BASE_URL + f"{channel.version}/manifest.json": channel.manifest,
        },
    )
    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed
    assert [call[0] for call in calls] == [
        BASE_URL + "latest.json",
        BASE_URL + f"{channel.version}/manifest.json",
    ]


def test_force_install_checks_latest_even_when_interval_is_fresh(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: 10_000)
    install_fake_channel(monkeypatch, channel.response_map())
    manager = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)
    installed = manager.resolve()

    calls = install_fake_channel(
        monkeypatch,
        {
            BASE_URL + "latest.json": channel.latest,
            BASE_URL + f"{channel.version}/manifest.json": channel.manifest,
        },
    )
    assert manager.install() == installed
    assert [call[0] for call in calls] == [
        BASE_URL + "latest.json",
        BASE_URL + f"{channel.version}/manifest.json",
    ]


def test_newer_signed_release_switches_pointer_and_keeps_old_release(
    tmp_path,
    monkeypatch,
):
    old = SignedChannel.build("2.0.7")
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, old.response_map())
    old_path = Path(BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve())

    new = SignedChannel.build(
        "2.0.8",
        private_key=old.signer,
        source_commit="b" * 40,
        marker=b"new-release",
    )
    now["value"] += 21_600
    install_fake_channel(monkeypatch, new.response_map())
    new_path = Path(BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve())

    assert new_path.parent.name == "2.0.8"
    assert old_path.parent.name == "2.0.7"
    assert old_path.is_file()
    assert new_path.is_file()
    current = json.loads((tmp_path / "bin" / "locker.current.json").read_text())
    assert current["version"] == "2.0.8"


def test_network_failure_only_falls_back_to_reverified_cache(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    installed = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()
    now["value"] += 21_600

    attempts = {"value": 0}

    def unavailable(*args, **kwargs):
        attempts["value"] += 1
        raise requests.ConnectionError("offline")

    monkeypatch.setattr("locker.binary_manager.requests.Session.get", unavailable)
    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed
    state = json.loads((tmp_path / "bin" / "locker.update-check.json").read_text())
    assert state["checked_at"] == 1_000
    assert state["retry_after"] == now["value"] + 60
    assert attempts["value"] == 1

    now["value"] += 59
    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed
    assert attempts["value"] == 1

    now["value"] += 1
    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed
    assert attempts["value"] == 2


def test_transient_http_status_uses_verified_cache(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    installed = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()
    now["value"] += 21_600
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda _session, url, **kwargs: FakeResponse(
            url,
            b"unavailable",
            status_code=503,
        ),
    )

    assert BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve() == installed


def test_slow_drip_download_exceeding_absolute_deadline_is_transient(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    response = FakeResponse(BASE_URL + "latest.json", channel.latest)
    monotonic = iter([0.0, 121.0])
    monkeypatch.setattr("locker.binary_manager.time.monotonic", lambda: next(monotonic))
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: response,
    )

    with pytest.raises(UpdateNetworkError, match="absolute deadline"):
        BinaryManager(
            cache_dir=tmp_path,
            release_trust=channel.trust,
        )._download_bytes(
            BASE_URL + "latest.json",
            maximum_size=64 << 10,
            expected_size=None,
            subject="test metadata",
        )


def test_managed_resolution_shares_one_timeout_budget_across_downloads(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    responses = channel.response_map()
    clock = {"value": 100.0}
    requested_timeouts = []

    def monotonic():
        return clock["value"]

    def delayed_response(_session, url, **kwargs):
        requested_timeouts.append(kwargs["timeout"])
        clock["value"] += 0.3
        return FakeResponse(url, responses[url])

    monkeypatch.setattr("locker.binary_manager.time.monotonic", monotonic)
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        delayed_response,
    )

    with pytest.raises(UpdateNetworkError, match="deadline|timeout budget"):
        BinaryManager(
            cache_dir=tmp_path,
            release_trust=channel.trust,
        ).resolve(timeout=1.0)

    assert len(requested_timeouts) == 4
    assert requested_timeouts[0][0] <= 1.0
    assert requested_timeouts[-1][0] < requested_timeouts[0][0]
    assert requested_timeouts[-1][1] < requested_timeouts[0][1]


def test_each_body_read_is_bounded_by_remaining_absolute_deadline(
    tmp_path,
    monkeypatch,
):
    class RecordingSocket:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

    class Connection:
        def __init__(self, network_socket):
            self.sock = network_socket

    class RawResponse:
        closed = False

        def __init__(self, network_socket):
            self._connection = Connection(network_socket)

    channel = SignedChannel.build()
    response = FakeResponse(BASE_URL + "latest.json", channel.latest)
    network_socket = RecordingSocket()
    response.raw = RawResponse(network_socket)
    monotonic = iter([10.0, 11.0, 12.0])
    monkeypatch.setattr("locker.binary_manager.DOWNLOAD_TOTAL_TIMEOUT", 3)
    monkeypatch.setattr("locker.binary_manager.time.monotonic", lambda: next(monotonic))
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: response,
    )

    assert (
        BinaryManager(
            cache_dir=tmp_path,
            release_trust=channel.trust,
        )._download_bytes(
            BASE_URL + "latest.json",
            maximum_size=64 << 10,
            expected_size=len(channel.latest),
            subject="test metadata",
        )
        == channel.latest
    )
    assert network_socket.timeouts == [2.0, 1.0]


def test_tls_failure_never_uses_verified_cache(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()
    now["value"] += 21_600
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            requests.exceptions.SSLError("certificate verify failed")
        ),
    )

    with pytest.raises(BinaryInstallationError, match="TLS verification"):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


@pytest.mark.parametrize("status_code", [301, 401, 404])
def test_permanent_http_failure_never_uses_verified_cache(
    tmp_path,
    monkeypatch,
    status_code,
):
    channel = SignedChannel.build()
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()
    now["value"] += 21_600
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda _session, url, **kwargs: FakeResponse(
            url,
            b"rejected",
            status_code=status_code,
        ),
    )

    with pytest.raises(BinaryInstallationError):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


def test_network_failure_without_verified_cache_fails(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: (_ for _ in ()).throw(requests.Timeout("offline")),
    )

    with pytest.raises(BinaryInstallationError, match="Unable to download"):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


def test_invalid_signed_latest_never_falls_back_to_cache(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, channel.response_map())
    BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()
    now["value"] += 21_600
    tampered = bytearray(channel.latest)
    tampered[-10] ^= 1
    install_fake_channel(
        monkeypatch,
        {BASE_URL + "latest.json": bytes(tampered)},
    )

    with pytest.raises(BinaryInstallationError):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


def test_rollback_and_same_version_mutation_fail_closed(tmp_path, monkeypatch):
    key_channel = SignedChannel.build("2.0.8")
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, key_channel.response_map())
    BinaryManager(cache_dir=tmp_path, release_trust=key_channel.trust).resolve()

    for replacement, expected in (
        (
            SignedChannel.build("2.0.7", private_key=key_channel.signer),
            "rollback",
        ),
        (
            SignedChannel.build(
                "2.0.8",
                private_key=key_channel.signer,
                source_commit="b" * 40,
            ),
            "mutated",
        ),
    ):
        now["value"] += 21_600
        install_fake_channel(
            monkeypatch,
            {BASE_URL + "latest.json": replacement.latest},
        )
        with pytest.raises(BinaryInstallationError, match=expected):
            BinaryManager(
                cache_dir=tmp_path,
                release_trust=key_channel.trust,
            ).resolve()


def test_signed_latest_high_water_survives_downstream_network_failure(
    tmp_path,
    monkeypatch,
):
    old = SignedChannel.build("2.0.7")
    install_fake_channel(monkeypatch, old.response_map())
    manager = BinaryManager(cache_dir=tmp_path, release_trust=old.trust)
    old_path = manager.resolve()

    accepted = SignedChannel.build(
        "2.0.8",
        private_key=old.signer,
        source_commit="b" * 64,
    )

    def latest_then_offline(_session, url, **kwargs):
        if url == BASE_URL + "latest.json":
            return FakeResponse(url, accepted.latest)
        raise requests.ConnectionError("offline after signed latest")

    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        latest_then_offline,
    )
    assert manager.install() == old_path
    accepted_state = json.loads((tmp_path / "bin" / "locker.accepted.json").read_text())
    assert accepted_state["version"] == "2.0.8"
    assert accepted_state["source_commit"] == "b" * 64

    for replacement, expected in (
        (
            SignedChannel.build("2.0.7", private_key=old.signer),
            "rollback",
        ),
        (
            SignedChannel.build(
                "2.0.8",
                private_key=old.signer,
                source_commit="c" * 64,
            ),
            "accepted version",
        ),
    ):
        install_fake_channel(
            monkeypatch,
            {BASE_URL + "latest.json": replacement.latest},
        )
        with pytest.raises(BinaryInstallationError, match=expected):
            BinaryManager(
                cache_dir=tmp_path,
                release_trust=old.trust,
            ).install()


def test_pending_accepted_release_resumes_after_interrupted_force_check(
    tmp_path,
    monkeypatch,
):
    old = SignedChannel.build("2.0.7")
    now = {"value": 10_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, old.response_map())
    BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve()

    new = SignedChannel.build("2.0.8", private_key=old.signer)

    def interrupted(_session, url, **kwargs):
        if url == BASE_URL + "latest.json":
            return FakeResponse(url, new.latest)
        raise RuntimeError("simulated interruption after accepted latest")

    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        interrupted,
    )
    with pytest.raises(RuntimeError, match="simulated interruption"):
        BinaryManager(cache_dir=tmp_path, release_trust=old.trust).install()

    calls = install_fake_channel(monkeypatch, new.response_map())
    installed = Path(BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve())
    assert installed.parent.name == "2.0.8"
    assert calls
    assert calls[0][0] == BASE_URL + "latest.json"


def test_failed_new_release_keeps_old_atomic_pointer(tmp_path, monkeypatch):
    old = SignedChannel.build("2.0.7")
    now = {"value": 1_000}
    monkeypatch.setattr("locker.binary_manager.time.time", lambda: now["value"])
    install_fake_channel(monkeypatch, old.response_map())
    old_path = BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve()
    old_pointer = (tmp_path / "bin" / "locker.current.json").read_bytes()

    new = SignedChannel.build("2.0.8", private_key=old.signer)
    _, _, filename = selected_target()
    new.files[BASE_URL + f"{new.version}/{filename}"] = b"not-the-signed-binary"
    now["value"] += 21_600
    install_fake_channel(monkeypatch, new.response_map())

    with pytest.raises(BinaryInstallationError, match="Content-Length|size"):
        BinaryManager(cache_dir=tmp_path, release_trust=old.trust).resolve()
    assert (tmp_path / "bin" / "locker.current.json").read_bytes() == old_pointer
    assert Path(old_path).is_file()


def test_cached_binary_tampering_fails_before_network(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    install_fake_channel(monkeypatch, channel.response_map())
    installed = Path(BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve())
    installed.write_bytes(b"tampered")
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: pytest.fail("corrupt cache must fail first"),
    )

    with pytest.raises(BinaryInstallationError, match="verification"):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


def test_same_size_restored_mtime_tampering_fails_execution_rebind(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    install_fake_channel(monkeypatch, channel.response_map())
    manager = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)
    installed = Path(manager.resolve())
    original = installed.stat()
    tampered = bytearray(installed.read_bytes())
    tampered[-1] ^= 1
    installed.write_bytes(tampered)
    os.utime(
        installed,
        ns=(original.st_atime_ns, original.st_mtime_ns),
    )

    assert manager._can_reuse_managed_resolution()
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda *args, **kwargs: pytest.fail("execution rebind must not use network"),
    )
    with pytest.raises(BinaryInstallationError, match="verification"):
        manager.rebind_for_execution(installed)


def test_same_size_restored_mtime_manifest_tampering_fails_execution_rebind(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    install_fake_channel(monkeypatch, channel.response_map())
    manager = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)
    installed = Path(manager.resolve())
    manifest = installed.parent / "manifest.json"
    original = manifest.stat()
    tampered = bytearray(manifest.read_bytes())
    tampered[-2] ^= 1
    manifest.write_bytes(tampered)
    os.utime(
        manifest,
        ns=(original.st_atime_ns, original.st_mtime_ns),
    )

    with pytest.raises(BinaryInstallationError, match="manifest"):
        manager.rebind_for_execution(installed)


def test_execution_verification_streams_large_binary_without_full_heap_copy(
    tmp_path,
):
    operating_system, architecture, filename = selected_target()
    path = tmp_path / filename
    prefix = executable_header(operating_system, architecture)
    size = 8 << 20
    zero_chunk = b"\0" * (64 << 10)
    digest = hashlib.sha256()
    with path.open("wb") as binary:
        binary.write(prefix)
        digest.update(prefix)
        remaining = size - len(prefix)
        while remaining:
            chunk = zero_chunk[: min(len(zero_chunk), remaining)]
            binary.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    artifact = Artifact(
        operating_system,
        architecture,
        filename,
        f"2.0.7/{filename}",
        f"2.0.7/{filename}.sig",
        digest.hexdigest(),
        size,
    )
    channel = SignedChannel.build()
    manager = BinaryManager(cache_dir=tmp_path / "cache", release_trust=channel.trust)

    tracemalloc.start()
    try:
        identity = manager._verify_binary_file_with_identity(
            path,
            artifact,
            channel.trust,
            b"\0" * 64,
            verify_detached_artifact=False,
            deadline=None,
            cancel_event=None,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert identity == manager._file_identity(path)
    assert peak < 2 << 20


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable mode semantics")
def test_execution_rebind_does_not_mutate_verified_executable_identity(
    tmp_path,
    monkeypatch,
):
    channel = SignedChannel.build()
    install_fake_channel(monkeypatch, channel.response_map())
    manager = BinaryManager(cache_dir=tmp_path, release_trust=channel.trust)
    installed = Path(manager.resolve())
    before = installed.stat()

    assert manager.rebind_for_execution(installed) == str(installed)

    after = installed.stat()
    assert after.st_ctime_ns == before.st_ctime_ns
    assert after.st_mtime_ns == before.st_mtime_ns


def test_verified_file_identity_is_bound_until_resolution(tmp_path):
    binary = tmp_path / ("locker.exe" if os.name == "nt" else "locker")
    binary.write_bytes(b"identity")
    if os.name != "nt":
        binary.chmod(0o700)
    manager = BinaryManager(cache_dir=tmp_path / "cache")
    identity = manager._file_identity(binary)
    assert identity is not None
    wrong_identity = (identity[0], identity[1], identity[2] + 1, identity[3])

    with pytest.raises(BinaryInstallationError, match="changed"):
        manager._remember(binary, "managed", wrong_identity)


def test_redirect_is_integrity_failure_not_network_fallback(tmp_path, monkeypatch):
    channel = SignedChannel.build()
    monkeypatch.setattr(
        "locker.binary_manager.requests.Session.get",
        lambda _session, url, **kwargs: FakeResponse(url, b"x", status_code=302),
    )

    with pytest.raises(BinaryInstallationError, match="redirects"):
        BinaryManager(cache_dir=tmp_path, release_trust=channel.trust).resolve()


@pytest.mark.parametrize(
    ("system_platform", "machine", "expected"),
    [
        ("darwin", "arm64", "darwin-arm64"),
        ("darwin", "x86_64", "darwin-amd64"),
        ("linux", "aarch64", "linux-arm64"),
        ("linux", "AMD64", "linux-amd64"),
        ("win32", "AMD64", "windows-amd64"),
    ],
)
def test_platform_mapping(monkeypatch, system_platform, machine, expected):
    monkeypatch.setattr(sys, "platform", system_platform)
    monkeypatch.setattr("locker.binary_manager.platform.machine", lambda: machine)

    assert platform_key() == expected


def test_import_has_no_network_or_filesystem_side_effect(tmp_path):
    environment = os.environ.copy()
    environment["HOME"] = str(tmp_path)
    environment["USERPROFILE"] = str(tmp_path)
    environment.pop("LOCKER_CLI_PATH", None)
    completed = subprocess.run(
        [sys.executable, "-c", "import locker; print(locker.__version__)"],
        cwd=os.getcwd(),
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    assert completed.stdout.strip() == __version__
    assert not (tmp_path / ".locker").exists()
