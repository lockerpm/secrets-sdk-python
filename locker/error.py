"""Public exception hierarchy for the Locker Secrets SDK."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Type

CODE_OPERATION_FAILED = -32000
CODE_AUTHENTICATION = -32001
CODE_PERMISSION = -32003
CODE_NOT_FOUND = -32004
CODE_CONFLICT = -32009
CODE_VALIDATION = -32022
CODE_RATE_LIMITED = -32029
CODE_NETWORK = -32050
CODE_SERVER = -32051
CODE_STORAGE = -32060
CODE_INTEGRITY = -32070

_STANDARD_PROTOCOL_CODES = frozenset({-32700, -32600, -32601, -32602, -32603})

_MIN_SERVER_REQUEST_ID_LENGTH = 16
_MAX_SERVER_REQUEST_ID_LENGTH = 128


def sanitize_server_request_id(value: Any) -> Optional[str]:
    """Return one trusted backend correlation ID or discard it."""

    if (
        not isinstance(value, str)
        or not _MIN_SERVER_REQUEST_ID_LENGTH <= len(value) <= _MAX_SERVER_REQUEST_ID_LENGTH
    ):
        return None
    if not all(
        ("a" <= character <= "z")
        or ("A" <= character <= "Z")
        or ("0" <= character <= "9")
        or character in {"_", "-"}
        for character in value
    ):
        return None
    return value


def sanitize_error_kind(value: Any) -> Optional[str]:
    """Return one protocol-safe error kind or discard it."""

    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return None
    if not ("a" <= value[0] <= "z"):
        return None
    if not all(
        ("a" <= character <= "z") or ("0" <= character <= "9") or character == "_"
        for character in value
    ):
        return None
    return value


class LockerError(Exception):
    """Base class for all Locker SDK failures.

    The positional arguments retain compatibility with the previous SDK.  New
    protocol metadata is exposed through ``code``, ``kind``, ``retryable`` and
    ``request_id``.
    """

    def __init__(
        self,
        message: Optional[str] = None,
        http_body: Any = None,
        http_status: Optional[int] = None,
        json_body: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        code: Any = None,
        status_code: Optional[int] = None,
        *,
        kind: Optional[str] = None,
        retryable: bool = False,
        retry_after_seconds: Optional[int] = None,
        request_id: Any = None,
        server_request_id: Any = None,
    ) -> None:
        safe_message = message if isinstance(message, str) and message else "<empty message>"
        super().__init__(safe_message)
        self._message = safe_message
        self.http_body = http_body
        self.http_status = http_status
        self.json_body = dict(json_body) if isinstance(json_body, Mapping) else json_body
        self.headers = dict(headers or {})
        self.code = code
        self.rpc_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        self.status_code = status_code
        self.kind = kind
        self.retryable = bool(retryable)
        self.retry_after_seconds = retry_after_seconds
        self.request_id = request_id if request_id is not None else self.headers.get("request-id")
        self.server_request_id = sanitize_server_request_id(server_request_id)
        self.error = self.construct_error_object()

    def __str__(self) -> str:
        if self.request_id is not None:
            return f"Request {self.request_id}: {self._message}"
        return self._message

    @property
    def user_message(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(message={self._message!r}, "
            f"code={self.code!r}, kind={self.kind!r}, "
            f"request_id={self.request_id!r}, "
            f"server_request_id={self.server_request_id!r})"
        )

    def construct_error_object(self) -> Any:
        """Build the legacy ``ErrorObject`` without retaining credentials."""

        if not isinstance(self.json_body, Mapping):
            return None
        payload = self.json_body.get("error")
        if not isinstance(payload, Mapping):
            return None
        try:
            from locker.ls_resources.error_object import ErrorObject

            return ErrorObject.construct_from(dict(payload), None, None)
        except (AttributeError, TypeError, ValueError):
            return None


class APIError(LockerError):
    """The Locker service rejected or could not complete an operation."""


class CliRunError(LockerError):
    """The Locker CLI transport could not complete an exchange."""

    process = None

    def __init__(
        self, message: Optional[str] = None, *args: Any, should_retry: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(
            message,
            *args,
            retryable=kwargs.pop("retryable", should_retry),
            **kwargs,
        )
        self.should_retry = self.retryable


class ProtocolError(CliRunError):
    """The CLI returned a response that violates Locker protocol v1."""


class BinaryInstallationError(CliRunError):
    """The Locker CLI could not be securely resolved or installed."""


class OperationError(APIError, CliRunError):
    """A Locker operation failed without a more specific classification.

    ``CliRunError`` remains a secondary base for compatibility with SDK
    releases that exposed generic JSON-RPC operation failures as CLI runtime
    failures. New code should catch ``APIError`` or a specific subclass.
    """


class ConflictError(OperationError):
    """The operation conflicts with the current Locker resource state."""


class AlreadyExistsError(ConflictError):
    """The secret or environment being created already exists."""


class ValidationError(OperationError):
    """Locker rejected invalid operation data."""


class RequestRejectedError(OperationError):
    """A legacy CLI reported a non-specific Locker request rejection."""


class ResponseTooLargeError(OperationError):
    """The requested result cannot fit within the protocol response limit."""


class IntegrityError(OperationError):
    """Locker refused data that failed a cryptographic integrity check."""


class OperationCancelledError(OperationError):
    """The operation was cancelled and its remote commit may be unknown."""


class APIConnectionError(APIError):
    def __init__(
        self, message: Optional[str] = None, *args: Any, should_retry: bool = True, **kwargs: Any
    ) -> None:
        super().__init__(
            message,
            *args,
            retryable=kwargs.pop("retryable", should_retry),
            **kwargs,
        )
        self.should_retry = self.retryable


class APIServerError(APIError):
    """Locker failed while processing the operation."""


class LocalStorageError(OperationError):
    """The CLI could not safely read or write its local state."""


class LockerErrorWithParamCode(LockerError):
    def __init__(self, message: str, param: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(message, *args, **kwargs)
        self.param = param

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(message={self._message!r}, "
            f"param={self.param!r}, code={self.code!r}, "
            f"request_id={self.request_id!r}, "
            f"server_request_id={self.server_request_id!r})"
        )


class IdempotencyError(APIError):
    """An idempotency key was reused with different operation data."""


class InvalidRequestError(LockerErrorWithParamCode):
    pass


class AuthenticationError(APIError):
    """Locker rejected the supplied credentials."""


class PermissionDeniedError(APIError):
    """The authenticated principal may not perform the operation."""


class ResourceNotFoundError(APIError):
    """The requested Locker resource does not exist."""


class RateLimitError(APIError):
    """Locker rate-limited the operation."""


_RPC_ERROR_TYPES: Mapping[int, Type[LockerError]] = {
    CODE_OPERATION_FAILED: OperationError,
    CODE_AUTHENTICATION: AuthenticationError,
    CODE_PERMISSION: PermissionDeniedError,
    CODE_NOT_FOUND: ResourceNotFoundError,
    CODE_CONFLICT: ConflictError,
    CODE_VALIDATION: ValidationError,
    CODE_RATE_LIMITED: RateLimitError,
    CODE_NETWORK: APIConnectionError,
    CODE_SERVER: APIServerError,
    CODE_STORAGE: LocalStorageError,
    CODE_INTEGRITY: IntegrityError,
}

_HTTP_STATUS_BY_CODE = {
    CODE_AUTHENTICATION: 401,
    CODE_PERMISSION: 403,
    CODE_NOT_FOUND: 404,
    CODE_CONFLICT: 409,
    CODE_VALIDATION: 422,
    CODE_RATE_LIMITED: 429,
    CODE_NETWORK: 503,
    CODE_SERVER: 500,
}

_ALREADY_EXISTS_KINDS = frozenset(
    {
        "already_exists",
        "secret_already_exists",
        "environment_already_exists",
        # Backward compatibility with the legacy API/CLI error identifier.
        "duplicate_hash",
    }
)

_LEGACY_OPERATION_ERROR_TYPES: Mapping[str, Type[LockerError]] = {
    "cancelled": OperationCancelledError,
    "conflict": ConflictError,
    "data_error": IntegrityError,
    "data_integrity_error": IntegrityError,
    "integrity_error": IntegrityError,
    "request_rejected": RequestRejectedError,
    "response_too_large": ResponseTooLargeError,
    "transport_integrity_error": IntegrityError,
    "validation_error": ValidationError,
}

_SAFE_MESSAGES_BY_KIND = {
    "already_exists": "the requested resource already exists",
    "secret_already_exists": "a secret with this key already exists",
    "environment_already_exists": "an environment with this name already exists",
    "duplicate_hash": "the requested resource already exists",
    "conflict": "the operation conflicts with current state",
    "validation_error": "the request is invalid",
    "request_rejected": "the request is invalid",
    "missing_credentials": "access key ID and secret access key are required",
    "invalid_access_key_id": "access key ID must be a UUIDv4",
    "malformed_secret_access_key": "secret access key must be non-empty canonical base64",
    "invalid_secret_access_key": "the secret access key does not match the access key ID",
    "unauthorized": "authentication failed",
    "forbidden": "you do not have permission to perform this operation",
    "permission_denied": "you do not have permission to perform this operation",
    "secret_not_found": "the requested secret was not found",
    "environment_not_found": "the requested environment was not found",
    "not_found": "the requested resource was not found",
    "not_found_error": "the requested resource was not found",
    "rate_limited": "too many requests; retry later",
    "rate_limit_error": "too many requests; retry later",
    "network_timeout": "network request timed out",
    "network_error": "network request failed",
    "http_error": "network request failed",
    "service_unavailable": "the service is temporarily unavailable",
    "server_error": "the service is temporarily unavailable",
    "internal_error": "the request could not be completed",
    "database_error": "local storage operation failed",
    "file_error": "local storage operation failed",
    "path_error": "local storage operation failed",
    "integrity_error": "stored data failed an integrity check",
    "transport_integrity_error": "transport integrity verification failed",
    "data_integrity_error": "data integrity verification failed",
    "data_error": "data integrity verification failed",
    "response_too_large": "protocol response exceeds the size limit",
    "cancelled": "request cancelled",
    "operation_error": "the Locker operation failed",
}

_SAFE_MESSAGES_BY_CODE = {
    CODE_OPERATION_FAILED: "the Locker operation failed",
    CODE_AUTHENTICATION: "authentication failed",
    CODE_PERMISSION: "you do not have permission to perform this operation",
    CODE_NOT_FOUND: "the requested resource was not found",
    CODE_CONFLICT: "the operation conflicts with current state",
    CODE_VALIDATION: "the request is invalid",
    CODE_RATE_LIMITED: "too many requests; retry later",
    CODE_NETWORK: "network request failed",
    CODE_SERVER: "the service is temporarily unavailable",
    CODE_STORAGE: "local storage operation failed",
    CODE_INTEGRITY: "data integrity verification failed",
    -32700: "the Locker CLI returned invalid JSON",
    -32600: "the Locker CLI rejected the request envelope",
    -32601: "the requested Locker operation is not supported",
    -32602: "the Locker request parameters are invalid",
    -32603: "the Locker CLI encountered an internal protocol error",
}

_SAFE_KINDS_BY_CODE = {
    CODE_OPERATION_FAILED: frozenset(
        {
            "already_exists",
            "secret_already_exists",
            "environment_already_exists",
            "duplicate_hash",
            "conflict",
            "request_rejected",
            "response_too_large",
            "cancelled",
            "validation_error",
            "integrity_error",
            "transport_integrity_error",
            "data_integrity_error",
            "data_error",
            "operation_error",
        }
    ),
    CODE_AUTHENTICATION: frozenset(
        {
            "missing_credentials",
            "invalid_access_key_id",
            "malformed_secret_access_key",
            "invalid_secret_access_key",
            "unauthorized",
        }
    ),
    CODE_PERMISSION: frozenset({"forbidden", "permission_denied"}),
    CODE_NOT_FOUND: frozenset(
        {
            "secret_not_found",
            "environment_not_found",
            "not_found",
            "not_found_error",
        }
    ),
    CODE_CONFLICT: frozenset(
        {
            "already_exists",
            "secret_already_exists",
            "environment_already_exists",
            "duplicate_hash",
            "conflict",
        }
    ),
    CODE_VALIDATION: frozenset({"validation_error"}),
    CODE_RATE_LIMITED: frozenset({"rate_limited", "rate_limit_error"}),
    CODE_NETWORK: frozenset({"network_timeout", "network_error", "http_error"}),
    CODE_SERVER: frozenset({"service_unavailable", "server_error", "internal_error"}),
    CODE_STORAGE: frozenset({"database_error", "file_error", "path_error"}),
    CODE_INTEGRITY: frozenset(
        {
            "integrity_error",
            "transport_integrity_error",
            "data_integrity_error",
            "data_error",
        }
    ),
}


def safe_error_message(code: int, kind: Optional[str]) -> str:
    """Return the canonical user-safe text for one protocol error."""

    stable_kind = kind.replace("-", "_") if isinstance(kind, str) else None
    if stable_kind is not None and stable_kind in _SAFE_KINDS_BY_CODE.get(code, ()):
        message = _SAFE_MESSAGES_BY_KIND.get(stable_kind)
        if message is not None:
            return message
    message = _SAFE_MESSAGES_BY_CODE.get(code)
    if message is not None:
        return message
    if -32099 <= code <= -32000:
        return "the Locker operation failed"
    return "the Locker CLI returned an unknown error"


def _rpc_error_type(code: int, kind: Optional[str]) -> Type[LockerError]:
    """Resolve an error by numeric code, then refine generic legacy codes by kind."""

    if code == CODE_CONFLICT:
        if kind in _ALREADY_EXISTS_KINDS:
            return AlreadyExistsError
        return ConflictError
    if code == CODE_OPERATION_FAILED:
        if kind in _ALREADY_EXISTS_KINDS:
            return AlreadyExistsError
        return _LEGACY_OPERATION_ERROR_TYPES.get(kind or "", OperationError)
    known_type = _RPC_ERROR_TYPES.get(code)
    if known_type is not None:
        return known_type
    if code in _STANDARD_PROTOCOL_CODES:
        return ProtocolError
    if -32099 <= code <= -32000:
        # Unknown Locker server-range codes remain API failures. They must
        # never be mistaken for process-spawn or stdio transport failures.
        return OperationError
    return ProtocolError


def _http_status(code: int, kind: Optional[str]) -> Optional[int]:
    status = _HTTP_STATUS_BY_CODE.get(code)
    if status is not None:
        return status
    if code != CODE_OPERATION_FAILED:
        return None
    if kind == "conflict" or kind in _ALREADY_EXISTS_KINDS:
        return 409
    if kind == "request_rejected":
        return 400
    if kind == "response_too_large":
        return 413
    return None


def from_rpc_error(error_data: Mapping[str, Any], request_id: Any) -> LockerError:
    """Map one validated JSON-RPC error object to a public SDK exception."""

    code = error_data["code"]
    metadata = error_data.get("data")
    if not isinstance(metadata, Mapping):
        metadata = {}
    kind = metadata.get("kind")
    retryable = metadata.get("retryable", False)
    retry_after_seconds = metadata.get("retry_after_seconds")
    server_request_id = metadata.get("server_request_id")
    stable_kind = sanitize_error_kind(kind)
    error_type = _rpc_error_type(code, stable_kind)
    http_status = _http_status(code, stable_kind)
    safe_message = safe_error_message(code, stable_kind)
    if code in {CODE_RATE_LIMITED, CODE_NETWORK}:
        effective_retryable = retryable is True
    elif code == CODE_SERVER:
        effective_retryable = retryable is True and stable_kind != "internal_error"
    elif -32099 <= code <= -32000 and code not in _RPC_ERROR_TYPES:
        effective_retryable = retryable is True
    else:
        effective_retryable = False
    stable_retry_after = (
        retry_after_seconds
        if code == CODE_RATE_LIMITED
        and isinstance(retry_after_seconds, int)
        and not isinstance(retry_after_seconds, bool)
        and 0 <= retry_after_seconds <= 86400
        else None
    )
    stable_server_request_id = sanitize_server_request_id(server_request_id)
    sanitized_metadata = {
        "protocol_version": 1,
        "kind": stable_kind or "operation_error",
        "retryable": effective_retryable,
    }
    if stable_retry_after is not None:
        sanitized_metadata["retry_after_seconds"] = stable_retry_after
    if stable_server_request_id is not None:
        sanitized_metadata["server_request_id"] = stable_server_request_id
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": code,
            "message": safe_message,
            "data": sanitized_metadata,
        },
    }
    return error_type(
        safe_message,
        http_body=payload,
        http_status=http_status,
        json_body=payload,
        code=code,
        status_code=http_status,
        kind=stable_kind,
        retryable=effective_retryable,
        retry_after_seconds=stable_retry_after,
        request_id=request_id,
        server_request_id=stable_server_request_id,
    )
