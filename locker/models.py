"""Stable public DTOs introduced by Locker SDK protocol v1."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Tuple

from locker.ls_resources.environment import Environment
from locker.ls_resources.secret import Secret


@dataclass(frozen=True)
class SecretPage:
    """One immutable page returned by ``secret.list_page``."""

    object: Literal["secret_page"]
    items: Tuple[Secret, ...]
    next_cursor: Optional[str]


@dataclass(frozen=True)
class EnvironmentPage:
    """One immutable page returned by ``environment.list_page``."""

    object: Literal["environment_page"]
    items: Tuple[Environment, ...]
    next_cursor: Optional[str]


__all__ = ["EnvironmentPage", "SecretPage"]
