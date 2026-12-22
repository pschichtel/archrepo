"""Small helpers shared by all modules."""

import hashlib
import subprocess
from pathlib import Path


class Error(Exception):
    """An expected problem that is reported without a traceback."""


def run(args: list[str], **kwargs) -> str:
    """Run a command and return its stdout. Raises Error with stderr on failure."""
    result = subprocess.run(args, text=True, capture_output=True, **kwargs)
    if result.returncode != 0:
        raise Error(f"`{' '.join(args[:4])}` failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()
