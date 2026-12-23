import pytest

from archrepo.container import Container
from archrepo.publish import _index
from archrepo.state import Build, PackageFile, State
from archrepo.util import Error


def state(name, version):
    return State(packages={name: Build(name, "k", "", [PackageFile("f", name, version, "", 1)])})


def test_index_lists_all_architectures(repo):
    text = _index(repo.config, {"x86_64": state("foo", "2-1"), "aarch64": state("bar", "1-1")}, True)
    assert "<th>x86_64</th><th>aarch64</th>" in text
    assert "<tr><td>bar</td><td></td><td>1-1</td></tr>\n<tr><td>foo</td><td>2-1</td><td></td></tr>" in text
    assert "aarch64" not in _index(repo.config, {"x86_64": state("foo", "2-1"), "aarch64": State()}, True)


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
