"""Public exception hierarchy for the Locker Secrets SDK."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Type

CODE_AUTHENTICATION = -32001
CODE_PERMISSION = -32003
CODE_NOT_FOUND = -32004
CODE_RATE_LIMITED = -32029
CODE_NETWORK = -32050
CODE_SERVER = -32051
CODE_STORAGE = -32060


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
        request_id: Any = None,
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
        self.request_id = request_id if request_id is not None else self.headers.get("request-id")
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
            f"request_id={self.request_id!r})"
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
    pass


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


class APIConnectionError(LockerError):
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


class APIServerError(LockerError):
    pass


class LocalStorageError(CliRunError):
    pass


class LockerErrorWithParamCode(LockerError):
    def __init__(self, message: str, param: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(message, *args, **kwargs)
        self.param = param

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(message={self._message!r}, "
            f"param={self.param!r}, code={self.code!r}, "
            f"request_id={self.request_id!r})"
        )


class IdempotencyError(LockerError):
    pass


class InvalidRequestError(LockerErrorWithParamCode):
    pass


class AuthenticationError(LockerError):
    pass


class PermissionDeniedError(LockerError):
    pass


class ResourceNotFoundError(LockerError):
    pass


class RateLimitError(LockerError):
    pass


_RPC_ERROR_TYPES: Mapping[int, Type[LockerError]] = {
    CODE_AUTHENTICATION: AuthenticationError,
    CODE_PERMISSION: PermissionDeniedError,
    CODE_NOT_FOUND: ResourceNotFoundError,
    CODE_RATE_LIMITED: RateLimitError,
    CODE_NETWORK: APIConnectionError,
    CODE_SERVER: APIServerError,
    CODE_STORAGE: LocalStorageError,
}

_HTTP_STATUS_BY_CODE = {
    CODE_AUTHENTICATION: 401,
    CODE_PERMISSION: 403,
    CODE_NOT_FOUND: 404,
    CODE_RATE_LIMITED: 429,
    CODE_NETWORK: 503,
    CODE_SERVER: 500,
}


def from_rpc_error(error_data: Mapping[str, Any], request_id: Any) -> LockerError:
    """Map one validated JSON-RPC error object to a public SDK exception."""

    code = error_data["code"]
    message = error_data["message"]
    metadata = error_data.get("data")
    if not isinstance(metadata, Mapping):
        metadata = {}
    kind = metadata.get("kind")
    retryable = metadata.get("retryable", False)
    error_type = _RPC_ERROR_TYPES.get(code)
    if error_type is None:
        error_type = ProtocolError if -32700 <= code <= -32600 else CliRunError
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": dict(error_data),
    }
    return error_type(
        message,
        http_body=payload,
        http_status=_HTTP_STATUS_BY_CODE.get(code),
        json_body=payload,
        code=code,
        status_code=_HTTP_STATUS_BY_CODE.get(code),
        kind=kind if isinstance(kind, str) else None,
        retryable=bool(retryable),
        request_id=request_id,
    )
