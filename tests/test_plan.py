import io
import tarfile

import pytest

from archrepo.build import BuildFailed, check_filenames
from archrepo.plan import BUILD, FAILED, PUBLISHED, REUSABLE, Plan, create_plan, official_packages
from archrepo.state import Build, PackageFile, State
from archrepo.util import Error


def plan(repo, state=None, built=(), official=("glibc",), config=None, **kwargs):
    return create_plan(config or repo.config, state or State(), lambda name, key: name in built,
                       repo.generate, lambda: set(official), **kwargs)


def published(repo, *names, state=None):
    state = state or State()
    for name, item in plan(repo).items.items():
        if name in names:
            file = PackageFile(f"{name}-1-1-any.pkg.tar.zst", name, "1-1", "", 1)
            state.packages[name] = Build(name, item.key, item.srcinfo, [file])
    return state


def failed(repo, name):
    item = plan(repo).items[name]
    return State(failed={name: Build(name, item.key, item.srcinfo, [], item.setup)})


def test_levels_follow_dependencies(repo):
    repo.add("app", "makedepends = lib>=2", "depends = glibc")
    repo.add("lib", "makedepends = tool-bin")
    repo.add("tool", names=["tool", "tool-bin"])
    repo.add("other")
    items = plan(repo).items
    assert {n: i.level for n, i in items.items()} == {"app": 2, "lib": 1, "tool": 0, "other": 0}


def test_published_dependencies_do_not_delay(repo):
    repo.add("app", "makedepends = lib")
    repo.add("lib")
    items = plan(repo, published(repo, "lib")).items
    assert (items["lib"].status, items["app"].status, items["app"].level) == (PUBLISHED, BUILD, 0)


def test_runtime_dependencies_of_dependencies_are_needed(repo):
    repo.add("app", "makedepends = lib")
    repo.add("lib")
    repo.srcinfos["lib"] += "\ndepends = base-lib"
    repo.add("base-lib")
    items = plan(repo).items
    assert items["app"].deps == ["base-lib", "lib"]
    # Not needed to build lib itself.
    assert items["lib"].deps == []


def test_provides(repo):
    repo.add("app", "makedepends = java-openjfx=25")
    repo.add("jfx")
    repo.srcinfos["jfx"] += "\nprovides = java-openjfx=25"
    assert plan(repo).items["app"].deps == ["jfx"]


def test_cycle(repo):
    repo.add("a", "makedepends = b")
    repo.add("b", "makedepends = a")
    with pytest.raises(Error, match="cycle"):
        plan(repo)


def test_nothing_to_do_needs_no_index_or_container(repo):
    repo.add("foo")
    state = published(repo, "foo")

    def fail(*_):
        raise AssertionError("must not be called")

    result = create_plan(repo.config, state, fail, fail, fail)
    assert result.items["foo"].status == PUBLISHED
    result = create_plan(repo.config, failed(repo, "foo"), lambda *_: False, fail, fail)
    assert result.items["foo"].status == FAILED


def test_reusable(repo):
    repo.add("foo")
    assert plan(repo, built=["foo"]).items["foo"].status == REUSABLE


def test_failed_builds_are_only_retried_on_request_or_change(repo):
    recipe = repo.add("foo")
    state = failed(repo, "foo")
    assert plan(repo, state).items["foo"].status == FAILED
    assert plan(repo, state, retry_failed=True).items["foo"].status == BUILD
    assert plan(repo, state, selected=["foo"]).items["foo"].status == BUILD
    (recipe / "fix").touch()
    assert plan(repo, state).items["foo"].status == BUILD


def test_failed_builds_are_retried_when_the_setup_changes(repo):
    recipe = repo.add("foo")
    state = failed(repo, "foo")
    (recipe.parent / "package.yaml").write_text("cache: [gradle]")
    assert plan(repo, state).items["foo"].status == BUILD
    # Packages that did build are not affected.
    assert plan(repo, published(repo, "foo")).items["foo"].status == PUBLISHED
    (recipe.parent / "package.yaml").write_text("cache: [go]")
    assert plan(repo, published(repo, "foo")).items["foo"].status == PUBLISHED


def test_dependency_that_failed_before(repo):
    repo.add("app", "makedepends = lib")
    repo.add("lib")
    state = failed(repo, "lib")
    assert "lib failed" in plan(repo, state).items["app"].error


def test_change_without_new_version_is_rejected(repo):
    recipe = repo.add("foo")
    state = published(repo, "foo")
    (recipe / "extra").touch()
    assert "increase 'rebuild'" in plan(repo, state).items["foo"].error


def test_unknown_dependency(repo):
    repo.add("foo", "depends = java25-openjfx", "checkdepends = nope", settings="check: false")
    error = plan(repo).items["foo"].error
    assert "java25-openjfx" in error and "nope" not in error


def test_selection_includes_dependencies_and_removes_nothing(repo):
    repo.add("app", "makedepends = lib")
    repo.add("lib")
    repo.add("other")
    state = State(packages={"gone": Build("gone", "", "", [])})
    result = plan(repo, state, selected=["app"])
    assert set(result.items) == {"app", "lib"} and result.removed == []
    assert plan(repo, state).removed == ["gone"]


def test_folder_must_match_pkgbase(repo):
    repo.add("foo")
    repo.srcinfos["foo"] = repo.srcinfos["foo"].replace("pkgbase = foo", "pkgbase = bar")
    with pytest.raises(Error, match="'bar'"):
        plan(repo)


def test_published_filenames_are_immutable(repo):
    repo.add("foo")
    state = published(repo, "foo")
    build = state.packages["foo"]
    with pytest.raises(BuildFailed, match="already published"):
        check_filenames(build, state)
    with pytest.raises(BuildFailed):
        check_filenames(build, State(unreferenced={build.files[0].filename: 0}))
    check_filenames(build, State())


def test_serialization(repo):
    repo.add("foo")
    state = published(repo, "foo")
    assert State.loads(state.dumps()) == state
    original = plan(repo)
    assert Plan.loads(original.dumps()) == original


def test_only_selected_packages_are_planned(repo):
    repo.add("foo")
    repo.add("bar")
    assert set(plan(repo).items) == {"foo", "bar"}
    assert set(plan(repo, config=repo.arm).items) == {"foo"}
    with pytest.raises(Error, match="not enabled for aarch64"):
        plan(repo, config=repo.arm, selected=["bar"])


def test_selecting_an_unknown_package(repo):
    repo.add("bar")
    with pytest.raises(Error, match="unknown packages for aarch64: foo"):
        plan(repo, config=repo.arm)


def exclude(repo, arch, *names):
    path = repo.root / "config.yaml"
    path.write_text(path.read_text().replace(f"{arch}: {{", f"{arch}: {{exclude: [{', '.join(names)}], "))


def test_excluded_packages_are_not_planned(repo):
    repo.add("foo")
    repo.add("bar")
    exclude(repo, "x86_64", "foo")
    state = State(packages={"foo": Build("foo", "", "", [])})
    result = plan(repo, state)
    assert (set(result.items), result.removed) == ({"bar"}, ["foo"])
    assert set(plan(repo, config=repo.arm).items) == {"foo"}
    with pytest.raises(Error, match="not enabled for x86_64"):
        plan(repo, selected=["foo"])


def test_exclude_wins_over_packages(repo):
    repo.add("foo")
    exclude(repo, "aarch64", "foo")
    assert plan(repo, config=repo.arm).items == {}


def test_excluding_an_unknown_package(repo):
    repo.add("foo")
    exclude(repo, "x86_64", "bar")
    with pytest.raises(Error, match="unknown packages for x86_64: bar"):
        plan(repo)


def test_deselected_packages_are_removed_from_one_architecture(repo):
    repo.add("foo")
    repo.add("bar")
    state = State(packages={"bar": Build("bar", "", "", [])})
    assert plan(repo, state, config=repo.arm).removed == ["bar"]
    assert plan(repo, state).removed == []


def test_dependency_that_is_not_selected(repo):
    repo.add("foo", "makedepends = bar-bin")
    recipe = repo.add("bar", names=["bar", "bar-bin"])
    (recipe / ".SRCINFO").write_text(repo.srcinfos["bar"])
    assert plan(repo).items["foo"].error == ""
    assert "enable bar for aarch64" in plan(repo, config=repo.arm).items["foo"].error


def test_official_packages_with_separate_depends_file(repo, monkeypatch):
    """Arch Linux ARM's format."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, text in (("desc", "%NAME%\nrust\n"), ("depends", "%DEPENDS%\ngcc\n\n%PROVIDES%\ncargo=1\n")):
            info = tarfile.TarInfo(f"rust-1-1/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    urls = []

    def urlopen(url, timeout):
        urls.append(url)
        return io.BytesIO(data.getvalue())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert official_packages(repo.arm) == {"rust", "cargo"}
    assert urls == ["https://arm.example/aarch64/core/core.db"]
