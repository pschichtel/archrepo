"""Storage on GitHub: artifacts for builds and caches, a release for packages, Pages for the rest.

Artifacts can only be uploaded by actions/upload-artifact. Everything meant for upload is put
into .archrepo/<arch>/upload/{build,failure,cache}, which the workflow turns into artifacts.
"""

import json
import os
import shutil
import subprocess
import time
import urllib.parse
import zipfile
from pathlib import Path

from .config import Config
from .state import Build, State
from .storage import Storage, read_build
from .util import Error, run

MAX_ASSETS = 1000
MAX_ASSET_SIZE = 2 * 1024**3 - 1
PAGES = "gh-pages"


def _artifact(kind: str, arch: str, *parts: str) -> str:
    # "@" cannot be mistaken for a part of a package name here. x86_64 came first and has no marker.
    return "-".join([kind if arch == "x86_64" else f"{kind}@{arch}", *parts])


def build_artifact(arch: str, name: str, key: str) -> str:
    return _artifact("pkg", arch, name, key)


def failure_artifact(arch: str, name: str, key: str) -> str:
    return _artifact("failed", arch, name, key)


def cache_artifact(arch: str, name: str) -> str:
    return _artifact("cache", arch, name)


class GitHubStorage(Storage):
    def __init__(self, config: Config):
        self.config = config
        self.repository = os.environ["GITHUB_REPOSITORY"]
        self.run_id = int(os.environ["GITHUB_RUN_ID"])
        self.server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        self.tag = config.arch
        self.upload = config.work / "upload"
        self.pages = config.work / "pages"
        self.pages_loaded = False
        self.pages_commit = ""  # empty if the branch does not exist yet

    # --- API helpers ---

    def _api(self, path: str, *args: str) -> str:
        return run(["gh", "api", *args, f"repos/{self.repository}/{path}"])

    def _artifacts(self, name: str) -> list[dict]:
        """Usable artifacts with this exact name, newest first."""
        query = urllib.parse.urlencode({"name": name, "per_page": 100})
        artifacts = json.loads(self._api(f"actions/artifacts?{query}"))["artifacts"]
        usable = []
        for artifact in artifacts:
            origin = artifact["workflow_run"]
            # Pull requests from forks run untrusted code, never use what they built.
            trusted = origin["head_repository_id"] == origin["repository_id"]
            if not artifact["expired"] and (trusted or origin["id"] == self.run_id):
                usable.append(artifact)
        return sorted(usable, key=lambda a: a["created_at"], reverse=True)

    def _download(self, artifact: dict, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        archive = dest / ".artifact.zip"
        with archive.open("wb") as f:
            command = ["gh", "api", f"repos/{self.repository}/actions/artifacts/{artifact['id']}/zip"]
            result = subprocess.run(command, stdout=f, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            raise Error(f"cannot download artifact {artifact['name']}: {result.stderr.strip()}")
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)
        archive.unlink()

    def _git(self, *args: str) -> str:
        # The token is passed through the environment to keep it out of process lists and errors.
        env = os.environ | {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"credential.{self.server}.helper",
            "GIT_CONFIG_VALUE_0": '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f',
        }
        return run(["git", *args], env=env)

    @property
    def _remote(self) -> str:
        return f"{self.server}/{self.repository}.git"

    def _load_pages(self) -> Path:
        if not self.pages_loaded:
            shutil.rmtree(self.pages, ignore_errors=True)
            # An unreachable remote has to be an error, not an empty repository.
            if self._git("ls-remote", self._remote, f"refs/heads/{PAGES}").strip():
                self._git("clone", "-q", "--depth=1", f"--branch={PAGES}", self._remote, str(self.pages))
                self.pages_commit = self._git("-C", str(self.pages), "rev-parse", "HEAD").strip()
            else:
                self.pages.mkdir(parents=True)
            self.pages_loaded = True
        return self.pages

    # --- Storage ---

    def load_state(self, arch: str | None = None) -> State:
        path = self._load_pages() / (arch or self.config.arch) / "state.json"
        return State.loads(path.read_text()) if path.exists() else State()

    def has_build(self, name: str, key: str) -> bool:
        return bool(self._artifacts(build_artifact(self.config.arch, name, key)))

    def fetch_build(self, name: str, key: str, dest: Path) -> Build | None:
        artifacts = self._artifacts(build_artifact(self.config.arch, name, key))
        if not artifacts:
            return None
        self._download(artifacts[0], dest)
        build = read_build(dest)
        if (build.name, build.key) != (name, key):
            raise Error(f"artifact {artifacts[0]['name']} contains something else")
        return build

    def _stage(self, kind: str) -> Path:
        target = self.upload / kind
        shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def save_build(self, build: Build, directory: Path) -> None:
        shutil.move(directory, self._stage("build"))

    def save_failure(self, name: str, key: str) -> None:
        target = self._stage("failure")
        target.mkdir()
        (target / "failed.json").write_text(json.dumps({"name": name, "key": key}))

    def has_failure(self, name: str, key: str) -> bool:
        artifacts = self._artifacts(failure_artifact(self.config.arch, name, key))
        return any(a["workflow_run"]["id"] == self.run_id for a in artifacts)

    def fetch_cache(self, name: str) -> Path | None:
        artifacts = self._artifacts(cache_artifact(self.config.arch, name))
        if not artifacts:
            return None
        dest = self.config.work / "restored"
        shutil.rmtree(dest, ignore_errors=True)
        self._download(artifacts[0], dest)
        return dest / f"{name}.tar.zst"

    def cache_target(self, name: str) -> Path:
        # Not needed any more once the new cache is written, and disk space is scarce.
        shutil.rmtree(self.config.work / "restored", ignore_errors=True)
        target = self.upload / "cache"
        target.mkdir(parents=True, exist_ok=True)
        return target / f"{name}.tar.zst"

    def fetch_published(self, build: Build, dest: Path) -> None:
        for file in build.files:
            run(["gh", "release", "download", self.tag, "--repo", self.repository,
                 "--pattern", file.filename, "--dir", str(dest)])

    def fetch_metadata(self, dest: Path) -> None:
        for kind in ("db", "files"):
            path = self._load_pages() / self.config.arch / f"{self.config.repo}.{kind}"
            if path.exists():
                shutil.copy2(path, dest / path.name)

    def _assets(self) -> dict[str, dict]:
        releases = json.loads(self._api("releases?per_page=100", "--paginate", "--slurp"))
        for release in (r for page in releases for r in page):
            if release["tag_name"] == self.tag:
                pages = self._api(f"releases/{release['id']}/assets?per_page=100", "--paginate", "--slurp")
                return {a["name"]: a for page in json.loads(pages) for a in page}
        run(["gh", "release", "create", self.tag, "--repo", self.repository, "--latest=false",
             "--title", f"Packages ({self.tag})",
             "--notes", "Files of the pacman repository, managed automatically."])
        return {}

    def delete_packages(self, names: list[str]) -> list[str]:
        assets = self._assets() if names else {}
        gone = []
        for name in names:
            try:
                for filename in (name, f"{name}.sig"):
                    if filename in assets:
                        self._api(f"releases/assets/{assets[filename]['id']}", "--method=DELETE")
            except Error as e:
                reason = " ".join(str(e).split()).replace("%", "%25")
                print(f"::warning title=Cleanup::{name} was not deleted, trying again next time: {reason}")
            else:
                print(f"deleted {name}")
                gone.append(name)
        return gone

    def publish(self, packages: Path, site: Path, state: State) -> None:
        files = sorted(packages.iterdir())
        assets = self._assets()
        if len(assets.keys() | {f.name for f in files}) > MAX_ASSETS:
            raise Error(f"a release cannot have more than {MAX_ASSETS} files")
        for file in files:
            if file.stat().st_size > MAX_ASSET_SIZE:
                raise Error(f"{file.name} is larger than GitHub allows (2 GiB)")
        for start in range(0, len(files), 20):
            batch = [str(f) for f in files[start : start + 20]]
            run(["gh", "release", "upload", self.tag, "--repo", self.repository, "--clobber", *batch])
        if files:
            assets = self._assets()
        for file in files:
            asset = assets.get(file.name)
            if not asset or asset["size"] != file.stat().st_size or asset["state"] != "uploaded":
                raise Error(f"{file.name} did not arrive on GitHub under this name")

        self._push_pages(site)

        # From here on the new state is live, only cleaning up is left.
        for name in state.packages:
            for artifact in self._artifacts(cache_artifact(self.config.arch, name))[1:]:
                self._api(f"actions/artifacts/{artifact['id']}", "--method=DELETE")

    def _push_pages(self, site: Path) -> None:
        pages = self._load_pages()
        # Start a new history, old databases are of no use. Other files (CNAME) are kept.
        shutil.rmtree(pages / ".git", ignore_errors=True)
        shutil.copytree(site, pages, dirs_exist_ok=True)
        (pages / ".nojekyll").touch()
        git = ("-C", str(pages))
        self._git(*git, "init", "-q", f"--initial-branch={PAGES}")
        self._git(*git, "add", "--all")
        self._git(
            *git, "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-q", "-m", f"Update repository ({time.strftime('%Y-%m-%d %H:%M', time.gmtime())})",
        )
        # Never overwrite what somebody else published in the meantime, e.g. another architecture.
        lease = f"--force-with-lease={PAGES}:{self.pages_commit}"
        self._git(*git, "push", "-q", lease, self._remote, PAGES)
