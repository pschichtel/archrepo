import os
import shutil

import pytest

from archrepo.build import asset_name, makepkg_conf, source_name
from archrepo.config import PackageConfig, load_config, load_package_config, set_rebuild
from archrepo.recipe import Srcinfo, prepare
from archrepo.util import Error

PATCH = """--- a/PKGBUILD
+++ b/PKGBUILD
@@ -1,3 +1,4 @@
 pkgname=foo
 pkgver=1
 pkgrel=1
+options=(!lto)
"""


def key(repo, name="foo"):
    return prepare(repo.config, name, repo.config.work / "r" / name).key


def test_key_is_stable_and_reacts_to_relevant_changes(repo):
    recipe = repo.add("foo")
    original = key(repo)
    assert key(repo) == original

    (recipe / ".SRCINFO").write_text("whatever")
    (recipe.parent / "package.yaml").write_text("cache: [go]\ntimeout_minutes: 5\ncheck: true\n")
    assert key(repo) == original

    seen = {original}
    for settings in ("rebuild: 1", "install: [git]", "check: false", "setup: ['true']"):
        (recipe.parent / "package.yaml").write_text(settings)
        seen.add(key(repo))
    (recipe.parent / "package.yaml").unlink()
    (recipe / "PKGBUILD").chmod(0o755)
    seen.add(key(repo))
    (recipe / "new-file").touch()
    seen.add(key(repo))
    assert len(seen) == 7


def test_patches_are_applied_in_the_copy_only(repo):
    recipe = repo.add("foo")
    original = key(repo)
    (recipe.parent / "patches").mkdir()
    (recipe.parent / "patches" / "1.patch").write_text(PATCH)
    prepared = prepare(repo.config, "foo", repo.config.work / "r" / "foo")
    assert "options=(!lto)" in (prepared.path / "PKGBUILD").read_text()
    assert "options" not in (recipe / "PKGBUILD").read_text()
    assert prepared.key != original


def test_links_are_copied_without_metadata(repo, monkeypatch):
    recipe = repo.add("foo")
    (recipe / "link").symlink_to("../missing")
    copystat = shutil.copystat

    def fail_for_links(src, dst, *, follow_symlinks=True):
        assert not os.path.islink(src)
        copystat(src, dst, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(shutil, "copystat", fail_for_links)
    prepared = prepare(repo.config, "foo", repo.config.work / "r" / "foo")
    assert os.readlink(prepared.path / "link") == "../missing"


def test_broken_patch_is_an_error(repo):
    recipe = repo.add("foo", version="2")
    (recipe.parent / "patches").mkdir()
    (recipe.parent / "patches" / "1.patch").write_text(PATCH)
    with pytest.raises(Error, match="1.patch does not apply"):
        key(repo)


@pytest.mark.parametrize("before, value, after", [
    (None, 1, "rebuild: 1\n"),
    ("rebuild: 1\n", 0, None),
    ("# why\nrebuild: 1\ncheck: false\n", 2, "# why\ncheck: false\nrebuild: 2\n"),
    ("check: false", 1, "check: false\nrebuild: 1\n"),
])
def test_set_rebuild(tmp_path, before, value, after):
    path = tmp_path / "package.yaml"
    if before:
        path.write_text(before)
    set_rebuild(tmp_path, value)
    assert (path.read_text() if path.exists() else None) == after


def test_set_rebuild_with_unusual_yaml(tmp_path):
    (tmp_path / "package.yaml").write_text("{rebuild: 1}")
    with pytest.raises(Error, match="cannot change"):
        set_rebuild(tmp_path, 2)
    assert (tmp_path / "package.yaml").read_text() == "{rebuild: 1}"


def test_rebuild_extends_pkgrel(repo):
    repo.add("foo", settings="rebuild: 2")
    prepared = prepare(repo.config, "foo", repo.config.work / "r" / "foo")
    assert "\npkgrel=1.2\n" in (prepared.path / "PKGBUILD").read_text()


@pytest.mark.parametrize("text, message", [
    ("instal: [x]", "unknown field 'instal'"),
    ("install: x", "wrong type"),
    ("runner: ubuntu-latest", "wrong type"),
    ("rebuild: true", "wrong type"),
    ("rebuild: -1", "negative"),
    ("cache: [foo]", "unknown cache"),
    ("timeout_minutes: 331", "between"),
    ("[1]", "expected a mapping"),
])
def test_invalid_package_yaml(tmp_path, text, message):
    (tmp_path / "package.yaml").write_text(text)
    with pytest.raises(Error, match=message):
        load_package_config(tmp_path)


def test_key_depends_on_the_architecture(repo):
    repo.add("foo")
    arm = prepare(repo.arm, "foo", repo.arm.work / "r").key
    assert arm != key(repo)
    assert arm == prepare(repo.arm, "foo", repo.arm.work / "r").key


def test_runner_for_unknown_architecture(repo):
    repo.add("foo", settings="runner: {arm64: mine}")
    with pytest.raises(Error, match="unknown architecture arm64"):
        key(repo)


@pytest.mark.parametrize("text, message", [
    ("repo: x", "'architectures' must be"),
    ("architectures: {}", "'architectures' must be"),
    ("architectures: {x86_64: {runer: x}}", "architectures.x86_64: unknown field 'runer'"),
    ("architectures: {x86_64: {runner: x}}", "architectures.x86_64: .*missing"),
    ("architectures: {riscv64: {runner: x, index: x, repos: []}}", "'x86_64' is not configured"),
])
def test_invalid_architectures(tmp_path, text, message):
    (tmp_path / "config.yaml").write_text(text)
    with pytest.raises(Error, match=message):
        load_config(tmp_path, "x86_64")


@pytest.mark.parametrize("archs, supported", [
    (["x86_64", "aarch64"], True), (["any"], True), (["x86_64"], False),
])
def test_supported_architectures(archs, supported):
    lines = ["pkgbase = foo", "pkgver = 1", "pkgrel = 1", *(f"arch = {a}" for a in archs)]
    # A split package can differ, this must not count.
    info = Srcinfo.parse("\n".join([*lines, "pkgname = foo", "pkgname = foo-doc", "arch = any"]))
    assert info.supports("aarch64") == supported


def test_srcinfo():
    info = Srcinfo.parse("""
pkgbase = foo
\tpkgver = 2.0
\tpkgrel = 3
\tepoch = 1
\tmakedepends = go>=1.26
\tmakedepends_x86_64 = nasm
\tmakedepends_aarch64 = other
\tdepends = glibc
\tcheckdepends = python

pkgname = foo
\tdepends = foo-libs=1:2.0-3
\tprovides = bar=2

pkgname = foo-libs
""")
    assert info.version == "1:2.0-3"
    assert info.names == ["foo", "foo-libs"]
    assert info.build_deps == {"go", "nasm", "glibc"}
    assert info.check_deps == {"python"}
    assert info.runtime_deps == {"glibc", "foo-libs"}
    assert info.provides == {"bar"}


def test_asset_name():
    assert asset_name("java-1:25.0-1-x86_64.pkg.tar.zst") == "java-1.25.0-1-x86_64.pkg.tar.zst"
    assert asset_name("libc++-1-1-any.pkg.tar.zst") == "libc..-1-1-any.pkg.tar.zst"


def test_makepkg_conf_limits_jobs(repo):
    conf = makepkg_conf(repo.config, PackageConfig(cache=["ccache"]), 3)
    assert 'MAKEFLAGS="-j3"' in conf and "BUILDENV+=(ccache)" in conf


@pytest.mark.parametrize("source, name", [
    ("git+https://github.com/k0sproject/k0sctl.git#commit=c79", "k0sctl"),
    ("git+https://example.org/foo?signed#tag=1", "foo"),
    ("bar::git+https://example.org/foo.git", "bar"),
    ("app-1.zip::https://example.org/Microsoft", "app-1.zip"),
    ("https://example.org/a/foo-1.tar.gz", "foo-1.tar.gz"),
])
def test_source_name(source, name):
    assert source_name(source) == name
