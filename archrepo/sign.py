"""GPG signatures. Keys never enter a container."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .util import Error, run


class Signer:
    """Signs with the armored key in $SIGNING_KEY or a key from the user's own keyring."""

    def __init__(self, key: str | None = None):
        self.key = key
        self.home: str | None = None

    @staticmethod
    def create(key: str | None) -> "Signer | None":
        return Signer(key) if key or os.environ.get("SIGNING_KEY") else None

    def __enter__(self) -> "Signer":
        if self.key is None:
            self.home = tempfile.mkdtemp(prefix="archrepo-gpg-")
            try:
                self._gpg("--import", input=os.environ["SIGNING_KEY"])
                listing = self._gpg("--list-secret-keys", "--with-colons")
                self.key = next(l.split(":")[9] for l in listing.splitlines() if l.startswith("fpr:"))
            except (Error, StopIteration) as e:
                self.__exit__()
                raise Error(f"cannot use SIGNING_KEY: {e}") from e
        return self

    def __exit__(self, *_) -> None:
        if self.home:
            subprocess.run(["gpgconf", "--homedir", self.home, "--kill", "all"], capture_output=True)
            shutil.rmtree(self.home, ignore_errors=True)

    def _gpg(self, *args: str, **kwargs) -> str:
        home = ["--homedir", self.home] if self.home else []
        return run(["gpg", *home, "--batch", "--yes", "--quiet", *args], **kwargs)

    def sign(self, path: Path) -> None:
        self._gpg("--local-user", self.key, "--output", f"{path}.sig", "--detach-sign", str(path))

    def export(self, path: Path) -> None:
        self._gpg("--output", str(path), "--export", self.key)
