"""Builds a single recipe in a fresh container."""

import os
import re
import shutil
import tarfile
from pathlib import Path
from typing import BinaryIO

from .config import Config, PackageConfig
from .container import CommandFailed, Container
from .plan import BUILD, FAILED, PUBLISHED, Item, Plan
from .recipe import Recipe, Srcinfo
from .state import Build, PackageFile, State
from .storage import Storage, write_build
from .util import Error, sha256

CACHE = "/build/cache"  # saved after the build
TREE = "/build/cache/tree"  # makepkg's BUILDDIR if the build tree is cached
DEPS = "/build/deps"
INSTALL_DEPS_FAILED = 8  # makepkg's exit code
MAX_CACHE_SIZE = 8 * 1024**3  # larger caches are dropped, so the next build starts fresh

LANGUAGE_CACHES = {
    "ccache": {
        "CCACHE_DIR": f"{CACHE}/ccache",
        "CCACHE_MAXSIZE": "5G",
        "CCACHE_NOHASHDIR": "1",
        "CCACHE_BASEDIR": "/build",
    },
    "go": {"GOCACHE": f"{CACHE}/go/build", "GOMODCACHE": f"{CACHE}/go/mod"},
    "cargo": {"CARGO_HOME": f"{CACHE}/cargo"},
    "gradle": {},  # always set, see below
    "sbt": {},  # always set, see below
    "build-dir": {},
}


GRADLE_HOME = f"{CACHE}/gradle"
GRADLE_INIT = """\
def redirect = { repository ->
    if (repository instanceof MavenArtifactRepository
            && repository.url?.host in ['repo.maven.apache.org', 'repo1.maven.org']) {
        repository.url = '%s'
    }
}
beforeSettings { settings ->
    settings.pluginManagement.repositories.all(redirect)
    settings.dependencyResolutionManagement.repositories.all(redirect)
}
allprojects {
    buildscript.repositories.all(redirect)
    repositories.all(redirect)
}
"""

SBT_HOME = f"{CACHE}/sbt"
SBT_ENV = {
    "COURSIER_CACHE": f"{SBT_HOME}/coursier",
    "SBT_OPTS": f"-Dsbt.boot.directory={SBT_HOME}/boot -Dsbt.ivy.home={SBT_HOME}/ivy",
}


class BuildFailed(Error):
    """The recipe itself does not build. Trying again without a change is pointless."""


def asset_name(filename: str) -> str:
    """GitHub replaces special characters in names of release assets, so avoid them upfront."""
    return re.sub(r"[^A-Za-z0-9._-]", ".", filename)


def source_name(source: str) -> str:
    """Name of a source below SRCDEST, following makepkg's get_filename."""
    if "::" in source:
        return source.split("::", 1)[0]
    protocol = source.split("://", 1)[0] if "://" in source else ""
    if protocol.split("+")[0] in ("bzr", "fossil", "git", "hg", "svn"):
        name = source.split("#")[0].split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        return name.removesuffix(".git")
    return source.rsplit("/", 1)[-1]


def makepkg_conf(config: Config, settings: PackageConfig, cpus: int) -> str:
    tree = TREE if "build-dir" in settings.cache else "/build/tree"
    lines = [
        f"PACKAGER='{config.packager}'",
        f'MAKEFLAGS="-j{cpus}"',
        "PKGDEST=/packages",
        "PKGEXT=.pkg.tar.zst",  # Arch Linux ARM still uses xz
        f"SRCDEST={CACHE}/sources",
        f"BUILDDIR={tree}",
        "OPTIONS+=(!debug)",
    ]
    if "ccache" in settings.cache:
        lines.append("BUILDENV+=(ccache)")
    return "\n".join(lines) + "\n"


def read_pkginfo(path: Path) -> dict[str, str]:
    with tarfile.open(path) as tar:
        for member in tar:
            if member.name == ".PKGINFO":
                text = tar.extractfile(member).read().decode()
                pairs = (line.partition(" = ") for line in text.splitlines() if not line.startswith("#"))
                return {key: value for key, _, value in reversed(list(pairs))}
    raise Error(f"{path.name} is not a package")


def collect(directory: Path, item: Item) -> Build:
    """Rename the built packages, check them and describe them in build.json."""
    allowed = Srcinfo.parse(item.srcinfo).names
    files = []
    for path in sorted(directory.iterdir()):
        if not re.search(r"\.pkg\.tar(\.[a-z0-9]+)?$", path.name) or path.is_symlink():
            raise BuildFailed(f"unexpected build result {path.name}")
        info = read_pkginfo(path)
        if info["pkgname"] not in allowed:
            raise BuildFailed(f"recipe built the undeclared package {info['pkgname']}")
        target = path.with_name(asset_name(path.name))
        if target != path:
            if target.exists():
                raise BuildFailed(f"several files would be called {target.name}")
            path.rename(target)
        files.append(
            PackageFile(target.name, info["pkgname"], info["pkgver"], sha256(target), target.stat().st_size)
        )
    if not files:
        raise BuildFailed("no packages were built")
    build = Build(item.name, item.key, item.srcinfo, files)
    write_build(directory, build)
    return build


def check_filenames(build: Build, state: State) -> None:
    """Published files must never change, clients would see checksum errors."""
    known = state.filenames() | set(state.unreferenced)
    if clash := [f.filename for f in build.files if f.filename in known]:
        raise BuildFailed(
            f"{clash[0]} was already published with different content, "
            f"increase 'rebuild' in packages/{build.name}/package.yaml"
        )


def collect_deps(item: Item, plan: Plan, state: State, storage: Storage, dest: Path) -> None:
    dest.mkdir(parents=True)
    for dep in item.deps:
        planned = plan.items[dep]
        if planned.status not in (PUBLISHED, FAILED):
            if storage.fetch_build(dep, planned.key, dest) is None:
                raise Error(f"dependency {dep} was not built")
        elif dep in state.packages:
            storage.fetch_published(state.packages[dep], dest)
        else:
            raise Error(f"dependency {dep} is not available")
    (dest / "build.json").unlink(missing_ok=True)


def _prepare(c: Container, config: Config, settings: PackageConfig, cpus: int, deps: Path) -> None:
    c.write("/etc/makepkg.conf.d/zz-archrepo.conf", makepkg_conf(config, settings, cpus))
    if mirror := config.architecture.mirror:
        c.write("/etc/pacman.d/mirrorlist", f"Server = {mirror}\n")
    caches = ("sources", "ccache", "go", "cargo", "gradle", "gradle/init.d", "sbt")
    dirs = ["/build/tree", TREE, *(f"{CACHE}/{name}" for name in caches)]
    c.run('install -d -o builder -g builder "$@"', *dirs)
    init = f"{GRADLE_HOME}/init.d/archrepo.gradle"
    c.run('rm -f "$1"', init)
    if config.maven_mirror:
        c.write(init, GRADLE_INIT % config.maven_mirror)
        mirror = config.maven_mirror.rstrip("/")
        # The first file is for sbt itself, the second one for what it downloads.
        c.write("/build/sbt-repositories", f"[repositories]\nlocal\ncentral: {mirror}/\n")
        c.write("/build/coursier-mirrors", f"central.from=https://repo1.maven.org/maven2\ncentral.to={mirror}\n")
    # Keep downloaded packages in the cache, too.
    c.run(f"mkdir -p {CACHE}/pacman && sed -i '/^\\[options\\]/a CacheDir = {CACHE}/pacman/' /etc/pacman.conf")
    if any(deps.iterdir()):
        c.put(deps, DEPS)
        c.run(f"cd {DEPS} && repo-add -q archrepo-deps.db.tar.gz *.pkg.tar.*")
        entry = f"[archrepo-deps]\\nSigLevel = Optional TrustAll\\nServer = file://{DEPS}\\n"
        c.run(f"sed -i '0,/^\\[core\\]/s|^\\[core\\]|{entry}\\n[core]|' /etc/pacman.conf")
    c.run("pacman -Syu --noconfirm --noprogressbar", tries=3)
    packages = [*settings.install, *(["ccache"] if "ccache" in settings.cache else [])]
    if packages:
        c.run('pacman -S --needed --noconfirm --noprogressbar "$@"', *packages, tries=3)
    for command in settings.setup:
        c.run(command)


def _import_keys(c: Container, info: Srcinfo) -> None:
    signed = any(re.search(r"\.(sig|asc|sign)$|\?signed", s) for s in info.sources)
    c.run(
        "cd /build/recipe; shopt -s nullglob; "
        'for file in keys/pgp/*.asc; do gpg --import "$file"; done; '
        'for key in "$@"; do '
        'gpg --list-keys "$key" &>/dev/null || gpg --keyserver hkps://keyserver.ubuntu.com --recv-keys "$key" '
        '|| echo "warning: cannot fetch key $key"; done',
        *(info.pgp_keys if signed else []),
        user="builder",
    )


def _save_cache(c: Container, settings: PackageConfig, info: Srcinfo, target: Path) -> None:
    keep = {"sources", "pacman", *(n for n in settings.cache if n != "build-dir")}
    if "build-dir" in settings.cache:
        keep.add("tree")
    # Only keep the packages which are installed now, i.e. were needed by this build.
    c.run(
        f"cd {CACHE}; "
        'for dir in *; do [[ " $* " == *" $dir "* ]] || rm -rf "$dir"; done; '
        "declare -A installed; "
        'while read -r name version; do installed["$name-$version"]=1; done < <(pacman -Q); '
        "shopt -s nullglob; "
        'for file in pacman/*; do name="${file#pacman/}"; name="${name%%.pkg.tar*}"; '
        '[[ -f "$file" && -n "${installed["${name%-*}"]:-}" ]] || rm -rf "$file"; done',
        *sorted(keep),
    )
    c.run(
        f'cd {CACHE}/sources; shopt -s nullglob; for file in *; do '
        'for name in "$@"; do [[ "$file" != "$name" ]] || continue 2; done; rm -rf "$file"; done',
        *map(source_name, info.sources),
    )
    c.save_archive(CACHE, target)
    if target.stat().st_size > MAX_CACHE_SIZE:
        print(f"cache is too large ({target.stat().st_size} bytes), dropping it")
        target.unlink()


def build(
    config: Config,
    settings: PackageConfig,
    item: Item,
    plan: Plan,
    state: State,
    storage: Storage,
    recipe: Path,
    log: BinaryIO | None = None,
    cpus: int | None = None,
) -> Build:
    """Build an item and hand the result to the storage."""
    if item.status != BUILD:
        raise Error(f"nothing to build, status is '{item.status}'")
    if item.error:
        raise Error(item.error)
    info = Srcinfo.parse(item.srcinfo, config.arch)
    work = config.work / "tmp" / item.name
    shutil.rmtree(work, ignore_errors=True)
    result = work / "packages"
    cpus = cpus or os.cpu_count() or 1
    env = {k: v for name in settings.cache for k, v in LANGUAGE_CACHES[name].items()}
    # These tools ignore MAKEFLAGS.
    env |= {"CARGO_BUILD_JOBS": str(cpus), "CMAKE_BUILD_PARALLEL_LEVEL": str(cpus)}
    env |= {"GRADLE_USER_HOME": GRADLE_HOME, **SBT_ENV}
    if config.maven_mirror:
        env["SBT_OPTS"] += " -Dsbt.repository.config=/build/sbt-repositories"
        env["COURSIER_MIRRORS"] = "/build/coursier-mirrors"
    try:
        collect_deps(item, plan, state, storage, work / "deps")
        with Container(config.image, config.arch, log) as c:
            c.run(f"install -d -o builder -g builder /build {CACHE}")
            if cache := storage.fetch_cache(item.name):
                try:
                    c.restore_archive(cache, CACHE)
                except Error as e:
                    print(f"{item.name}: {e}, building without it")
                    c.run(f"rm -rf {CACHE}/*")
            _prepare(c, config, settings, cpus, work / "deps")
            c.put(recipe, "/build/recipe", user="builder")
            _import_keys(c, info)
            common = ["--noconfirm"] if info.supports(config.arch) else ["--noconfirm", "--ignorearch"]
            c.run('cd /build/recipe && makepkg --verifysource "$@"', *common, user="builder", env=env, tries=2)
            args = [*common, "--syncdeps", "--noprogressbar"]
            args.append("--check" if settings.check else "--nocheck")
            if "build-dir" not in settings.cache:
                args.append("--cleanbuild")
            try:
                c.run(
                    'cd /build/recipe && makepkg "$@"', *args,
                    user="builder", env=env, timeout=settings.timeout_minutes * 60,
                )
            except CommandFailed as e:
                if e.returncode == INSTALL_DEPS_FAILED:
                    raise Error("dependencies could not be installed") from e
                raise BuildFailed(f"makepkg failed with exit code {e.returncode}") from e
            finally:
                try:
                    _save_cache(c, settings, info, storage.cache_target(item.name))
                except Error as e:
                    print(f"{item.name}: {e}")  # must not hide the result of the build
            c.get("/packages", result)
        finished = collect(result, item)
        check_filenames(finished, state)
        storage.save_build(finished, result)
        return finished
    except BuildFailed:
        storage.save_failure(item.name, item.key)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def generate_srcinfo(config: Config, recipes: list[Recipe]) -> dict[str, str]:
    """Evaluate PKGBUILDs whose .SRCINFO is missing or outdated, without network access."""
    result = {}
    with Container(config.image, config.arch, network=False) as c:
        for recipe in recipes:
            path = f"/tmp/recipes/{recipe.name}"
            c.put(recipe.path, path, user="builder")
            try:
                result[recipe.name] = c.output(f"cd '{path}' && makepkg --ignorearch --printsrcinfo", user="builder")
            except CommandFailed as e:
                raise Error(f"{recipe.name}: cannot evaluate PKGBUILD: {e}") from e
    return result
