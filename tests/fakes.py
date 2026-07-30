import json
from pathlib import Path

from locker.process_runner import ProcessResult

TEST_ACCESS_KEY_ID = "00000000-0000-4000-8000-000000000001"
TEST_SECRET_ACCESS_KEY = "dGVzdC1vbmx5LWNyZWRlbnRpYWw="  # locker:allow-secret -- test fixture

METHODS = [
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
]


def capabilities():
    return {
        "protocol": {
            "name": "locker.sdk",
            "min_version": 1,
            "max_version": 1,
            "transport": "json-rpc-2.0-stdio",
        },
        "cli": {"version": "9.9.9"},
        "methods": list(METHODS),
        "limits": {
            "max_request_bytes": 20 << 20,
            "max_response_bytes": 20 << 20,
            "max_json_depth": 256,
        },
        "error_contracts": ["typed-v1"],
    }


def secret(**overrides):
    value = {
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
        "value": "value",
        "description": "",
    }
    value.update(overrides)
    return value


def environment(**overrides):
    value = {
        "object": "environment",
        "id": "environment-id",
        "name": "production",
        "external_url": "",
        "description": "",
        "creation_date": 1,
        "revision_date": 2,
        "updated_date": None,
        "project_id": 42,
    }
    value.update(overrides)
    return value


class FakeBinaryManager:
    def __init__(self, path):
        self.path = str(path)
        self.resolve_calls = 0
        self.install_calls = 0
        self.rebind_calls = 0

    def resolve(self, timeout=None, *, cancel_event=None):
        self.resolve_calls += 1
        return self.path

    def install(self, timeout=None, *, cancel_event=None):
        self.install_calls += 1
        return self.path

    def rebind_for_execution(self, binary_path, timeout=None, *, cancel_event=None):
        self.rebind_calls += 1
        if str(binary_path) != self.path:
            raise AssertionError("unexpected executable rebind path")
        return self.path


class FakeProtocolRunner:
    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})
        self.requests = []
        self.binary_paths = []
        self.stdout_limits = []
        self.timeouts = []

    def run(
        self,
        binary_path,
        request,
        timeout,
        *,
        stdout_limit=None,
        cancel_event=None,
    ):
        envelope = json.loads(request.decode("utf-8"))
        self.requests.append(envelope)
        self.binary_paths.append(binary_path)
        self.stdout_limits.append(stdout_limit)
        self.timeouts.append(timeout)
        method = envelope["method"]
        if method == "system.capabilities":
            response = self._success(envelope, capabilities())
        else:
            outcome = self.handlers.get(method)
            if callable(outcome):
                outcome = outcome(envelope)
            if isinstance(outcome, RpcFailure):
                response = {
                    "jsonrpc": "2.0",
                    "id": envelope["id"],
                    "error": {
                        "code": outcome.code,
                        "message": outcome.message,
                        "data": {
                            "protocol_version": 1,
                            "kind": outcome.kind,
                            "retryable": outcome.retryable,
                            **(
                                {"retry_after_seconds": outcome.retry_after_seconds}
                                if outcome.retry_after_seconds is not None
                                else {}
                            ),
                            **(
                                {"server_request_id": outcome.server_request_id}
                                if outcome.server_request_id is not None
                                else {}
                            ),
                        },
                    },
                }
            else:
                response = self._success(envelope, outcome)
        return ProcessResult(
            stdout=json.dumps(response).encode("utf-8"),
            stderr=b"",
            exit_code=0,
            duration_seconds=0.001,
        )

    @staticmethod
    def _success(request, data):
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "protocol_version": 1,
                "data": data,
                "meta": {"cli_version": "9.9.9"},
            },
        }


class RpcFailure:
    def __init__(
        self,
        code,
        kind,
        message="Locker operation failed",
        retryable=False,
        retry_after_seconds=None,
        server_request_id=None,
    ):
        self.code = code
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.server_request_id = server_request_id


def fake_manager(tmp_path: Path):
    path = tmp_path / "locker-test-binary"
    path.touch()
    return FakeBinaryManager(path)
