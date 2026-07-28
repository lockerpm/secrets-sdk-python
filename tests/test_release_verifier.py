from __future__ import annotations

import base64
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
    (root / "pyproject.toml").write_text(
        '[project]\nname = "lockersm"\ndynamic = ["version"]\nlicense = "Apache-2.0"\n',
        encoding="utf-8",
    )
    (root / "LICENSE").write_text(
        "Apache License\nVersion 2.0\n\nFixture terms.\n",
        encoding="utf-8",
    )
    (root / "MANIFEST.in").write_text("include LICENSE\n", encoding="utf-8")
    return (
        (root / "locker" / "__about__.json").read_bytes(),
        (root / "locker" / "locker-cli-release.json").read_bytes(),
        (root / "LICENSE").read_bytes(),
    )


def test_release_verifier_accepts_matching_independent_trust_root(tmp_path):
    release_fixture(tmp_path)

    VERIFIER.verify_release(tmp_path, "2.0.0", PUBLIC_KEY)


def test_release_verifier_validates_exact_package_artifacts(tmp_path):
    about, trust, license_bytes = release_fixture(tmp_path)
    artifacts = tmp_path / "release-dist"
    artifacts.mkdir()

    with zipfile.ZipFile(
        artifacts / "lockersm-2.0.0-py3-none-any.whl",
        "w",
    ) as wheel:
        wheel.writestr("locker/__about__.json", about)
        wheel.writestr("locker/locker-cli-release.json", trust)
        wheel.writestr(
            "lockersm-2.0.0.dist-info/licenses/LICENSE",
            license_bytes,
        )

    with tarfile.open(artifacts / "lockersm-2.0.0.tar.gz", "w:gz") as sdist:
        for name, content in (
            ("lockersm-2.0.0/locker/__about__.json", about),
            ("lockersm-2.0.0/locker/locker-cli-release.json", trust),
            ("lockersm-2.0.0/LICENSE", license_bytes),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            sdist.addfile(member, io.BytesIO(content))

    VERIFIER.verify_release(
        tmp_path,
        "2.0.0",
        PUBLIC_KEY,
        artifacts,
    )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("tag", "exactly equal"),
        ("key", "does not match"),
        ("blank_key", "nonempty"),
        ("license", "must not be empty"),
        ("license_id", "must be Apache-2.0"),
    ],
)
def test_release_verifier_fails_closed(
    tmp_path,
    mutation,
    expected,
):
    release_fixture(tmp_path)
    tag = "2.0.0"
    independent_key = PUBLIC_KEY
    if mutation == "tag":
        tag = "2.0.1"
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
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "lockersm"\ndynamic = ["version"]\nlicense = "MIT"\n',
            encoding="utf-8",
        )
        (tmp_path / "LICENSE").write_text("MIT License\n", encoding="utf-8")

    with pytest.raises(VERIFIER.VerificationError, match=expected):
        VERIFIER.verify_release(tmp_path, tag, independent_key)
