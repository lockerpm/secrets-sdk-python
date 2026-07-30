import logging
import threading
from dataclasses import FrozenInstanceError

import pytest

from locker import Locker
from locker.error import (
    CODE_NETWORK,
    CODE_RATE_LIMITED,
    AlreadyExistsError,
    APIConnectionError,
    AuthenticationError,
    CliRunError,
    InvalidRequestError,
    ProtocolError,
    ResourceNotFoundError,
)
from locker.ls_resources import Environment, Secret
from locker.models import EnvironmentPage, SecretPage
from tests.fakes import (
    TEST_ACCESS_KEY_ID,
    TEST_SECRET_ACCESS_KEY,
    FakeProtocolRunner,
    RpcFailure,
    fake_manager,
)

SECRET = {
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
    "key": "DATABASE_PASSWORD",
    "value": "value",
    "description": "",
}

ENVIRONMENT = {
    "object": "environment",
    "id": "environment-id",
    "name": "production",
    "external_url": "https://example.test",
    "description": "",
    "creation_date": 1,
    "revision_date": 2,
    "updated_date": None,
    "project_id": 42,
}


def client(tmp_path, runner):
    return Locker(
        access_key_id=TEST_ACCESS_KEY_ID,
        secret_access_key=TEST_SECRET_ACCESS_KEY,
        options={
            "_binary_manager": fake_manager(tmp_path),
            "_process_runner": runner,
        },
    )


def test_options_are_not_overwritten_by_omitted_keyword_defaults(tmp_path):
    subject = Locker(
        access_key_id=TEST_ACCESS_KEY_ID,
        secret_access_key=TEST_SECRET_ACCESS_KEY,
        options={
            "thread_locking": True,
            "max_network_retries": 3,
            "resttime": 45,
            "fetch": True,
            "timeout": 12,
            "insecure_skip_tls_verify": True,
            "_binary_manager": fake_manager(tmp_path),
            "_process_runner": FakeProtocolRunner(),
        },
    )

    assert subject.thread_locking is True
    assert subject.max_network_retries == 3
    assert subject.resttime == 45
    assert subject.fetch is True
    context = subject._adapter()._request_context()
    assert context["cache"] == {
        "force_refresh": True,
        "max_age_seconds": 45,
    }
    assert context["transport"]["insecure_skip_tls_verify"] is True


def test_network_retries_are_opt_in_and_default_to_zero(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                CODE_NETWORK,
                "network_error",
                retryable=True,
            )
        }
    )
    subject = client(tmp_path, runner)

    with pytest.raises(APIConnectionError):
        subject.get_required("DATABASE_PASSWORD")

    assert [request["method"] for request in runner.requests].count("secret.get") == 1


def test_safe_reads_retry_with_bounded_exponential_jitter(
    tmp_path,
    monkeypatch,
):
    outcomes = iter(
        [
            RpcFailure(CODE_NETWORK, "network_error", retryable=True),
            RpcFailure(CODE_NETWORK, "network_error", retryable=True),
            SECRET,
        ]
    )
    runner = FakeProtocolRunner({"secret.get": lambda _request: next(outcomes)})
    subject = client(tmp_path, runner)
    delays = []
    monkeypatch.setattr("locker.client._random", lambda: 0.0)
    monkeypatch.setattr("locker.client._sleep", delays.append)

    assert (
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=2,
        )
        == "value"
    )

    assert [request["method"] for request in runner.requests].count("secret.get") == 3
    assert delays == pytest.approx([0.05, 0.1])


def test_safe_read_retry_honors_longer_server_retry_after(
    tmp_path,
    monkeypatch,
):
    outcomes = iter(
        [
            RpcFailure(
                CODE_RATE_LIMITED,
                "rate_limited",
                retryable=True,
                retry_after_seconds=3,
            ),
            SECRET,
        ]
    )
    runner = FakeProtocolRunner({"secret.get": lambda _request: next(outcomes)})
    subject = client(tmp_path, runner)
    delays = []
    monkeypatch.setattr("locker.client._random", lambda: 0.0)
    monkeypatch.setattr("locker.client._sleep", delays.append)

    assert (
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=1,
        )
        == "value"
    )

    assert [request["method"] for request in runner.requests].count("secret.get") == 2
    assert delays == [3.0]


def test_retryable_mutations_are_never_retried(tmp_path, monkeypatch):
    runner = FakeProtocolRunner(
        {
            "secret.create": RpcFailure(
                CODE_NETWORK,
                "network_error",
                retryable=True,
            )
        }
    )
    subject = client(tmp_path, runner)
    monkeypatch.setattr(
        "locker.client._sleep",
        lambda _delay: pytest.fail("mutation entered retry backoff"),
    )

    with pytest.raises(APIConnectionError):
        subject.create(
            key="DATABASE_PASSWORD",
            value="value",
            max_network_retries=3,
        )

    assert [request["method"] for request in runner.requests].count("secret.create") == 1


def test_duplicate_secret_create_raises_actionable_already_exists_error(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.create": RpcFailure(
                -32009,
                "secret_already_exists",
                message="untrusted wire detail",
                retryable=False,
            )
        }
    )
    subject = client(tmp_path, runner)

    with pytest.raises(
        AlreadyExistsError,
        match="a secret with this key already exists",
    ) as captured:
        subject.create(
            key="PAYMENT_API_KEY",
            value="new-value",
        )

    assert captured.value.code == -32009
    assert captured.value.kind == "secret_already_exists"
    assert captured.value.retryable is False
    assert captured.value.request_id == runner.requests[-1]["id"]
    assert [request["method"] for request in runner.requests].count("secret.create") == 1


def test_non_retryable_reads_are_not_retried(tmp_path, monkeypatch):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                CODE_NETWORK,
                "network_error",
                retryable=False,
            )
        }
    )
    subject = client(tmp_path, runner)
    monkeypatch.setattr(
        "locker.client._sleep",
        lambda _delay: pytest.fail("non-retryable error entered backoff"),
    )

    with pytest.raises(APIConnectionError):
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=3,
        )

    assert [request["method"] for request in runner.requests].count("secret.get") == 1


def test_retry_attempts_share_one_total_timeout_budget(
    tmp_path,
    monkeypatch,
):
    clock = {"value": 10.0}

    class BudgetRunner(FakeProtocolRunner):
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
            method = self.requests[-1]["method"]
            clock["value"] += 0.2 if method == "system.capabilities" else 0.35
            return result

    runner = BudgetRunner(
        {
            "secret.get": RpcFailure(
                CODE_NETWORK,
                "network_error",
                retryable=True,
            )
        }
    )
    subject = client(tmp_path, runner)

    def monotonic():
        return clock["value"]

    monkeypatch.setattr("locker.client._monotonic", monotonic)
    monkeypatch.setattr("locker.binary_adapter._monotonic", monotonic)
    monkeypatch.setattr("locker.client._random", lambda: 1.0)
    monkeypatch.setattr(
        "locker.client._sleep",
        lambda delay: clock.__setitem__("value", clock["value"] + delay),
    )

    with pytest.raises(CliRunError) as captured:
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=5,
            timeout=1.0,
        )

    assert captured.value.kind == "timeout"
    operation_timeouts = [
        timeout
        for request, timeout in zip(
            runner.requests,
            runner.timeouts,
            strict=True,
        )
        if request["method"] == "secret.get"
    ]
    assert len(operation_timeouts) == 2
    assert 0 < operation_timeouts[1] < operation_timeouts[0] <= 1.0


def test_retry_backoff_honors_cancellation(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                CODE_RATE_LIMITED,
                "rate_limited",
                retryable=True,
                retry_after_seconds=60,
            )
        }
    )
    subject = client(tmp_path, runner)

    class CancellingEvent:
        def __init__(self):
            self.cancelled = False
            self.waited = []

        def is_set(self):
            return self.cancelled

        def wait(self, timeout):
            self.waited.append(timeout)
            self.cancelled = True
            return True

    cancel_event = CancellingEvent()
    with pytest.raises(CliRunError) as captured:
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=3,
            cancel_event=cancel_event,
        )

    assert captured.value.kind == "cancelled"
    assert captured.value.retryable is False
    assert cancel_event.waited == [60.0]
    assert [request["method"] for request in runner.requests].count("secret.get") == 1


def test_server_retry_after_cannot_exceed_total_timeout_budget(
    tmp_path,
    monkeypatch,
):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                CODE_RATE_LIMITED,
                "rate_limited",
                retryable=True,
                retry_after_seconds=60,
            )
        }
    )
    subject = client(tmp_path, runner)
    clock = {"value": 10.0}
    delays = []

    monkeypatch.setattr("locker.client._monotonic", lambda: clock["value"])
    monkeypatch.setattr("locker.binary_adapter._monotonic", lambda: clock["value"])

    def sleep(delay):
        delays.append(delay)
        clock["value"] += delay

    monkeypatch.setattr("locker.client._sleep", sleep)

    with pytest.raises(CliRunError) as captured:
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=1,
            timeout=1.0,
        )

    assert captured.value.kind == "timeout"
    assert delays == [1.0]
    assert [request["method"] for request in runner.requests].count("secret.get") == 1


def test_precancelled_request_never_starts_the_cli(tmp_path):
    runner = FakeProtocolRunner({"secret.get": SECRET})
    subject = client(tmp_path, runner)
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(CliRunError) as captured:
        subject.get_required(
            "DATABASE_PASSWORD",
            max_network_retries=3,
            cancel_event=cancel_event,
        )

    assert captured.value.kind == "cancelled"
    assert runner.requests == []


def test_cancellation_during_capability_negotiation_prevents_mutation_spawn(
    tmp_path,
):
    cancel_event = threading.Event()

    class CapabilityCancellingRunner(FakeProtocolRunner):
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
            if self.requests[-1]["method"] == "system.capabilities":
                cancel_event.set()
            return result

    runner = CapabilityCancellingRunner({"secret.create": SECRET})
    subject = client(tmp_path, runner)

    with pytest.raises(CliRunError) as captured:
        subject.create(
            key="DATABASE_PASSWORD",
            value="value",
            cancel_event=cancel_event,
        )

    assert captured.value.kind == "cancelled"
    assert [request["method"] for request in runner.requests] == ["system.capabilities"]


def test_unknown_constructor_option_is_rejected():
    with pytest.raises(InvalidRequestError, match="unsupported option"):
        Locker(options={"typo_option": True})


def test_from_env_uses_canonical_credentials_and_optional_configuration(tmp_path):
    runner = FakeProtocolRunner()
    manager = fake_manager(tmp_path)
    subject = Locker.from_env(
        env={
            "LOCKER_ACCESS_KEY_ID": "canonical-access",
            "ACCESS_KEY_ID": "legacy-access",
            "LOCKER_SECRET_ACCESS_KEY": "canonical-secret",  # locker:allow-secret -- precedence fixture
            "SECRET_ACCESS_KEY": "legacy-secret",  # locker:allow-secret -- precedence fixture
            "LOCKER_API_BASE": "https://environment.example/locker/",
            "LOCKER_CLI_PATH": str(tmp_path / "environment-locker"),
        },
        api_base="https://explicit.example/locker/",
        options={
            "_binary_manager": manager,
            "_process_runner": runner,
        },
    )

    assert subject.access_key_id == "canonical-access"
    assert subject.secret_access_key == "canonical-secret"
    assert subject.api_base == "https://explicit.example/locker"


def test_from_env_supports_legacy_names_and_fails_when_missing(tmp_path):
    subject = Locker.from_env(
        env={
            "ACCESS_KEY_ID": "legacy-access",
            "SECRET_ACCESS_KEY": "legacy-secret",  # locker:allow-secret -- migration fixture
        },
        options={
            "_binary_manager": fake_manager(tmp_path),
            "_process_runner": FakeProtocolRunner(),
        },
    )

    assert subject.access_key_id == "legacy-access"
    assert subject.secret_access_key == "legacy-secret"
    with pytest.raises(AuthenticationError) as captured:
        Locker.from_env(env={})
    assert str(captured.value) == ("access key ID and secret access key are required")
    assert captured.value.code == -32001
    assert captured.value.kind == "missing_credentials"
    assert captured.value.retryable is False
    assert captured.value.http_status == 401
    assert captured.value.status_code == 401


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        (
            {
                "LOCKER_SECRET_ACCESS_KEY": "canonical",
                "SECRET_ACCESS_KEY": "legacy",
                "LOCKER_ACCESS_KEY_SECRET": "older",
                "ACCESS_KEY_SECRET": "oldest",
            },
            "canonical",
        ),
        (
            {
                "SECRET_ACCESS_KEY": "legacy",
                "LOCKER_ACCESS_KEY_SECRET": "older",
                "ACCESS_KEY_SECRET": "oldest",
            },
            "legacy",
        ),
        (
            {
                "LOCKER_ACCESS_KEY_SECRET": "older",
                "ACCESS_KEY_SECRET": "oldest",
            },
            "older",
        ),
        ({"ACCESS_KEY_SECRET": "oldest"}, "oldest"),
    ],
)
def test_from_env_secret_credential_alias_precedence(
    tmp_path,
    environment,
    expected,
):
    subject = Locker.from_env(
        env={"LOCKER_ACCESS_KEY_ID": "access", **environment},
        options={
            "_binary_manager": fake_manager(tmp_path),
            "_process_runner": FakeProtocolRunner(),
        },
    )

    assert subject.secret_access_key == expected


def test_protocol_context_limits_are_validated_before_process_execution(tmp_path):
    runner = FakeProtocolRunner()
    transport = {
        "_binary_manager": fake_manager(tmp_path),
        "_process_runner": runner,
    }
    with pytest.raises(InvalidRequestError, match="api_base"):
        Locker(
            access_key_id="access-id",
            secret_access_key="secret-key",
            api_base="https://" + ("x" * 4096),
            options=transport,
        )
    with pytest.raises(InvalidRequestError, match="at most 64"):
        Locker(
            access_key_id="access-id",
            secret_access_key="secret-key",
            options={
                **transport,
                "headers": {f"X-{index}": "value" for index in range(65)},
            },
        ).capabilities()

    assert runner.requests == []


def test_install_cli_is_an_explicit_binary_manager_operation(tmp_path):
    manager = fake_manager(tmp_path)
    subject = Locker(
        options={
            "_binary_manager": manager,
            "_process_runner": FakeProtocolRunner(),
        }
    )

    assert subject.install_cli() == manager.path
    assert manager.install_calls == 1


def test_check_binary_performs_protocol_capability_handshake(tmp_path):
    runner = FakeProtocolRunner()
    subject = client(tmp_path, runner)

    assert subject.check_binary() is True
    assert [request["method"] for request in runner.requests] == ["system.capabilities"]


def test_get_and_get_required_return_secret_value(tmp_path):
    runner = FakeProtocolRunner({"secret.get": SECRET})
    subject = client(tmp_path, runner)

    assert subject.get("DATABASE_PASSWORD") == "value"
    assert subject.get_required("DATABASE_PASSWORD") == "value"
    assert runner.requests[-1]["params"]["key"] == "DATABASE_PASSWORD"


@pytest.mark.parametrize(
    ("access_key_id", "secret_access_key", "expected_kind", "expected_message"),
    [
        (
            None,
            TEST_SECRET_ACCESS_KEY,
            "missing_credentials",
            "access key ID and secret access key are required",
        ),
        (
            TEST_ACCESS_KEY_ID,
            None,
            "missing_credentials",
            "access key ID and secret access key are required",
        ),
        (
            TEST_ACCESS_KEY_ID,
            " \t\r\n",
            "missing_credentials",
            "access key ID and secret access key are required",
        ),
        (
            "not-a-uuid",
            TEST_SECRET_ACCESS_KEY,
            "invalid_access_key_id",
            "access key ID must be a UUIDv4",
        ),
        (
            "a" * 65_537,
            TEST_SECRET_ACCESS_KEY,
            "invalid_access_key_id",
            "access key ID must be a UUIDv4",
        ),
        (
            TEST_ACCESS_KEY_ID,
            "not-canonical-base64",
            "malformed_secret_access_key",
            "secret access key must be non-empty canonical base64",
        ),
        (
            TEST_ACCESS_KEY_ID,
            "A" * 65_537,
            "malformed_secret_access_key",
            "secret access key must be non-empty canonical base64",
        ),
    ],
    ids=[
        "missing-access-key-id",
        "missing-secret-access-key",
        "blank-secret-access-key",
        "invalid-access-key-id",
        "oversized-access-key-id",
        "malformed-secret-access-key",
        "oversized-secret-access-key",
    ],
)
def test_get_required_rejects_invalid_credentials_before_cli_resolution(
    tmp_path,
    access_key_id,
    secret_access_key,
    expected_kind,
    expected_message,
):
    runner = FakeProtocolRunner({"secret.get": SECRET})
    manager = fake_manager(tmp_path)
    subject = Locker(
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        options={
            "_binary_manager": manager,
            "_process_runner": runner,
        },
    )

    with pytest.raises(AuthenticationError, match=expected_message) as captured:
        subject.get_required("DATABASE_PASSWORD")

    assert captured.value.code == -32001
    assert captured.value.kind == expected_kind
    assert captured.value.retryable is False
    assert captured.value.http_status == 401
    assert captured.value.status_code == 401
    assert captured.value.request_id is None
    assert manager.resolve_calls == 0
    assert runner.requests == []


def test_get_required_exposes_rejected_well_formed_pair_as_authentication_error(
    tmp_path,
):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32001,
                "invalid_secret_access_key",
                "untrusted backend detail",
            )
        }
    )
    subject = client(tmp_path, runner)

    with pytest.raises(AuthenticationError) as captured:
        subject.get_required("DATABASE_PASSWORD")

    assert captured.value.code == -32001
    assert captured.value.kind == "invalid_secret_access_key"
    assert captured.value.user_message == "the secret access key does not match the access key ID"
    assert "untrusted backend detail" not in str(captured.value)


def test_default_is_returned_only_for_not_found(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.get": RpcFailure(
                -32004,
                "not_found_error",
                "Locker resource was not found",
            )
        }
    )
    subject = client(tmp_path, runner)

    assert subject.get("MISSING", default_value="fallback") == "fallback"
    with pytest.raises(ResourceNotFoundError):
        subject.get_required("MISSING")

    runner.handlers["secret.get"] = RpcFailure(
        -32001,
        "invalid_secret_access_key",
        "Locker authentication failed",
    )
    with pytest.raises(AuthenticationError):
        subject.get("MISSING", default_value="must-not-be-returned")


def test_retrieve_returns_typed_object_without_credentials(tmp_path):
    subject = client(tmp_path, FakeProtocolRunner({"secret.get": SECRET}))

    secret = subject.retrieve("DATABASE_PASSWORD")

    assert isinstance(secret, Secret)
    assert secret.value == "value"
    assert secret.access_key_id is None
    assert secret.secret_access_key is None


def test_list_and_environment_methods_return_typed_objects(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.list": [SECRET],
            "secret.list_page": {
                "object": "secret_page",
                "items": [SECRET],
                "next_cursor": "secret-cursor",
            },
            "environment.list": [ENVIRONMENT],
            "environment.list_page": {
                "object": "environment_page",
                "items": [ENVIRONMENT],
                "next_cursor": None,
            },
            "environment.get": ENVIRONMENT,
        }
    )
    subject = client(tmp_path, runner)

    assert isinstance(subject.list()[0], Secret)
    secret_page = subject.list_page(
        page_size=25,
        environment_name="production",
    )
    assert isinstance(secret_page, SecretPage)
    assert isinstance(secret_page.items, tuple)
    assert isinstance(secret_page.items[0], Secret)
    assert secret_page.next_cursor == "secret-cursor"
    with pytest.raises(FrozenInstanceError):
        secret_page.next_cursor = None
    assert isinstance(subject.list_environments()[0], Environment)
    environment_page = subject.list_environments_page(
        page_size=25,
        cursor="environment-cursor",
    )
    assert isinstance(environment_page, EnvironmentPage)
    assert isinstance(environment_page.items[0], Environment)
    assert environment_page.next_cursor is None
    assert isinstance(subject.retrieve_environment("production"), Environment)

    secret_page_request = next(
        request for request in runner.requests if request["method"] == "secret.list_page"
    )
    assert secret_page_request["params"]["page_size"] == 25
    assert secret_page_request["params"]["environment"] == "production"


def test_create_and_modify_preserve_empty_and_null_changes(tmp_path):
    runner = FakeProtocolRunner(
        {
            "secret.create": {**SECRET, "value": ""},
            "secret.update": {**SECRET, "value": ""},
        }
    )
    subject = client(tmp_path, runner)

    subject.create(key="EMPTY", value="", description="")
    create_params = runner.requests[-1]["params"]
    assert create_params["value"] == ""
    assert create_params["description"] == ""

    subject.modify(
        key="EMPTY",
        value="",
        new_environment_name=None,
        description="",
    )
    changes = runner.requests[-1]["params"]["changes"]
    assert changes == {
        "value": "",
        "environment": None,
        "description": "",
    }


def test_get_environment_returns_none_only_for_not_found(tmp_path):
    runner = FakeProtocolRunner(
        {
            "environment.get": RpcFailure(
                -32004,
                "not_found_error",
            )
        }
    )
    subject = client(tmp_path, runner)

    assert subject.get_environment("missing") is None
    with pytest.raises(ResourceNotFoundError):
        subject.retrieve_environment("missing")


def test_export_is_rendered_locally_from_protocol_data(tmp_path):
    runner = FakeProtocolRunner(
        {"secret.list": [{**SECRET, "key": "MULTILINE", "value": "line 1\nline 2"}]}
    )
    subject = client(tmp_path, runner)

    assert subject.export() == 'MULTILINE="line 1\\nline 2"\n'
    assert '"object":"secret"' in subject.export(output_format="json")


def test_dotenv_export_rejects_key_injection(tmp_path):
    runner = FakeProtocolRunner(
        {"secret.list": [{**SECRET, "key": "SAFE\nINJECTED", "value": "value"}]}
    )
    subject = client(tmp_path, runner)

    with pytest.raises(ProtocolError, match="dotenv"):
        subject.export()


def test_logger_handler_is_not_duplicated():
    logger = logging.getLogger("locker")
    before = len(
        [handler for handler in logger.handlers if getattr(handler, "_locker_sdk_handler", False)]
    )

    Locker()
    Locker()

    after = len(
        [handler for handler in logger.handlers if getattr(handler, "_locker_sdk_handler", False)]
    )
    assert after == max(1, before)
