"""Loading and validation of config.yaml and package.yaml."""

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
    runner: str = "ubuntu-latest"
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
class Config:
    root: Path
    repo: str
    image: str
    packager: str
    arch: str = "x86_64"
    mirror: str | None = None
    maven_mirror: str | None = None
    packages_url: str = ""
    metadata_url: str = ""

    @property
    def work(self) -> Path:
        return self.root / ".archrepo"


def _load(path: Path, cls, **extra):
    try:
        data = yaml.safe_load(path.read_text()) if path.exists() else None
    except yaml.YAMLError as e:
        raise Error(f"{path}: {e}") from e
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise Error(f"{path}: expected a mapping")
    known = {f.name: f.type for f in fields(cls) if f.name not in extra}
    for key, value in data.items():
        if key not in known:
            raise Error(f"{path}: unknown field '{key}' (known: {', '.join(known)})")
        expected = known[key]
        if expected == list[str]:
            valid = isinstance(value, list) and all(isinstance(v, str) for v in value)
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


def load_config(root: Path) -> Config:
    path = root / "config.yaml"
    if not path.exists():
        raise Error(f"{path} not found")
    config = _load(path, Config, root=root)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", config.repo) or config.repo == "local":
        raise Error(f"{path}: invalid repo name '{config.repo}'")
    return config


def load_package_config(directory: Path) -> PackageConfig:
    path = directory / "package.yaml"
    config = _load(path, PackageConfig)
    if unknown := set(config.cache) - set(CACHES):
        raise Error(f"{path}: unknown cache {sorted(unknown)} (known: {', '.join(CACHES)})")
    if config.rebuild < 0:
        raise Error(f"{path}: rebuild must not be negative")
    if not 1 <= config.timeout_minutes <= MAX_TIMEOUT:
        raise Error(f"{path}: timeout_minutes must be between 1 and {MAX_TIMEOUT}")
    return config


def package_names(config: Config) -> list[str]:
    base = config.root / "packages"
    names = sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []
    for name in names:
        if not NAME.fullmatch(name):
            raise Error(f"packages/{name}: not a valid package name")
    return names
