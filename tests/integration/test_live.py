"""Opt-in tests against a real released Locker CLI and vault."""

import os

import pytest

from locker import Locker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("LOCKER_RUN_INTEGRATION") != "1",
        reason="set LOCKER_RUN_INTEGRATION=1 to run live Locker tests",
    ),
]


def test_list_secrets_with_real_cli():
    access_key_id = os.environ.get("LOCKER_TEST_ACCESS_KEY_ID")
    secret_access_key = os.environ.get("LOCKER_TEST_SECRET_ACCESS_KEY")
    binary_path = os.environ.get("LOCKER_TEST_CLI_PATH")
    if not access_key_id or not secret_access_key or not binary_path:
        pytest.fail(
            "live tests require LOCKER_TEST_ACCESS_KEY_ID, "
            "LOCKER_TEST_SECRET_ACCESS_KEY, and LOCKER_TEST_CLI_PATH"
        )

    client = Locker(
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        binary_path=binary_path,
    )

    assert isinstance(client.list(), list)
