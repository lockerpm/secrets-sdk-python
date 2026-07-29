"""Normalize Python release archives into deterministic, safe byte streams."""

from __future__ import annotations

import argparse
import gzip
import io
import os
import re
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

VERSION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
MAX_ARCHIVE_BYTES = 128 << 20
MAX_MEMBERS = 10_000


class NormalizationError(RuntimeError):
    """A distribution cannot be normalized safely."""


@dataclass(frozen=True)
class Member:
    name: str
    data: bytes
    is_directory: bool


def _safe_name(name: str, *, is_directory: bool) -> str:
    if not name or "\\" in name or "\x00" in name:
        raise NormalizationError("archive contains an invalid member name")
    normalized = name[:-1] if is_directory and name.endswith("/") else name
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != normalized
    ):
        raise NormalizationError(f"archive contains unsafe path {name!r}")
    return f"{normalized}/" if is_directory else normalized


def _read_wheel(path: Path) -> list[Member]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise NormalizationError("wheel must be a bounded regular non-symlink file")
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_MEMBERS:
                raise NormalizationError("wheel contains too many members")
            if sum(entry.file_size for entry in entries) > MAX_ARCHIVE_BYTES:
                raise NormalizationError("expanded wheel exceeds the size limit")
            result: list[Member] = []
            names: set[str] = set()
            for entry in entries:
                is_directory = entry.is_dir()
                name = _safe_name(entry.filename, is_directory=is_directory)
                mode = entry.external_attr >> 16
                if entry.flag_bits & 0x1 or stat.S_ISLNK(mode):
                    raise NormalizationError("wheel contains an encrypted or linked member")
                if name in names:
                    raise NormalizationError("wheel contains duplicate member names")
                names.add(name)
                result.append(
                    Member(
                        name=name,
                        data=b"" if is_directory else archive.read(entry),
                        is_directory=is_directory,
                    )
                )
            return result
    except (OSError, zipfile.BadZipFile, RuntimeError) as error:
        if isinstance(error, NormalizationError):
            raise
        raise NormalizationError(f"cannot read wheel {path.name}") from error


def _read_sdist(path: Path) -> list[Member]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise NormalizationError("sdist must be a bounded regular non-symlink file")
        with tarfile.open(path, mode="r:gz") as archive:
            entries = archive.getmembers()
            if len(entries) > MAX_MEMBERS:
                raise NormalizationError("sdist contains too many members")
            if sum(entry.size for entry in entries) > MAX_ARCHIVE_BYTES:
                raise NormalizationError("expanded sdist exceeds the size limit")
            result: list[Member] = []
            names: set[str] = set()
            for entry in entries:
                if not (entry.isfile() or entry.isdir()):
                    raise NormalizationError("sdist contains a link, device, or special member")
                name = _safe_name(entry.name, is_directory=entry.isdir())
                if name in names:
                    raise NormalizationError("sdist contains duplicate member names")
                names.add(name)
                extracted = archive.extractfile(entry) if entry.isfile() else None
                if entry.isfile() and extracted is None:
                    raise NormalizationError("sdist contains an unreadable file")
                result.append(
                    Member(
                        name=name,
                        data=extracted.read() if extracted is not None else b"",
                        is_directory=entry.isdir(),
                    )
                )
            return result
    except (OSError, tarfile.TarError) as error:
        if isinstance(error, NormalizationError):
            raise
        raise NormalizationError(f"cannot read sdist {path.name}") from error


def _temporary_path(path: Path) -> Path:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    os.close(descriptor)
    return Path(name)


def normalize_wheel(path: Path, epoch: int) -> None:
    members = _read_wheel(path)
    timestamp = tuple(time.gmtime(epoch)[:6])
    if timestamp[0] < 1980 or timestamp[0] > 2107:
        raise NormalizationError("SOURCE_DATE_EPOCH is outside the ZIP timestamp range")
    temporary = _temporary_path(path)
    try:
        with zipfile.ZipFile(
            temporary,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
            strict_timestamps=True,
        ) as archive:
            for member in sorted(members, key=lambda value: value.name):
                info = zipfile.ZipInfo(member.name, date_time=timestamp)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (
                    ((stat.S_IFDIR | 0o755) << 16) | 0x10
                    if member.is_directory
                    else (stat.S_IFREG | 0o644) << 16
                )
                archive.writestr(
                    info, member.data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
                )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def normalize_sdist(path: Path, epoch: int) -> None:
    members = _read_sdist(path)
    temporary = _temporary_path(path)
    try:
        with temporary.open("wb") as raw:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw,
                compresslevel=9,
                mtime=epoch,
            ) as compressed:
                with tarfile.open(
                    fileobj=compressed,
                    mode="w",
                    format=tarfile.USTAR_FORMAT,
                ) as archive:
                    for member in sorted(members, key=lambda value: value.name):
                        info = tarfile.TarInfo(
                            member.name[:-1] if member.is_directory else member.name
                        )
                        info.type = tarfile.DIRTYPE if member.is_directory else tarfile.REGTYPE
                        info.mode = 0o755 if member.is_directory else 0o644
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        info.mtime = epoch
                        info.size = 0 if member.is_directory else len(member.data)
                        archive.addfile(
                            info,
                            None if member.is_directory else io.BytesIO(member.data),
                        )
        os.replace(temporary, path)
    except (OSError, tarfile.TarError, ValueError) as error:
        raise NormalizationError(f"cannot normalize sdist {path.name}") from error
    finally:
        temporary.unlink(missing_ok=True)


def normalize_distributions(directory: Path, version: str, epoch: int) -> None:
    if VERSION_PATTERN.fullmatch(version) is None:
        raise NormalizationError("release version must be canonical MAJOR.MINOR.PATCH")
    if epoch < 1:
        raise NormalizationError("SOURCE_DATE_EPOCH must be positive")
    expected = {
        f"lockersm-{version}-py3-none-any.whl",
        f"lockersm-{version}.tar.gz",
    }
    try:
        entries = list(directory.iterdir())
    except OSError as error:
        raise NormalizationError("release artifact directory is unavailable") from error
    if {entry.name for entry in entries} != expected:
        raise NormalizationError("release artifact filenames are not canonical")
    wheel = directory / f"lockersm-{version}-py3-none-any.whl"
    sdist = directory / f"lockersm-{version}.tar.gz"
    normalize_wheel(wheel, epoch)
    normalize_sdist(sdist, epoch)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--source-date-epoch", required=True, type=int)
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    try:
        normalize_distributions(
            arguments.artifact_dir,
            arguments.version,
            arguments.source_date_epoch,
        )
    except NormalizationError as error:
        print(f"distribution normalization error: {error}", file=sys.stderr)
        return 1
    print(f"normalized lockersm {arguments.version} release artifacts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
