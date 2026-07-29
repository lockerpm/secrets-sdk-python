"""Package metadata with a VCS-derived installed distribution version."""

from __future__ import annotations

import json
from pathlib import Path

_METADATA_PATH = Path(__file__).with_name("__about__.json")
with _METADATA_PATH.open("r", encoding="utf-8") as metadata_file:
    _metadata = json.load(metadata_file)

try:
    from locker._version import __version__
except ImportError:
    # A raw development checkout has no generated version file. Release builds
    # generate it from the exact vMAJOR.MINOR.PATCH tag (or the protected CI
    # pretend-version override) through setuptools-scm.
    __version__ = str(_metadata["version"])
__author__ = str(_metadata["author"])
__copyright__ = str(_metadata["copyright"])

__all__ = ("__version__",)
