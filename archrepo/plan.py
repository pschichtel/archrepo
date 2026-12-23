"""Decides what has to be built, and in which order."""

import hashlib
import json
import shutil
import tarfile
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Config, PackageConfig, package_names, selected_packages
from .recipe import Recipe, Srcinfo, dep_name, prepare
from .state import State
from .util import Error

MAX_LEVELS = 4  # number of build jobs in .github/workflows/ci.yml

PUBLISHED = "published"  # nothing to do
REUSABLE = "reusable"  # built before, only needs publishing
FAILED = "failed"  # this exact recipe failed before
BUILD = "build"


@dataclass
class Item:
    name: str
    key: str
    status: str
    srcinfo: str
    deps: list[str] = field(default_factory=list)  # in-repo packages needed for the build
    level: int = 0
    error: str = ""  # known problem, the build is going to fail immediately
    setup: str = ""  # see setup_hash


@dataclass
class Plan:
    items: dict[str, Item]
    removed: list[str]

    def dumps(self) -> str:
        return json.dumps(asdict(self), indent=1)

    @staticmethod
    def loads(text: str) -> "Plan":
        data = json.loads(text)
        return Plan({n: Item(**i) for n, i in data["items"].items()}, data["removed"])

    def with_status(self, status: str) -> list[Item]:
        return [i for i in self.items.values() if i.status == status]


def setup_hash(config: Config, settings: PackageConfig) -> str:
    """Identifies how a package is built. Failures are worth a retry when this changes.

    Unlike the build key it does not cause rebuilds of packages which did build.
    """
    digest = hashlib.sha256()
    for module in ("build.py", "container.py"):
        digest.update((Path(__file__).parent / module).read_bytes())
    common = [config.image, config.architecture.mirror, config.maven_mirror]
    digest.update(json.dumps([common, asdict(settings)], sort_keys=True).encode())
    return digest.hexdigest()[:20]


def build_closures(infos: dict[str, Srcinfo], checks: dict[str, bool]) -> dict[str, list[str]]:
    """Per package, all in-repo packages which must be installable to build it."""
    providers: dict[str, set[str]] = {}
    for name, info in infos.items():
        for provided in {*info.names, *info.provides}:
            providers.setdefault(provided, set()).add(name)

    def resolve(name: str, deps: Iterable[str]) -> set[str]:
        result = set()
        for dep in deps:
            if dep in infos[name].names:
                continue
            candidates = providers.get(dep, set())
            exact = {c for c in candidates if dep in infos[c].names}
            result |= (exact or candidates) - {name}
        return result

    closures = {}
    for name, info in infos.items():
        seen: set[str] = set()
        direct = info.build_deps | (info.check_deps if checks[name] else set())
        todo = resolve(name, direct)
        while todo:
            dep = todo.pop()
            seen.add(dep)
            todo |= resolve(dep, infos[dep].runtime_deps) - seen
        if name in seen:
            raise Error(f"dependency cycle: {name} is needed to build itself")
        closures[name] = sorted(seen)
    return closures


def assign_levels(items: dict[str, Item]) -> None:
    """A package comes after those of its dependencies which are built as well."""
    waiting = {i.name: i for i in items.values() if i.status == BUILD}
    level = 0
    while waiting:
        ready = [i for i in waiting.values() if not any(d in waiting for d in i.deps)]
        if not ready:
            raise Error(f"dependency cycle between: {', '.join(sorted(waiting))}")
        for item in ready:
            item.level = level
        for item in ready:
            del waiting[item.name]
        level += 1


def official_packages(config: Config) -> set[str]:
    """Names and provides of all packages in the official repositories."""
    cache = config.work / "index"
    cache.mkdir(parents=True, exist_ok=True)
    names: set[str] = set()
    for repo in config.architecture.repos:
        path = cache / f"{repo}.db"
        if not path.exists() or time.time() - path.stat().st_mtime > 24 * 3600:
            base = config.architecture.index.replace("$repo", repo).replace("$arch", config.arch)
            url = f"{base}/{repo}.db"
            partial = path.with_suffix(".part")
            try:
                with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as f:
                    shutil.copyfileobj(response, f)
            except OSError as e:
                raise Error(f"cannot download {url}: {e}") from e
            partial.rename(path)
        with tarfile.open(path) as tar:
            for member in tar:
                # Arch Linux ARM keeps the provides in a separate file.
                if not member.name.endswith(("/desc", "/depends")):
                    continue
                section = ""
                for line in tar.extractfile(member).read().decode().splitlines():
                    if line.startswith("%"):
                        section = line
                    elif line and section in ("%NAME%", "%PROVIDES%"):
                        names.add(dep_name(line))
    return names


def _elsewhere(config: Config, missing: list[str], names: list[str]) -> str:
    """A hint if missing packages are part of this repository, but not for this architecture."""
    hints = []
    for other in sorted(set(package_names(config)) - set(names)):
        path = config.root / "packages" / other / "recipe" / ".SRCINFO"
        try:
            info = Srcinfo.parse(path.read_text(), config.arch)
        except (Error, OSError):
            continue
        if {*info.names, *info.provides} & set(missing):
            hints.append(other)
    if not hints:
        return ""
    return f" (add {', '.join(hints)} to the packages for {config.arch} in config.yaml?)"


def create_plan(
    config: Config,
    state: State,
    has_build: Callable[[str, str], bool],
    generate_srcinfo: Callable[[list[Recipe]], dict[str, str]],
    official: Callable[[], set[str]],
    selected: list[str] | None = None,
    retry_failed: bool = False,
) -> Plan:
    names = selected_packages(config)
    if unknown := set(selected or []) - set(package_names(config)):
        raise Error(f"unknown packages: {', '.join(sorted(unknown))}")
    if disabled := set(selected or []) - set(names):
        raise Error(f"not enabled for {config.arch} in config.yaml: {', '.join(sorted(disabled))}")

    recipes = {n: prepare(config, n, config.work / "recipes" / n) for n in names}
    for name, recipe in recipes.items():
        for known in (state.packages.get(name), state.failed.get(name)):
            if recipe.srcinfo is None and known and known.key == recipe.key:
                recipe.srcinfo = known.srcinfo
    if missing := [r for r in recipes.values() if r.srcinfo is None]:
        for name, text in generate_srcinfo(missing).items():
            recipes[name].srcinfo = text

    infos = {}
    for name, recipe in recipes.items():
        try:
            infos[name] = Srcinfo.parse(recipe.srcinfo, config.arch)
        except Error as e:
            raise Error(f"{name}: {e}") from e
        if infos[name].pkgbase != name:
            raise Error(f"packages/{name} must be named like its pkgbase '{infos[name].pkgbase}'")
    owners: dict[str, str] = {}
    for name, info in infos.items():
        for pkgname in info.names:
            if other := owners.get(pkgname):
                raise Error(f"both {other} and {name} build the package '{pkgname}'")
            owners[pkgname] = name

    closures = build_closures(infos, {n: r.config.check for n, r in recipes.items()})
    if selected:
        wanted = {*selected, *(d for n in selected for d in closures[n])}
    else:
        wanted = set(names)

    items = {}
    for name in sorted(wanted):
        recipe, published, failed = recipes[name], state.packages.get(name), state.failed.get(name)
        setup = setup_hash(config, recipe.config)
        failed_before = failed and (failed.key, failed.setup) == (recipe.key, setup)
        if published and published.key == recipe.key:
            status = PUBLISHED
        elif has_build(name, recipe.key):
            status = REUSABLE
        elif failed_before and not retry_failed and name not in (selected or []):
            status = FAILED
        else:
            status = BUILD
        items[name] = Item(name, recipe.key, status, recipe.srcinfo, closures[name], setup=setup)
        if status == BUILD and published:
            version = infos[name].version
            if any(f.version == version for f in published.files):
                items[name].error = (
                    f"version {version} is already published with different content, "
                    f"increase 'rebuild' in packages/{name}/package.yaml"
                )

    if building := [i for i in items.values() if i.status == BUILD]:
        available = official() | {p for i in infos.values() for p in (*i.names, *i.provides)}
        for item in building:
            info = infos[item.name]
            deps = info.build_deps | info.runtime_deps
            if recipes[item.name].config.check:
                deps |= info.check_deps
            if absent := sorted(d for d in deps if d not in available):
                item.error = item.error or (
                    f"dependencies are neither in this nor in the official repositories: {', '.join(absent)}"
                    + _elsewhere(config, absent, names)
                )
            for dep in item.deps:
                if items[dep].status == FAILED and dep not in state.packages:
                    item.error = item.error or f"dependency {dep} failed to build before"
    assign_levels(items)
    return Plan(items, [] if selected else sorted(set(state.packages) - set(names)))
