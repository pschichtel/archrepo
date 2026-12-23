"""Preparing recipes (copy, patch, rebuild suffix), build keys and .SRCINFO parsing."""

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, PackageConfig, load_package_config
from .util import Error, run, sha256

# Changes to these files do not affect the resulting package.
IGNORED = {".SRCINFO", ".gitignore", ".gitattributes", ".nvchecker.toml"}


def dep_name(dep: str) -> str:
    """'java-environment=25' -> 'java-environment'"""
    return re.split(r"[<>=]", dep, maxsplit=1)[0]


@dataclass
class Srcinfo:
    pkgbase: str = ""
    archs: set[str] = field(default_factory=set)  # of the recipe, split packages can differ
    version: str = ""
    names: list[str] = field(default_factory=list)
    provides: set[str] = field(default_factory=set)
    build_deps: set[str] = field(default_factory=set)
    check_deps: set[str] = field(default_factory=set)
    runtime_deps: set[str] = field(default_factory=set)
    sources: list[str] = field(default_factory=list)
    pgp_keys: list[str] = field(default_factory=list)

    @staticmethod
    def parse(text: str, arch: str = "x86_64") -> "Srcinfo":
        info = Srcinfo()
        base: dict[str, str] = {}
        for line in text.splitlines():
            key, separator, value = line.strip().partition(" = ")
            if not separator or key.startswith("#"):
                continue
            key = key.removesuffix(f"_{arch}")
            if key == "pkgbase":
                info.pkgbase = value
            elif key == "pkgname":
                info.names.append(value)
            elif key == "arch" and not info.names:
                info.archs.add(value)
            elif key in ("epoch", "pkgver", "pkgrel"):
                base[key] = value
            elif key == "provides":
                info.provides.add(dep_name(value))
            elif key == "makedepends":
                info.build_deps.add(dep_name(value))
            elif key == "checkdepends":
                info.check_deps.add(dep_name(value))
            elif key == "depends":
                info.runtime_deps.add(dep_name(value))
                # makepkg only installs dependencies declared for the whole recipe.
                if not info.names:
                    info.build_deps.add(dep_name(value))
            elif key == "source":
                info.sources.append(value)
            elif key == "validpgpkeys":
                info.pgp_keys.append(value)
        if not info.pkgbase or not info.names or "pkgver" not in base or "pkgrel" not in base:
            raise Error("incomplete .SRCINFO")
        epoch = f"{base['epoch']}:" if base.get("epoch", "0") != "0" else ""
        info.version = f"{epoch}{base['pkgver']}-{base['pkgrel']}"
        return info

    def supports(self, arch: str) -> bool:
        return bool(self.archs & {arch, "any"})


@dataclass
class Recipe:
    name: str
    config: PackageConfig
    path: Path  # prepared copy
    key: str
    srcinfo: str | None  # None if it has to be generated


def _tree_hash(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if relative in IGNORED or (path.is_dir() and not path.is_symlink()):
            continue
        if path.is_symlink():
            entry = ("link", os.readlink(path))
        else:
            entry = ("exec" if path.stat().st_mode & 0o100 else "file", sha256(path))
        digest.update(json.dumps([relative, *entry]).encode())
    return digest.hexdigest()


def _apply_rebuild(pkgbuild: Path, rebuild: int) -> None:
    text, count = re.subn(
        r"""^(pkgrel=)(["']?)([0-9]+)\2[ \t]*(#.*)?$""",
        rf"\g<1>\g<3>.{rebuild}",
        pkgbuild.read_text(),
        flags=re.MULTILINE,
    )
    if count != 1:
        raise Error("cannot apply 'rebuild': expected exactly one integer pkgrel= line in PKGBUILD")
    pkgbuild.write_text(text)


def copy_recipe(recipe: Path, dest: Path) -> None:
    """Copy the files known to git or not ignored, so leftovers of manual builds are not picked up."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    listed = run(["git", "-C", str(recipe), "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    for relative in sorted(set(filter(None, listed.split("\0")))):
        source, target = recipe / relative, dest / relative
        if not os.path.lexists(source):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            # Without metadata, reading that of links fails on some shared file systems.
            target.symlink_to(os.readlink(source))
        else:
            shutil.copy2(source, target)


def prepare(config: Config, name: str, dest: Path) -> Recipe:
    """Create the final recipe for a package in dest."""
    source = config.root / "packages" / name
    recipe = source / "recipe"
    settings = load_package_config(source)
    if unknown := set(settings.runner) - set(config.architectures):
        raise Error(f"{name}: package.yaml: runner for unknown architecture {', '.join(sorted(unknown))}")
    if not (recipe / "PKGBUILD").exists():
        raise Error(f"{name}: recipe/PKGBUILD is missing (submodule? run: git submodule update --init)")

    copy_recipe(recipe, dest)
    patches = sorted((source / "patches").glob("*.patch"))
    # Without the ceiling, git would find the surrounding repository and skip the files.
    env = os.environ | {"GIT_CEILING_DIRECTORIES": str(dest.resolve().parent)}
    for patch in patches:
        try:
            run(["git", "apply", "--whitespace=nowarn", str(patch.resolve())], cwd=dest, env=env)
        except Error as e:
            raise Error(f"{name}: {patch.name} does not apply: {e}") from e

    payload = [_tree_hash(dest), settings.build_settings()]
    if config.arch != "x86_64":  # the first architecture, its keys existed before there were others
        payload.append(config.arch)
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]

    if settings.rebuild:
        try:
            _apply_rebuild(dest / "PKGBUILD", settings.rebuild)
        except Error as e:
            raise Error(f"{name}: {e}") from e

    srcinfo = dest / ".SRCINFO"
    pristine = (recipe / ".git").exists() and not patches and not settings.rebuild
    text = srcinfo.read_text() if pristine and srcinfo.exists() else None
    return Recipe(name, settings, dest, key, text)
