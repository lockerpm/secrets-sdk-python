from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import io
import json
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

pytest.importorskip("tomllib", reason="release verifier runs on Python 3.11+")

PUBLIC_KEY = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode()
VERSION_FILE = b"__version__: str\n__version__ = version = '2.0.0'\n"
CORE_METADATA = (
    b"Metadata-Version: 2.4\n"
    b"Name: lockersm\n"
    b"Version: 2.0.0\n"
    b"License-Expression: Apache-2.0\n"
    b"Requires-Python: >=3.10\n"
    b"Requires-Dist: cryptography>=44.0.0\n"
    b"Requires-Dist: requests<3,>=2.32.0\n\n"
)


def load_verifier() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_release.py"
    spec = importlib.util.spec_from_file_location("locker_release_verifier", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load release verifier")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VERIFIER = load_verifier()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )


def write_pyproject(root: Path, license_name: str = "Apache-2.0") -> None:
    (root / "pyproject.toml").write_text(
        (
            '[build-system]\nrequires = ["setuptools>=77", "setuptools-scm>=9,<10", "wheel"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            'name = "lockersm"\n'
            'dynamic = ["version"]\n'
            'requires-python = ">=3.10"\n'
            f'license = "{license_name}"\n\n'
            'dependencies = ["cryptography>=44.0.0", "requests>=2.32.0,<3"]\n\n'
            "[tool.setuptools_scm]\n"
            'fallback_version = "2.0.0"\n'
            'version_file = "locker/_version.py"\n'
            'version_scheme = "no-guess-dev"\n'
            'local_scheme = "no-local-version"\n'
            'tag_regex = "^v(?P<version>(0|[1-9][0-9]*)\\\\.'
            '(0|[1-9][0-9]*)\\\\.(0|[1-9][0-9]*))$"\n'
        ),
        encoding="utf-8",
    )


def release_fixture(root: Path) -> tuple[bytes, bytes, bytes]:
    about = {
        "author": "CyStack",
        "copyright": "Copyright CyStack",
        "license": "Apache-2.0",
        "version": "2.0.0",
    }
    trust = {
        "base_url": "https://files.locker.io/cli/releases/",
        "check_interval_seconds": 21_600,
        "key_id": "locker-cli-release-v1",
        "public_key": PUBLIC_KEY,
        "schema_version": 2,
    }
    write_json(root / "locker" / "__about__.json", about)
    write_json(root / "locker" / "locker-cli-release.json", trust)
    write_pyproject(root)
    (root / "LICENSE").write_text(
        "Apache License\nVersion 2.0\n\nFixture terms.\n",
        encoding="utf-8",
    )
    (root / "MANIFEST.in").write_text("include LICENSE\n", encoding="utf-8")
    (root / ".gitattributes").write_text(
        ".git_archival.txt export-subst\n",
        encoding="utf-8",
    )
    (root / ".git_archival.txt").write_text(
        "node: $Format:%H$\n"
        "node-date: $Format:%cI$\n"
        "describe-name: "
        "$Format:%(describe:tags=true,match=v[0-9]*.[0-9]*.[0-9]*)$\n",
        encoding="utf-8",
    )
    return (
        (root / "locker" / "__about__.json").read_bytes(),
        (root / "locker" / "locker-cli-release.json").read_bytes(),
        (root / "LICENSE").read_bytes(),
    )


def test_release_verifier_accepts_matching_independent_trust_root(tmp_path):
    release_fixture(tmp_path)

    VERIFIER.verify_release(tmp_path, "v2.0.0", PUBLIC_KEY)


def test_release_verifier_accepts_later_patch_in_configured_release_line(tmp_path):
    release_fixture(tmp_path)

    VERIFIER.verify_release(tmp_path, "v2.0.9", PUBLIC_KEY)


def test_release_verifier_accepts_substituted_tag_archive_metadata(tmp_path):
    release_fixture(tmp_path)
    (tmp_path / ".git_archival.txt").write_text(
        f"node: {'a' * 40}\nnode-date: 2026-07-29T01:02:03+00:00\ndescribe-name: v2.0.9\n",
        encoding="utf-8",
    )

    VERIFIER.verify_release(tmp_path, "v2.0.9", PUBLIC_KEY)


@pytest.mark.parametrize(
    "tag",
    [
        "2.0.0",
        "v2.0.0-rc.1",
        "v2.0.0rc1",
    ],
)
def test_release_verifier_rejects_noncanonical_release_tags(tmp_path, tag):
    release_fixture(tmp_path)

    with pytest.raises(VERIFIER.VerificationError, match="canonical"):
        VERIFIER.verify_release(tmp_path, tag, PUBLIC_KEY)


def test_release_verifier_validates_exact_package_artifacts(tmp_path):
    about, trust, license_bytes = release_fixture(tmp_path)
    artifacts = tmp_path / "release-dist"
    artifacts.mkdir()

    record_name = "lockersm-2.0.0.dist-info/RECORD"
    wheel_members = {
        "locker/__about__.json": about,
        "locker/locker-cli-release.json": trust,
        "locker/_version.py": VERSION_FILE,
        "lockersm-2.0.0.dist-info/METADATA": CORE_METADATA,
        "lockersm-2.0.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        "lockersm-2.0.0.dist-info/licenses/LICENSE": license_bytes,
    }
    record_buffer = io.StringIO(newline="")
    writer = csv.writer(record_buffer, lineterminator="\n")
    for name, content in sorted(wheel_members.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
        writer.writerow((name, f"sha256={digest.decode('ascii')}", len(content)))
    writer.writerow((record_name, "", ""))
    wheel_members[record_name] = record_buffer.getvalue().encode()

    with zipfile.ZipFile(
        artifacts / "lockersm-2.0.0-py3-none-any.whl",
        "w",
    ) as wheel:
        for name, content in wheel_members.items():
            wheel.writestr(name, content)

    with tarfile.open(artifacts / "lockersm-2.0.0.tar.gz", "w:gz") as sdist:
        for name, content in (
            ("lockersm-2.0.0/locker/__about__.json", about),
            ("lockersm-2.0.0/locker/locker-cli-release.json", trust),
            ("lockersm-2.0.0/locker/_version.py", VERSION_FILE),
            ("lockersm-2.0.0/PKG-INFO", CORE_METADATA),
            ("lockersm-2.0.0/LICENSE", license_bytes),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            sdist.addfile(member, io.BytesIO(content))

    VERIFIER.verify_release(
        tmp_path,
        "v2.0.0",
        PUBLIC_KEY,
        artifacts,
    )

    wheel_path = artifacts / "lockersm-2.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path) as wheel:
        corrupted_members = {
            member.filename: wheel.read(member)
            for member in wheel.infolist()
            if not member.is_dir()
        }
    corrupted_members[record_name] = b""
    with zipfile.ZipFile(wheel_path, "w") as wheel:
        for name, content in corrupted_members.items():
            wheel.writestr(name, content)

    with pytest.raises(VERIFIER.VerificationError, match="RECORD"):
        VERIFIER.verify_release(
            tmp_path,
            "v2.0.0",
            PUBLIC_KEY,
            artifacts,
        )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("tag", "release line"),
        ("key", "does not match"),
        ("blank_key", "nonempty"),
        ("license", "must not be empty"),
        ("license_id", "must be Apache-2.0"),
        ("tag_regex", "setuptools-scm"),
        ("attributes", "export-substitute"),
        ("archive", "partially substituted"),
    ],
)
def test_release_verifier_fails_closed(
    tmp_path,
    mutation,
    expected,
):
    release_fixture(tmp_path)
    tag = "v2.0.0"
    independent_key = PUBLIC_KEY
    if mutation == "tag":
        tag = "v2.1.0"
    elif mutation == "key":
        independent_key = base64.urlsafe_b64encode(bytes(reversed(range(32)))).rstrip(b"=").decode()
    elif mutation == "blank_key":
        independent_key = ""
    elif mutation == "license":
        (tmp_path / "LICENSE").write_text(" \n", encoding="utf-8")
    elif mutation == "license_id":
        about = json.loads((tmp_path / "locker" / "__about__.json").read_text(encoding="utf-8"))
        about["license"] = "MIT"
        write_json(tmp_path / "locker" / "__about__.json", about)
        write_pyproject(tmp_path, "MIT")
        (tmp_path / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    elif mutation == "tag_regex":
        pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text(
            pyproject.replace(
                'tag_regex = "^v(?P<version>',
                'tag_regex = "^(?P<version>',
            ),
            encoding="utf-8",
        )
    elif mutation == "attributes":
        (tmp_path / ".gitattributes").write_text(
            ".git_archival.txt text\n",
            encoding="utf-8",
        )
    elif mutation == "archive":
        (tmp_path / ".git_archival.txt").write_text(
            "node: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
            "node-date: $Format:%cI$\n"
            "describe-name: v2.0.0\n",
            encoding="utf-8",
        )

    with pytest.raises(VERIFIER.VerificationError, match=expected):
        VERIFIER.verify_release(tmp_path, tag, independent_key)
