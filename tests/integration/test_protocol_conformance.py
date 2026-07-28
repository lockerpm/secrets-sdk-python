"""Opt-in protocol conformance against a real Locker CLI binary."""

import os

import pytest

from locker import Locker

pytestmark = pytest.mark.integration


def test_real_cli_capabilities_support_protocol_v1():
    binary_path = os.environ.get("LOCKER_TEST_CLI_PATH")
    if not binary_path:
        pytest.skip("set LOCKER_TEST_CLI_PATH to run real CLI conformance")

    capabilities = Locker(binary_path=binary_path).capabilities(timeout=10)

    protocol = capabilities["protocol"]
    assert protocol["name"] == "locker.sdk"
    assert protocol["transport"] == "json-rpc-2.0-stdio"
    assert protocol["min_version"] <= 1 <= protocol["max_version"]
    assert {
        "environment.create",
        "environment.get",
        "environment.list",
        "environment.list_page",
        "environment.update",
        "secret.create",
        "secret.get",
        "secret.list",
        "secret.list_page",
        "secret.update",
        "system.capabilities",
    }.issubset(capabilities["methods"])
    assert capabilities["limits"] == {
        "max_request_bytes": 20 << 20,
        "max_response_bytes": 20 << 20,
        "max_json_depth": 256,
    }
