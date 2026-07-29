import json

import pytest

from locker.error import InvalidRequestError, ProtocolError, ValidationError
from locker.protocol import (
    MAX_JSON_DEPTH,
    MAX_REQUEST_BYTES,
    decode_response,
    encode_request,
    validate_capabilities,
    validate_method_result,
)
from tests.fakes import capabilities, secret

_UNSET = object()


def response(request_id, data):
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocol_version": 1,
                "data": data,
                "meta": {"cli_version": "1.2.3"},
            },
        }
    ).encode()


def error_response(
    *,
    message="the request is invalid",
    kind="validation_error",
    retry_after_seconds=_UNSET,
    server_request_id=_UNSET,
):
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "request-1",
            "error": {
                "code": -32022,
                "message": message,
                "data": {
                    "protocol_version": 1,
                    "kind": kind,
                    "retryable": False,
                    **(
                        {"retry_after_seconds": retry_after_seconds}
                        if retry_after_seconds is not _UNSET
                        else {}
                    ),
                    **(
                        {"server_request_id": server_request_id}
                        if server_request_id is not _UNSET
                        else {}
                    ),
                },
            },
        }
    ).encode()


def test_encode_request_is_compact_utf8():
    request_id, raw = encode_request(
        "secret.create",
        {"value": "mật-khẩu"},
        request_id="request-1",
    )

    assert request_id == "request-1"
    assert b" " not in raw
    assert json.loads(raw)["params"]["value"] == "mật-khẩu"


def test_encode_request_rejects_oversized_values():
    with pytest.raises(InvalidRequestError, match="20 MiB"):
        encode_request(
            "secret.create",
            {"value": "x" * MAX_REQUEST_BYTES},
        )


def test_protocol_rejects_non_scalar_unicode_and_non_string_object_keys():
    with pytest.raises(InvalidRequestError, match="cannot be encoded"):
        encode_request("secret.create", {"value": "\ud800"})

    with pytest.raises(InvalidRequestError, match="cannot be encoded"):
        encode_request("secret.create", {1: "value"})

    raw = (
        b'{"jsonrpc":"2.0","id":"request-1",'
        b'"result":{"protocol_version":1,"data":"\\ud800",'
        b'"meta":{"cli_version":"1.2.3"}}}'
    )
    with pytest.raises(ProtocolError, match="invalid JSON"):
        decode_response(raw, "request-1")


def test_protocol_rejects_excessive_json_nesting():
    nested = "value"
    for _ in range(MAX_JSON_DEPTH + 1):
        nested = [nested]

    with pytest.raises(InvalidRequestError, match="cannot be encoded"):
        encode_request("secret.create", {"value": nested})

    envelope = {
        "jsonrpc": "2.0",
        "id": "request-1",
        "result": {
            "protocol_version": 1,
            "data": nested,
            "meta": {"cli_version": "1.2.3"},
        },
    }
    with pytest.raises(ProtocolError, match="invalid JSON"):
        decode_response(json.dumps(envelope).encode(), "request-1")


def test_decode_response_ignores_unknown_response_fields():
    raw = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "request-1",
            "future": True,
            "result": {
                "protocol_version": 1,
                "data": {"value": "secret"},
                "meta": {"cli_version": "1.2.3", "future": True},
                "future": True,
            },
        }
    ).encode()

    result = decode_response(raw, "request-1")

    assert result.data == {"value": "secret"}
    assert result.cli_version == "1.2.3"


def test_decode_response_rejects_duplicate_fields():
    raw = (
        b'{"jsonrpc":"2.0","id":"one","id":"one",'
        b'"result":{"protocol_version":1,"data":{},'
        b'"meta":{"cli_version":"1"}}}'
    )

    with pytest.raises(ProtocolError, match="invalid JSON"):
        decode_response(raw, "one")


def test_decode_response_rejects_nonstandard_json_constants():
    raw = (
        b'{"jsonrpc":"2.0","id":"one",'
        b'"result":{"protocol_version":1,"data":NaN,'
        b'"meta":{"cli_version":"1"}}}'
    )

    with pytest.raises(ProtocolError, match="invalid JSON"):
        decode_response(raw, "one")


@pytest.mark.parametrize(
    "message",
    [
        "",
        "x" * 513,
        "invalid\nmessage",
        "invalid\tmessage",
        "invalid\u007fmessage",
        "invalid\u0085message",
    ],
)
def test_decode_response_rejects_unbounded_or_controlled_error_messages(message):
    with pytest.raises(ProtocolError, match="invalid message"):
        decode_response(error_response(message=message), "request-1")


@pytest.mark.parametrize(
    "kind",
    [
        "",
        "ValidationError",
        "validation-error",
        "validation\nerror",
        "1validation_error",
        "x" * 65,
    ],
)
def test_decode_response_rejects_invalid_error_kinds(kind):
    with pytest.raises(ProtocolError, match="invalid kind"):
        decode_response(error_response(kind=kind), "request-1")


@pytest.mark.parametrize("delay", [None, True, -1, 86401, 1.5, "10"])
def test_decode_response_rejects_invalid_retry_after_seconds(delay):
    with pytest.raises(ProtocolError, match="retry-after"):
        decode_response(
            error_response(retry_after_seconds=delay),
            "request-1",
        )


@pytest.mark.parametrize("server_request_id", ["a" * 16, "A0_-" * 32])
def test_decode_response_exposes_bounded_server_request_id(server_request_id):
    with pytest.raises(ValidationError) as captured:
        decode_response(
            error_response(server_request_id=server_request_id),
            "request-1",
        )

    assert captured.value.request_id == "request-1"
    assert captured.value.server_request_id == server_request_id


@pytest.mark.parametrize(
    "server_request_id",
    [
        None,
        True,
        123,
        "",
        "a" * 15,
        "a" * 129,
        "a" * 15 + ".",
        "a" * 15 + "\n",
        "a" * 15 + "\u0085",
    ],
)
def test_decode_response_rejects_invalid_server_request_id(server_request_id):
    with pytest.raises(ProtocolError, match="invalid server request ID"):
        decode_response(
            error_response(server_request_id=server_request_id),
            "request-1",
        )


def test_capability_validation_requires_v1_and_method():
    value = capabilities()
    value["limits"]["max_json_depth"] = 256

    assert validate_capabilities(value, "secret.get") is value

    value["protocol"]["min_version"] = 2
    with pytest.raises(ProtocolError, match="protocol v1"):
        validate_capabilities(value)


def test_capability_validation_rejects_duplicate_methods():
    value = capabilities()
    value["methods"].append(value["methods"][0])

    with pytest.raises(ProtocolError, match="duplicate methods"):
        validate_capabilities(value)


@pytest.mark.parametrize(
    "error_contracts",
    [
        "typed-v1",
        ["typed-v1", "typed-v1"],
        ["Typed-v1"],
        ["typed_v1"],
        ["x" * 33],
        [1],
        ["typed-v1"] * 9,
    ],
)
def test_capability_validation_rejects_invalid_error_contracts(error_contracts):
    value = capabilities()
    value["error_contracts"] = error_contracts

    with pytest.raises(ProtocolError, match="error-contract"):
        validate_capabilities(value)


def test_capability_validation_allows_absent_and_unknown_safe_error_contracts():
    legacy = capabilities()
    legacy.pop("error_contracts")
    future = capabilities()
    future["error_contracts"].append("typed-v2")

    assert validate_capabilities(legacy) is legacy
    assert validate_capabilities(future) is future


def test_capability_validation_requires_response_limit():
    value = capabilities()
    value["limits"].pop("max_response_bytes")

    with pytest.raises(ProtocolError, match="response-size"):
        validate_capabilities(value)


@pytest.mark.parametrize("missing", ["secret.get", "system.capabilities"])
def test_capability_validation_rejects_incomplete_methods_and_invalid_limits(missing):
    missing_method = capabilities()
    missing_method["methods"].remove(missing)
    with pytest.raises(ProtocolError, match="required methods"):
        validate_capabilities(missing_method)

    invalid_depth = capabilities()
    invalid_depth["limits"]["max_json_depth"] = 0
    with pytest.raises(ProtocolError, match="JSON-depth"):
        validate_capabilities(invalid_depth)

    invalid_range = capabilities()
    invalid_range["protocol"]["min_version"] = 0
    with pytest.raises(ProtocolError, match="protocol v1"):
        validate_capabilities(invalid_range)


def test_page_capabilities_are_additive():
    value = capabilities()
    value["methods"].remove("secret.list_page")

    assert validate_capabilities(value, "secret.list") is value
    with pytest.raises(ProtocolError, match="does not support method"):
        validate_capabilities(value, "secret.list_page")


def test_method_result_validation_requires_complete_safe_dtos():
    secret = {
        "object": "secret",
        "id": "secret-id",
        "creation_date": 1,
        "revision_date": 2,
        "updated_date": None,
        "deleted_date": None,
        "last_use_date": None,
        "project_id": 42,
        "environment_id": None,
        "environment_name": None,
        "key": "KEY",
        "value": "",
        "description": "",
        "future": True,
    }

    assert validate_method_result("secret.get", secret) is secret

    missing = dict(secret)
    missing.pop("value")
    with pytest.raises(ProtocolError, match="incomplete secret"):
        validate_method_result("secret.get", missing)

    internal = dict(secret, secret_hash="must-not-leak")
    with pytest.raises(ProtocolError, match="internal secret metadata"):
        validate_method_result("secret.get", internal)

    invalid_number = dict(secret, creation_date=float("inf"))
    with pytest.raises(ProtocolError, match="creation_date"):
        validate_method_result("secret.get", invalid_number)


def test_method_result_validation_checks_every_list_item():
    with pytest.raises(ProtocolError, match="incomplete environment"):
        validate_method_result(
            "environment.list",
            [{"object": "environment"}],
        )


def test_method_result_validation_checks_bounded_pages():
    page = {
        "object": "secret_page",
        "items": [secret()],
        "next_cursor": "opaque-cursor",
    }
    assert validate_method_result("secret.list_page", page) is page

    invalid_cursor = dict(page, next_cursor="")
    with pytest.raises(ProtocolError, match="page cursor"):
        validate_method_result("secret.list_page", invalid_cursor)

    oversized = dict(page, items=[secret()] * 1001)
    with pytest.raises(ProtocolError, match="page items"):
        validate_method_result("secret.list_page", oversized)
