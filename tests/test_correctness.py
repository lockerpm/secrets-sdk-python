import copy
import inspect
import json
import pickle
from pathlib import Path

import pytest
from packaging.version import Version

from locker import __version__
from locker.error import InvalidRequestError, LockerError
from locker.ls_object import LSObject
from locker.ls_resources import Environment, Secret
from locker.ls_resources.abstract import APIResource, SingletonAPIResource
from locker.ls_resources.abstract.deletable_api_resource import (
    DeletableAPIResource,
)
from locker.util import api_encode
from tests.fakes import (
    TEST_ACCESS_KEY_ID,
    TEST_SECRET_ACCESS_KEY,
    FakeProtocolRunner,
    environment,
    fake_manager,
    secret,
)


def test_package_and_checkout_versions_are_canonical():
    metadata_path = Path(__file__).parents[1] / "locker" / "__about__.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    base = Version(metadata["version"])
    current = Version(__version__)

    assert not base.is_prerelease and not base.is_devrelease and not base.local
    assert not current.local


def test_package_metadata_has_no_legacy_cli_distribution_pin():
    metadata_path = Path(__file__).parents[1] / "locker" / "__about__.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert "binary_version" not in metadata
    assert "binary_checksum" not in metadata
    assert "cli_distribution" not in metadata


def test_invalid_request_error_preserves_all_fields():
    subject = InvalidRequestError(
        "invalid",
        "key",
        http_body="body",
        http_status=400,
        json_body={"details": True},
        headers={"request-id": "request-1"},
        code=-32602,
        status_code=400,
        kind="invalid_params",
    )

    assert subject.param == "key"
    assert subject.http_body == "body"
    assert subject.http_status == 400
    assert subject.code == -32602
    assert subject.status_code == 400
    assert subject.request_id == "request-1"


def test_error_json_body_never_uses_missing_global_credentials():
    subject = LockerError(
        "failure",
        json_body={"error": {"object": "error", "message": "failure"}},
    )

    assert subject.error is not None
    assert subject.error.message == "failure"
    assert subject.error.access_key_id is None
    assert subject.error.secret_access_key is None


def test_locker_object_copy_preserves_runtime_credentials_but_pickle_drops_them():
    subject = LSObject(
        "object-id",
        "access-id",
        "secret-key",
        api_base="https://example.test",
        api_version="v1",
    )
    subject["key"] = "value"

    copied = copy.copy(subject)
    restored = pickle.loads(pickle.dumps(subject))

    for value in (copied, restored):
        assert value.id == "object-id"
        assert value.key == "value"
    assert copied.access_key_id == "access-id"
    assert copied.secret_access_key == "secret-key"
    assert restored.access_key_id is None
    assert restored.secret_access_key is None


def test_api_encode_uses_locker_id():
    subject = LSObject("object-id")

    assert list(api_encode({"resource": subject})) == [("resource", "object-id")]


def test_secret_string_representations_redact_the_value():
    subject = Secret.construct_from(
        {
            "object": "secret",
            "id": "secret-id",
            "key": "DATABASE_PASSWORD",
            "value": "must-never-appear",
        },
        None,
        None,
    )

    assert "must-never-appear" not in str(subject)
    assert "must-never-appear" not in repr(subject)
    assert subject.to_dict()["value"] == "must-never-appear"


def test_legacy_resource_updates_translate_without_sensitive_command_flags(
    tmp_path,
):
    runner = FakeProtocolRunner(
        {
            "secret.update": secret(key="EMPTY", value=""),
            "environment.update": environment(
                name="production",
                external_url="",
            ),
        }
    )
    transport = {
        "access_key_id": TEST_ACCESS_KEY_ID,
        "secret_access_key": TEST_SECRET_ACCESS_KEY,
        "_binary_manager": fake_manager(tmp_path),
        "_process_runner": runner,
    }

    Secret.modify(key="EMPTY", value="", **transport)
    assert runner.requests[-1]["params"]["changes"]["value"] == ""
    Environment.modify(
        name="production",
        external_url="",
        **transport,
    )
    assert runner.requests[-1]["params"]["changes"]["external_url"] == ""


def test_delete_fails_explicitly_in_protocol_v1():
    with pytest.raises(InvalidRequestError, match="not supported"):
        DeletableAPIResource._cls_delete("id")


def test_legacy_resource_base_classes_are_explicit_abstract_contracts():
    assert inspect.isabstract(APIResource)
    assert inspect.isabstract(SingletonAPIResource)
    assert not inspect.isabstract(Secret)
    assert not inspect.isabstract(Environment)
    assert Secret.class_cli() == "secret"
    assert Environment.class_cli() == "environment"
