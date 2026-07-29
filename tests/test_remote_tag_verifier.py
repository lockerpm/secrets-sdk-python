from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


def load_verifier() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_remote_tag.py"
    spec = importlib.util.spec_from_file_location("locker_verify_remote_tag", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load remote tag verifier")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


VERIFIER = load_verifier()
TAG = "v2.0.0"
COMMIT = "a" * 40


def test_missing_remote_tag_is_safe():
    assert VERIFIER.parse_remote_tag("", TAG) is None


def test_lightweight_remote_tag_resolves_to_commit():
    output = f"{COMMIT}\trefs/tags/{TAG}\n"

    assert VERIFIER.parse_remote_tag(output, TAG) == COMMIT


def test_annotated_remote_tag_resolves_to_peeled_commit():
    output = f"{'b' * 40}\trefs/tags/{TAG}\n{COMMIT}\trefs/tags/{TAG}^{{}}\n"

    assert VERIFIER.parse_remote_tag(output, TAG) == COMMIT


def test_unexpected_remote_tag_data_fails_closed():
    with pytest.raises(VERIFIER.RemoteTagError, match="invalid"):
        VERIFIER.parse_remote_tag(f"{COMMIT}\trefs/heads/main\n", TAG)
