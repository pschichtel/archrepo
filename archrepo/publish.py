"""Updates the repository database and publishes finished builds."""

import html
import shutil
import time
from pathlib import Path

from .build import BuildFailed, check_filenames
from .config import Config
from .container import Container
from .plan import BUILD, REUSABLE, Plan
from .sign import Signer
from .state import Build, State
from .storage import Storage
from .util import Error, sha256


def _update_databases(config: Config, packages: Path, site: Path, dropped: list[str]) -> None:
    """Add all files in packages to the databases in site and drop the given package names."""
    with Container(config.image, config.arch, network=False) as c:
        c.put(site, "/repo/db")
        c.put(packages, "/repo/new")
        c.run(
            'repo="$1"; shift; cd /repo/db; '
            # repo-add works on archives, clients download the plain names.
            'for kind in db files; do [[ ! -e "$repo.$kind" ]] || mv "$repo.$kind" "$repo.$kind.tar.gz"; done; '
            '[[ $# -eq 0 ]] || repo-remove -q "$repo.db.tar.gz" "$@"; '
            "shopt -s nullglob; new=(/repo/new/*.pkg.tar.*); "
            '[[ ${#new[@]} -eq 0 && -e "$repo.db.tar.gz" ]] || repo-add -q "$repo.db.tar.gz" "${new[@]}"; '
            'rm -f "$repo.db" "$repo.files" ./*.old; '
            'for kind in db files; do mv "$repo.$kind.tar.gz" "$repo.$kind"; done',
            config.repo,
            *dropped,
        )
        c.get("/repo/db", site)


def _index(config: Config, states: dict[str, State], signed: bool) -> str:
    """The start page, states are by architecture."""
    versions = {
        arch: {f.pkgname: f.version for build in state.packages.values() for f in build.files}
        for arch, state in states.items()
        if state.packages
    }
    head = "".join(f"<th>{html.escape(arch)}</th>" for arch in versions)
    rows = "\n".join(
        f"<tr><td>{html.escape(name)}</td>"
        + "".join(f"<td>{html.escape(known.get(name, ''))}</td>" for known in versions.values())
        + "</tr>"
        for name in sorted({name for known in versions.values() for name in known})
    )
    key = f"""<h2>Key</h2>
<p>Verify the fingerprint of <a href="{config.repo}.gpg">{config.repo}.gpg</a>, then import it:</p>
<pre>pacman-key --add {config.repo}.gpg
pacman-key --lsign-key FINGERPRINT</pre>""" if signed else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>{config.repo} package repository</title>
<style>
:root {{ color-scheme: light dark }}
body {{ font: 1rem/1.5 system-ui, sans-serif; max-width: 50rem; margin: 2rem auto; padding: 0 1rem }}
pre {{ overflow-x: auto }}
td, th {{ text-align: left; padding-right: 2rem }}
</style>
</head>
<body>
<h1>{config.repo}</h1>
{key}
<h2>pacman.conf</h2>
<pre>[{config.repo}]
SigLevel = {"Required" if signed else "Optional TrustAll"}
CacheServer = {html.escape(config.packages_url)}
Server = {html.escape(config.metadata_url)}</pre>
<h2>Packages</h2>
<table>
<tr><th>Name</th>{head}</tr>
{rows}
</table>
</body>
</html>
"""


def publish(config: Config, plan: Plan, storage: Storage, signer: Signer | None) -> list[str]:
    """Publish everything that is ready. Returns the names of packages which are missing."""
    state = storage.load_state()
    work = config.work / "tmp" / ".publish"
    shutil.rmtree(work, ignore_errors=True)
    packages, site = work / "packages", work / "site"
    repo_dir = site / config.arch
    packages.mkdir(parents=True)
    repo_dir.mkdir(parents=True)

    before = state.dumps()
    old_files = state.filenames()
    old_names = {f.pkgname for b in state.packages.values() for f in b.files}
    missing, new_files = [], set()
    try:
        for item in plan.items.values():
            if item.status not in (BUILD, REUSABLE):
                continue
            staging = work / "staging"
            shutil.rmtree(staging, ignore_errors=True)
            build = storage.fetch_build(item.name, item.key, staging)
            if build is None:
                missing.append(item.name)
                if storage.has_failure(item.name, item.key):
                    state.failed[item.name] = Build(item.name, item.key, item.srcinfo, [], item.setup)
                continue
            try:
                check_filenames(build, state)
            except BuildFailed as e:
                print(f"{item.name}: {e}")
                missing.append(item.name)
                state.failed[item.name] = Build(item.name, item.key, item.srcinfo, [], item.setup)
                continue
            for file in build.files:
                path = staging / file.filename
                if sha256(path) != file.sha256:
                    raise Error(f"{file.filename} is damaged")
                path.rename(packages / file.filename)
                new_files.add(file.filename)
            state.packages[item.name] = build
            state.failed.pop(item.name, None)
        shutil.rmtree(work / "staging", ignore_errors=True)
        for name in plan.removed:
            state.packages.pop(name, None)
            state.failed.pop(name, None)

        now = time.time()
        for name in old_files - state.filenames():
            state.unreferenced.setdefault(name, now)
        # Before the new state is published, so that files are only forgotten once they are gone.
        # The published databases have not contained them for a long time.
        for name in storage.delete_packages(state.expired()):
            del state.unreferenced[name]

        unsigned = storage.unsigned_packages(state) if signer else []
        if state.dumps() == before and not unsigned and state.packages:
            print("nothing to publish")
            return missing

        storage.fetch_metadata(repo_dir)
        current = {f.pkgname for b in state.packages.values() for f in b.files}
        _update_databases(config, packages, repo_dir, sorted(old_names - current))
        if signer:
            for path in [*sorted(packages.iterdir()), *unsigned]:
                signer.sign(path)
            for kind in ("db", "files"):
                signer.sign(repo_dir / f"{config.repo}.{kind}")
            signer.export(site / f"{config.repo}.gpg")
        states = {a: state if a == config.arch else storage.load_state(a) for a in config.architectures}
        (repo_dir / "state.json").write_text(state.dumps())
        (site / "index.html").write_text(_index(config, states, signer is not None))
        storage.publish(packages, site, state)
        print(f"published {len(new_files)} new files, {len(state.packages)} recipes in total")
        return missing
    finally:
        shutil.rmtree(work, ignore_errors=True)
