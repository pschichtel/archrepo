import subprocess
from pathlib import Path

import pytest

from archrepo.config import load_config

CONFIG = """\
repo: test
image: none
packager: me
architectures:
  x86_64: {runner: x86, index: "https://x86.example/$repo/$arch", repos: [core, extra]}
  aarch64: {runner: arm, index: "https://arm.example/$arch/$repo", repos: [core], packages: [foo]}
"""
PKGBUILD = "pkgname={name}\npkgver={version}\npkgrel=1\n"


class Repo:
    """A repository with fake recipes. .SRCINFO files are generated without a container."""

    def __init__(self, root: Path):
        self.root = root
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".gitignore").write_text("/.archrepo/\n")
        (root / "config.yaml").write_text(CONFIG)
        self.srcinfos: dict[str, str] = {}

    @property
    def config(self):
        return load_config(self.root, "x86_64")

    @property
    def arm(self):
        """The configuration for aarch64, which only has the package foo."""
        return load_config(self.root, "aarch64")

    def add(self, name: str, *lines: str, version: str = "1", settings: str = "", names=None) -> Path:
        recipe = self.root / "packages" / name / "recipe"
        recipe.mkdir(parents=True, exist_ok=True)
        (recipe / "PKGBUILD").write_text(PKGBUILD.format(name=name, version=version))
        if settings:
            (recipe.parent / "package.yaml").write_text(settings)
        base = [f"pkgbase = {name}", f"pkgver = {version}", "pkgrel = 1", *lines]
        self.srcinfos[name] = "\n".join([*base, *(f"pkgname = {n}" for n in names or [name])])
        return recipe

    def generate(self, recipes):
        return {r.name: self.srcinfos[r.name] for r in recipes}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)
