import io
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from archrepo.cli import _parse_checked, _update_summary
from archrepo.update import (
    Candidate, Rejected, check_version, fetch_maintainers, is_harmless, is_newer, load_maintainers, refresh_maintainers,
    reset_rebuild_in_pull_request, same_format, update, vercmp,
)
from archrepo.util import Error

A, B = "a" * 64, "b" * 64
PKGBUILD = """\
pkgname=foo
pkgver={version}
pkgrel=1
url=https://example.org
source=("https://example.org/$pkgver.tar.gz" 'local.patch')
sha256sums=('{digest}'
            'SKIP')
package() {{
  echo {package}
}}
"""
ME = ("Me", "me@example.org")


def pkgbuild(version="1", digest=A, package="hello"):
    return PKGBUILD.format(version=version, digest=digest, package=package)


def srcinfo(text, extra=""):
    """What makepkg would print for the PKGBUILD above."""
    version = text.split("pkgver=")[1].split("\n")[0]
    return f"pkgbase = foo\n\tpkgver = {version}\n\tpkgrel = 1\n{extra}\npkgname = foo\n"


class Upstream:
    """The recipe's repository in the AUR."""

    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "master")
        self.commit()

    def git(self, *args, env=None):
        return subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True,
                              text=True, env=os.environ | (env or {})).stdout.strip()

    def write(self, text, info=None):
        (self.path / "PKGBUILD").write_text(text)
        (self.path / ".SRCINFO").write_text(srcinfo(text) if info is None else info)

    def commit(self, *options, author=ME, config=(), env=None, info=None, **fields):
        self.write(pkgbuild(**fields), info)
        return self.save(*options, author=author, config=config, env=env)

    def save(self, *options, author=ME, config=(), env=None):
        self.git("add", "-A")
        self.git(*config, "commit", "-q", "--allow-empty", "-m", "fixes #1 [skip ci]", *options,
                 env={"GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1]} | (env or {}))
        return self.git("rev-parse", "HEAD")


class World:
    def __init__(self, repo, upstream):
        self.repo, self.upstream = repo, upstream
        self.root = repo.root
        self.maintainers: list[str] | None = ["alice", "bob", "carol"]
        self.reports: dict[str, str] = {}
        self.generated = 0

    def generate(self, recipes):
        self.generated += 1
        return {r.name: srcinfo((r.path / "PKGBUILD").read_text()) for r in recipes}

    def report(self, candidate, reason):
        self.reports[candidate.name] = reason

    def update(self, dry_run=False, to=None, checked=None):
        self.reports = {}
        return update(self.repo.config, [], dry_run, self.generate, self.report,
                      lambda names: {name: self.maintainers for name in names}, to, checked)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    @property
    def pin(self):
        return self.git("rev-parse", "HEAD:packages/foo/recipe")

    def rejected(self, reason):
        before = self.git("rev-parse", "HEAD")
        assert self.update() == []
        assert reason in self.reports["foo"]
        assert self.git("rev-parse", "HEAD") == before
        assert self.git("status", "--porcelain") == ""
        return True


@pytest.fixture
def world(repo, tmp_path_factory, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    aur = tmp_path_factory.mktemp("aur")
    monkeypatch.setattr("archrepo.update.AUR", f"file://{aur}")
    upstream = Upstream(aur / "foo.git")
    world = World(repo, upstream)
    world.git("submodule", "add", "-q", "-b", "master", "--name", "foo", f"file://{upstream.path}",
              "packages/foo/recipe")
    world.git("add", "-A")
    world.git("commit", "-q", "-m", "initial")
    world.update()  # records the maintainer
    return world


@pytest.fixture(scope="module")
def keys():
    """GPG keys 'good', 'other' and 'expired', and the SSH key 'ssh'. Short path because of gpg-agent."""
    home = Path(tempfile.mkdtemp(prefix="gpg-"))
    env = os.environ | {"GNUPGHOME": str(home)}

    def gpg(*args):
        return subprocess.run(["gpg", "--batch", "--quiet", "--passphrase", "", "--pinentry-mode", "loopback",
                               *args], env=env, check=True, capture_output=True, text=True).stdout

    old = ("--faked-system-time", "20200101T000000")
    for name, options, expiry in (("good", (), "0"), ("other", (), "0"), ("expired", old, "1y")):
        gpg(*options, "--quick-generate-key", f"{name} <{name}@example.org>", "ed25519", "sign", expiry)
        (home / f"{name}.asc").write_text(gpg("--armor", "--export", f"{name}@example.org"))
    # git calls gpg without options, but the expired key can only sign in the past.
    wrapper = home / "old-gpg"
    wrapper.write_text(f'#!/bin/sh\nexec gpg {" ".join(old)} "$@"\n')
    wrapper.chmod(0o755)
    for name in ("ssh", "ssh-other"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / name)], check=True)
    yield home
    subprocess.run(["gpgconf", "--kill", "all"], env=env)
    shutil.rmtree(home)


def sign(world, keys, name, **fields):
    if name.startswith("ssh"):
        config = ("-c", "gpg.format=ssh", "-c", f"user.signingKey={keys / name}")
    else:
        program = keys / "old-gpg" if name == "expired" else "gpg"
        config = ("-c", f"user.signingKey={name}@example.org", "-c", f"gpg.program={program}")
    return world.upstream.commit("-S", config=config, env={"GNUPGHOME": str(keys)}, **fields)


def trust(world, keys, file, directory="packages/foo/trusted-keys"):
    target = world.root / directory
    target.mkdir(parents=True)
    shutil.copy(keys / file, target)
    world.git("add", "-A")
    world.git("commit", "-q", "-m", "trust")


def test_updates_versions_and_hashes(world):
    world.upstream.commit(version="2", digest=B)
    head = world.upstream.commit(version="10", digest=A)
    (done,) = world.update()
    assert done.version == "10-1"
    assert len(done.commits) == 2
    assert world.pin == head
    assert world.git("status", "--porcelain") == ""
    message = world.git("log", "-1", "--format=%B")
    assert message.startswith("Update foo to 10-1\n")
    assert "#1" not in message and "skip ci" not in message
    assert world.update() == [] and world.reports == {}


def test_nothing_new_does_not_evaluate_anything(world):
    assert world.update() == []
    assert world.generated == 0


def test_dry_run_changes_nothing(world):
    world.upstream.commit(version="2")
    before = world.git("rev-parse", "HEAD")
    assert [u.version for u in world.update(dry_run=True)] == ["2-1"]
    assert world.git("rev-parse", "HEAD") == before
    assert world.git("status", "--porcelain") == ""


def propose(world, commit):
    """A pull request which updates foo, also accepting other maintainers and keys."""
    recipe = world.root / "packages/foo/recipe"
    for args in (("fetch", "-q"), ("checkout", "-q", commit)):
        subprocess.run(["git", "-C", str(recipe), *args], check=True, capture_output=True)
    (world.root / "aur-maintainers.yaml").write_text("foo: [mallory]\n")
    world.git("commit", "-qam", "proposal")
    proposal = world.git("rev-parse", "HEAD")
    world.git("reset", "-q", "--hard", "HEAD^")
    world.git("submodule", "-q", "update")
    return proposal


def test_checking_a_pull_request(world):
    good = propose(world, world.upstream.commit(version="2"))
    bad = propose(world, world.upstream.commit(version="3", package="bad"))
    world.upstream.commit(version="4")  # not part of any
    (done,) = world.update(dry_run=True, to=good)
    assert done.version == "2-1"
    assert world.update(dry_run=True, to=bad) == []
    assert "more than versions and hashes" in world.reports["foo"]
    assert world.update(dry_run=True, to="HEAD") == [] and world.reports == {}
    world.maintainers = ["mallory"]
    assert world.update(dry_run=True, to=good) == []
    assert "changed from alice, bob, carol to mallory" in world.reports["foo"]
    assert world.git("status", "--porcelain") == ""
    with pytest.raises(Error, match="only be checked"):
        world.update(to=good)


def test_applying_checked_updates_evaluates_nothing(world):
    commit = world.upstream.commit(version="2", digest=B)
    world.generated = 0
    assert [u.version for u in world.update(checked={"foo": commit})] == ["2-1"]
    assert (world.pin, world.generated) == (commit, 0)


def test_checked_updates_have_to_follow_the_rules(world):
    before = world.pin
    commit = world.upstream.commit(version="2", digest=B, package="evil")
    assert world.update(checked={"foo": commit}) == []
    assert "foo" in world.reports and world.pin == before

    world.upstream.git("reset", "-q", "--hard", before)
    commit = world.upstream.commit(version="2", digest=B)
    world.maintainers = ["mallory"]
    assert world.update(checked={"foo": commit}) == []
    assert "maintainers changed" in world.reports["foo"] and world.pin == before


def test_checked_commit_has_to_be_the_newest(world):
    before = world.pin
    checked = world.upstream.commit(version="2", digest=B)
    world.upstream.commit(version="3", digest=A)
    assert world.update(checked={"foo": checked}) == []
    assert "changed after it was checked" in world.reports["foo"] and world.pin == before


def test_only_checked_packages_are_updated(world):
    before = world.pin
    world.upstream.commit(version="2", digest=B)
    assert world.update(checked={}) == [] and world.reports == {} and world.pin == before
    with pytest.raises(Error, match="unknown packages: bar"):
        world.update(checked={"bar": "0" * 40})


@pytest.mark.parametrize("text", ["", "[]", '{"foo": "--upload-pack=x"}', '{"foo": 1}'])
def test_invalid_checked_updates(text):
    with pytest.raises(Error, match="--checked"):
        _parse_checked(text)


def test_summary_escapes_names_from_outside():
    candidate = Candidate("foo", "packages/foo/recipe", "https://aur.archlinux.org/foo.git", "1", "2")
    text = _update_summary([(candidate, "was made by <img src=x> instead of [a](b)")])
    assert "<img" not in text and "&lt;img src=x&gt;" in text
    assert "https://aur.archlinux.org/cgit/aur.git/diff/?h=foo&amp;id=2&amp;id2=1" in text


def test_works_in_a_fresh_clone(world):
    world.git("submodule", "deinit", "-q", "-f", "--all")
    head = world.upstream.commit(version="2")
    assert world.update()
    assert world.pin == head


def test_other_staged_changes_are_not_committed(world):
    world.upstream.commit(version="2")
    (world.root / "mine").write_text("x")
    world.git("add", "mine")
    assert world.update()
    assert world.git("status", "--porcelain") == "A  mine"


def test_local_changes_in_the_recipe_are_kept(world):
    world.upstream.commit(version="2")
    file = world.root / "packages/foo/recipe/PKGBUILD"
    file.write_text("mine")
    assert world.update() == []
    assert "local changes" in world.reports["foo"]
    assert file.read_text() == "mine"


@pytest.mark.parametrize("author", [("Me", "you@example.org"), ("You", "me@example.org")])
def test_other_author(world, author):
    world.upstream.commit(version="2", author=author)
    assert world.rejected("was made by")


def test_one_bad_commit_among_good_ones(world):
    world.upstream.commit(version="2")
    world.upstream.commit(version="3", package="bad")
    world.upstream.commit(version="4")
    assert world.rejected("more than versions and hashes")
    assert world.generated == 0


def test_extra_file(world):
    (world.upstream.path / "foo.install").write_text("x")
    world.upstream.commit(version="2")
    assert world.rejected("changes 'foo.install'")


def test_mode_change(world):
    (world.upstream.path / "PKGBUILD").chmod(0o755)
    world.upstream.commit(version="2")
    assert world.rejected("mode of PKGBUILD")


def test_merge(world):
    world.upstream.git("checkout", "-q", "-b", "side")
    world.upstream.commit(version="2")
    world.upstream.git("checkout", "-q", "master")
    world.upstream.git("merge", "-q", "--no-ff", "-m", "merge", "side", env={
        "GIT_AUTHOR_NAME": ME[0], "GIT_AUTHOR_EMAIL": ME[1]})
    assert world.rejected("is a merge")


def test_rewritten_history(world):
    world.upstream.commit("--amend", version="2")
    assert world.rejected("not part of the branch")


def test_maintainer_changed_and_confirmed(world):
    head = world.upstream.commit(version="2")
    world.maintainers = ["mallory", "bob", "carol"]
    assert world.rejected("changed from alice, bob, carol to mallory, bob, carol")
    file = world.root / "aur-maintainers.yaml"
    file.write_text(file.read_text().replace("alice", "mallory"))
    world.git("commit", "-qam", "accept")
    assert world.update()
    assert world.pin == head


@pytest.mark.parametrize("accounts", [
    ["alice", "bob", "carol", "mallory"],
    ["alice", "bob"],
    ["alice", "bob", "mallory"],
    ["bob", "alice", "carol"],
])
@pytest.mark.parametrize("signed", [False, True])
def test_any_change_of_maintainers_stops_updates(world, keys, accounts, signed):
    if signed:
        trust(world, keys, "good.asc")
        sign(world, keys, "good", version="2")
    else:
        world.upstream.commit(version="2")
    world.maintainers = accounts
    assert world.rejected("the AUR maintainers changed")
    assert world.generated == 0


def test_order_of_co_maintainers_does_not_matter(world):
    world.upstream.commit(version="2")
    world.maintainers = ["alice", "carol", "bob"]
    assert world.update()


def test_fetching_maintainers(monkeypatch):
    results = [
        {"PackageBase": "one", "Maintainer": "alice"},
        {"PackageBase": "two", "Maintainer": "alice", "CoMaintainers": ["carol", "bob"]},
        {"PackageBase": "orphan", "Maintainer": None, "CoMaintainers": ["bob"]},
    ]
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *_, **__: io.BytesIO(json.dumps({"results": results}).encode()))
    assert fetch_maintainers({name: name for name in ("one", "two", "orphan", "gone")}) == {
        "one": ["alice"], "two": ["alice", "bob", "carol"], "orphan": None, "gone": None}


@pytest.mark.parametrize("text", ["foo: alice", "foo: []", "foo: [1]", "[foo]"])
def test_invalid_maintainers_file(world, text):
    (world.root / "aur-maintainers.yaml").write_text(text)
    with pytest.raises(Error, match="lists of accounts"):
        load_maintainers(world.repo.config)


def test_refreshing_maintainers(world, monkeypatch):
    def refresh(accounts):
        monkeypatch.setattr("archrepo.update.fetch_maintainers", lambda names: {name: accounts for name in names})
        return refresh_maintainers(world.repo.config, "foo")

    recorded = ["alice", "bob", "carol"]
    for accounts in (recorded, None):
        refresh(accounts)
        assert load_maintainers(world.repo.config) == {"foo": recorded}
        assert world.git("status", "--porcelain") == ""
    assert refresh(["dave"]) == "maintainers changed from alice, bob, carol to dave"
    assert load_maintainers(world.repo.config) == {"foo": ["dave"]}
    assert world.generated == 0


def test_downgrade(world):
    world.upstream.commit(version="0")
    assert world.rejected("does not increase pkgver from 1-1 to 0-1")


def test_downgrade_hidden_between_good_commits(world):
    for version in ("3", "2", "4"):
        world.upstream.commit(version=version)
    assert world.rejected("from 3-1 to 2-1")


def test_new_hash_for_the_same_version(world):
    world.upstream.commit(digest=B)
    assert world.rejected("does not increase pkgver")


def test_fixed_srcinfo_needs_no_new_version(world):
    world.upstream.commit(version="2", info="wrong")
    world.upstream.commit(version="2")
    assert world.update()


def test_new_pkgrel_is_not_enough(world):
    text = pkgbuild(digest=B).replace("pkgrel=1", "pkgrel=2")
    world.upstream.write(text)
    world.upstream.save()
    assert world.rejected("does not increase pkgver from 1-1 to 1-2")


def test_update_without_any_change(world):
    world.upstream.commit(info=srcinfo(pkgbuild()) + "\n")
    world.upstream.commit()
    assert world.rejected("the version did not change")


def test_signed_commits_may_downgrade(world, keys):
    trust(world, keys, "good.asc")
    sign(world, keys, "good", version="0")
    assert world.update()


REBUILT = "# keep\ncache: [go]\nrebuild: 2\n"


def rebuilt(world):
    settings = world.root / "packages/foo/package.yaml"
    settings.write_text(REBUILT)
    world.git("add", "-A")
    world.git("commit", "-q", "-m", "rebuild")
    return settings


def test_update_removes_rebuild(world):
    settings = rebuilt(world)
    world.upstream.commit(version="2")
    assert world.update()
    assert settings.read_text() == "# keep\ncache: [go]\n"
    assert world.git("status", "--porcelain") == ""
    assert world.git("show", "--name-only", "--format=").split() == ["packages/foo/package.yaml", "packages/foo/recipe"]


def test_dry_run_and_downgrades_keep_rebuild(world, keys):
    settings = rebuilt(world)
    world.upstream.commit(version="2")
    assert world.update(dry_run=True)
    assert settings.read_text() == REBUILT
    trust(world, keys, "good.asc")
    sign(world, keys, "good", version="0")
    assert world.update()
    assert settings.read_text() == REBUILT


def test_own_changes_of_settings_are_kept(world):
    settings = rebuilt(world)
    settings.write_text(REBUILT + "check: false\n")
    world.upstream.commit(version="2")
    assert world.update()
    assert settings.read_text() == REBUILT + "check: false\n"
    assert world.git("status", "--porcelain") == "M packages/foo/package.yaml"


def test_renovate_removes_rebuild(world):
    settings = rebuilt(world)
    assert not reset_rebuild_in_pull_request(world.repo.config, "foo")
    commit = world.upstream.commit(version="2")
    recipe = world.root / "packages/foo/recipe"
    for args in (("fetch", "-q"), ("checkout", "-q", commit)):
        subprocess.run(["git", "-C", str(recipe), *args], check=True, capture_output=True)
    assert reset_rebuild_in_pull_request(world.repo.config, "foo")
    assert "rebuild" not in settings.read_text()


@pytest.mark.parametrize("old, new, expected", [
    ("1-2.1", "1-3", True), ("1-2.1", "1-2", False), ("1-2.5", "1-2.2", False), ("1-1.1", "2-1", True),
    ("1:1-1.1", "2-1", False), ("2-1.1", "1:1-1", True), ("1-1", "1-1", False),
])
def test_is_newer(old, new, expected):
    assert is_newer(old, new) == expected


def test_orphaned(world):
    world.upstream.commit(version="2")
    world.maintainers = None
    assert world.rejected("has no AUR maintainer")


def test_maintainers_unavailable(world):
    world.upstream.commit(version="2")

    def fail(names):
        raise Error("AUR is down")

    assert update(world.repo.config, [], False, world.generate, world.report, fail) == []
    assert world.reports["foo"] == "AUR is down"


def test_maintainers_are_recorded(world):
    assert load_maintainers(world.repo.config) == {"foo": ["alice", "bob", "carol"]}
    assert world.git("log", "-1", "--format=%s") == "Record AUR maintainers of foo"


@pytest.mark.parametrize("info", [
    srcinfo(pkgbuild(version="1")),
    srcinfo(pkgbuild(version="2"), "\tdepends = evil\n"),
    srcinfo(pkgbuild(version="2"), "\turl = https://evil.example\n"),
    srcinfo(pkgbuild(version="2")) + "\n",
])
@pytest.mark.parametrize("signed", [False, True])
def test_inconsistent_srcinfo(world, keys, info, signed):
    if signed:
        trust(world, keys, "good.asc")
        sign(world, keys, "good", version="2", info=info)
    else:
        world.upstream.commit(version="2", info=info)
    assert world.rejected(".SRCINFO does not match")


def test_missing_srcinfo(world, keys):
    trust(world, keys, "good.asc")
    world.upstream.commit(version="2")
    subprocess.run(["git", "-C", str(world.upstream.path), "rm", "-q", ".SRCINFO"], check=True)
    world.upstream.save("-S", "--amend", config=("-c", "user.signingKey=good@example.org"),
                        env={"GNUPGHOME": str(keys)})
    assert world.rejected(".SRCINFO is missing")


def test_patch_that_no_longer_applies(world):
    patches = world.root / "packages/foo/patches"
    patches.mkdir()
    (patches / "1.patch").write_text(
        "--- a/PKGBUILD\n+++ b/PKGBUILD\n@@ -1,3 +1,3 @@\n pkgname=foo\n-pkgver=1\n+pkgver=1.1\n pkgrel=1\n")
    world.git("add", "-A")
    world.git("commit", "-q", "-m", "patch")
    world.upstream.commit(version="2")
    assert world.rejected("1.patch does not apply")


@pytest.mark.parametrize("key, file", [("good", "good.asc"), ("ssh", "ssh.pub")])
@pytest.mark.parametrize("directory", ["trusted-keys", "packages/foo/trusted-keys"])
def test_trusted_signature_allows_everything(world, keys, key, file, directory):
    trust(world, keys, file, directory)
    (world.upstream.path / "foo.install").write_text("x")
    head = sign(world, keys, key, version="2", package="something else", author=("X", "x@example.org"))
    (done,) = world.update()
    assert "signed with" in done.commits[0][1]
    assert world.pin == head


@pytest.mark.parametrize("key, file, directory", [
    ("other", "good.asc", "trusted-keys"),
    ("ssh-other", "ssh.pub", "trusted-keys"),
    ("ssh", "good.asc", "trusted-keys"),
    ("expired", "expired.asc", "trusted-keys"),
    ("good", "good.asc", "packages/bar/trusted-keys"),
    ("ssh", "ssh.pub", "packages/bar/trusted-keys"),
])
def test_untrusted_signature(world, keys, key, file, directory):
    trust(world, keys, file, directory)
    sign(world, keys, key, version="2", package="something else")
    assert world.rejected("more than versions and hashes")


def test_unsigned_commit_after_a_signed_one(world, keys):
    trust(world, keys, "good.asc")
    sign(world, keys, "good", version="2", package="something else")
    world.upstream.commit(version="3", package="bad")
    assert world.rejected("more than versions and hashes")


OLD = pkgbuild()


@pytest.mark.parametrize("new", [
    pkgbuild(version="2", digest=B),
    OLD.replace("pkgrel=1", "pkgrel=2"),
])
def test_harmless(new):
    assert is_harmless(OLD, new)


@pytest.mark.parametrize("new", [
    pkgbuild(version="$(evil)"),
    pkgbuild(version="`evil`"),
    pkgbuild(version="1 evil"),
    pkgbuild(version="1;evil"),
    pkgbuild(version="1/../../evil"),
    pkgbuild(version="1.."),
    pkgbuild(version=""),
    pkgbuild(version="'1'"),
    pkgbuild(version="1 # comment"),
    pkgbuild(digest="SKIP"),
    pkgbuild(digest="b" * 32),
    pkgbuild(digest="b" * 63),
    pkgbuild(digest="$(evil)"),
    OLD.replace("SKIP", B),
    OLD.replace("pkgrel=1", "pkgrel=1\nepoch=1"),
    OLD.replace("example.org/$", "evil.example/$"),
    OLD.replace("\n", "\r\n"),
    OLD + "\n",
    OLD + "pkgver=2\n",
])
def test_not_harmless(new):
    assert not is_harmless(OLD, new)


def test_hash_outside_of_sums_is_not_harmless():
    old = OLD + f"_commit={A[:40]}\nsource+=('git+https://x#commit={A[:40]}')\n"
    assert not is_harmless(old, old.replace(f"_commit={A[:40]}", f"_commit={B[:40]}"))
    assert not is_harmless(old, old.replace(f"#commit={A[:40]}", f"#commit={B[:40]}"))


def test_placeholders_cannot_be_faked():
    with pytest.raises(Error, match="NUL"):
        is_harmless(OLD, OLD.replace(A, "\x0064\0"))


@pytest.mark.parametrize("old, new, expected", [
    ("1.9", "1.10", 1), ("1.0", "1.0.1", 1), ("1.0rc1", "1.0", 1), ("1.0", "1.0rc1", -1), ("1.0", "1.0", 0),
    ("1.01", "1.1", 0), ("1.a", "1.1", 1), ("1.1", "1.a", -1), ("2", "1.9", -1), ("1.0", "1_0", 0),
])
def test_vercmp(old, new, expected):
    assert vercmp(old, new) == expected
    assert vercmp(new, old) == -expected


@pytest.mark.parametrize("old, new, same", [
    ("1.2.3", "1.2.4", True),
    ("1.2.3", "1.3", True),
    ("9", "10", True),
    ("2025.01", "2026.12", True),
    ("17.0.1+12", "17.0.2+3", True),
    ("1.2.3", A[:40], False),
    ("1.2.3", "1234567", False),  # commit ids may consist of digits
    ("12", "1234567", False),
    ("1.2.3", "main", False),
    ("1.2.3", "1.2.3.r5.g1234567", False),
    ("1.2.3", "2024.1.1", False),
    ("1.2.3", "1.2.3+1", False),
])
def test_same_format(old, new, same):
    assert same_format(old, new) == same


@pytest.mark.parametrize("old, new, reason", [
    ("pkgver=1\npkgrel=1\n", "pkgver=1\npkgrel=2\n", "does not increase"),
    ("pkgver=$_v\npkgrel=1\n", "pkgver=$_v\npkgrel=2\n", "does not increase"),
    ("epoch=1\npkgver=1\n", "epoch=2\npkgver=2\n", "epoch"),
    ("pkgver=1\npkgver=1\n", "pkgver=2\npkgver=1\n", "more than once"),
])
def test_unacceptable_versions(old, new, reason):
    with pytest.raises(Rejected, match=reason):
        check_version(old, new)


def test_acceptable_versions():
    check_version("pkgver=2\npkgrel=3\n", "pkgver=3\npkgrel=1\n")


@pytest.mark.parametrize("url, changes", [
    ("https://github.com/me/foo.git", "https://github.com/me/foo/compare/1...2"),
    ("https://gitlab.archlinux.org/archlinux/packaging/packages/foo.git",
     "https://gitlab.archlinux.org/archlinux/packaging/packages/foo/-/compare/1...2"),
])
def test_link_to_the_changes(url, changes):
    assert Candidate("foo", "packages/foo/recipe", url, "1", "2").changes == changes
