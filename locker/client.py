"""Public synchronous Locker Secrets client."""

from __future__ import annotations

import copy
import logging
import math
import os
import socket
import threading
from random import random as _random
from time import monotonic as _monotonic
from time import sleep as _sleep
from typing import Any, Dict, Mapping, MutableMapping, Optional, Union, cast

from locker import DEFAULT_TIMEOUT, error, util
from locker.binary_adapter import BinaryAdapter
from locker.binary_manager import BinaryManager
from locker.models import EnvironmentPage, SecretPage
from locker.process_runner import ProcessRunner

_MISSING = object()
_LOGGER_HANDLER_MARKER = "_locker_sdk_handler"
_SAFE_RETRY_METHODS = frozenset(
    {
        "environment.get",
        "environment.list",
        "environment.list_page",
        "secret.get",
        "secret.list",
        "secret.list_page",
    }
)
_RETRY_BASE_DELAY_SECONDS = 0.1
_RETRY_MAX_DELAY_SECONDS = 2.0
_CANCELLATION_POLL_SECONDS = 0.05


class Locker:
    DEFAULT_OPTIONS: Dict[str, Any] = {
        "access_key_id": None,
        "secret_access_key": None,
        "thread_locking": False,
        "api_base": "https://api.locker.io/locker_secrets",
        "api_version": "v1",
        "proxy": None,
        "log": "error",
        "max_network_retries": 0,
        "skip_cli_lines": 0,
        "headers": {},
        "resttime": 120,
        "fetch": False,
        "binary_path": None,
        "timeout": DEFAULT_TIMEOUT,
        "insecure_skip_tls_verify": False,
    }

    def __init__(
        self,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        api_base: Optional[str] = None,
        api_version: Optional[str] = None,
        proxy: Any = None,
        log: Optional[str] = None,
        thread_locking: Optional[bool] = None,
        max_network_retries: Optional[int] = None,
        resttime: Optional[int] = None,
        fetch: Optional[bool] = None,
        options: Optional[Mapping[str, Any]] = None,
        *,
        binary_path: Optional[os.PathLike] = None,
        timeout: Optional[float] = None,
        insecure_skip_tls_verify: Optional[bool] = None,
    ) -> None:
        supplied = dict(options or {})
        if access_key_id is not None:
            supplied["access_key_id"] = access_key_id
        if secret_access_key is not None:
            supplied["secret_access_key"] = secret_access_key
        if api_base is not None:
            supplied["api_base"] = api_base
        if api_version is not None:
            supplied["api_version"] = api_version
        if proxy is not None:
            supplied["proxy"] = proxy
        if thread_locking is not None:
            supplied["thread_locking"] = thread_locking
        if max_network_retries is not None:
            supplied["max_network_retries"] = max_network_retries
        if resttime is not None:
            supplied["resttime"] = resttime
        if fetch is not None:
            supplied["fetch"] = fetch
        if timeout is not None:
            supplied["timeout"] = timeout
        if insecure_skip_tls_verify is not None:
            supplied["insecure_skip_tls_verify"] = insecure_skip_tls_verify
        if binary_path is not None:
            supplied["binary_path"] = binary_path
        selected_log = log if log is not None else os.environ.get("LOCKER_LOG")
        if selected_log is not None:
            supplied["log"] = selected_log

        known_options = set(self.DEFAULT_OPTIONS) | {
            "_binary_manager",
            "_process_runner",
        }
        unknown_options = sorted(set(supplied) - known_options)
        if unknown_options:
            raise error.InvalidRequestError(
                "unsupported option(s): " + ", ".join(unknown_options),
                "options",
            )
        self._options: Dict[str, Any] = copy.deepcopy(self.DEFAULT_OPTIONS)
        custom_headers = supplied.pop("headers", None)
        self._options.update(supplied)
        if custom_headers is not None:
            if not isinstance(custom_headers, Mapping):
                raise error.InvalidRequestError(
                    "headers must be a mapping",
                    "headers",
                )
            self._options["headers"] = dict(custom_headers)

        self._validate_options()
        self._options["logger"] = self._set_stream_logger(self._options["log"])
        self.lock: Optional[threading.RLock] = (
            threading.RLock() if self._options["thread_locking"] else None
        )
        manager = self._options.pop("_binary_manager", None)
        runner = self._options.pop("_process_runner", None)
        self._binary_manager = manager or BinaryManager(
            self._options.get("binary_path"),
            logger=self._options["logger"],
        )
        self._process_runner = runner or ProcessRunner()

    @classmethod
    def from_env(
        cls,
        *,
        env: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> "Locker":
        """Create a client from the canonical Locker application variables.

        ``LOCKER_ACCESS_KEY_ID`` and ``LOCKER_SECRET_ACCESS_KEY`` are the
        canonical names. Historical aliases remain accepted in deterministic
        migration order. Explicit keyword configuration always takes
        precedence over optional environment configuration such as the API or
        CLI path.
        """

        source = os.environ if env is None else env
        access_key_id = cls._required_environment_value(
            source,
            "LOCKER_ACCESS_KEY_ID",
            "ACCESS_KEY_ID",
        )
        secret_access_key = cls._required_environment_value(
            source,
            "LOCKER_SECRET_ACCESS_KEY",
            "SECRET_ACCESS_KEY",
            "LOCKER_ACCESS_KEY_SECRET",
            "ACCESS_KEY_SECRET",
        )
        if "api_base" not in kwargs:
            api_base = source.get("LOCKER_API_BASE")
            if isinstance(api_base, str) and api_base.strip():
                kwargs["api_base"] = api_base
        if "binary_path" not in kwargs:
            binary_path = source.get("LOCKER_CLI_PATH")
            if isinstance(binary_path, str) and binary_path.strip():
                kwargs["binary_path"] = binary_path
        return cls(
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            **kwargs,
        )

    @staticmethod
    def _required_environment_value(
        source: Mapping[str, str],
        canonical_name: str,
        *aliases: str,
    ) -> str:
        for name in (canonical_name, *aliases):
            value = source.get(name)
            if isinstance(value, str) and value.strip():
                return value
        raise error.AuthenticationError(
            "access key ID and secret access key are required",
            http_status=401,
            code=error.CODE_AUTHENTICATION,
            status_code=401,
            kind="missing_credentials",
        )

    def _validate_options(self) -> None:
        api_base = self._options.get("api_base")
        if not isinstance(api_base, str) or not api_base.strip() or len(api_base) > 4096:
            raise error.InvalidRequestError(
                "api_base must be a non-empty string of at most 4096 characters",
                "api_base",
            )
        self._options["api_base"] = api_base.rstrip("/")
        resttime = self._options.get("resttime")
        if (
            not isinstance(resttime, int)
            or isinstance(resttime, bool)
            or resttime < -1
            or resttime > 86400
        ):
            raise error.InvalidRequestError(
                "resttime must be -1 or between 0 and 86400",
                "resttime",
            )
        timeout = self._options.get("timeout")
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise error.InvalidRequestError(
                "timeout must be a positive number",
                "timeout",
            )
        if not isinstance(self._options.get("fetch"), bool):
            raise error.InvalidRequestError("fetch must be a boolean", "fetch")
        if not isinstance(self._options.get("thread_locking"), bool):
            raise error.InvalidRequestError(
                "thread_locking must be a boolean",
                "thread_locking",
            )
        if not isinstance(
            self._options.get("insecure_skip_tls_verify"),
            bool,
        ):
            raise error.InvalidRequestError(
                "insecure_skip_tls_verify must be a boolean",
                "insecure_skip_tls_verify",
            )
        api_version = self._options.get("api_version")
        if not isinstance(api_version, str) or not api_version.strip():
            raise error.InvalidRequestError(
                "api_version must be a non-empty string",
                "api_version",
            )
        retries = self._options.get("max_network_retries")
        if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
            raise error.InvalidRequestError(
                "max_network_retries must be a non-negative integer",
                "max_network_retries",
            )

    @property
    def access_key_id(self) -> Optional[str]:
        return self._options.get("access_key_id")

    @access_key_id.setter
    def access_key_id(self, value: Optional[str]) -> None:
        self._options["access_key_id"] = value

    @property
    def secret_access_key(self) -> Optional[str]:
        return self._options.get("secret_access_key")

    @secret_access_key.setter
    def secret_access_key(self, value: Optional[str]) -> None:
        self._options["secret_access_key"] = value

    @property
    def api_base(self) -> str:
        return str(self._options.get("api_base"))

    @api_base.setter
    def api_base(self, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise error.InvalidRequestError(
                "api_base must be a non-empty string",
                "api_base",
            )
        self._options["api_base"] = value.rstrip("/")

    @property
    def api_version(self) -> str:
        return str(self._options.get("api_version"))

    @property
    def log(self) -> str:
        return str(self._options.get("log"))

    @log.setter
    def log(self, value: str) -> None:
        self._options["log"] = value
        self._options["logger"] = self._set_stream_logger(value)

    @property
    def thread_locking(self) -> bool:
        return bool(self._options.get("thread_locking"))

    @thread_locking.setter
    def thread_locking(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise error.InvalidRequestError(
                "thread_locking must be a boolean",
                "thread_locking",
            )
        self._options["thread_locking"] = value
        self.lock = threading.RLock() if value else None

    @staticmethod
    def _set_stream_logger(level: str, name: str = "locker") -> logging.Logger:
        normalized = str(level).lower()
        levels = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
        }
        if normalized not in levels:
            raise error.InvalidRequestError(
                "log must be debug, info, warning, or error",
                "log",
            )
        logger = logging.getLogger(name)
        logger.setLevel(levels[normalized])
        logger.propagate = False
        handler = next(
            (
                current
                for current in logger.handlers
                if getattr(current, _LOGGER_HANDLER_MARKER, False)
            ),
            None,
        )
        if handler is None:
            handler = logging.StreamHandler()
            setattr(handler, _LOGGER_HANDLER_MARKER, True)
            logger.addHandler(handler)
        handler.setLevel(levels[normalized])
        handler.setFormatter(
            logging.Formatter("%(asctime)s " + socket.gethostname() + " %(levelname)s %(message)s")
        )
        return logger

    @property
    def resttime(self) -> int:
        return cast(int, self._options.get("resttime"))

    @resttime.setter
    def resttime(self, value: int) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or value < -1 or value > 86400:
            raise error.InvalidRequestError(
                "resttime must be -1 or between 0 and 86400",
                "resttime",
            )
        self._options["resttime"] = value

    @property
    def fetch(self) -> bool:
        return bool(self._options.get("fetch"))

    @fetch.setter
    def fetch(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise error.InvalidRequestError("fetch must be a boolean", "fetch")
        self._options["fetch"] = value

    @property
    def skip_cli_lines(self) -> int:
        return int(self._options.get("skip_cli_lines", 0))

    @property
    def headers(self) -> Mapping[str, str]:
        return dict(self._options.get("headers") or {})

    @headers.setter
    def headers(self, value: Mapping[str, str]) -> None:
        if not isinstance(value, Mapping):
            raise error.InvalidRequestError(
                "headers must be a mapping",
                "headers",
            )
        self._options["headers"] = dict(value)

    @property
    def max_network_retries(self) -> int:
        return int(self._options.get("max_network_retries", 0))

    def _adapter(
        self,
        overrides: Optional[MutableMapping[str, Any]] = None,
    ) -> BinaryAdapter:
        values = self._options.copy()
        values["headers"] = dict(self._options.get("headers") or {})
        if overrides is not None:
            aliases = {
                "unsafe": "insecure_skip_tls_verify",
                "cli_path": "binary_path",
            }
            for source, destination in aliases.items():
                if source in overrides and destination not in overrides:
                    overrides[destination] = overrides.pop(source)
            for name in (
                "access_key_id",
                "secret_access_key",
                "api_base",
                "api_version",
                "headers",
                "resttime",
                "fetch",
                "binary_path",
                "insecure_skip_tls_verify",
            ):
                if name in overrides:
                    values[name] = overrides.pop(name)
        manager = self._binary_manager
        if values.get("binary_path") != self._options.get("binary_path"):
            manager = BinaryManager(
                values.get("binary_path"),
                logger=values["logger"],
            )
        return BinaryAdapter(
            access_key_id=values.get("access_key_id"),
            secret_access_key=values.get("secret_access_key"),
            api_base=values.get("api_base"),
            api_version=values.get("api_version"),
            headers=values.get("headers"),
            logger=values.get("logger"),
            resttime=values.get("resttime", 120),
            fetch=values.get("fetch", False),
            insecure_skip_tls_verify=values.get(
                "insecure_skip_tls_verify",
                False,
            ),
            binary_manager=manager,
            process_runner=self._process_runner,
        )

    def _request(
        self,
        method: str,
        payload: Mapping[str, Any],
        options: Optional[MutableMapping[str, Any]] = None,
    ) -> Any:
        call_options = options if options is not None else {}
        timeout = self._validated_request_timeout(
            call_options.pop("timeout", self._options["timeout"])
        )
        max_network_retries = self._validated_retry_count(
            call_options.pop(
                "max_network_retries",
                self._options["max_network_retries"],
            )
        )
        cancel_event = call_options.pop("cancel_event", None)
        self._validate_cancel_event(cancel_event)
        call_options.pop("skip_cli_lines", None)
        call_options.pop("logger", None)
        call_options.pop("proxy", None)
        adapter = self._adapter(call_options)
        if call_options:
            unknown = ", ".join(sorted(call_options))
            raise error.InvalidRequestError(
                f"unsupported parameter(s): {unknown}",
                "params",
            )
        deadline = _monotonic() + timeout
        for retry_number in range(max_network_retries + 1):
            self._raise_if_cancelled(cancel_event)
            try:
                return self._request_once(
                    adapter,
                    method,
                    payload,
                    deadline,
                    cancel_event,
                )
            except error.LockerError as request_error:
                if (
                    method not in _SAFE_RETRY_METHODS
                    or not request_error.retryable
                    or retry_number >= max_network_retries
                ):
                    raise
                self._options["logger"].debug(
                    "Retrying safe Locker read method=%s attempt=%d max_attempts=%d kind=%s",
                    method,
                    retry_number + 2,
                    max_network_retries + 1,
                    request_error.kind or "unknown",
                )
                self._wait_for_retry(
                    deadline,
                    retry_number + 1,
                    cancel_event,
                    request_error.retry_after_seconds,
                )
        raise AssertionError("unreachable retry loop")

    def _request_once(
        self,
        adapter: BinaryAdapter,
        method: str,
        payload: Mapping[str, Any],
        deadline: float,
        cancel_event: Any,
    ) -> Any:
        if self.lock is None:
            return adapter.request(
                method,
                payload,
                timeout=self._remaining_request_timeout(deadline),
                cancel_event=cancel_event,
            )

        while True:
            self._raise_if_cancelled(cancel_event)
            remaining = self._remaining_request_timeout(deadline)
            lock_timeout = min(remaining, threading.TIMEOUT_MAX)
            if cancel_event is not None:
                lock_timeout = min(
                    lock_timeout,
                    _CANCELLATION_POLL_SECONDS,
                )
            if self.lock.acquire(timeout=lock_timeout):
                break

        try:
            self._raise_if_cancelled(cancel_event)
            return adapter.request(
                method,
                payload,
                timeout=self._remaining_request_timeout(deadline),
                cancel_event=cancel_event,
            )
        finally:
            self.lock.release()

    @staticmethod
    def _validated_request_timeout(value: Any) -> float:
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise error.InvalidRequestError(
                "timeout must be a positive number",
                "timeout",
            )
        return float(value)

    @staticmethod
    def _validated_retry_count(value: Any) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise error.InvalidRequestError(
                "max_network_retries must be a non-negative integer",
                "max_network_retries",
            )
        return value

    @staticmethod
    def _validate_cancel_event(cancel_event: Any) -> None:
        if cancel_event is None:
            return
        if not callable(getattr(cancel_event, "is_set", None)) or not callable(
            getattr(cancel_event, "wait", None)
        ):
            raise error.InvalidRequestError(
                "cancel_event must provide is_set() and wait(timeout)",
                "cancel_event",
            )

    @staticmethod
    def _cancelled_error() -> error.CliRunError:
        return error.CliRunError(
            "Locker SDK request was cancelled",
            should_retry=False,
            kind="cancelled",
        )

    @classmethod
    def _raise_if_cancelled(cls, cancel_event: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise cls._cancelled_error()

    @staticmethod
    def _timeout_budget_error() -> error.CliRunError:
        return error.CliRunError(
            "Locker SDK request timeout budget was exhausted",
            should_retry=True,
            kind="timeout",
        )

    @classmethod
    def _remaining_request_timeout(cls, deadline: float) -> float:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise cls._timeout_budget_error()
        return remaining

    @classmethod
    def _wait_for_retry(
        cls,
        deadline: float,
        retry_number: int,
        cancel_event: Any,
        server_delay_seconds: Optional[int],
    ) -> None:
        cls._raise_if_cancelled(cancel_event)
        remaining = cls._remaining_request_timeout(deadline)
        exponent = min(max(retry_number - 1, 0), 16)
        delay_cap = min(
            _RETRY_MAX_DELAY_SECONDS,
            _RETRY_BASE_DELAY_SECONDS * (2**exponent),
        )
        jitter = min(max(_random(), 0.0), 1.0)
        jittered_backoff = delay_cap * (0.5 + (0.5 * jitter))
        bounded_server_delay = (
            min(max(server_delay_seconds, 0), 86400)
            if isinstance(server_delay_seconds, int) and not isinstance(server_delay_seconds, bool)
            else 0
        )
        delay = min(
            max(jittered_backoff, float(bounded_server_delay)),
            remaining,
        )
        if cancel_event is None:
            _sleep(delay)
        elif cancel_event.wait(delay):
            raise cls._cancelled_error()
        cls._raise_if_cancelled(cancel_event)
        cls._remaining_request_timeout(deadline)

    def _convert(self, value: Any) -> Any:
        # Protocol DTOs never retain a second copy of SDK credentials.
        return util.convert_to_ls_object(
            value,
            access_key_id=None,
            secret_access_key=None,
            api_base=self.api_base,
            api_version=self.api_version,
        )

    def check_binary(self) -> bool:
        self.capabilities()
        return True

    def install_cli(
        self,
        *,
        timeout: Optional[float] = None,
        cancel_event: Any = None,
    ) -> str:
        """Force a signed latest check and install the verified Locker CLI."""

        self._validate_cancel_event(cancel_event)
        self._raise_if_cancelled(cancel_event)
        resolved_timeout = self._validated_request_timeout(
            self._options["timeout"] if timeout is None else timeout
        )
        return self._binary_manager.install(
            timeout=resolved_timeout,
            cancel_event=cancel_event,
        )

    def capabilities(
        self,
        *,
        timeout: Optional[float] = None,
        cancel_event: Any = None,
    ) -> Mapping[str, Any]:
        self._validate_cancel_event(cancel_event)
        self._raise_if_cancelled(cancel_event)
        adapter = self._adapter()
        return adapter.capabilities(
            self._options["timeout"] if timeout is None else timeout,
            cancel_event=cancel_event,
        )

    def list(self, **params: Any) -> Any:
        options = dict(params)
        payload = {}
        environment = self._pop_first(
            options,
            "environment_name",
            "environment",
            "env",
        )
        if environment is not _MISSING and environment is not None:
            payload["environment"] = environment
        return self._convert(self._request("secret.list", payload, options))

    def list_page(
        self,
        *,
        page_size: int = 100,
        cursor: Optional[str] = None,
        environment_name: Optional[str] = None,
        **params: Any,
    ) -> SecretPage:
        """Return one bounded secret page from ``secret.list_page``."""

        payload = self._page_payload(page_size, cursor)
        if environment_name is not None:
            payload["environment"] = self._required_string(
                environment_name,
                "environment_name",
            )
        return cast(
            SecretPage,
            self._convert_page(
                self._request("secret.list_page", payload, dict(params)),
            ),
        )

    def export(
        self,
        environment_name: Optional[str] = None,
        output_format: str = "dotenv",
        **params: Any,
    ) -> str:
        if output_format not in {"dotenv", "json"}:
            raise error.InvalidRequestError(
                "output_format must be dotenv or json",
                "output_format",
            )
        options = dict(params)
        payload = {}
        if environment_name is not None:
            payload["environment"] = environment_name
        data = self._request("secret.list", payload, options)
        if output_format == "dotenv":
            return BinaryAdapter._format_dotenv(data)
        import json

        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def get(
        self,
        key: str,
        environment_name: Optional[str] = None,
        default_value: Any = None,
        **params: Any,
    ) -> Any:
        try:
            return self.get_required(
                key,
                environment_name=environment_name,
                **params,
            )
        except error.ResourceNotFoundError:
            return default_value

    def get_secret(
        self,
        key: str,
        environment_name: Optional[str] = None,
        default_value: Any = None,
        **params: Any,
    ) -> Any:
        return self.get(
            key,
            environment_name=environment_name,
            default_value=default_value,
            **params,
        )

    def get_required(
        self,
        key: str,
        environment_name: Optional[str] = None,
        **params: Any,
    ) -> str:
        options = dict(params)
        payload = {"key": self._required_string(key, "key")}
        if environment_name is not None:
            payload["environment"] = self._required_string(
                environment_name,
                "environment_name",
            )
        secret = self._request("secret.get", payload, options)
        if not isinstance(secret, Mapping) or not isinstance(
            secret.get("value"),
            str,
        ):
            raise error.ProtocolError("Locker CLI returned an invalid secret")
        return secret["value"]

    def retrieve(
        self,
        key: str,
        environment_name: Optional[str] = None,
        **params: Any,
    ) -> Any:
        options = dict(params)
        payload = {"key": self._required_string(key, "key")}
        if environment_name is not None:
            payload["environment"] = self._required_string(
                environment_name,
                "environment_name",
            )
        return self._convert(self._request("secret.get", payload, options))

    def create(self, **params: Any) -> Any:
        options = dict(params)
        key = self._pop_first(options, "key")
        value = self._pop_first(options, "value")
        payload = {
            "key": self._required_string(key, "key"),
            "value": self._required_string(value, "value", allow_empty=True),
        }
        environment = self._pop_first(
            options,
            "environment_name",
            "environment",
            "env",
        )
        if environment is not _MISSING and environment is not None:
            payload["environment"] = self._required_string(
                environment,
                "environment",
            )
        description = self._pop_first(options, "description")
        if description is not _MISSING and description is not None:
            payload["description"] = self._required_string(
                description,
                "description",
                allow_empty=True,
            )
        return self._convert(self._request("secret.create", payload, options))

    def modify(self, **params: Any) -> Any:
        options = dict(params)
        key = self._pop_first(options, "key")
        payload: Dict[str, Any] = {
            "key": self._required_string(key, "key"),
            "changes": {},
        }
        environment = self._pop_first(options, "environment_name", "environment")
        if environment is not _MISSING and environment is not None:
            payload["environment"] = self._required_string(
                environment,
                "environment",
            )
        changes = payload["changes"]
        self._add_change(changes, "key", options, "new_key")
        self._add_change(changes, "value", options, "new_value", "value", allow_empty=True)
        self._add_change(
            changes,
            "environment",
            options,
            "new_environment_name",
            "new_environment",
            allow_none=True,
        )
        self._add_change(
            changes,
            "description",
            options,
            "new_description",
            "description",
            allow_empty=True,
        )
        if not changes:
            raise error.InvalidRequestError(
                "modify requires at least one change",
                "changes",
            )
        return self._convert(self._request("secret.update", payload, options))

    def list_environments(self, **params: Any) -> Any:
        options = dict(params)
        return self._convert(self._request("environment.list", {}, options))

    def list_environments_page(
        self,
        *,
        page_size: int = 100,
        cursor: Optional[str] = None,
        **params: Any,
    ) -> EnvironmentPage:
        """Return one bounded environment page."""

        payload = self._page_payload(page_size, cursor)
        return cast(
            EnvironmentPage,
            self._convert_page(
                self._request(
                    "environment.list_page",
                    payload,
                    dict(params),
                ),
            ),
        )

    def get_environment(self, name: str, **params: Any) -> Any:
        try:
            return self.retrieve_environment(name, **params)
        except error.ResourceNotFoundError:
            return None

    def retrieve_environment(self, name: str, **params: Any) -> Any:
        options = dict(params)
        payload = {"name": self._required_string(name, "name")}
        return self._convert(self._request("environment.get", payload, options))

    def create_environment(self, **params: Any) -> Any:
        options = dict(params)
        name = self._pop_first(options, "name")
        payload = {"name": self._required_string(name, "name")}
        external_url = self._pop_first(options, "external_url", "url")
        if external_url is not _MISSING and external_url is not None:
            payload["external_url"] = self._required_string(
                external_url,
                "external_url",
                allow_empty=True,
            )
        description = self._pop_first(options, "description")
        if description is not _MISSING and description is not None:
            payload["description"] = self._required_string(
                description,
                "description",
                allow_empty=True,
            )
        return self._convert(self._request("environment.create", payload, options))

    def modify_environment(self, **params: Any) -> Any:
        options = dict(params)
        name = self._pop_first(options, "name")
        payload: Dict[str, Any] = {
            "name": self._required_string(name, "name"),
            "changes": {},
        }
        changes = payload["changes"]
        self._add_change(changes, "name", options, "new_name")
        self._add_change(
            changes,
            "external_url",
            options,
            "new_external_url",
            "external_url",
            "new_url",
            allow_empty=True,
        )
        self._add_change(
            changes,
            "description",
            options,
            "new_description",
            "description",
            allow_empty=True,
        )
        if not changes:
            raise error.InvalidRequestError(
                "modify_environment requires at least one change",
                "changes",
            )
        return self._convert(self._request("environment.update", payload, options))

    @staticmethod
    def _pop_first(
        values: MutableMapping[str, Any],
        *names: str,
    ) -> Any:
        for name in names:
            if name in values:
                value = values.pop(name)
                for duplicate in names:
                    if duplicate != name:
                        values.pop(duplicate, None)
                return value
        return _MISSING

    @staticmethod
    def _required_string(
        value: Any,
        name: str,
        *,
        allow_empty: bool = False,
    ) -> str:
        if value is _MISSING or value is None or not isinstance(value, str):
            raise error.InvalidRequestError(
                f"{name} must be a string",
                name,
            )
        if not allow_empty and not value.strip():
            raise error.InvalidRequestError(
                f"{name} is required",
                name,
            )
        return value

    @staticmethod
    def _page_payload(
        page_size: int,
        cursor: Optional[str],
    ) -> Dict[str, Any]:
        if (
            not isinstance(page_size, int)
            or isinstance(page_size, bool)
            or page_size < 1
            or page_size > 1000
        ):
            raise error.InvalidRequestError(
                "page_size must be an integer between 1 and 1000",
                "page_size",
            )
        payload: Dict[str, Any] = {"page_size": page_size}
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or len(cursor.encode("utf-8")) > 4096:
                raise error.InvalidRequestError(
                    "cursor must be a non-empty string of at most 4096 bytes",
                    "cursor",
                )
            payload["cursor"] = cursor
        return payload

    def _convert_page(self, value: Any) -> Union[SecretPage, EnvironmentPage]:
        if not isinstance(value, Mapping):
            raise error.ProtocolError(
                "Locker CLI returned an invalid list page",
            )
        items = tuple(self._convert(value["items"]))
        discriminator = value["object"]
        cursor = value["next_cursor"]
        if discriminator == "secret_page":
            return SecretPage(discriminator, items, cursor)
        if discriminator == "environment_page":
            return EnvironmentPage(discriminator, items, cursor)
        raise error.ProtocolError(
            "Locker CLI returned an invalid page object",
        )

    def _add_change(
        self,
        changes: Dict[str, Any],
        output_name: str,
        values: MutableMapping[str, Any],
        *input_names: str,
        allow_empty: bool = False,
        allow_none: bool = False,
    ) -> None:
        value = self._pop_first(values, *input_names)
        if value is _MISSING:
            return
        if value is None and allow_none:
            changes[output_name] = None
            return
        changes[output_name] = self._required_string(
            value,
            input_names[0],
            allow_empty=allow_empty,
        )
