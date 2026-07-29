import json
import logging

import pytest

from locker import __version__
from locker.binary_adapter import BinaryAdapter
from locker.error import (
    AuthenticationError,
    InvalidRequestError,
    ProtocolError,
    ResourceNotFoundError,
)
from locker.process_runner import ProcessResult
from tests.fakes import (
    FakeBinaryManager,
    FakeProtocolRunner,
    RpcFailure,
    capabilities,
    fake_manager,
    secret,
)


def adapter(tmp_path, runner, **overrides):
    values = {
        "access_key_id": "access-id",
        "secret_access_key": "secret-key",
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
        "credentials": {
            "access_key_id": "access-id",
            "secret_access_key": "secret-key",
        },
        "client": {"name": "locker-python", "version": __version__},
        "transport": {
            "api_base": "https://api.example.test/locker",
            "headers": {"CF-Access-Client-Id": "client-id"},
        },
        "cache": {"force_refresh": True, "max_age_seconds": 45},
    }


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
    assert "secret-key" not in messages
    assert "super-secret-value" not in messages
    assert "secret.create" in messages


@pytest.mark.parametrize(
    ("code", "kind", "exception_type"),
    [
        (-32001, "invalid_secret_access_key", AuthenticationError),
        (-32004, "not_found_error", ResourceNotFoundError),
    ],
)
def test_numeric_error_mapping(tmp_path, code, kind, exception_type):
    runner = FakeProtocolRunner({"secret.get": RpcFailure(code, kind, retryable=False)})
    subject = adapter(tmp_path, runner)

    with pytest.raises(exception_type) as captured:
        subject.request("secret.get", {"key": "MISSING"})

    assert captured.value.code == code
    assert captured.value.kind == kind
    assert captured.value.retryable is False
    assert captured.value.request_id == runner.requests[-1]["id"]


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
