from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from locker.error import BinaryInstallationError
from locker.update_contract import (
    BASE_URL,
    CHECK_INTERVAL_SECONDS,
    KEY_ID,
    MAX_LATEST_BYTES,
    canonical_json,
    compare_versions,
    load_release_trust,
    parse_latest,
    parse_manifest,
    parse_strict_json,
    verify_binary_header,
)
from tests.release_channel import SignedChannel, executable_header, signed_envelope


def test_bundled_production_trust_root_is_provisioned_and_canonical():
    trust = load_release_trust()

    assert trust.base_url == BASE_URL
    assert trust.key_id == KEY_ID
    assert len(trust.public_key) == 32
    assert trust.check_interval_seconds == CHECK_INTERVAL_SECONDS


def test_shared_fixture_has_cross_sdk_canonical_hashes():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "update-channel-v2.json").read_text(encoding="utf-8")
    )

    assert hashlib.sha256(canonical_json(fixture["latest_payload"])).hexdigest() == (
        "dd32ad36e2ac2fac72220ad8ad8b72da3200799d7d33e7c93f08aa5221b2b22c"
    )
    assert hashlib.sha256(canonical_json(fixture["manifest_payload"])).hexdigest() == (
        "dbac1da6c487aac212fb9cf18cc547983749d226f4958de849d00d15116e6212"
    )


def test_valid_signed_channel_parses_exact_contract():
    channel = SignedChannel.build()

    latest = parse_latest(channel.latest, channel.trust)
    manifest = parse_manifest(channel.manifest, channel.trust)

    assert latest.version == channel.version
    assert latest.source_commit == channel.source_commit
    assert manifest.version == channel.version
    assert len(manifest.artifacts) == 5


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":1,"a":1}',
        b'{"a":1.0}',
        b'{"a":9223372036854775808}',
        b'{"a":"non-ascii: \xc3\xa9"}',
        b"\xef\xbb\xbf{}",
    ],
)
def test_strict_json_rejects_ambiguous_or_noncanonical_values(raw):
    with pytest.raises(BinaryInstallationError):
        parse_strict_json(raw, maximum=MAX_LATEST_BYTES)


def test_signed_envelope_rejects_unknown_fields_and_bad_signature():
    channel = SignedChannel.build()
    envelope = json.loads(channel.latest)
    payload_text = envelope["payload"]
    latest_payload = json.loads(
        base64.urlsafe_b64decode(payload_text + ("=" * (-len(payload_text) % 4))).decode()
    )
    latest_payload["unknown"] = True
    unknown = signed_envelope(channel.signer, latest_payload)
    with pytest.raises(BinaryInstallationError, match="shape"):
        parse_latest(unknown, channel.trust)

    other = SignedChannel.build()
    with pytest.raises(BinaryInstallationError, match="signature"):
        parse_latest(channel.latest, other.trust)


def test_manifest_rejects_boolean_protocol_versions():
    channel = SignedChannel.build()
    envelope = json.loads(channel.manifest)
    payload_text = envelope["payload"]
    payload = json.loads(
        base64.urlsafe_b64decode(payload_text + ("=" * (-len(payload_text) % 4))).decode()
    )
    payload["protocol"]["min_version"] = True

    with pytest.raises(BinaryInstallationError, match="protocol"):
        parse_manifest(
            signed_envelope(channel.signer, payload),
            channel.trust,
        )


@pytest.mark.parametrize(
    ("operating_system", "architecture"),
    [
        ("linux", "amd64"),
        ("linux", "arm64"),
        ("darwin", "amd64"),
        ("darwin", "arm64"),
        ("windows", "amd64"),
    ],
)
def test_executable_header_matches_declared_target(
    operating_system,
    architecture,
):
    content = executable_header(operating_system, architecture, b"fixture")
    verify_binary_header(content, operating_system, architecture)

    with pytest.raises(BinaryInstallationError, match="header"):
        verify_binary_header(b"not-an-executable", operating_system, architecture)


def test_version_comparison_handles_all_major_two_minors_without_integer_overflow():
    assert compare_versions("2.0." + ("9" * 500), "2.0.7") > 0
    assert compare_versions("2.0.7", "2.0." + ("9" * 500)) < 0
    assert compare_versions("2.0." + ("9" * 500), "2.1.0") < 0
    assert compare_versions("2." + ("9" * 500) + ".0", "2.10.999") > 0
    assert compare_versions("2.0.7", "2.0.7") == 0
    for invalid in ("2.01.0", "2.1.00", "2.1.0-rc.1", "3.0.0"):
        with pytest.raises(BinaryInstallationError):
            compare_versions(invalid, "2.0.0")
