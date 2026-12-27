"""Where builds, caches and the finished repository are kept."""

import json
import os
import shutil
from abc import ABC, abstractmethod
from dataclasses import asdict
from pathlib import Path

from .config import Config
from .state import Build, State


def link_or_copy(source: Path, dest: Path) -> None:
    dest.unlink(missing_ok=True)
    try:
        os.link(source, dest)
    except OSError:
        shutil.copy2(source, dest)


def write_build(directory: Path, build: Build) -> None:
    (directory / "build.json").write_text(json.dumps(asdict(build), indent=1))


def read_build(directory: Path) -> Build:
    return Build.from_dict(json.loads((directory / "build.json").read_text()))


class Storage(ABC):
    @abstractmethod
    def load_state(self, arch: str | None = None) -> State:
        """What is published for an architecture, by default the selected one."""

    @abstractmethod
    def has_build(self, name: str, key: str) -> bool: ...

    @abstractmethod
    def fetch_build(self, name: str, key: str, dest: Path) -> Build | None:
        """Copy a finished build, consisting of package files and build.json, to dest."""

    @abstractmethod
    def save_build(self, build: Build, directory: Path) -> None: ...

    @abstractmethod
    def save_failure(self, name: str, key: str) -> None: ...

    @abstractmethod
    def has_failure(self, name: str, key: str) -> bool:
        """Whether the build failed in the current run."""

    @abstractmethod
    def fetch_cache(self, name: str) -> Path | None: ...

    @abstractmethod
    def cache_target(self, name: str) -> Path:
        """Where the new cache archive has to be written."""

    @abstractmethod
    def fetch_published(self, build: Build, dest: Path) -> None:
        """Copy published package files to dest."""

    @abstractmethod
    def fetch_metadata(self, dest: Path) -> None:
        """Copy the published databases, if any, to dest."""

    @abstractmethod
    def delete_packages(self, names: list[str]) -> list[str]:
        """Delete published package files and their signatures. Returns those which are gone."""

    @abstractmethod
    def publish(self, packages: Path, site: Path, state: State) -> None:
        """Publish new package files first, then the site."""

    def unsigned_packages(self, state: State) -> list[Path]:
        """Published files without signature, which can be signed in place."""
        return []


class LocalStorage(Storage):
    """Everything below .archrepo/, with a repository usable through a file:// URL."""

    def __init__(self, config: Config):
        self.config = config
        self.builds = config.work / "builds"
        self.caches = config.work / "cache"
        self.site = config.site
        self.packages = self.site / config.arch
        self.failures: set[tuple[str, str]] = set()

    def load_state(self, arch: str | None = None) -> State:
        path = self.site / (arch or self.config.arch) / "state.json"
        return State.loads(path.read_text()) if path.exists() else State()

    def has_build(self, name: str, key: str) -> bool:
        return (self.builds / name / key / "build.json").exists()

    def fetch_build(self, name: str, key: str, dest: Path) -> Build | None:
        if not self.has_build(name, key):
            return None
        source = self.builds / name / key
        build = read_build(source)
        dest.mkdir(parents=True, exist_ok=True)
        for file in build.files:
            link_or_copy(source / file.filename, dest / file.filename)
        return build

    def save_build(self, build: Build, directory: Path) -> None:
        shutil.rmtree(self.builds / build.name, ignore_errors=True)
        target = self.builds / build.name / build.key
        target.parent.mkdir(parents=True)
        shutil.move(directory, target)

    def save_failure(self, name: str, key: str) -> None:
        self.failures.add((name, key))

    def has_failure(self, name: str, key: str) -> bool:
        return (name, key) in self.failures

    def fetch_cache(self, name: str) -> Path | None:
        path = self.cache_target(name)
        return path if path.exists() else None

    def cache_target(self, name: str) -> Path:
        self.caches.mkdir(parents=True, exist_ok=True)
        return self.caches / f"{name}.tar.zst"

    def fetch_published(self, build: Build, dest: Path) -> None:
        for file in build.files:
            link_or_copy(self.packages / file.filename, dest / file.filename)

    def fetch_metadata(self, dest: Path) -> None:
        for kind in ("db", "files"):
            path = self.packages / f"{self.config.repo}.{kind}"
            if path.exists():
                shutil.copy2(path, dest / path.name)

    def unsigned_packages(self, state: State) -> list[Path]:
        paths = [self.packages / name for name in state.filenames()]
        return [p for p in paths if p.exists() and not p.with_name(f"{p.name}.sig").exists()]

    def delete_packages(self, names: list[str]) -> list[str]:
        for name in names:
            (self.packages / name).unlink(missing_ok=True)
            (self.packages / f"{name}.sig").unlink(missing_ok=True)
        return names

    def publish(self, packages: Path, site: Path, state: State) -> None:
        self.packages.mkdir(parents=True, exist_ok=True)
        for source, target in ((packages, self.packages), (site, self.site)):
            for path in sorted(p for p in source.rglob("*") if p.is_file()):
                dest = target / path.relative_to(source)
                dest.parent.mkdir(parents=True, exist_ok=True)
                partial = dest.with_name(f".{dest.name}.part")
                shutil.move(path, partial)
                partial.replace(dest)
        for name, build in state.packages.items():
            shutil.rmtree(self.builds / name / build.key, ignore_errors=True)
