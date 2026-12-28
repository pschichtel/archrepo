"""Loading and validation of config.yaml and package.yaml."""

import platform
import re
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

from .util import Error

CACHES = ("ccache", "go", "cargo", "gradle", "sbt", "build-dir")
MAX_TIMEOUT = 330  # leaves time to save caches within GitHub's 6 hour job limit
NAME = re.compile(r"[a-z0-9@_+][a-z0-9@._+-]*")


@dataclass(frozen=True)
class PackageConfig:
    install: list[str] = field(default_factory=list)
    setup: list[str] = field(default_factory=list)
    check: bool = True
    rebuild: int = 0
    cache: list[str] = field(default_factory=list)
    free_disk: bool = False
    runner: dict[str, str] = field(default_factory=dict)  # by architecture
    timeout_minutes: int = 120

    def build_settings(self) -> dict:
        """The settings that influence the resulting package, without defaults."""
        default = PackageConfig()
        return {
            name: getattr(self, name)
            for name in ("install", "setup", "check", "rebuild")
            if getattr(self, name) != getattr(default, name)
        }


@dataclass(frozen=True)
class Architecture:
    runner: str  # GitHub runner label
    index: str  # where to look up which official packages exist
    repos: list[str]  # the official repositories
    mirror: str | None = None
    packages: list[str] | None = None  # None means all
    exclude: list[str] = field(default_factory=list)  # removed from packages


@dataclass(frozen=True)
class Config:
    root: Path
    arch: str  # the selected one
    architectures: dict[str, Architecture]
    repo: str
    image: str
    packager: str
    maven_mirror: str | None = None
    packages_url: str = ""
    metadata_url: str = ""

    @property
    def architecture(self) -> Architecture:
        return self.architectures[self.arch]

    @property
    def work(self) -> Path:
        """Files of the selected architecture."""
        return self.root / ".archrepo" / self.arch

    @property
    def site(self) -> Path:
        """The local repository, with one folder per architecture."""
        return self.root / ".archrepo" / "repo"


def _read(path: Path):
    try:
        data = yaml.safe_load(path.read_text()) if path.exists() else None
    except yaml.YAMLError as e:
        raise Error(f"{path}: {e}") from e
    return {} if data is None else data


def _parse(path: Path | str, data, cls, **extra):
    if not isinstance(data, dict):
        raise Error(f"{path}: expected a mapping")
    known = {f.name: f.type for f in fields(cls) if f.name not in extra}
    for key, value in data.items():
        if key not in known:
            raise Error(f"{path}: unknown field '{key}' (known: {', '.join(known)})")
        expected = known[key]
        if expected in (list[str], list[str] | None):
            valid = isinstance(value, list) and all(isinstance(v, str) for v in value)
            valid = valid or (value is None and expected != list[str])
        elif expected == dict[str, str]:
            valid = isinstance(value, dict) and all(isinstance(v, str) for pair in value.items() for v in pair)
        elif expected is int:
            valid = isinstance(value, int) and not isinstance(value, bool)
        else:
            valid = isinstance(value, expected)
        if not valid:
            raise Error(f"{path}: field '{key}' has the wrong type")
    try:
        return cls(**data, **extra)
    except TypeError as e:
        raise Error(f"{path}: {e}") from e


def load_config(root: Path, arch: str | None = None) -> Config:
    """Load the configuration for an architecture, by default the one of this machine."""
    path = root / "config.yaml"
    if not path.exists():
        raise Error(f"{path} not found")
    data = _read(path)
    entries = data.pop("architectures", None) if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise Error(f"{path}: 'architectures' must be a mapping with at least one entry")
    architectures = {
        str(name): _parse(f"{path}: architectures.{name}", entry, Architecture) for name, entry in entries.items()
    }
    arch = arch or platform.machine()
    if arch not in architectures:
        raise Error(f"{path}: architecture '{arch}' is not configured (known: {', '.join(architectures)})")
    config = _parse(path, data, Config, root=root, arch=arch, architectures=architectures)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", config.repo) or config.repo == "local":
        raise Error(f"{path}: invalid repo name '{config.repo}'")
    return config


def load_package_config(directory: Path) -> PackageConfig:
    path = directory / "package.yaml"
    config = _parse(path, _read(path), PackageConfig)
    if unknown := set(config.cache) - set(CACHES):
        raise Error(f"{path}: unknown cache {sorted(unknown)} (known: {', '.join(CACHES)})")
    if config.rebuild < 0:
        raise Error(f"{path}: rebuild must not be negative")
    if not 1 <= config.timeout_minutes <= MAX_TIMEOUT:
        raise Error(f"{path}: timeout_minutes must be between 1 and {MAX_TIMEOUT}")
    return config


def set_rebuild(directory: Path, value: int) -> None:
    """Change 'rebuild' in package.yaml, but keep everything else, including comments."""
    path = directory / "package.yaml"
    before = path.read_text() if path.exists() else ""
    text = re.sub(r"^rebuild:.*(\n|\Z)", "", before, flags=re.MULTILINE)
    if value:
        text = f"{text.rstrip()}\nrebuild: {value}\n".lstrip()
    if text.strip():
        path.write_text(text)
    else:
        path.unlink(missing_ok=True)
    try:
        valid = load_package_config(directory).rebuild == value
    except Error:
        valid = False
    if not valid:
        path.write_text(before)
        raise Error(f"{path}: cannot change 'rebuild'")


def package_names(config: Config) -> list[str]:
    base = config.root / "packages"
    names = sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []
    for name in names:
        if not NAME.fullmatch(name):
            raise Error(f"packages/{name}: not a valid package name")
    return names


def selected_packages(config: Config) -> list[str]:
    """The packages which are built for the selected architecture."""
    names = package_names(config)
    selected = config.architecture.packages
    if selected is None:
        selected = names
    excluded = config.architecture.exclude
    if unknown := {*selected, *excluded} - set(names):
        raise Error(f"config.yaml: unknown packages for {config.arch}: {', '.join(sorted(unknown))}")
    return sorted(set(selected) - set(excluded))
