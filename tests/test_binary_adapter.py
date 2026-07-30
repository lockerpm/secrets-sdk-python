import json
import logging

import pytest

from locker import __version__
from locker.binary_adapter import BinaryAdapter
from locker.error import (
    AlreadyExistsError,
    APIConnectionError,
    APIError,
    APIServerError,
    AuthenticationError,
    ConflictError,
    IntegrityError,
    InvalidRequestError,
    LocalStorageError,
    OperationCancelledError,
    OperationError,
    PermissionDeniedError,
    ProtocolError,
    RateLimitError,
    RequestRejectedError,
    ResourceNotFoundError,
    ResponseTooLargeError,
    ValidationError,
    from_rpc_error,
    safe_error_message,
)
from locker.process_runner import ProcessResult
from tests.fakes import (
    TEST_ACCESS_KEY_ID,
    TEST_SECRET_ACCESS_KEY,
    FakeBinaryManager,
    FakeProtocolRunner,
    RpcFailure,
    capabilities,
    fake_manager,
    secret,
)


def adapter(tmp_path, runner, **overrides):
    values = {
        "access_key_id": TEST_ACCESS_KEY_ID,
        "secret_access_key": TEST_SECRET_ACCESS_KEY,
        "api_base": "https://api.example.test/locker",
        "headers": {"CF-Access-Client-Id": "client-id"},
        "resttime": 45,
        "fetch": True,
        "binary_manager": fake_manager(tmp_path),
        "process_runner": runner,
    }
    values.update(overrides)
    return BinaryAdapter(**values)


def test_protocol_request_uses_stdin_context_and_negotiates_once(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": secret(
                key="DATABASE_PASSWORD",
                value="value",
            )
        }
    )
    subject = adapter(tmp_path, runner)

    result = subject.request(
        "secret.get",
        {"key": "DATABASE_PASSWORD", "environment": "production"},
    )
    subject.request("secret.get", {"key": "DATABASE_PASSWORD"})

    assert result["value"] == "value"
    assert [request["method"] for request in runner.requests] == [
        "system.capabilities",
        "secret.get",
        "secret.get",
    ]
    assert subject._binary_manager.rebind_calls == 3
    request = runner.requests[1]
    assert request["jsonrpc"] == "2.0"
    assert isinstance(request["id"], str)
    assert request["params"]["context"] == {
        "protocol_version": 1,
        "error_contract": "typed-v1",
        "credentials": {
            "access_key_id": TEST_ACCESS_KEY_ID,
            "secret_access_key": TEST_SECRET_ACCESS_KEY,
        },
        "client": {"name": "locker-python", "version": __version__},
        "transport": {
            "api_base": "https://api.example.test/locker",
            "headers": {"CF-Access-Client-Id": "client-id"},
        },
        "cache": {"force_refresh": True, "max_age_seconds": 45},
    }


def test_protocol_normalizes_surrounding_credential_whitespace(tmp_path):
    runner = FakeProtocolRunner({"secret.get": secret()})
    subject = adapter(
        tmp_path,
        runner,
        access_key_id=f" \t{TEST_ACCESS_KEY_ID}\r\n",
        secret_access_key=f"\n{TEST_SECRET_ACCESS_KEY} ",
    )

    subject.request("secret.get", {"key": "KEY"})

    credentials = runner.requests[-1]["params"]["context"]["credentials"]
    assert credentials == {
        "access_key_id": TEST_ACCESS_KEY_ID,
        "secret_access_key": TEST_SECRET_ACCESS_KEY,
    }


def test_protocol_omits_typed_errors_when_cli_does_not_advertise_them(
    tmp_path,
    monkeypatch,
):
    negotiated = capabilities()
    negotiated.pop("error_contracts")
    monkeypatch.setattr("tests.fakes.capabilities", lambda: negotiated)
    runner = FakeProtocolRunner({"secret.get": secret()})
    subject = adapter(tmp_path, runner)

    subject.request("secret.get", {"key": "KEY"})

    context = runner.requests[-1]["params"]["context"]
    assert "error_contract" not in context


def test_protocol_applies_negotiated_response_and_depth_limits(
    tmp_path,
    monkeypatch,
):
    negotiated = capabilities()
    negotiated["limits"]["max_response_bytes"] = 4096
    negotiated["limits"]["max_json_depth"] = 8
    monkeypatch.setattr("tests.fakes.capabilities", lambda: negotiated)
    runner = FakeProtocolRunner({"secret.get": secret()})
    subject = adapter(tmp_path, runner)

    subject.request("secret.get", {"key": "KEY"})

    assert runner.stdout_limits == [20 << 20, 4096]
    nested = "value"
    for _ in range(10):
        nested = [nested]
    with pytest.raises(InvalidRequestError, match="cannot be encoded"):
        subject.request("secret.get", {"key": "KEY", "future": nested})


def test_page_methods_are_additive_and_checked_before_operation_spawn(
    tmp_path,
    monkeypatch,
):
    negotiated = capabilities()
    negotiated["methods"].remove("secret.list_page")
    monkeypatch.setattr("tests.fakes.capabilities", lambda: negotiated)
    runner = FakeProtocolRunner({"secret.get": secret()})
    subject = adapter(tmp_path, runner)

    subject.request("secret.get", {"key": "KEY"})
    with pytest.raises(ProtocolError, match="does not support method"):
        subject.request("secret.list_page", {})

    assert [request["method"] for request in runner.requests] == [
        "system.capabilities",
        "secret.get",
    ]


def test_sensitive_values_are_not_logged(tmp_path, caplog):
    runner = FakeProtocolRunner(
        {
            "secret.create": secret(
                key="TOKEN",
                value="super-secret-value",
            )
        }
    )
    subject = adapter(tmp_path, runner)

    subject.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG, logger="locker"):
            subject.request(
                "secret.create",
                {"key": "TOKEN", "value": "super-secret-value"},
            )
    finally:
        subject.logger.removeHandler(caplog.handler)

    messages = caplog.text
    assert TEST_SECRET_ACCESS_KEY not in messages
    assert "super-secret-value" not in messages
    assert "secret.create" in messages


@pytest.mark.parametrize(
    ("code", "kind", "retryable", "exception_type"),
    [
        (-32000, "operation_error", False, OperationError),
        (-32000, "cancelled", False, OperationCancelledError),
        (-32000, "request_rejected", False, RequestRejectedError),
        (-32000, "response_too_large", False, ResponseTooLargeError),
        (-32000, "conflict", False, ConflictError),
        (-32000, "duplicate_hash", False, AlreadyExistsError),
        (-32000, "validation_error", False, ValidationError),
        (-32000, "integrity_error", False, IntegrityError),
        (-32000, "data_integrity_error", False, IntegrityError),
        (-32001, "missing_credentials", False, AuthenticationError),
        (-32001, "invalid_access_key_id", False, AuthenticationError),
        (-32001, "malformed_secret_access_key", False, AuthenticationError),
        (-32001, "invalid_secret_access_key", False, AuthenticationError),
        (-32001, "unauthorized", False, AuthenticationError),
        (-32003, "permission_denied", False, PermissionDeniedError),
        (-32004, "not_found_error", False, ResourceNotFoundError),
        (-32009, "conflict", False, ConflictError),
        (-32009, "already_exists", False, AlreadyExistsError),
        (-32009, "secret_already_exists", False, AlreadyExistsError),
        (-32009, "environment_already_exists", False, AlreadyExistsError),
        (-32022, "validation_error", False, ValidationError),
        (-32029, "rate_limit_error", True, RateLimitError),
        (-32050, "network_error", True, APIConnectionError),
        (-32051, "server_error", True, APIServerError),
        (-32051, "internal_error", True, APIServerError),
        (-32060, "database_error", False, LocalStorageError),
        # Integrity failures are never retryable, even if malformed metadata
        # from an older CLI incorrectly claims otherwise.
        (-32070, "integrity_error", True, IntegrityError),
    ],
)
def test_numeric_error_mapping(tmp_path, code, kind, retryable, exception_type):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                code,
                kind,
                message="Safe Locker error message",
                retryable=retryable,
            )
        }
    )
    subject = adapter(tmp_path, runner)

    with pytest.raises(exception_type) as captured:
        subject.request("secret.get", {"key": "MISSING"})

    assert captured.value.code == code
    assert captured.value.kind == kind
    assert captured.value.retryable is (retryable and code != -32070 and kind != "internal_error")
    assert captured.value.request_id == runner.requests[-1]["id"]
    expected_message = safe_error_message(code, kind)
    assert captured.value.user_message == expected_message
    assert str(captured.value) == (f"Request {runner.requests[-1]['id']}: {expected_message}")
    assert "Safe Locker error message" not in repr(captured.value)
    assert "Safe Locker error message" not in json.dumps(captured.value.json_body)
    assert isinstance(captured.value, APIError)


def test_unknown_application_error_maps_to_public_operation_error(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32099,
                "future_operation_error",
                retryable=False,
            )
        }
    )
    subject = adapter(tmp_path, runner)

    with pytest.raises(OperationError) as captured:
        subject.request("secret.get", {"key": "MISSING"})

    assert captured.value.code == -32099
    assert captured.value.kind == "future_operation_error"
    assert captured.value.http_status is None
    assert isinstance(captured.value, APIError)


@pytest.mark.parametrize(
    ("code", "kind", "wire_message", "wire_retryable", "expected_message", "expected_retryable"),
    [
        (
            -32070,
            "secret_already_exists",
            "malicious mismatch",
            True,
            "data integrity verification failed",
            False,
        ),
        (
            -32001,
            "service_unavailable",
            "malicious mismatch",
            True,
            "authentication failed",
            False,
        ),
        (
            -32051,
            "conflict",
            "malicious mismatch",
            True,
            "the service is temporarily unavailable",
            True,
        ),
        (
            -32099,
            "secret_already_exists",
            "malicious mismatch",
            True,
            "the Locker operation failed",
            True,
        ),
    ],
)
def test_numeric_code_controls_message_and_retry_semantics(
    tmp_path,
    code,
    kind,
    wire_message,
    wire_retryable,
    expected_message,
    expected_retryable,
):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                code,
                kind,
                message=wire_message,
                retryable=wire_retryable,
            )
        }
    )

    with pytest.raises(APIError) as captured:
        adapter(tmp_path, runner).request("secret.get", {"key": "MISSING"})

    assert captured.value.user_message == expected_message
    assert captured.value.retryable is expected_retryable
    assert wire_message not in repr(captured.value)


def test_rpc_error_payload_discards_unknown_wire_fields():
    mapped = from_rpc_error(
        {
            "code": -32022,
            "message": "untrusted detail",
            "unknown": "sensitive top-level value",
            "data": {
                "protocol_version": 1,
                "kind": "validation_error",
                "retryable": False,
                "unknown": "sensitive metadata value",
            },
        },
        "request-safe-123",
    )

    serialized = json.dumps(mapped.json_body)
    assert "untrusted detail" not in serialized
    assert "sensitive top-level value" not in serialized
    assert "sensitive metadata value" not in serialized


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (-32700, "parse_error"),
        (-32600, "invalid_request"),
        (-32601, "method_not_found"),
        (-32602, "invalid_params"),
        (-32603, "internal_protocol_error"),
        (-32000, "operation_error"),
        (-32001, "unauthorized"),
        (-32003, "forbidden"),
        (-32004, "secret_not_found"),
        (-32009, "conflict"),
        (-32022, "validation_error"),
        (-32060, "database_error"),
        (-32070, "integrity_error"),
    ],
)
def test_known_non_retryable_codes_ignore_inconsistent_wire_metadata(
    tmp_path,
    code,
    kind,
):
    runner = FakeProtocolRunner({"secret.get": RpcFailure(code, kind, retryable=True)})

    with pytest.raises(Exception) as captured:
        adapter(tmp_path, runner).request("secret.get", {"key": "MISSING"})

    assert captured.value.retryable is False


def test_rate_limit_exposes_bounded_retry_after_seconds(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32029,
                "rate_limited",
                retryable=True,
                retry_after_seconds=37,
            )
        }
    )

    with pytest.raises(RateLimitError) as captured:
        adapter(tmp_path, runner).request("secret.get", {"key": "MISSING"})

    assert captured.value.retryable is True
    assert captured.value.retry_after_seconds == 37


def test_backend_request_id_is_separate_from_rpc_request_id(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32022,
                "validation_error",
                server_request_id="backend-request-0001",
            )
        }
    )

    with pytest.raises(ValidationError) as captured:
        adapter(tmp_path, runner).request("secret.get", {"key": "MISSING"})

    assert captured.value.request_id == runner.requests[-1]["id"]
    assert captured.value.server_request_id == "backend-request-0001"
    assert captured.value.server_request_id != captured.value.request_id


def test_error_code_outside_protocol_ranges_fails_as_protocol_error(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32123,
                "invalid_future_code",
                retryable=False,
            )
        }
    )
    subject = adapter(tmp_path, runner)

    with pytest.raises(ProtocolError) as captured:
        subject.request("secret.get", {"key": "MISSING"})

    assert captured.value.code == -32123
    assert captured.value.kind == "invalid_future_code"


@pytest.mark.parametrize(
    ("code", "kind", "exception_type"),
    [
        (-32009, "conflict", ConflictError),
        (-32009, "secret_already_exists", AlreadyExistsError),
        (-32022, "validation_error", ValidationError),
        (-32000, "duplicate_hash", AlreadyExistsError),
        (-32000, "request_rejected", RequestRejectedError),
        (-32000, "response_too_large", ResponseTooLargeError),
        (-32000, "cancelled", OperationCancelledError),
        (-32000, "validation_error", ValidationError),
        (-32000, "integrity_error", IntegrityError),
    ],
)
def test_non_retryable_domain_invariants_override_legacy_metadata(
    tmp_path,
    code,
    kind,
    exception_type,
):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                code,
                kind,
                retryable=True,
            )
        }
    )
    subject = adapter(tmp_path, runner)

    with pytest.raises(exception_type) as captured:
        subject.request("secret.get", {"key": "MISSING"})

    assert captured.value.retryable is False


def test_rejects_mismatched_response_id(tmp_path):
    class MismatchedRunner(FakeProtocolRunner):
        def run(
            self,
            binary_path,
            request,
            timeout,
            *,
            stdout_limit=None,
            cancel_event=None,
        ):
            result = super().run(
                binary_path,
                request,
                timeout,
                stdout_limit=stdout_limit,
                cancel_event=cancel_event,
            )
            response = json.loads(result.stdout)
            response["id"] = "different-id"
            return ProcessResult(
                stdout=json.dumps(response).encode(),
                stderr=b"",
                exit_code=0,
                duration_seconds=0,
            )

    subject = adapter(tmp_path, MismatchedRunner())

    with pytest.raises(ProtocolError, match="request ID"):
        subject.capabilities()


def test_binary_replacement_renegotiates_and_binds_cli_version(tmp_path):
    runner = FakeProtocolRunner({"secret.get": secret()})
    subject = adapter(tmp_path, runner)

    subject.request("secret.get", {"key": "FIRST"})
    binary = subject.get_binary_file()
    with open(binary, "ab") as executable:
        executable.write(b"replacement")
    subject.request("secret.get", {"key": "SECOND"})

    assert [request["method"] for request in runner.requests].count("system.capabilities") == 2

    class VersionMismatchRunner(FakeProtocolRunner):
        def run(
            self,
            binary_path,
            request,
            timeout,
            *,
            stdout_limit=None,
            cancel_event=None,
        ):
            result = super().run(
                binary_path,
                request,
                timeout,
                stdout_limit=stdout_limit,
                cancel_event=cancel_event,
            )
            response = json.loads(result.stdout)
            if json.loads(request)["method"] != "system.capabilities":
                response["result"]["meta"]["cli_version"] = "different-cli"
            return ProcessResult(
                stdout=json.dumps(response).encode(),
                stderr=b"",
                exit_code=0,
                duration_seconds=0,
            )

    mismatched = adapter(
        tmp_path,
        VersionMismatchRunner({"secret.get": secret()}),
    )
    with pytest.raises(ProtocolError, match="differs from negotiated"):
        mismatched.request("secret.get", {"key": "MISMATCHED"})

    class CapabilityVersionMismatchRunner(FakeProtocolRunner):
        def run(
            self,
            binary_path,
            request,
            timeout,
            *,
            stdout_limit=None,
            cancel_event=None,
        ):
            result = super().run(
                binary_path,
                request,
                timeout,
                stdout_limit=stdout_limit,
                cancel_event=cancel_event,
            )
            response = json.loads(result.stdout)
            response["result"]["meta"]["cli_version"] = "different-cli"
            return ProcessResult(
                stdout=json.dumps(response).encode(),
                stderr=b"",
                exit_code=0,
                duration_seconds=0,
            )

    capability_directory = tmp_path / "capability-version"
    capability_directory.mkdir()
    with pytest.raises(ProtocolError, match="capability version differs"):
        adapter(
            capability_directory,
            CapabilityVersionMismatchRunner(),
        ).capabilities()


def test_legacy_call_translates_empty_secret_value(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.create": secret(
                key="EMPTY",
                value="",
            )
        }
    )
    subject = adapter(tmp_path, runner)

    result = subject.call(
        ["secret", "create"],
        params={"key": "EMPTY", "value": "", "description": ""},
    )

    assert result["value"] == ""
    params = runner.requests[-1]["params"]
    assert params["value"] == ""
    assert params["description"] == ""


def test_interpret_legacy_not_found_error():
    subject = BinaryAdapter(
        binary_manager=FakeBinaryManager("unused"),
        process_runner=FakeProtocolRunner(),
    )
    body = json.dumps(
        {
            "object": "error",
            "error": "not_found_error",
            "message": "Not found",
        }
    )

    with pytest.raises(ResourceNotFoundError):
        subject.interpret_response(body)


def test_interpret_legacy_error_discards_unsafe_kind_and_correlation_id():
    subject = BinaryAdapter(
        binary_manager=FakeBinaryManager("unused"),
        process_runner=FakeProtocolRunner(),
    )
    payload = {
        "object": "error",
        "status_code": 400,
        "error": "validation\ninjected",
        "message": "untrusted detail",
        "request_id": "unsafe\nrequest",
        "server_request_id": "unsafe/request/id",
    }

    with pytest.raises(ValidationError) as captured:
        subject.interpret_response(json.dumps(payload))

    assert captured.value.kind is None
    assert captured.value.request_id is None
    assert captured.value.server_request_id is None
    assert "validation\ninjected" not in repr(captured.value)
    assert "unsafe\nrequest" not in repr(captured.value)
    assert "validation\ninjected" not in json.dumps(captured.value.json_body)


@pytest.mark.parametrize(
    ("status_code", "kind", "exception_type"),
    [
        (401, "unauthorized", AuthenticationError),
        (403, "forbidden", PermissionDeniedError),
        (404, "secret_not_found", ResourceNotFoundError),
        (400, "validation_error", ValidationError),
        (409, "conflict", ConflictError),
        (500, "integrity_error", IntegrityError),
    ],
)
def test_interpret_legacy_known_nonretryable_errors_ignore_wire_retry(
    status_code,
    kind,
    exception_type,
):
    subject = BinaryAdapter(
        binary_manager=FakeBinaryManager("unused"),
        process_runner=FakeProtocolRunner(),
    )

    with pytest.raises(exception_type) as captured:
        subject.interpret_response(
            json.dumps(
                {
                    "object": "error",
                    "status_code": status_code,
                    "error": kind,
                    "message": "untrusted detail",
                    "retryable": True,
                }
            )
        )

    assert captured.value.retryable is False


@pytest.mark.parametrize(
    ("payload", "exception_type", "code", "retryable"),
    [
        (
            {
                "status_code": 400,
                "error": "duplicate_hash",
                "message": "Secret already exists",
            },
            AlreadyExistsError,
            -32009,
            False,
        ),
        (
            {
                "status_code": 409,
                "error": "conflict",
                "message": "Resource state changed",
            },
            ConflictError,
            -32009,
            False,
        ),
        (
            {
                "status_code": 422,
                "error": "validation_error",
                "message": "Invalid operation data",
            },
            ValidationError,
            -32022,
            False,
        ),
        (
            {
                "status_code": 400,
                "error": "request_rejected",
                "message": "Legacy request rejected",
            },
            RequestRejectedError,
            -32000,
            False,
        ),
        (
            {
                "status_code": 500,
                "error": "integrity_error",
                "message": "Integrity check failed",
                "retryable": True,
            },
            IntegrityError,
            -32070,
            False,
        ),
        (
            {
                "status_code": 503,
                "error": "server_error",
                "message": "Server unavailable",
            },
            APIServerError,
            -32051,
            True,
        ),
        (
            {
                "status_code": 500,
                "error": "internal_error",
                "message": "Private implementation detail",
                "retryable": True,
            },
            APIServerError,
            -32051,
            False,
        ),
    ],
)
def test_interpret_legacy_error_uses_typed_taxonomy(
    payload,
    exception_type,
    code,
    retryable,
):
    subject = BinaryAdapter(
        binary_manager=FakeBinaryManager("unused"),
        process_runner=FakeProtocolRunner(),
    )
    payload = {
        "object": "error",
        "request_id": "legacy-request",
        "server_request_id": "backend-request-0001",
        **payload,
    }

    with pytest.raises(exception_type) as captured:
        subject.interpret_response(json.dumps(payload))

    assert captured.value.code == code
    assert captured.value.kind == payload["error"]
    assert captured.value.retryable is retryable
    assert captured.value.request_id == "legacy-request"
    assert captured.value.server_request_id == "backend-request-0001"
    assert captured.value.http_status == payload["status_code"]
    assert captured.value.user_message == safe_error_message(code, payload["error"])
    assert payload["message"] not in json.dumps(captured.value.json_body)
    assert isinstance(captured.value, APIError)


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
def test_interpret_legacy_error_discards_untrusted_server_request_id(
    server_request_id,
):
    subject = BinaryAdapter(
        binary_manager=FakeBinaryManager("unused"),
        process_runner=FakeProtocolRunner(),
    )
    payload = {
        "object": "error",
        "request_id": "legacy-request",
        "server_request_id": server_request_id,
        "status_code": 422,
        "error": "validation_error",
        "message": "Invalid operation data",
    }

    with pytest.raises(ValidationError) as captured:
        subject.interpret_response(json.dumps(payload))

    assert captured.value.request_id == "legacy-request"
    assert captured.value.server_request_id is None
