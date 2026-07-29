from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


def load_script(name: str) -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"locker_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


RELEASE = load_script("prepare_release")
REQUIRES_GIT = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="Git-backed release checks run in the dedicated release_policy CI job",
)


def test_release_versions_are_stable_and_follow_first_parent_order():
    policy = RELEASE.ReleasePolicy(
        baseline_commit="0" * 40,
        first_release_distance=1,
        mainline_mode="merge_commit",
    )

    first = RELEASE.derive_version(policy, 1, "2.0.0")
    second = RELEASE.derive_version(policy, 2, "2.0.0")

    assert (first.package_version, first.tag) == ("2.0.0", "v2.0.0")
    assert (second.package_version, second.tag) == ("2.0.1", "v2.0.1")
    assert RELEASE.derive_version(policy, 2, "2.0.0") == second


def test_release_policy_rejects_a_commit_before_the_release_baseline():
    policy = RELEASE.ReleasePolicy(
        baseline_commit="0" * 40,
        first_release_distance=1,
        mainline_mode="merge_commit",
    )

    with pytest.raises(RELEASE.ReleaseVersionError, match="predates"):
        RELEASE.derive_version(policy, 0, "2.0.0")


def test_release_dotenv_contains_exact_build_version_and_epoch(tmp_path):
    dotenv_path = tmp_path / "release.env"
    release = RELEASE.ReleaseVersion(
        package_version="2.0.7",
        tag="v2.0.7",
        first_parent_distance=8,
    )

    RELEASE.write_dotenv(dotenv_path, release, 1_750_000_000)

    assert dotenv_path.read_text(encoding="utf-8") == (
        "LOCKER_SDK_VERSION=2.0.7\n"
        "LOCKER_RELEASE_TAG=v2.0.7\n"
        "SOURCE_DATE_EPOCH=1750000000\n"
        "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LOCKERSM=2.0.7\n"
    )


@REQUIRES_GIT
def test_first_parent_distance_ignores_side_branch_commits(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return result.stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Locker Test")
    git("config", "user.email", "test@locker.invalid")
    tracked = repository / "tracked.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "--quiet", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")

    main_branch = git("branch", "--show-current")
    git("checkout", "--quiet", "-b", "feature")
    tracked.write_text("first\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "feature one")
    tracked.write_text("second\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "feature two")
    git("checkout", "--quiet", main_branch)
    git("merge", "--quiet", "--no-ff", "feature", "-m", "merge feature")
    commit = git("rev-parse", "HEAD")

    assert RELEASE.first_parent_distance(repository, baseline, commit) == 1


@REQUIRES_GIT
def test_prepare_release_end_to_end_requires_and_versions_one_merge(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return result.stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Locker Test")
    git("config", "user.email", "test@locker.invalid")
    metadata_path = repository / "locker" / "__about__.json"
    metadata_path.parent.mkdir()
    metadata = {
        "version": "2.0.0",
        "author": "CyStack",
        "copyright": "Copyright CyStack",
        "license": "Apache-2.0",
    }
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    git("add", ".")
    git("commit", "--quiet", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    main_branch = git("branch", "--show-current")

    git("checkout", "--quiet", "-b", "feature")
    policy_path = repository / "scripts" / "release_policy.json"
    policy_path.parent.mkdir()
    policy_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "baseline_commit": baseline,
                "first_release_distance": 1,
                "mainline_mode": "merge_commit",
            }
        ),
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "--quiet", "-m", "release automation")
    git("checkout", "--quiet", main_branch)
    git("merge", "--quiet", "--no-ff", "feature", "-m", "merge release automation")
    commit = git("rev-parse", "HEAD")
    dotenv_path = repository / "release.env"

    release = RELEASE.prepare_release(
        repository,
        commit,
        policy_path,
        metadata_path,
        dotenv_path,
    )

    assert release.package_version == "2.0.0"
    assert release.tag == "v2.0.0"
    assert json.loads(metadata_path.read_text(encoding="utf-8")) == metadata
    assert f"SOURCE_DATE_EPOCH={RELEASE.source_date_epoch(repository, commit)}" in (
        dotenv_path.read_text(encoding="utf-8")
    )


@REQUIRES_GIT
def test_prepare_release_rejects_a_direct_main_commit(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return result.stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Locker Test")
    git("config", "user.email", "test@locker.invalid")
    tracked = repository / "tracked.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    git("add", ".")
    git("commit", "--quiet", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    tracked.write_text("direct\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "direct update")
    commit = git("rev-parse", "HEAD")
    policy = RELEASE.ReleasePolicy(
        baseline_commit=baseline,
        first_release_distance=1,
        mainline_mode="merge_commit",
    )

    with pytest.raises(RELEASE.ReleaseVersionError, match="two-parent merge"):
        RELEASE.validate_mainline_history(repository, policy, commit, 1)


@REQUIRES_GIT
def test_release_line_cannot_skip_its_base_version(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return result.stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Locker Test")
    git("config", "user.email", "test@locker.invalid")
    (repository / "baseline.txt").write_text("baseline\n", encoding="utf-8")
    git("add", ".")
    git("commit", "--quiet", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    main_branch = git("branch", "--show-current")
    release_commits = []
    for number in (1, 2):
        git("checkout", "--quiet", "-b", f"feature-{number}")
        (repository / f"feature-{number}.txt").write_text(
            f"feature {number}\n",
            encoding="utf-8",
        )
        git("add", ".")
        git("commit", "--quiet", "-m", f"feature {number}")
        git("checkout", "--quiet", main_branch)
        git("merge", "--quiet", "--no-ff", f"feature-{number}", "-m", f"merge {number}")
        release_commits.append(git("rev-parse", "HEAD"))

    policy = RELEASE.ReleasePolicy(
        baseline_commit=baseline,
        first_release_distance=1,
        mainline_mode="merge_commit",
    )
    with pytest.raises(RELEASE.ReleaseVersionError, match="base tag v2.0.0 is missing"):
        RELEASE.validate_release_line_base(
            repository,
            policy,
            release_commits[1],
            2,
            "2.0.0",
        )

    git("tag", "v2.0.0", release_commits[0])
    RELEASE.validate_release_line_base(
        repository,
        policy,
        release_commits[1],
        2,
        "2.0.0",
    )


@REQUIRES_GIT
def test_repository_release_policy_baseline_exists():
    root = Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        pytest.skip("release policy ancestry requires a Git checkout")
    policy = RELEASE.load_policy(root / "scripts" / "release_policy.json")
    result = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{policy.baseline_commit}^{{commit}}"],
        check=False,
    )

    if result.returncode != 0:
        shallow = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-shallow-repository"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()
        if shallow == "true":
            pytest.skip("release policy ancestry is validated by the full-history CI job")
    assert result.returncode == 0
    assert (
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "merge-base",
                "--is-ancestor",
                policy.baseline_commit,
                "HEAD",
            ],
            check=False,
        ).returncode
        == 0
    )
