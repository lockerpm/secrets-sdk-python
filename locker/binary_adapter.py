"""Compatibility adapter backed exclusively by Locker SDK protocol v1."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import logging
import math
import os
import re
import shlex
import stat
import sys
import threading
from time import monotonic as _monotonic
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Type

from locker import DEFAULT_TIMEOUT, __version__, error
from locker.binary_manager import BinaryManager
from locker.process_runner import ProcessRunner
from locker.protocol import (
    CLIENT_NAME,
    MAX_JSON_DEPTH,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    PROTOCOL_VERSION,
    TYPED_ERROR_CONTRACT,
    ParsedResult,
    decode_response,
    encode_request,
    validate_capabilities,
    validate_method_result,
)

_MISSING = object()
_CAPABILITY_CACHE_MAX_ENTRIES = 32
_DOTENV_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_LEGACY_ERROR_KIND_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_LEGACY_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACCESS_KEY_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_MAX_API_BASE_LENGTH = 4096
_MAX_CREDENTIAL_LENGTH = 65536
_MAX_HEADER_COUNT = 64


class BinaryAdapter:
    """Execute one protocol request per ``locker sdk`` process.

    ``call`` retains the old command-array interface for resource-class
    compatibility, while ``request`` is the canonical protocol-native API.
    """

    _capability_lock = threading.RLock()
    _capability_cache: Dict[
        Tuple[str, int, int, int, int, int],
        Mapping[str, Any],
    ] = {}

    def __init__(
        self,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        api_base: Optional[str] = None,
        api_version: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        logger: Optional[logging.Logger] = None,
        resttime: int = 120,
        fetch: bool = False,
        *,
        binary_path: Optional[os.PathLike] = None,
        insecure_skip_tls_verify: bool = False,
        binary_manager: Optional[BinaryManager] = None,
        process_runner: Optional[ProcessRunner] = None,
    ) -> None:
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.api_base = api_base
        self.api_version = api_version
        self.headers = self._normalize_headers(headers)
        self.logger = logger or logging.getLogger("locker")
        self.resttime = resttime
        self.fetch = bool(fetch)
        self.insecure_skip_tls_verify = bool(insecure_skip_tls_verify)
        self._binary_manager = binary_manager or BinaryManager(
            binary_path,
            logger=self.logger,
        )
        self._process_runner = process_runner or ProcessRunner()

    @classmethod
    def make_executable(cls, path: os.PathLike) -> None:
        if os.name == "nt":
            return
        current = os.stat(path).st_mode
        os.chmod(path, current | stat.S_IXUSR)

    @staticmethod
    def get_platform() -> str:
        return sys.platform

    @staticmethod
    def get_sdk_version() -> str:
        if not __version__:
            raise error.BinaryInstallationError("Locker SDK version metadata is invalid")
        return __version__

    def get_binary_file(
        self,
        timeout: Optional[float] = None,
        *,
        cancel_event: Any = None,
    ) -> str:
        return self._binary_manager.resolve(
            timeout=timeout,
            cancel_event=cancel_event,
        )

    def capabilities(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        cancel_event: Any = None,
    ) -> Mapping[str, Any]:
        self._validate_cancel_event(cancel_event)
        self._raise_if_cancelled(cancel_event)
        deadline = self._timeout_deadline(timeout)
        binary_file = self.get_binary_file(
            self._remaining_timeout(deadline),
            cancel_event=cancel_event,
        )
        self._raise_if_cancelled(cancel_event)
        cache_key = self._binary_identity(binary_file)
        return self._capabilities_for_binary(
            binary_file,
            cache_key,
            deadline,
            cancel_event=cancel_event,
        )

    def _capabilities_for_binary(
        self,
        binary_file: str,
        cache_key: Tuple[str, int, int, int, int, int],
        deadline: float,
        cancel_event: Any = None,
        allow_identity_retry: bool = True,
    ) -> Mapping[str, Any]:
        while True:
            self._raise_if_cancelled(cancel_event)
            lock_timeout = min(
                self._remaining_timeout(deadline),
                threading.TIMEOUT_MAX,
            )
            if cancel_event is not None:
                lock_timeout = min(lock_timeout, 0.05)
            if self._capability_lock.acquire(timeout=lock_timeout):
                break
        try:
            self._raise_if_cancelled(cancel_event)
            cached = self._capability_cache.get(cache_key)
            if cached is not None:
                return copy.deepcopy(validate_capabilities(cached))
            result = self._exchange(
                binary_file,
                "system.capabilities",
                {},
                self._remaining_timeout(deadline),
                cancel_event=cancel_event,
            )
            self._raise_if_cancelled(cancel_event)
            capabilities = validate_capabilities(result.data)
            if result.cli_version != capabilities["cli"]["version"]:
                raise error.ProtocolError(
                    "Locker CLI capability version differs from response metadata"
                )
            observed_identity = self._binary_identity(binary_file)
            if observed_identity != cache_key:
                if allow_identity_retry:
                    return self._capabilities_for_binary(
                        binary_file,
                        observed_identity,
                        deadline,
                        cancel_event=cancel_event,
                        allow_identity_retry=False,
                    )
                raise error.ProtocolError(
                    "Locker CLI executable changed during capability negotiation"
                )
            if len(self._capability_cache) >= _CAPABILITY_CACHE_MAX_ENTRIES:
                oldest = next(iter(self._capability_cache))
                self._capability_cache.pop(oldest, None)
            self._capability_cache[cache_key] = copy.deepcopy(capabilities)
            return copy.deepcopy(capabilities)
        finally:
            self._capability_lock.release()

    def request(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        cancel_event: Any = None,
    ) -> Any:
        self._validate_cancel_event(cancel_event)
        self._raise_if_cancelled(cancel_event)
        deadline = self._timeout_deadline(timeout)
        request_params = dict(params or {})
        if method == "system.capabilities":
            return self.capabilities(
                self._remaining_timeout(deadline),
                cancel_event=cancel_event,
            )

        # Validate and normalize credentials before resolving, downloading, or
        # launching a CLI. Older CLI releases classified malformed credentials
        # as a generic input/operation error, which hid the actual caller
        # problem behind OperationError.
        request_context = dict(self._request_context())
        for _ in range(2):
            self._raise_if_cancelled(cancel_event)
            self._remaining_timeout(deadline)
            binary_file = self.get_binary_file(
                self._remaining_timeout(deadline),
                cancel_event=cancel_event,
            )
            self._raise_if_cancelled(cancel_event)
            binary_identity = self._binary_identity(binary_file)
            capabilities = self._capabilities_for_binary(
                binary_file,
                binary_identity,
                deadline,
                cancel_event=cancel_event,
            )
            self._raise_if_cancelled(cancel_event)
            if self._binary_identity(binary_file) == binary_identity:
                break
        else:
            raise error.ProtocolError("Locker CLI executable changed before the protocol operation")
        validate_capabilities(capabilities, method)
        if TYPED_ERROR_CONTRACT in capabilities.get("error_contracts", []):
            request_context["error_contract"] = TYPED_ERROR_CONTRACT
        request_params["context"] = request_context
        result = self._exchange(
            binary_file,
            method,
            request_params,
            self._remaining_timeout(deadline),
            min(
                capabilities["limits"]["max_request_bytes"],
                MAX_REQUEST_BYTES,
            ),
            min(
                capabilities["limits"]["max_response_bytes"],
                MAX_RESPONSE_BYTES,
            ),
            min(
                capabilities["limits"].get("max_json_depth", MAX_JSON_DEPTH),
                MAX_JSON_DEPTH,
            ),
            cancel_event=cancel_event,
        )
        if result.cli_version != capabilities["cli"]["version"]:
            raise error.ProtocolError(
                "Locker CLI response version differs from negotiated capabilities"
            )
        if self._binary_identity(binary_file) != binary_identity:
            raise error.ProtocolError("Locker CLI executable changed during the protocol operation")
        return validate_method_result(method, result.data)

    @staticmethod
    def _timeout_deadline(timeout: float) -> float:
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be positive")
        return _monotonic() + float(timeout)

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise BinaryAdapter._timeout_error()
        return remaining

    @staticmethod
    def _timeout_error() -> error.CliRunError:
        return error.CliRunError(
            "Locker SDK request timeout budget was exhausted",
            should_retry=True,
            kind="timeout",
        )

    @staticmethod
    def _raise_if_cancelled(cancel_event: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise error.CliRunError(
                "Locker SDK request was cancelled",
                should_retry=False,
                kind="cancelled",
            )

    @staticmethod
    def _validate_cancel_event(cancel_event: Any) -> None:
        if cancel_event is not None and (
            not callable(getattr(cancel_event, "is_set", None))
            or not callable(getattr(cancel_event, "wait", None))
        ):
            raise ValueError("cancel_event must provide is_set() and wait(timeout)")

    def _exchange(
        self,
        binary_file: str,
        method: str,
        params: Mapping[str, Any],
        timeout: float,
        request_limit: int = MAX_REQUEST_BYTES,
        response_limit: int = MAX_RESPONSE_BYTES,
        max_json_depth: int = MAX_JSON_DEPTH,
        *,
        cancel_event: Any = None,
    ) -> ParsedResult:
        self._raise_if_cancelled(cancel_event)
        deadline = self._timeout_deadline(timeout)
        request_id, request = encode_request(
            method,
            params,
            max_bytes=request_limit,
            max_depth=max_json_depth,
        )
        self._raise_if_cancelled(cancel_event)
        # Keep the path-based verification/launch interval as small as the
        # portable subprocess APIs allow: all potentially expensive request
        # encoding is complete before the managed artifact is rebound.
        binary_file = self._binary_manager.rebind_for_execution(
            binary_file,
            timeout=self._remaining_timeout(deadline),
            cancel_event=cancel_event,
        )
        self._raise_if_cancelled(cancel_event)
        self.logger.debug(
            "Locker CLI request method=%s request_id=%s",
            method,
            request_id,
        )
        result = self._process_runner.run(
            binary_file,
            request,
            self._remaining_timeout(deadline),
            stdout_limit=response_limit,
            cancel_event=cancel_event,
        )
        self.logger.debug(
            "Locker CLI response method=%s request_id=%s duration_ms=%d exit_status=%d",
            method,
            request_id,
            int(result.duration_seconds * 1000),
            result.exit_code,
        )
        if result.exit_code != 0:
            raise error.CliRunError(
                "Locker CLI could not complete the protocol exchange",
                code=result.exit_code,
                request_id=request_id,
            )
        return decode_response(result.stdout, request_id)

    def _request_context(self) -> Mapping[str, Any]:
        if not isinstance(self.access_key_id, str) or not self.access_key_id.strip():
            raise error.AuthenticationError(
                "access key ID and secret access key are required",
                http_status=401,
                code=error.CODE_AUTHENTICATION,
                status_code=401,
                kind="missing_credentials",
            )
        access_key_id = self.access_key_id.strip()
        if (
            len(access_key_id) > _MAX_CREDENTIAL_LENGTH
            or _ACCESS_KEY_ID_PATTERN.fullmatch(access_key_id) is None
        ):
            raise error.AuthenticationError(
                "access key ID must be a UUIDv4",
                http_status=401,
                code=error.CODE_AUTHENTICATION,
                status_code=401,
                kind="invalid_access_key_id",
            )
        if not isinstance(self.secret_access_key, str) or not self.secret_access_key.strip():
            raise error.AuthenticationError(
                "access key ID and secret access key are required",
                http_status=401,
                code=error.CODE_AUTHENTICATION,
                status_code=401,
                kind="missing_credentials",
            )
        secret_access_key = self.secret_access_key.strip()
        if len(secret_access_key) > _MAX_CREDENTIAL_LENGTH:
            raise error.AuthenticationError(
                "secret access key must be non-empty canonical base64",
                http_status=401,
                code=error.CODE_AUTHENTICATION,
                status_code=401,
                kind="malformed_secret_access_key",
            )
        decoded_secret_access_key = bytearray()
        try:
            decoded_secret_access_key = bytearray(
                base64.b64decode(
                    secret_access_key,
                    validate=True,
                )
            )
        except (binascii.Error, ValueError):
            pass
        malformed_secret_access_key = (
            not decoded_secret_access_key
            or base64.b64encode(decoded_secret_access_key).decode("ascii") != secret_access_key
        )
        for index in range(len(decoded_secret_access_key)):
            decoded_secret_access_key[index] = 0
        if malformed_secret_access_key:
            raise error.AuthenticationError(
                "secret access key must be non-empty canonical base64",
                http_status=401,
                code=error.CODE_AUTHENTICATION,
                status_code=401,
                kind="malformed_secret_access_key",
            )
        if not isinstance(self.resttime, int) or isinstance(self.resttime, bool):
            raise error.InvalidRequestError(
                "resttime must be an integer",
                "resttime",
            )
        force_refresh = self.fetch
        max_age = self.resttime
        if max_age == -1:
            max_age = 0
            force_refresh = True
        if max_age < 0 or max_age > 86400:
            raise error.InvalidRequestError(
                "resttime must be between 0 and 86400",
                "resttime",
            )

        context: Dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "credentials": {
                "access_key_id": access_key_id,
                "secret_access_key": secret_access_key,
            },
            "client": {
                "name": CLIENT_NAME,
                "version": self.get_sdk_version(),
            },
            "cache": {
                "force_refresh": force_refresh,
                "max_age_seconds": max_age,
            },
        }
        transport: Dict[str, Any] = {}
        if (
            isinstance(self.api_base, str)
            and self.api_base.strip()
            and len(self.api_base) <= _MAX_API_BASE_LENGTH
        ):
            transport["api_base"] = self.api_base.rstrip("/")
        elif self.api_base is not None:
            raise error.InvalidRequestError(
                f"api_base must contain at most {_MAX_API_BASE_LENGTH} characters",
                "api_base",
            )
        if self.headers:
            transport["headers"] = dict(self.headers)
        if self.insecure_skip_tls_verify:
            transport["insecure_skip_tls_verify"] = True
        if transport:
            context["transport"] = transport
        return context

    @staticmethod
    def _normalize_headers(
        headers: Optional[Mapping[str, str]],
    ) -> Mapping[str, str]:
        if headers is None:
            return {}
        if not isinstance(headers, Mapping):
            raise error.InvalidRequestError(
                "headers must be a mapping",
                "headers",
            )
        if len(headers) > _MAX_HEADER_COUNT:
            raise error.InvalidRequestError(
                f"headers must contain at most {_MAX_HEADER_COUNT} fields",
                "headers",
            )
        normalized = {}
        for name, value in headers.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise error.InvalidRequestError(
                    "header names and values must be strings",
                    "headers",
                )
            normalized[name] = value
        return normalized

    @staticmethod
    def _binary_identity(
        binary_file: str,
    ) -> Tuple[str, int, int, int, int, int]:
        path = os.path.realpath(binary_file)
        try:
            info = os.stat(path)
            return (
                path,
                info.st_dev,
                info.st_ino,
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_size,
            )
        except OSError as identity_error:
            raise error.BinaryInstallationError(
                "Locker CLI executable identity is unavailable"
            ) from identity_error

    def call(
        self,
        cli: Any,
        params: Optional[Mapping[str, Any]] = None,
        asjson: bool = True,
        timeout: float = DEFAULT_TIMEOUT,
        skip_cli_lines: int = 0,
        output_format: str = "json",
    ) -> Any:
        del skip_cli_lines
        method, rpc_params = self._legacy_request(cli, params or {})
        data = self.request(method, rpc_params, timeout=timeout)
        if asjson:
            return data
        if output_format == "dotenv":
            return self._format_dotenv(data)
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def _legacy_request(
        self,
        cli: Any,
        params: Mapping[str, Any],
    ) -> Tuple[str, Mapping[str, Any]]:
        tokens = self._command_tokens(cli)
        if len(tokens) < 2:
            raise error.InvalidRequestError(
                "Locker command must include a resource and action",
                "cli",
            )
        resource, action = tokens[0], tokens[1]
        if action == "modify":
            action = "update"
        method = f"{resource}.{action}"
        if method not in {
            "secret.get",
            "secret.list",
            "secret.create",
            "secret.update",
            "environment.get",
            "environment.list",
            "environment.create",
            "environment.update",
        }:
            raise error.InvalidRequestError(
                f"Locker command {method!r} is not supported by protocol v1",
                "cli",
            )
        flags = self._parse_flags(tokens[2:])
        payload = self._translate_legacy_params(method, flags, dict(params))
        return method, payload

    @staticmethod
    def _command_tokens(cli: Any) -> Sequence[str]:
        if isinstance(cli, (list, tuple)):
            if not all(isinstance(value, str) for value in cli):
                raise error.InvalidRequestError(
                    "Locker command arguments must be strings",
                    "cli",
                )
            return list(cli)
        if isinstance(cli, str):
            return shlex.split(cli)
        raise error.InvalidRequestError(
            "Locker command must be a list or string",
            "cli",
        )

    @staticmethod
    def _parse_flags(tokens: Sequence[str]) -> Dict[str, Any]:
        flags: Dict[str, Any] = {}
        index = 0
        boolean_flags = {"output", "fetch"}
        while index < len(tokens):
            token = tokens[index]
            if not token.startswith("--") or len(token) <= 2:
                raise error.InvalidRequestError(
                    "Locker command contains an invalid argument",
                    "cli",
                )
            name = token[2:].replace("-", "_")
            if name in boolean_flags:
                flags[name] = True
                index += 1
                continue
            if index + 1 >= len(tokens):
                raise error.InvalidRequestError(
                    f"Locker command flag --{name.replace('_', '-')} needs a value",
                    "cli",
                )
            flags[name] = tokens[index + 1]
            index += 2
        return flags

    @staticmethod
    def _pick(
        flags: Mapping[str, Any],
        params: Mapping[str, Any],
        *names: str,
        default: Any = _MISSING,
    ) -> Any:
        for name in names:
            if name in flags:
                return flags[name]
            if name in params:
                return params[name]
        return default

    def _translate_legacy_params(
        self,
        method: str,
        flags: Mapping[str, Any],
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        if method == "secret.list":
            return self._optional_environment(flags, params)
        if method == "secret.get":
            payload = {
                "key": self._required(
                    self._pick(flags, params, "key"),
                    "key",
                )
            }
            payload.update(self._optional_environment(flags, params))
            return payload
        if method == "secret.create":
            payload = {
                "key": self._required(
                    self._pick(flags, params, "key"),
                    "key",
                ),
                "value": self._required(
                    self._pick(flags, params, "value"),
                    "value",
                    allow_empty=True,
                ),
            }
            payload.update(self._optional_environment(flags, params))
            description = self._pick(flags, params, "description")
            if description is not _MISSING:
                payload["description"] = description
            return payload
        if method == "secret.update":
            payload = {
                "key": self._required(
                    self._pick(flags, params, "key"),
                    "key",
                ),
                "changes": {},
            }
            payload.update(self._optional_environment(flags, params))
            changes = payload["changes"]
            self._copy_change(changes, "key", flags, params, "new_key")
            self._copy_change(changes, "value", flags, params, "new_value", "value")
            self._copy_change(
                changes,
                "environment",
                flags,
                params,
                "new_environment",
                "new_environment_name",
            )
            self._copy_change(
                changes,
                "description",
                flags,
                params,
                "new_description",
                "description",
            )
            if not changes:
                raise error.InvalidRequestError(
                    "secret update requires at least one change",
                    "changes",
                )
            return payload
        if method == "environment.list":
            return {}
        if method == "environment.get":
            return {
                "name": self._required(
                    self._pick(flags, params, "name"),
                    "name",
                )
            }
        if method == "environment.create":
            payload = {
                "name": self._required(
                    self._pick(flags, params, "name"),
                    "name",
                )
            }
            self._copy_optional(payload, "external_url", flags, params, "url", "external_url")
            self._copy_optional(payload, "description", flags, params, "description")
            return payload
        if method == "environment.update":
            payload = {
                "name": self._required(
                    self._pick(flags, params, "name"),
                    "name",
                ),
                "changes": {},
            }
            changes = payload["changes"]
            self._copy_change(changes, "name", flags, params, "new_name")
            self._copy_change(
                changes,
                "external_url",
                flags,
                params,
                "new_url",
                "external_url",
            )
            self._copy_change(
                changes,
                "description",
                flags,
                params,
                "new_description",
                "description",
            )
            if not changes:
                raise error.InvalidRequestError(
                    "environment update requires at least one change",
                    "changes",
                )
            return payload
        raise error.InvalidRequestError("unsupported Locker operation", "cli")

    def _optional_environment(
        self,
        flags: Mapping[str, Any],
        params: Mapping[str, Any],
    ) -> Dict[str, Any]:
        environment = self._pick(
            flags,
            params,
            "environment",
            "environment_name",
            "env",
        )
        if environment is _MISSING or environment is None:
            return {}
        return {"environment": environment}

    @staticmethod
    def _required(value: Any, name: str, allow_empty: bool = False) -> Any:
        if value is _MISSING or value is None:
            raise error.InvalidRequestError(f"{name} is required", name)
        if not isinstance(value, str):
            value = str(value)
        if not allow_empty and not value.strip():
            raise error.InvalidRequestError(f"{name} is required", name)
        return value

    def _copy_change(
        self,
        destination: Dict[str, Any],
        output_name: str,
        flags: Mapping[str, Any],
        params: Mapping[str, Any],
        *names: str,
    ) -> None:
        value = self._pick(flags, params, *names)
        if value is not _MISSING:
            destination[output_name] = value

    def _copy_optional(
        self,
        destination: Dict[str, Any],
        output_name: str,
        flags: Mapping[str, Any],
        params: Mapping[str, Any],
        *names: str,
    ) -> None:
        value = self._pick(flags, params, *names)
        if value is not _MISSING and value is not None:
            destination[output_name] = value

    @staticmethod
    def _format_dotenv(data: Any) -> str:
        if not isinstance(data, list):
            raise error.ProtocolError("dotenv output requires a list of Locker secrets")
        lines = []
        for item in data:
            if not isinstance(item, Mapping):
                raise error.ProtocolError("Locker CLI returned an invalid secret list")
            key = item.get("key")
            value = item.get("value")
            if not isinstance(key, str) or not isinstance(value, str):
                raise error.ProtocolError("Locker CLI returned an invalid secret")
            if not _DOTENV_KEY_PATTERN.fullmatch(key):
                raise error.ProtocolError(
                    "Locker secret key cannot be represented safely as dotenv"
                )
            encoded = json.dumps(value, ensure_ascii=False)
            lines.append(f"{key}={encoded}")
        return "\n".join(lines) + ("\n" if lines else "")

    def interpret_response(
        self,
        res_body: Any,
        asjson: bool = True,
        skip_cli_lines: int = 0,
    ) -> Any:
        """Interpret legacy raw JSON without logging its potentially sensitive body."""

        del skip_cli_lines
        if not asjson:
            return res_body
        if isinstance(res_body, bytes):
            try:
                res_body = res_body.decode("utf-8")
            except UnicodeDecodeError as decode_error:
                raise error.CliRunError("CLI returned non-UTF-8 output") from decode_error
        if isinstance(res_body, str):
            try:
                res_body = json.loads(res_body)
            except json.JSONDecodeError as decode_error:
                raise error.CliRunError("CLI returned invalid JSON") from decode_error
        if self._should_handle_as_error(res_body):
            self.handle_error_response(res_body)
        return res_body

    @staticmethod
    def _should_handle_as_error(res_body: Any) -> bool:
        return isinstance(res_body, Mapping) and (
            res_body.get("object") == "error"
            or res_body.get("success") is False
            or res_body.get("success") == "false"
        )

    def handle_error_response(self, res_body: Mapping[str, Any]) -> None:
        raise self.specific_cli_error(res_body)

    def specific_cli_error(self, error_data: Mapping[str, Any]) -> error.LockerError:
        status_code = error_data.get("status_code")
        error_code = error_data.get("error")
        stable_status = (
            status_code
            if isinstance(status_code, int)
            and not isinstance(status_code, bool)
            and 100 <= status_code <= 599
            else None
        )
        stable_kind = (
            error_code.replace("-", "_")
            if isinstance(error_code, str)
            and _LEGACY_ERROR_KIND_PATTERN.fullmatch(error_code) is not None
            else None
        )
        error_code = stable_kind
        request_id_value = error_data.get("request_id")
        request_id = (
            request_id_value
            if isinstance(request_id_value, str)
            and _LEGACY_REQUEST_ID_PATTERN.fullmatch(request_id_value) is not None
            else None
        )
        server_request_id = error.sanitize_server_request_id(error_data.get("server_request_id"))
        retryable_value = error_data.get("retryable")
        retry_after_value = error_data.get("retry_after_seconds")
        has_retryable = isinstance(retryable_value, bool)
        retryable: bool
        if has_retryable:
            retryable = bool(retryable_value)
        else:
            retryable = False
        error_type: Type[error.LockerError]
        if stable_status == 429 or error_code in {
            "rate_limit",
            "rate_limit_error",
            "rate_limited",
        }:
            error_type = error.RateLimitError
            rpc_code = error.CODE_RATE_LIMITED
            if not has_retryable:
                retryable = True
        elif stable_status == 401 or error_code in {"unauthorized", "invalid_secret_access_key"}:
            error_type = error.AuthenticationError
            rpc_code = error.CODE_AUTHENTICATION
        elif stable_status == 403 or error_code in {"forbidden", "permission_denied"}:
            error_type = error.PermissionDeniedError
            rpc_code = error.CODE_PERMISSION
        elif stable_status == 404 or error_code in {
            "environment_not_found",
            "not_found",
            "not_found_error",
            "secret_not_found",
        }:
            error_type = error.ResourceNotFoundError
            rpc_code = error.CODE_NOT_FOUND
        elif error_code in {
            "already_exists",
            "duplicate_hash",
            "environment_already_exists",
            "secret_already_exists",
        }:
            error_type = error.AlreadyExistsError
            rpc_code = error.CODE_CONFLICT
            retryable = False
        elif stable_status == 409 or error_code == "conflict":
            error_type = error.ConflictError
            rpc_code = error.CODE_CONFLICT
            retryable = False
        elif error_code in {
            "data_error",
            "data_integrity_error",
            "integrity_error",
            "transport_integrity_error",
        }:
            error_type = error.IntegrityError
            rpc_code = error.CODE_INTEGRITY
            retryable = False
        elif error_code == "response_too_large":
            error_type = error.ResponseTooLargeError
            rpc_code = error.CODE_OPERATION_FAILED
            retryable = False
        elif error_code == "request_rejected":
            error_type = error.RequestRejectedError
            rpc_code = error.CODE_OPERATION_FAILED
            retryable = False
        elif error_code == "validation_error" or stable_status in {400, 422}:
            error_type = error.ValidationError
            rpc_code = error.CODE_VALIDATION
            retryable = False
        elif error_code == "internal_error":
            error_type = error.APIServerError
            rpc_code = error.CODE_SERVER
            retryable = False
        elif (stable_status is not None and stable_status >= 500) or error_code in {
            "server_error",
            "service_unavailable",
        }:
            error_type = error.APIServerError
            rpc_code = error.CODE_SERVER
            if not has_retryable:
                retryable = True
        elif error_code in {"http_error", "network_error", "network_timeout"}:
            error_type = error.APIConnectionError
            rpc_code = error.CODE_NETWORK
            if not has_retryable:
                retryable = True
        elif error_code in {"database_error", "file_error", "path_error"}:
            error_type = error.LocalStorageError
            rpc_code = error.CODE_STORAGE
        else:
            error_type = error.OperationError
            rpc_code = error.CODE_OPERATION_FAILED
        if rpc_code in {error.CODE_RATE_LIMITED, error.CODE_NETWORK}:
            retryable = retryable is True
        elif rpc_code == error.CODE_SERVER:
            retryable = retryable is True and stable_kind != "internal_error"
        else:
            retryable = False
        message = error.safe_error_message(rpc_code, stable_kind)
        retry_after_seconds = (
            retry_after_value
            if rpc_code == error.CODE_RATE_LIMITED
            and isinstance(retry_after_value, int)
            and not isinstance(retry_after_value, bool)
            and 0 <= retry_after_value <= 86400
            else None
        )
        sanitized_error_data: Dict[str, Any] = {
            "object": "error",
            "message": message,
            "retryable": retryable,
        }
        if stable_status is not None:
            sanitized_error_data["status_code"] = stable_status
        if stable_kind is not None:
            sanitized_error_data["error"] = stable_kind
        if retry_after_seconds is not None:
            sanitized_error_data["retry_after_seconds"] = retry_after_seconds
        if request_id is not None:
            sanitized_error_data["request_id"] = request_id
        if server_request_id is not None:
            sanitized_error_data["server_request_id"] = server_request_id
        return error_type(
            message,
            http_body=sanitized_error_data,
            http_status=stable_status,
            json_body=sanitized_error_data,
            code=rpc_code,
            kind=stable_kind,
            retryable=retryable,
            retry_after_seconds=retry_after_seconds,
            request_id=request_id,
            server_request_id=server_request_id,
            status_code=stable_status,
        )
