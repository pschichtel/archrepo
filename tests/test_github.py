import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from archrepo.github import GitHubStorage, build_artifact, cache_artifact, failure_artifact
from archrepo.state import Build, PackageFile, State
from archrepo.storage import write_build
from archrepo.util import Error

RUN = 7


class Remote:
    def __init__(self, root: Path):
        self.root = root
        (root / "artifacts").mkdir(parents=True)
        self.git = root / "me" / "repo.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.git)], check=True)
        self.count = 0

    def upload(self, name: str, directory: Path, run: int = RUN, fork: bool = False) -> int:
        """What actions/upload-artifact does."""
        self.count += 1
        base = self.root / "artifacts" / str(self.count)
        with zipfile.ZipFile(f"{base}.zip", "w") as z:
            for path in directory.iterdir():
                z.write(path, path.name)
        Path(f"{base}.json").write_text(json.dumps({
            "id": self.count, "name": name, "expired": False, "created_at": f"2026-01-01T00:00:{self.count:02}Z",
            "workflow_run": {"id": run, "repository_id": 1, "head_repository_id": 2 if fork else 1},
        }))
        return self.count

    def show(self, path: str) -> str:
        command = ["git", "-C", str(self.git), "show", f"gh-pages:{path}"]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def remote(tmp_path, monkeypatch):
    remote = Remote(tmp_path / "remote")
    (tmp_path / "bin").mkdir()
    shutil.copy(Path(__file__).parent / "fake_gh.py", tmp_path / "bin" / "gh")
    (tmp_path / "bin" / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"), prepend=":")
    monkeypatch.setenv("FAKE_GH", str(remote.root))
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/repo")
    monkeypatch.setenv("GITHUB_SERVER_URL", str(remote.root))
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN))
    return remote


@pytest.fixture
def storage(repo, remote):
    return GitHubStorage(repo.config)


def make_build(directory: Path) -> Build:
    directory.mkdir()
    (directory / "foo-1-1-any.pkg.tar.zst").write_text("content")
    build = Build("foo", "k", "", [PackageFile("foo-1-1-any.pkg.tar.zst", "foo", "1-1", "", 7)])
    write_build(directory, build)
    return build


def test_builds_of_forks_are_not_trusted(storage, remote, tmp_path):
    build = make_build(tmp_path / "b")
    name = build_artifact("foo", "k")
    remote.upload(name, tmp_path / "b", run=3, fork=True)
    assert not storage.has_build("foo", "k")
    # Within the run of the fork's own pull request they are needed as dependencies.
    remote.upload(name, tmp_path / "b", run=RUN, fork=True)
    assert storage.fetch_build("foo", "k", tmp_path / "out") == build
    assert (tmp_path / "out" / "foo-1-1-any.pkg.tar.zst").read_text() == "content"


def test_failures_count_only_in_the_same_run(storage, remote, tmp_path):
    storage.save_failure("foo", "k")
    directory = storage.upload / "failure"
    remote.upload(failure_artifact("foo", "k"), directory, run=3)
    assert not storage.has_failure("foo", "k")
    remote.upload(failure_artifact("foo", "k"), directory)
    assert storage.has_failure("foo", "k")


def test_newest_cache_is_used(storage, remote, tmp_path):
    assert storage.fetch_cache("foo") is None
    for text in ("old", "new"):
        storage.cache_target("foo").write_text(text)
        remote.upload(cache_artifact("foo"), storage.upload / "cache")
    assert storage.fetch_cache("foo").read_text() == "new"


def test_publish(repo, storage, remote, tmp_path):
    assert storage.load_state() == State()
    (tmp_path / "cache").mkdir()
    old, new = (remote.upload(cache_artifact("foo"), tmp_path / "cache") for _ in range(2))

    def publish(state, files, expired):
        packages, site = tmp_path / "packages", tmp_path / "site"
        for directory in (packages, site):
            shutil.rmtree(directory, ignore_errors=True)
        packages.mkdir()
        (site / "x86_64").mkdir(parents=True)
        (site / "x86_64" / "state.json").write_text(state.dumps())
        (site / "x86_64" / "test.db").write_text("db")
        for name in files:
            (packages / name).write_text(name)
        GitHubStorage(repo.config).publish(packages, site, state, expired)

    state = State(packages={"foo": Build("foo", "k", "", [])})
    publish(state, ["a.pkg.tar.zst", "a.pkg.tar.zst.sig"], [])
    assert not (remote.root / "artifacts" / f"{old}.json").exists()
    assert (remote.root / "artifacts" / f"{new}.json").exists()
    fresh = GitHubStorage(repo.config)
    assert fresh.load_state() == state
    fresh.fetch_metadata(tmp_path)
    assert (tmp_path / "test.db").read_text() == "db"

    publish(State(), ["b.pkg.tar.zst"], ["a.pkg.tar.zst"])
    assert json.loads(remote.show("x86_64/state.json"))["packages"] == {}
    assert (remote.root / "deleted").read_text().split() == ["a.pkg.tar.zst", "a.pkg.tar.zst.sig"]
    log = subprocess.run(["git", "-C", str(remote.git), "log", "--oneline", "gh-pages"],
                         capture_output=True, text=True)
    assert len(log.stdout.splitlines()) == 1


def test_renamed_asset_is_detected_before_pages_change(storage, remote, tmp_path):
    (tmp_path / "packages").mkdir()
    (tmp_path / "site").mkdir()
    (tmp_path / "packages" / "a-1:1-1-any.pkg.tar.zst").write_text("x")
    with pytest.raises(Error, match="did not arrive"):
        storage.publish(tmp_path / "packages", tmp_path / "site", State(), [])
    assert GitHubStorage(storage.config).load_state() == State()


def test_unreachable_remote_is_not_an_empty_repository(storage, remote):
    shutil.rmtree(remote.git)
    with pytest.raises(Error):
        storage.load_state()
