import hashlib
import json
from importlib import resources
from pathlib import Path

import locker.error as locker_error

_CATALOG_SHA256 = "631ac21d6add27f7bac24e889fc565ca4cdb790c45ee4068c489481ca58594f5"
_CATALOG_FILENAME = "locker-rpc-errors.v1.json"
_PYTHON_ERROR_NAME_OVERRIDES = {
    "NetworkError": "APIConnectionError",
    "NotFoundError": "ResourceNotFoundError",
    "ServerError": "APIServerError",
    "StorageError": "LocalStorageError",
}


def catalog_bytes():
    return resources.files("locker").joinpath("data").joinpath(_CATALOG_FILENAME).read_bytes()


def catalog():
    return json.loads(catalog_bytes())


def python_error_type(catalog_name):
    python_name = _PYTHON_ERROR_NAME_OVERRIDES.get(catalog_name, catalog_name)
    return getattr(locker_error, python_name)


def test_vendored_rpc_error_catalog_is_canonical_and_packaged():
    raw = catalog_bytes()
    document = json.loads(raw)

    assert hashlib.sha256(raw).hexdigest() == _CATALOG_SHA256
    assert document["schema_version"] == 1
    assert document["protocol"] == "locker.sdk/1"
    assert document["optional_metadata"] == {
        "retry_after_seconds": {
            "rpc_code": locker_error.CODE_RATE_LIMITED,
            "minimum": 0,
            "maximum": 86400,
        },
        "server_request_id": {
            "minimum_length": 16,
            "maximum_length": 128,
            "pattern": "^[A-Za-z0-9_-]+$",
        },
    }

    package_configuration = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert '"data/*.json"' in package_configuration


def test_every_catalog_entry_matches_python_message_type_and_retry_semantics():
    seen = set()
    for entry in catalog()["errors"]:
        identity = (entry["rpc_code"], entry["kind"])
        assert identity not in seen
        seen.add(identity)

        assert locker_error.safe_error_message(entry["rpc_code"], entry["kind"]) == entry["message"]
        mapped = locker_error.from_rpc_error(
            {
                "code": entry["rpc_code"],
                "message": "untrusted wire message",
                "data": {
                    "protocol_version": 1,
                    "kind": entry["kind"],
                    "retryable": entry["retryable"],
                },
            },
            "rpc-request-0001",
        )
        assert type(mapped) is python_error_type(entry["sdk_error"])
        assert mapped.user_message == entry["message"]
        assert mapped.retryable is entry["retryable"]
        assert mapped.retry_after_seconds is None
        assert mapped.request_id == "rpc-request-0001"
        assert mapped.server_request_id is None
        assert "untrusted wire message" not in json.dumps(mapped.json_body)


def test_unknown_server_code_policy_matches_python_fallback():
    policy = catalog()["unknown_server_code_policy"]
    assert policy == {
        "minimum": -32099,
        "maximum": -32000,
        "sdk_error": "OperationError",
        "message": "the Locker operation failed",
        "preserve_retryable": True,
    }

    for code in (-32099, -32042):
        for retryable in (False, True):
            mapped = locker_error.from_rpc_error(
                {
                    "code": code,
                    "message": "untrusted future message",
                    "data": {
                        "protocol_version": 1,
                        "kind": "future_operation_error",
                        "retryable": retryable,
                    },
                },
                "rpc-request-0001",
            )
            assert type(mapped) is locker_error.OperationError
            assert mapped.user_message == policy["message"]
            assert mapped.retryable is retryable


def test_catalog_retry_after_boundaries_are_exposed():
    metadata = catalog()["optional_metadata"]["retry_after_seconds"]

    for delay in (metadata["minimum"], metadata["maximum"]):
        mapped = locker_error.from_rpc_error(
            {
                "code": metadata["rpc_code"],
                "message": "untrusted rate-limit message",
                "data": {
                    "protocol_version": 1,
                    "kind": "rate_limited",
                    "retryable": True,
                    "retry_after_seconds": delay,
                },
            },
            "rpc-request-0001",
        )
        assert type(mapped) is locker_error.RateLimitError
        assert mapped.retry_after_seconds == delay
