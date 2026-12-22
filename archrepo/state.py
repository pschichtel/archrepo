"""What has been published. Stored as state.json next to the database."""

import json
from dataclasses import asdict, dataclass, field


@dataclass
class PackageFile:
    filename: str
    pkgname: str
    version: str
    sha256: str
    size: int


@dataclass
class Build:
    """The result of building one recipe."""

    name: str
    key: str
    srcinfo: str
    files: list[PackageFile]
    setup: str = ""  # only for failures, see plan.setup_hash

    @staticmethod
    def from_dict(data: dict) -> "Build":
        return Build(**{**data, "files": [PackageFile(**f) for f in data["files"]]})


@dataclass
class State:
    packages: dict[str, Build] = field(default_factory=dict)
    failed: dict[str, Build] = field(default_factory=dict)  # without files
    unreferenced: dict[str, float] = field(default_factory=dict)  # filename -> since

    @staticmethod
    def loads(text: str) -> "State":
        data = json.loads(text)
        return State(
            {name: Build.from_dict(b) for name, b in data["packages"].items()},
            {name: Build.from_dict(b) for name, b in data["failed"].items()},
            data["unreferenced"],
        )

    def dumps(self) -> str:
        return json.dumps(asdict(self), indent=1, sort_keys=True)

    def filenames(self) -> set[str]:
        return {f.filename for b in self.packages.values() for f in b.files}
