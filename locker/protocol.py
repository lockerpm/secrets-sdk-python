"""Locker SDK JSON-RPC 2.0 protocol v1 primitives."""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from locker.error import (
    InvalidRequestError,
    ProtocolError,
    from_rpc_error,
    sanitize_server_request_id,
)

JSONRPC_VERSION = "2.0"
PROTOCOL_NAME = "locker.sdk"
PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 20 << 20
MAX_RESPONSE_BYTES = 20 << 20
MAX_JSON_DEPTH = 256
MAX_LIST_PAGE_SIZE = 1000
MAX_LIST_CURSOR_BYTES = 4096
CLIENT_NAME = "locker-python"
TYPED_ERROR_CONTRACT = "typed-v1"

_ERROR_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ERROR_CONTRACT_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

_SECRET_METHODS = {
    "secret.get",
    "secret.create",
    "secret.update",
}
_ENVIRONMENT_METHODS = {
    "environment.get",
    "environment.create",
    "environment.update",
}
_REQUIRED_METHODS = (
    _SECRET_METHODS
    | _ENVIRONMENT_METHODS
    | {
        "secret.list",
        "environment.list",
        "system.capabilities",
    }
)
_SECRET_FIELDS = {
    "object",
    "id",
    "creation_date",
    "revision_date",
    "updated_date",
    "deleted_date",
    "last_use_date",
    "project_id",
    "environment_id",
    "environment_name",
    "key",
    "value",
    "description",
}
_ENVIRONMENT_FIELDS = {
    "object",
    "id",
    "name",
    "external_url",
    "description",
    "creation_date",
    "revision_date",
    "updated_date",
    "project_id",
}


@dataclass(frozen=True)
class ParsedResult:
    data: Any
    cli_version: str
    request_id: str


def new_request_id() -> str:
    return uuid.uuid4().hex


def encode_request(
    method: str,
    params: Mapping[str, Any],
    request_id: Optional[str] = None,
    max_bytes: int = MAX_REQUEST_BYTES,
    max_depth: int = MAX_JSON_DEPTH,
) -> Tuple[str, bytes]:
    if not isinstance(method, str) or not method:
        raise InvalidRequestError("method is required", "method")
    if not isinstance(params, Mapping):
        raise InvalidRequestError("params must be an object", "params")
    identifier = request_id or new_request_id()
    envelope = {
        "jsonrpc": JSONRPC_VERSION,
        "id": identifier,
        "method": method,
        "params": dict(params),
    }
    try:
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or max_depth < 1:
            raise ValueError("request depth limit is invalid")
        _validate_json_value(envelope, max_depth=max_depth)
        encoded = json.dumps(
            envelope,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as encode_error:
        raise InvalidRequestError(
            "request contains a value that cannot be encoded",
            "params",
        ) from encode_error
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
        raise InvalidRequestError("request limit is invalid", "params")
    if len(encoded) > min(max_bytes, MAX_REQUEST_BYTES):
        raise InvalidRequestError(
            "request exceeds the 20 MiB protocol limit",
            "params",
        )
    return identifier, encoded


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    value: Dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate object field")
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value!r}")


def _validate_json_value(
    value: Any,
    *,
    max_depth: int,
    depth: int = 0,
    ancestors: Optional[Set[int]] = None,
) -> None:
    if depth > max_depth:
        raise ValueError(f"JSON nesting exceeds {max_depth} levels")
    if isinstance(value, str):
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise ValueError("JSON contains an unpaired Unicode surrogate")
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON contains a non-finite number")
        return

    active = set() if ancestors is None else ancestors
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise ValueError("JSON contains a reference cycle")
        active.add(identity)
        try:
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError("JSON object keys must be strings")
                _validate_json_value(
                    key,
                    max_depth=max_depth,
                    depth=depth + 1,
                    ancestors=active,
                )
                _validate_json_value(
                    item,
                    max_depth=max_depth,
                    depth=depth + 1,
                    ancestors=active,
                )
        finally:
            active.remove(identity)
        return
    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in active:
            raise ValueError("JSON contains a reference cycle")
        active.add(identity)
        try:
            for item in value:
                _validate_json_value(
                    item,
                    max_depth=max_depth,
                    depth=depth + 1,
                    ancestors=active,
                )
        finally:
            active.remove(identity)
        return
    raise TypeError(f"{type(value).__name__} is not a JSON value")


def decode_response(raw: bytes, expected_id: str) -> ParsedResult:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as decode_error:
        raise ProtocolError("Locker CLI returned non-UTF-8 protocol output") from decode_error
    try:
        response = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        _validate_json_value(response, max_depth=MAX_JSON_DEPTH)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError) as json_error:
        raise ProtocolError("Locker CLI returned invalid JSON") from json_error
    if not isinstance(response, Mapping):
        raise ProtocolError("Locker CLI response must be an object")
    if response.get("jsonrpc") != JSONRPC_VERSION:
        raise ProtocolError("Locker CLI returned an unsupported JSON-RPC version")
    if response.get("id") != expected_id:
        raise ProtocolError("Locker CLI response request ID does not match")

    has_result = "result" in response
    has_error = "error" in response
    if has_result == has_error:
        raise ProtocolError("Locker CLI response must contain exactly one result or error")
    if has_error:
        error_value = _validate_error(response["error"])
        raise from_rpc_error(error_value, expected_id)

    result = response["result"]
    if not isinstance(result, Mapping):
        raise ProtocolError("Locker CLI result must be an object")
    version = result.get("protocol_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise ProtocolError("Locker CLI result has an unsupported protocol version")
    if "data" not in result:
        raise ProtocolError("Locker CLI result is missing data")
    metadata = result.get("meta")
    if not isinstance(metadata, Mapping):
        raise ProtocolError("Locker CLI result is missing metadata")
    cli_version = metadata.get("cli_version")
    if not isinstance(cli_version, str) or not cli_version:
        raise ProtocolError("Locker CLI result has an invalid CLI version")
    return ParsedResult(
        data=result["data"],
        cli_version=cli_version,
        request_id=expected_id,
    )


def _validate_error(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProtocolError("Locker CLI error must be an object")
    code = value.get("code")
    message = value.get("message")
    metadata = value.get("data")
    if not isinstance(code, int) or isinstance(code, bool):
        raise ProtocolError("Locker CLI error has an invalid numeric code")
    if (
        not isinstance(message, str)
        or not 1 <= len(message) <= 512
        or any(ord(character) <= 0x1F or 0x7F <= ord(character) <= 0x9F for character in message)
    ):
        raise ProtocolError("Locker CLI error has an invalid message")
    if not isinstance(metadata, Mapping):
        raise ProtocolError("Locker CLI error is missing metadata")
    version = metadata.get("protocol_version")
    kind = metadata.get("kind")
    retryable = metadata.get("retryable")
    retry_after_seconds = metadata.get("retry_after_seconds")
    server_request_id = metadata.get("server_request_id")
    if not isinstance(version, int) or isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise ProtocolError("Locker CLI error has an unsupported protocol version")
    if not isinstance(kind, str) or _ERROR_KIND_PATTERN.fullmatch(kind) is None:
        raise ProtocolError("Locker CLI error has an invalid kind")
    if not isinstance(retryable, bool):
        raise ProtocolError("Locker CLI error has an invalid retryable flag")
    if "retry_after_seconds" in metadata and (
        not isinstance(retry_after_seconds, int)
        or isinstance(retry_after_seconds, bool)
        or not 0 <= retry_after_seconds <= 86400
    ):
        raise ProtocolError("Locker CLI error has an invalid retry-after delay")
    if "server_request_id" in metadata and sanitize_server_request_id(server_request_id) is None:
        raise ProtocolError("Locker CLI error has an invalid server request ID")
    return value


def validate_capabilities(data: Any, method: Optional[str] = None) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ProtocolError("Locker CLI capabilities must be an object")
    protocol = data.get("protocol")
    cli = data.get("cli")
    methods = data.get("methods")
    limits = data.get("limits")
    if (
        not isinstance(protocol, Mapping)
        or not isinstance(cli, Mapping)
        or not isinstance(limits, Mapping)
        or not isinstance(methods, list)
    ):
        raise ProtocolError("Locker CLI capabilities are incomplete")
    min_version = protocol.get("min_version")
    max_version = protocol.get("max_version")
    if (
        protocol.get("name") != PROTOCOL_NAME
        or protocol.get("transport") != "json-rpc-2.0-stdio"
        or not isinstance(min_version, int)
        or isinstance(min_version, bool)
        or not isinstance(max_version, int)
        or isinstance(max_version, bool)
        or min_version < 1
        or max_version < 1
        or min_version > max_version
        or not (min_version <= PROTOCOL_VERSION <= max_version)
    ):
        raise ProtocolError("Locker CLI does not support SDK protocol v1")
    if not isinstance(cli.get("version"), str) or not cli.get("version"):
        raise ProtocolError("Locker CLI capabilities have an invalid version")
    if any(not isinstance(item, str) or not item for item in methods):
        raise ProtocolError("Locker CLI capabilities have an invalid method list")
    if len(set(methods)) != len(methods):
        raise ProtocolError("Locker CLI capabilities contain duplicate methods")
    if not _REQUIRED_METHODS.issubset(methods):
        raise ProtocolError("Locker CLI capabilities are missing required methods")
    maximum = limits.get("max_request_bytes")
    maximum_response = limits.get("max_response_bytes")
    maximum_depth = limits.get("max_json_depth")
    error_contracts = data.get("error_contracts", [])
    if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
        raise ProtocolError("Locker CLI request-size capability is incompatible")
    if (
        not isinstance(maximum_response, int)
        or isinstance(maximum_response, bool)
        or maximum_response < 1
    ):
        raise ProtocolError("Locker CLI response-size capability is incompatible")
    if maximum_depth is not None and (
        not isinstance(maximum_depth, int) or isinstance(maximum_depth, bool) or maximum_depth < 1
    ):
        raise ProtocolError("Locker CLI JSON-depth capability is incompatible")
    if (
        not isinstance(error_contracts, list)
        or len(error_contracts) > 8
        or any(
            not isinstance(item, str) or _ERROR_CONTRACT_PATTERN.fullmatch(item) is None
            for item in error_contracts
        )
        or len(set(error_contracts)) != len(error_contracts)
    ):
        raise ProtocolError("Locker CLI error-contract capability is incompatible")
    if method is not None and method not in methods:
        raise ProtocolError(f"Locker CLI does not support method {method!r}")
    return data


def validate_method_result(method: str, data: Any) -> Any:
    """Validate required protocol DTO fields while allowing additive fields."""

    if method in _SECRET_METHODS:
        _validate_secret(data)
    elif method == "secret.list":
        _validate_list(data, _validate_secret, "secret")
    elif method == "secret.list_page":
        _validate_page(data, _validate_secret, "secret_page")
    elif method in _ENVIRONMENT_METHODS:
        _validate_environment(data)
    elif method == "environment.list":
        _validate_list(data, _validate_environment, "environment")
    elif method == "environment.list_page":
        _validate_page(
            data,
            _validate_environment,
            "environment_page",
        )
    else:
        raise ProtocolError(f"Locker CLI returned data for unsupported method {method!r}")
    return data


def _validate_list(data: Any, validator: Any, subject: str) -> None:
    if not isinstance(data, list):
        raise ProtocolError(f"Locker CLI returned an invalid {subject} list")
    for value in data:
        validator(value)


def _validate_page(
    data: Any,
    validator: Any,
    discriminator: str,
) -> None:
    if not isinstance(data, Mapping):
        raise ProtocolError("Locker CLI returned an invalid list page")
    if data.get("object") != discriminator:
        raise ProtocolError("Locker CLI returned an invalid page object")
    if "items" not in data or "next_cursor" not in data:
        raise ProtocolError("Locker CLI returned an incomplete list page")
    items = data["items"]
    if not isinstance(items, list) or len(items) > MAX_LIST_PAGE_SIZE:
        raise ProtocolError("Locker CLI returned invalid page items")
    for item in items:
        validator(item)
    cursor = data["next_cursor"]
    if cursor is not None and (
        not isinstance(cursor, str)
        or not cursor
        or len(cursor.encode("utf-8")) > MAX_LIST_CURSOR_BYTES
    ):
        raise ProtocolError("Locker CLI returned an invalid page cursor")


def _validate_secret(value: Any) -> None:
    if not isinstance(value, Mapping) or not _SECRET_FIELDS.issubset(value):
        raise ProtocolError("Locker CLI returned an incomplete secret")
    if "secret_hash" in value or "environment_hash" in value:
        raise ProtocolError("Locker CLI exposed internal secret metadata")
    _require_string(value, "object", expected="secret")
    for field in ("id", "key", "value", "description"):
        _require_string(value, field)
    _require_number(value, "creation_date")
    _require_number(value, "revision_date")
    for field in ("updated_date", "deleted_date", "last_use_date"):
        _require_nullable_number(value, field)
    _require_integer(value, "project_id")
    for field in ("environment_id", "environment_name"):
        _require_nullable_string(value, field)


def _validate_environment(value: Any) -> None:
    if not isinstance(value, Mapping) or not _ENVIRONMENT_FIELDS.issubset(value):
        raise ProtocolError("Locker CLI returned an incomplete environment")
    if "environment_hash" in value:
        raise ProtocolError("Locker CLI exposed internal environment metadata")
    _require_string(value, "object", expected="environment")
    for field in ("id", "name", "external_url", "description"):
        _require_string(value, field)
    _require_number(value, "creation_date")
    _require_number(value, "revision_date")
    _require_nullable_number(value, "updated_date")
    _require_integer(value, "project_id")


def _require_string(
    value: Mapping[str, Any],
    field: str,
    *,
    expected: Optional[str] = None,
) -> None:
    item = value[field]
    if not isinstance(item, str) or (expected is not None and item != expected):
        raise ProtocolError(f"Locker CLI returned an invalid {field!r} field")


def _require_nullable_string(value: Mapping[str, Any], field: str) -> None:
    item = value[field]
    if item is not None and not isinstance(item, str):
        raise ProtocolError(f"Locker CLI returned an invalid {field!r} field")


def _require_number(value: Mapping[str, Any], field: str) -> None:
    item = value[field]
    if not isinstance(item, (int, float)) or isinstance(item, bool) or not math.isfinite(item):
        raise ProtocolError(f"Locker CLI returned an invalid {field!r} field")


def _require_nullable_number(value: Mapping[str, Any], field: str) -> None:
    if value[field] is not None:
        _require_number(value, field)


def _require_integer(value: Mapping[str, Any], field: str) -> None:
    item = value[field]
    if not isinstance(item, int) or isinstance(item, bool):
        raise ProtocolError(f"Locker CLI returned an invalid {field!r} field")
