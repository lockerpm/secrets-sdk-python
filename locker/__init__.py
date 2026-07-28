"""Locker Secrets Python SDK.

Importing :mod:`locker` is intentionally side-effect free.  In particular it
never creates directories, performs network I/O, or starts the Locker CLI.
The CLI is resolved lazily when the first SDK operation is made.
"""

from __future__ import annotations

import os
from pathlib import Path

from locker.__about__ import __version__

ROOT_PATH = os.path.dirname(os.path.realpath(__file__))
DEFAULT_TIMEOUT = 180
DEV_MODE = False


def _default_binary_path() -> str:
    filename = "locker"
    if os.name == "nt":
        filename += ".exe"
    return str(Path.home() / ".locker" / "sdk-cli" / "python" / "bin" / filename)


# Kept as a compatibility attribute for applications that inspected the old
# module-level path.  No file is created until an operation is executed.
binary_file_path = _default_binary_path()


from locker.client import Locker  # noqa: E402  (depends on constants above)
from locker.models import EnvironmentPage, SecretPage  # noqa: E402

__all__ = [
    "DEFAULT_TIMEOUT",
    "DEV_MODE",
    "Locker",
    "EnvironmentPage",
    "ROOT_PATH",
    "SecretPage",
    "__version__",
    "binary_file_path",
]
