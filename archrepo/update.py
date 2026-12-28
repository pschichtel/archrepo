"""Moves pinned recipes to newer upstream commits if these are known to be harmless.

The package must still have the same maintainers in the AUR. Every new commit must either be signed
with a trusted key, or come from the same author and change nothing but versions and hashes.
Everything else is left to a pull request.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from .config import Config, load_package_config, package_names, set_rebuild
from .recipe import Recipe, Srcinfo, copy_recipe, prepare
from .util import Error, run

AUR = "https://aur.archlinux.org"
MAINTAINERS = "aur-maintainers.yaml"
MAINTAINERS_HEADER = """\
# AUR accounts of each package: the maintainer, followed by the co-maintainers.
# All automatic updates of a package stop when they change. To accept that, change them here.
"""

VERSION = re.compile(
    r"""^(pkgver|pkgrel|epoch)=(["']?)([A-Za-z0-9][A-Za-z0-9._+]*)\2(?=[ \t]*(?:#.*)?$)""", re.MULTILINE
)
SUMS = re.compile(
    r"^(?:md5|sha1|sha224|sha256|sha384|sha512|b2)sums(?:_[a-z0-9_]+)?=\([^)]*\)", re.MULTILINE
)
DIGEST = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]+(?![0-9A-Za-z])")
DIGEST_LENGTHS = (32, 40, 56, 64, 96, 128)


class Rejected(Error):
    """The update needs a human."""


@dataclass
class Candidate:
    name: str
    path: str  # of the submodule, relative to the root
    url: str
    pin: str
    head: str

    @property
    def from_aur(self) -> bool:
        return self.url.startswith(f"{AUR}/")

    @property
    def changes(self) -> str:
        """Web page with the changes between the two commits."""
        url = self.url.removesuffix("/").removesuffix(".git")
        if self.from_aur:
            branch = urllib.parse.quote(url.rpartition("/")[2])
            return f"{AUR}/cgit/aur.git/diff/?h={branch}&id={self.head}&id2={self.pin}"
        separator = "" if url.startswith("https://github.com/") else "/-"  # GitLab
        return f"{url}{separator}/compare/{self.pin}...{self.head}"


@dataclass
class Update:
    candidate: Candidate
    version: str
    commits: list[tuple[str, str]]  # commit and why it was accepted

    @property
    def name(self) -> str:
        return self.candidate.name


def git(directory: Path, *args: str) -> str:
    return run(["git", "-C", str(directory), *args], env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})


# Rule A: signatures


class Verifier:
    """Checks signatures against the given key files only, ignoring the user's keyring."""

    def __init__(self, keys: list[Path]):
        self.keys = keys

    def __enter__(self) -> "Verifier":
        self.home = Path(tempfile.mkdtemp(prefix="archrepo-"))
        self.env = os.environ | {"GNUPGHOME": str(self.home)}
        try:
            signers = []
            for key in self.keys:
                if key.suffix == ".asc":
                    run(["gpg", "--batch", "--quiet", "--import", str(key)], env=self.env)
                elif key.suffix == ".pub":
                    lines = [line.strip() for line in key.read_text().splitlines()]
                    signers += [f'trusted namespaces="git" {line}\n' for line in lines if line]
                else:
                    raise Error(f"{key}: expected a .asc (GPG) or .pub (SSH) file")
            (self.home / "signers").write_text("".join(signers))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    def signer(self, repo: Path, commit: str) -> str | None:
        """The trusted key that signed a commit."""
        result = subprocess.run(
            ["git", "-C", str(repo), "-c", "gpg.program=gpg", "-c", "gpg.openpgp.program=gpg",
             "-c", "gpg.ssh.program=ssh-keygen", "-c", "gpg.minTrustLevel=undefined",
             "-c", f"gpg.ssh.allowedSignersFile={self.home / 'signers'}",
             "verify-commit", "--raw", commit],
            capture_output=True, text=True, errors="replace", env=self.env | {"LC_ALL": "C"},
        )
        if result.returncode != 0:
            return None
        # gpg reports GOODSIG only for valid keys, there are others for expired and revoked ones.
        if re.search(r"^\[GNUPG:\] GOODSIG ", result.stderr, re.MULTILINE):
            if valid := re.search(r"^\[GNUPG:\] VALIDSIG ([0-9A-F]+)", result.stderr, re.MULTILINE):
                return f"GPG key {valid[1]}"
        # git also accepts unknown SSH keys, but then prints "signature with" instead of "for".
        if good := re.search(r'^Good "git" signature for trusted with \S+ key (\S+)$', result.stderr,
                             re.MULTILINE):
            return f"SSH key {good[1]}"
        return None


def trusted_keys(config: Config, name: str) -> list[Path]:
    directories = (config.root / "trusted-keys", config.root / "packages" / name / "trusted-keys")
    return [path for directory in directories if directory.is_dir() for path in sorted(directory.iterdir())]


# Rule B: only versions and hashes


def mask(pkgbuild: str) -> str:
    """Replace everything that may change. NUL marks replacements, it cannot occur in the input."""
    if "\0" in pkgbuild:
        raise Rejected("PKGBUILD contains NUL bytes")

    def version(match: re.Match) -> str:
        if ".." in match[3]:  # could leave a directory of a URL
            return match[0]
        return f"{match[1]}={match[2]}\0{match[2]}"

    def digest(match: re.Match) -> str:
        return f"\0{len(match[0])}\0" if len(match[0]) in DIGEST_LENGTHS else match[0]

    masked = VERSION.sub(version, pkgbuild)
    return SUMS.sub(lambda match: DIGEST.sub(digest, match[0]), masked)


def is_harmless(old: str, new: str) -> bool:
    """Whether two PKGBUILDs differ only in versions and hashes."""
    return mask(old) == mask(new)


def vercmp(old: str, new: str) -> int:
    """Compare like pacman's vercmp, but without epoch and pkgrel. Positive if new is newer."""
    a, b = new, old
    while a and b:
        rest_a, rest_b = re.sub(r"^[^0-9A-Za-z]+", "", a), re.sub(r"^[^0-9A-Za-z]+", "", b)
        separators = (len(a) - len(rest_a)) - (len(b) - len(rest_b))
        a, b = rest_a, rest_b
        if not (a and b):
            break
        if separators:
            return separators
        kind = r"[0-9]*" if a[0].isdigit() else r"[A-Za-z]*"
        part_a, part_b = re.match(kind, a)[0], re.match(kind, b)[0]
        if not part_b:  # numbers are newer than letters
            return 1 if a[0].isdigit() else -1
        a, b = a[len(part_a):], b[len(part_b):]
        if part_a[0].isdigit():
            part_a, part_b = int(part_a), int(part_b)
        if part_a != part_b:
            return 1 if part_a > part_b else -1
    if not a and not b:
        return 0
    # Additional letters are older (1.0rc < 1.0), everything else is newer (1.0.1 > 1.0).
    return -1 if a[:1].isalpha() or (not a and not b[0].isalpha()) else 1


def same_format(old: str, new: str) -> bool:
    """Whether a version looks like the previous one, instead of like a commit id or branch.

    The count of dotted numbers may change, but not whether there is a dot. Numbers may only grow by one
    digit. Commit ids can consist of digits only, and forges find them by their first few.
    """
    def form(version: str) -> str:
        return re.sub(r"0(\.0)+", "0.0", re.sub(r"[0-9]+", "0", version))

    def digits(version: str) -> int:
        return max(map(len, re.findall(r"[0-9]+", version)), default=0)

    return form(old) == form(new) and digits(new) <= digits(old) + 1


def check_version(old: str, new: str) -> None:
    """Raise Rejected unless a changed PKGBUILD has a newer pkgver in the same format.

    An increased pkgrel is not enough: new hashes for the same version mean that a published file was
    replaced.
    """
    if old == new:
        return
    versions = []
    for text in (old, new):
        found = [(match[1], match[3]) for match in VERSION.finditer(text)]
        if len(dict(found)) != len(found):
            raise Rejected("sets the version more than once")
        versions.append(dict(found))
    before, after = versions
    if before.get("epoch") != after.get("epoch"):
        raise Rejected("changes the epoch")
    # Values which are not literals are missing here, but these cannot change.
    (ver, rel), (new_ver, new_rel) = ((v.get("pkgver", ""), v.get("pkgrel", "")) for v in versions)
    change = f"from {ver}-{rel} to {new_ver}-{new_rel}"
    if not same_format(ver, new_ver) or not same_format(rel, new_rel):
        raise Rejected(f"changes the format of the version {change}")
    if vercmp(ver, new_ver) <= 0:
        raise Rejected(f"does not increase pkgver {change}")


def _author(repo: Path, commit: str) -> str:
    return git(repo, "log", "-1", "--no-show-signature", "--no-mailmap", "--format=%an <%ae>", commit).strip()


def _pkgbuild(repo: Path, commit: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{commit}:PKGBUILD"], capture_output=True)
    if result.returncode != 0:
        raise Rejected("PKGBUILD is missing")
    return result.stdout.decode("latin-1")  # accepts and keeps every byte


def check_unsigned(repo: Path, commit: str, author: str) -> None:
    """Raise Rejected unless a commit only updates to a newer version."""
    parents = git(repo, "rev-list", "--parents", "-n1", commit).split()[1:]
    if len(parents) != 1:
        raise Rejected("is a merge or has no parent")
    if (actual := _author(repo, commit)) != author:
        raise Rejected(f"was made by {actual} instead of {author}")
    changes = git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", parents[0], commit).split("\0")
    for info, path in zip(changes[::2], changes[1::2]):
        old_mode, new_mode, *_ = info.lstrip(":").split()
        if path not in ("PKGBUILD", ".SRCINFO"):
            raise Rejected(f"changes {path!r}")
        if old_mode != new_mode:
            raise Rejected(f"adds, removes or changes the mode of {path}")
    old, new = _pkgbuild(repo, parents[0]), _pkgbuild(repo, commit)
    if not is_harmless(old, new):
        raise Rejected("changes more than versions and hashes in PKGBUILD")
    check_version(old, new)


# Rebuilds


def is_newer(old: str, new: str) -> bool:
    """Compare complete versions."""
    def split(version: str) -> tuple[int, str, str]:
        epoch, _, rest = version.rpartition(":")
        ver, _, rel = rest.rpartition("-")
        return int(epoch or 0), ver, rel

    (old_epoch, *old_rest), (new_epoch, *new_rest) = split(old), split(new)
    if old_epoch != new_epoch:
        return new_epoch > old_epoch
    return next((c > 0 for a, b in zip(old_rest, new_rest) if (c := vercmp(a, b))), False)


def reset_rebuild(config: Config, name: str, pin: str) -> bool:
    """Remove 'rebuild' if the checked out recipe is newer than the rebuilt version of the pinned one.

    Has to be part of the same commit as the new recipe, otherwise the package is built twice.
    """
    directory = config.root / "packages" / name
    rebuild = load_package_config(directory).rebuild
    if not rebuild:
        return False
    recipe = directory / "recipe"
    old = Srcinfo.parse(git(recipe, "show", f"{pin}:.SRCINFO")).version
    if not is_newer(f"{old}.{rebuild}", Srcinfo.parse((recipe / ".SRCINFO").read_text()).version):
        return False
    set_rebuild(directory, 0)
    return True


def reset_rebuild_in_pull_request(config: Config, name: str) -> bool:
    """The same for Renovate, which has checked out the new recipe, but not committed it yet."""
    module = next(iter(submodules(config, [name])), None)
    return module is not None and reset_rebuild(config, name, module.pin)


# Maintainers


def fetch_maintainers(names: dict[str, str]) -> dict[str, list[str] | None]:
    """Current AUR maintainer and co-maintainers, None for orphans.

    Takes and returns recipes, looked up by one of their packages.
    """
    data = urllib.parse.urlencode([("arg[]", package) for package in names.values()]).encode()
    request = urllib.request.Request(f"{AUR}/rpc/v5/info", data, {"User-Agent": "archrepo"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            results = json.load(response)["results"]
        found = {
            entry["PackageBase"]: [entry["Maintainer"], *sorted(entry.get("CoMaintainers") or [])]
            for entry in results if entry["Maintainer"]
        }
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Error(f"cannot get maintainers from the AUR: {e}") from e
    return {name: found.get(name) for name in names}


def load_maintainers(config: Config) -> dict[str, list[str]]:
    path = config.root / MAINTAINERS
    try:
        data = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    except yaml.YAMLError as e:
        raise Error(f"{path}: {e}") from e
    if not isinstance(data, dict) or not all(
        isinstance(name, str) and isinstance(accounts, list) and accounts
        and all(isinstance(account, str) for account in accounts)
        for name, accounts in data.items()
    ):
        raise Error(f"{path}: expected package names and lists of accounts (quote numbers)")
    return data


def save_maintainers(config: Config, maintainers: dict[str, list[str]]) -> None:
    text = yaml.safe_dump(maintainers, default_flow_style=None, width=1000)
    (config.root / MAINTAINERS).write_text(MAINTAINERS_HEADER + text)


def refresh_maintainers(config: Config, name: str) -> str:
    """Record the current maintainers of a package, for review in a pull request. Returns what happened.

    Runs outside of the build container, so it must not evaluate the PKGBUILD.
    """
    module = next(iter(submodules(config, [name])), None)
    if module is None or not module.from_aur:
        return "not from the AUR"
    try:
        package = Srcinfo.parse((config.root / module.path / ".SRCINFO").read_text()).names[0]
    except OSError as e:
        raise Error(f"{name}: the recipe is not checked out") from e
    accounts = fetch_maintainers({name: package})[name]
    if not accounts:
        # Keep the old ones. Whoever adopts the package would be recorded as new otherwise.
        return "has no AUR maintainer, nothing changed"
    maintainers = load_maintainers(config)
    old = maintainers.get(name)
    if old and not maintainers_changed(old, accounts):
        return "maintainers did not change"
    save_maintainers(config, maintainers | {name: accounts})
    return f"maintainers changed from {', '.join(old or ['nobody'])} to {', '.join(accounts)}"


def maintainers_changed(old: list[str], new: list[str]) -> bool:
    """The first one is the maintainer, the order of the others does not matter."""
    return old[0] != new[0] or set(old) != set(new)


# Finding and applying updates


def _pins(config: Config, commit: str) -> dict[str, str]:
    """The commits of all submodules by path."""
    pins = {}
    for entry in filter(None, git(config.root, "ls-tree", "-r", "-z", commit, "packages/").split("\0")):
        info, _, path = entry.partition("\t")
        if info.startswith("160000 "):
            pins[path] = info.split()[2]
    return pins


def submodules(config: Config, names: list[str]) -> list[Candidate]:
    """The pinned recipes, with the branch name in place of its commit."""
    if not (config.root / ".gitmodules").exists():
        return []
    settings: dict[str, dict[str, str]] = {}
    for entry in git(config.root, "config", "--file", ".gitmodules", "--list", "-z").split("\0"):
        key, _, value = entry.partition("\n")
        if key.startswith("submodule."):
            name, _, field = key.removeprefix("submodule.").rpartition(".")
            settings.setdefault(name, {})[field] = value
    pins = _pins(config, "HEAD")
    result = []
    for name in names:
        path = f"packages/{name}/recipe"
        module = next((m for m in settings.values() if m.get("path") == path), None)
        if module and path in pins:
            branch = f"refs/heads/{module['branch']}" if "branch" in module else "HEAD"
            result.append(Candidate(name, path, module["url"], pins[path], branch))
    return result


def _find_head(module: Candidate) -> Candidate | Error:
    try:
        out = run(["git", "ls-remote", "--exit-code", module.url, module.head],
                  env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}, timeout=60)
    except subprocess.TimeoutExpired:
        return Error("timed out")
    except Error as e:
        return e
    return replace(module, head=out.split()[0])


def _find_heads_in(config: Config, modules: list[Candidate], commit: str) -> list[Candidate]:
    """Take the new commits from another commit of this repository, such as a pull request."""
    pins = _pins(config, commit)
    return [replace(module, head=pins.get(module.path, module.pin)) for module in modules]


def _fetch(repo: Path, commit: str) -> None:
    fetch = ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin"]
    try:
        git(repo, *fetch, commit)
    except Error:  # servers may refuse commits which are not the newest one anymore
        git(repo, *fetch)
        git(repo, "cat-file", "-e", f"{commit}^{{commit}}")


def _check_out(config: Config, module: Candidate) -> Path:
    """Make sure that a submodule is at its pinned commit."""
    recipe = config.root / module.path
    if not (recipe / ".git").exists():
        git(config.root, "submodule", "--quiet", "update", "--init", "--", module.path)
    if git(recipe, "rev-parse", "HEAD").strip() != module.pin or git(recipe, "status", "--porcelain"):
        raise Rejected("the submodule has local changes")
    return recipe


def _check_commits(config: Config, candidate: Candidate, repo: Path) -> list[tuple[str, str]]:
    ancestor = ["git", "-C", str(repo), "merge-base", "--is-ancestor", candidate.pin, candidate.head]
    if subprocess.run(ancestor, capture_output=True).returncode != 0:
        raise Rejected("the pinned commit is not part of the branch anymore")
    author = _author(repo, candidate.pin)
    accepted = []
    unsigned = False
    with Verifier(trusted_keys(config, candidate.name)) as verifier:
        for commit in git(repo, "rev-list", "--reverse", f"{candidate.pin}..{candidate.head}").split():
            if signer := verifier.signer(repo, commit):
                accepted.append((commit, f"signed with {signer}"))
                continue
            try:
                check_unsigned(repo, commit, author)
            except Rejected as e:
                raise Rejected(f"commit {commit[:10]} {e}") from e
            accepted.append((commit, "only versions and hashes"))
            unsigned = True
    if unsigned and _pkgbuild(repo, candidate.pin) == _pkgbuild(repo, candidate.head):
        raise Rejected("the version did not change")
    return accepted


def _check_recipe(config: Config, name: str, recipe: Path, generate: Callable) -> str:
    """Check the recipe as a whole and return its version. `generate` may evaluate the PKGBUILD."""
    path = recipe / ".SRCINFO"
    if path.is_symlink() or not path.is_file():
        raise Rejected(".SRCINFO is missing")
    work = config.work / "update" / name
    try:
        # A copy without git's files, they are none of the PKGBUILD's business.
        copy_recipe(recipe, work)
        settings = load_package_config(config.root / "packages" / name)
        generated = generate([Recipe(name, settings, work, "", None)])[name]
        if generated.encode() != path.read_bytes():
            raise Rejected(".SRCINFO does not match PKGBUILD")
        info = Srcinfo.parse(generated)
        if info.pkgbase != name:
            raise Rejected(f"pkgbase is now {info.pkgbase}")
        prepare(config, name, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return info.version


def _read_srcinfo(recipes: list[Recipe]) -> dict[str, str]:
    """Take .SRCINFO as it is, for recipes which were already compared to it."""
    return {recipe.name: (recipe.path / ".SRCINFO").read_text() for recipe in recipes}


def _message(update: Update) -> str:
    # No text from upstream commits: GitHub acts on things like "fixes #1" or "[skip ci]".
    lines = [f"- {commit[:12]}: {reason}" for commit, reason in update.commits]
    return "\n".join([f"Update {update.name} to {update.version}", "", "Included recipe commits:", *lines])


def update(
    config: Config,
    names: list[str],
    dry_run: bool,
    generate: Callable[[list[Recipe]], dict[str, str]],
    report: Callable[[Candidate, str], None],
    get_maintainers: Callable[[dict[str, str]], dict[str, list[str] | None]] = fetch_maintainers,
    to: str | None = None,
    checked: dict[str, str] | None = None,
) -> list[Update]:
    """Commit all acceptable updates. Calls report(candidate, reason) for those that are not.

    With `to`, the updates are those made by that commit of this repository. They are judged by the rules
    of the checked out one, so a pull request cannot change these.

    With `checked`, only these packages are updated, to exactly these commits. No PKGBUILD is evaluated:
    an earlier run did that, and is trusted only to have compared it to .SRCINFO. Everything else is
    checked again, including that the commits are the newest ones of their branches.
    """
    if to and not dry_run:
        raise Error("updates of another commit can only be checked, not applied")
    known = package_names(config)
    if checked is not None:
        generate = _read_srcinfo
    if unknown := {*names, *(checked or {})} - set(known):
        raise Error(f"unknown packages: {', '.join(sorted(unknown))}")
    modules = submodules(config, names or known)
    heads: list[Candidate] | list[Candidate | Error]
    if to:
        heads = _find_heads_in(config, modules, to)
    else:
        with ThreadPoolExecutor(4) as executor:
            heads = list(executor.map(_find_head, modules))
    candidates = []
    for module, head in zip(modules, heads):
        if checked is not None and module.name not in checked:
            continue
        if isinstance(head, Error):
            report(module, f"cannot check for updates: {head}")
        elif checked is not None and head.head != checked[module.name]:
            report(module, "the recipe changed after it was checked")
        elif head.head != head.pin:
            candidates.append(head)

    maintainers = load_maintainers(config)
    new = [m for m in modules if m.from_aur and m.name not in maintainers]
    current: dict[str, list[str] | None] = {}
    maintainers_error = "the AUR maintainers are unknown"
    wanted = {m.name: m for m in [*new, *candidates] if m.from_aur}
    if wanted:
        packages = {}
        for name, module in wanted.items():
            try:
                _check_out(config, module)
                info = Srcinfo.parse((config.root / module.path / ".SRCINFO").read_text())
                packages[name] = info.names[0]
            except (Error, OSError):
                packages[name] = name
        try:
            current = get_maintainers(packages)
        except Error as e:
            maintainers_error = str(e)
            print(f"warning: {e}")
    recorded = {m.name: current[m.name] for m in new if current.get(m.name)}
    if recorded:
        maintainers |= recorded
        for name, accounts in recorded.items():
            print(f"{name}: maintained by {', '.join(accounts)}", flush=True)
        if not dry_run:
            if git(config.root, "status", "--porcelain", "--", MAINTAINERS):
                raise Error(f"{MAINTAINERS} has uncommitted changes")
            save_maintainers(config, maintainers)
            git(config.root, "add", "--", MAINTAINERS)
            git(config.root, "commit", "--quiet", "-m",
                f"Record AUR maintainers of {', '.join(recorded)}", "--", MAINTAINERS)

    updates = []
    for candidate in candidates:
        name = candidate.name
        settings = f"packages/{name}/package.yaml"
        repo = None
        accepted = False
        try:
            # Also for signed commits: whoever took over may have pushed something in between.
            if candidate.from_aur:
                if name not in current:
                    raise Rejected(maintainers_error)
                if not (accounts := current[name]):
                    raise Rejected("the package has no AUR maintainer")
                if maintainers_changed(maintainers[name], accounts):
                    raise Rejected(f"the AUR maintainers changed from {', '.join(maintainers[name])} "
                                   f"to {', '.join(accounts)}")
            repo = _check_out(config, candidate)
            _fetch(repo, candidate.head)
            commits = _check_commits(config, candidate, repo)
            git(repo, "checkout", "--quiet", "--detach", candidate.head)
            version = _check_recipe(config, name, repo, generate)
            result = Update(candidate, version, commits)
            if not dry_run:
                paths = [candidate.path]
                if git(config.root, "status", "--porcelain", "--", settings):
                    print(f"{name}: package.yaml has uncommitted changes, leaving it alone")
                elif reset_rebuild(config, name, candidate.pin):
                    paths.append(settings)
                try:
                    git(config.root, "add", "--", *paths)
                    git(config.root, "commit", "--quiet", "-m", _message(result), "--", *paths)
                except Error:
                    if settings in paths:
                        git(config.root, "checkout", "--quiet", "HEAD", "--", settings)
                    raise
            accepted = True
            updates.append(result)
            print(f"{name}: {'can be updated' if dry_run else 'updated'} to {version}", flush=True)
            for commit, reason in commits:
                print(f"  {commit[:12]}: {reason}", flush=True)
        except Error as e:
            report(candidate, str(e))
        finally:
            if repo and (dry_run or not accepted):
                git(repo, "checkout", "--quiet", "--detach", "--force", candidate.pin)
                git(config.root, "reset", "--quiet", "--", candidate.path)
    return updates
