import time

import pytest

from archrepo.container import Container
from archrepo.plan import Plan
from archrepo.publish import _index, publish
from archrepo.state import Build, PackageFile, State
from archrepo.storage import LocalStorage
from archrepo.util import Error


def state(name, version):
    return State(packages={name: Build(name, "k", "", [PackageFile("f", name, version, "", 1)])})


def test_index_lists_all_architectures(repo):
    text = _index(repo.config, {"x86_64": state("foo", "2-1"), "aarch64": state("bar", "1-1")}, True)
    assert "<th>x86_64</th><th>aarch64</th>" in text
    assert "<tr><td>bar</td><td></td><td>1-1</td></tr>\n<tr><td>foo</td><td>2-1</td><td></td></tr>" in text
    assert "aarch64" not in _index(repo.config, {"x86_64": state("foo", "2-1"), "aarch64": State()}, True)


@pytest.fixture
def cleanup(repo, monkeypatch):
    """Publishes with one expired and one recent file, and no new packages."""
    monkeypatch.setattr("archrepo.publish._update_databases", lambda *_: None)
    storage = LocalStorage(repo.config)
    storage.packages.mkdir(parents=True)
    before = state("foo", "3-1")
    now = time.time()
    before.unreferenced = {"foo-1": now - 8 * 24 * 3600, "foo-2": now - 6 * 24 * 3600}
    (storage.packages / "state.json").write_text(before.dumps())
    for name in ("f", "foo-1", "foo-1.sig", "foo-2"):
        (storage.packages / name).write_text("x")

    def run():
        assert publish(repo.config, Plan({}, []), storage, None) == []
        return set(storage.load_state().unreferenced), {p.name for p in storage.packages.iterdir()}

    return storage, run


def test_expired_files_are_deleted_without_new_packages(cleanup):
    _, run = cleanup
    assert run() == ({"foo-2"}, {"f", "foo-2", "state.json"})


def test_failed_deletion_is_repeated(cleanup, monkeypatch, capsys):
    storage, run = cleanup
    with monkeypatch.context() as patch:
        patch.setattr(storage, "delete_packages", lambda names: [])
        assert run()[0] == {"foo-1", "foo-2"}
        assert "nothing to publish" in capsys.readouterr().out
    assert run()[0] == {"foo-2"}


@pytest.mark.parametrize("uname, message", [
    ("echo x86_64", "not available for aarch64, got x86_64"),
    ("echo 'exec format error' >&2; exit 1", "cannot run aarch64 containers.*exec format error"),
])
def test_image_for_wrong_architecture(tmp_path, monkeypatch, uname, message):
    podman = tmp_path / "podman"
    podman.write_text(f"""#!/bin/sh
echo "$@" >> {tmp_path}/calls
case $1 in run) echo id;; exec) {uname};; esac
""")
    podman.chmod(0o755)
    monkeypatch.setenv("ARCHREPO_PODMAN", str(podman))
    with pytest.raises(Error, match=message):
        with Container("image", "aarch64"):
            pass
    calls = (tmp_path / "calls").read_text().splitlines()
    assert "--platform=linux/arm64" in calls[0]
    assert calls[-1].startswith("rm --force")
    assert not Container.running
