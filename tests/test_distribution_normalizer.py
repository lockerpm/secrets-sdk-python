from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest


def load_normalizer() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "normalize_distributions.py"
    spec = importlib.util.spec_from_file_location("locker_normalize_distributions", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load distribution normalizer")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


NORMALIZER = load_normalizer()
VERSION = "2.0.0"
EPOCH = 1_750_000_000


def write_artifacts(directory: Path, timestamp: int, reverse: bool) -> None:
    directory.mkdir()
    wheel = directory / f"lockersm-{VERSION}-py3-none-any.whl"
    names = ["locker/value.py", "lockersm-2.0.0.dist-info/METADATA"]
    if reverse:
        names.reverse()
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in names:
            info = zipfile.ZipInfo(name, date_time=(2025, 1, 1, 0, 0, timestamp % 60))
            archive.writestr(info, name.encode())

    sdist = directory / f"lockersm-{VERSION}.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for name in names:
            content = name.encode()
            info = tarfile.TarInfo(f"lockersm-{VERSION}/{name}")
            info.size = len(content)
            info.mtime = timestamp
            info.uid = timestamp
            archive.addfile(info, io.BytesIO(content))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_normalization_is_byte_identical_across_build_metadata(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_artifacts(first, 1_700_000_001, reverse=False)
    write_artifacts(second, 1_700_000_099, reverse=True)

    NORMALIZER.normalize_distributions(first, VERSION, EPOCH)
    NORMALIZER.normalize_distributions(second, VERSION, EPOCH)

    for filename in (
        f"lockersm-{VERSION}-py3-none-any.whl",
        f"lockersm-{VERSION}.tar.gz",
    ):
        assert digest(first / filename) == digest(second / filename)


def test_normalization_is_idempotent(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_artifacts(artifacts, 1_700_000_001, reverse=False)

    NORMALIZER.normalize_distributions(artifacts, VERSION, EPOCH)
    first_hashes = {path.name: digest(path) for path in artifacts.iterdir()}
    NORMALIZER.normalize_distributions(artifacts, VERSION, EPOCH)

    assert {path.name: digest(path) for path in artifacts.iterdir()} == first_hashes


def test_normalizer_rejects_backslash_traversal(tmp_path):
    wheel = tmp_path / f"lockersm-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(r"..\outside", b"unsafe")

    with pytest.raises(NORMALIZER.NormalizationError, match="invalid member name|unsafe path"):
        NORMALIZER.normalize_wheel(wheel, EPOCH)


def test_normalizer_rejects_sdist_links(tmp_path):
    sdist = tmp_path / f"lockersm-{VERSION}.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        link = tarfile.TarInfo(f"lockersm-{VERSION}/linked")
        link.type = tarfile.SYMTYPE
        link.linkname = "outside"
        archive.addfile(link)

    with pytest.raises(NORMALIZER.NormalizationError, match="link, device, or special"):
        NORMALIZER.normalize_sdist(sdist, EPOCH)
