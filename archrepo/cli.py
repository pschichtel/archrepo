"""Builds a pacman repository. The github-* commands are the steps of the workflows."""

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

from .build import build, generate_srcinfo
from .config import Config, load_config, load_package_config, package_names, selected_packages
from .github import GitHubStorage, build_artifact, cache_artifact, failure_artifact
from .plan import BUILD, FAILED, MAX_LEVELS, PUBLISHED, REUSABLE, Plan, create_plan, official_packages
from .publish import publish
from .run import build_all
from .sign import Signer
from .storage import LocalStorage, Storage
from .update import Candidate, refresh_maintainers, reset_rebuild_in_pull_request, update
from .util import Error, run


def make_plan(config: Config, storage: Storage, names: list[str], retry_failed: bool) -> Plan:
    plan = create_plan(
        config,
        storage.load_state(),
        storage.has_build,
        lambda recipes: generate_srcinfo(config, recipes),
        lambda: official_packages(config),
        names,
        retry_failed,
    )
    reasons = {PUBLISHED: "up to date", REUSABLE: "already built", FAILED: "failed before, unchanged"}
    for item in plan.items.values():
        reason = item.error and f"cannot be built: {item.error}" or reasons.get(item.status, "changed")
        print(f"{item.name}: {item.status} ({reason})", flush=True)
    for name in plan.removed:
        print(f"{name}: to be removed")
    return plan


def _set_outputs(outputs: dict[str, str]) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.writelines(f"{key}={value}\n" for key, value in outputs.items())


def github_architectures(config: Config, _: Storage, args: argparse.Namespace) -> int:
    """Write the matrix of the pipelines as an output."""
    targets = [{"arch": name, "runner": a.runner} for name, a in config.architectures.items()]
    _set_outputs({"architectures": json.dumps(targets)})
    return 0


def _check_out_recipes(config: Config) -> None:
    """Fetch only the recipes needed for this architecture."""
    paths = [f"packages/{name}/recipe" for name in selected_packages(config)]
    git = ["git", "-C", str(config.root)]
    listed = run([*git, "ls-files", "--stage", "--", *paths]).splitlines()
    modules = [line.partition("\t")[2] for line in listed if line.startswith("160000 ")]
    if modules:
        # The AUR drops connections if there are too many.
        run([*git, "submodule", "update", "--init", "--jobs=4", "--", *modules])


def github_plan(config: Config, storage: Storage, args: argparse.Namespace) -> int:
    """Write the plan as an artifact and the job matrices as outputs."""
    _check_out_recipes(config)
    plan = make_plan(config, storage, [], args.retry_failed)
    for item in plan.with_status(FAILED):
        print(f"::warning title={item.name} is not up to date::It failed to build before and nothing "
              "changed since. Start the workflow manually to retry.")
    outputs = {}
    levels: list[list[dict]] = [[] for _ in range(MAX_LEVELS)]
    for item in plan.with_status(BUILD):
        if item.level >= MAX_LEVELS:
            raise Error(f"{item.name}: more than {MAX_LEVELS} levels of dependencies are not supported")
        settings = load_package_config(config.root / "packages" / item.name)
        levels[item.level].append({
            "name": item.name, "key": item.key,
            "runner": settings.runner.get(config.arch, config.architecture.runner),
            "free_disk": settings.free_disk,
            "build_artifact": build_artifact(config.arch, item.name, item.key),
            "failure_artifact": failure_artifact(config.arch, item.name, item.key),
            "cache_artifact": cache_artifact(config.arch, item.name),
        })
    for number, entries in enumerate(levels):
        if len(entries) > 256:
            raise Error("GitHub supports at most 256 builds per level")
        outputs[f"level{number}"] = json.dumps(entries)
    outputs["publish"] = json.dumps(
        bool(plan.with_status(BUILD) or plan.with_status(REUSABLE) or plan.removed
             or storage.load_state().expired())
    )
    target = config.work / "plan"
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    (target / "plan.json").write_text(plan.dumps())
    for item in plan.with_status(BUILD):
        # As archives, because artifacts lose permissions and links.
        with tarfile.open(target / f"{item.name}.tar", "w") as tar:
            tar.add(config.work / "recipes" / item.name, ".")
    _set_outputs(outputs)
    return 0


def github_build(config: Config, storage: Storage, args: argparse.Namespace) -> int:
    source = config.work / "plan"
    plan = Plan.loads((source / "plan.json").read_text())
    recipe = config.work / "recipes" / args.name
    shutil.rmtree(recipe, ignore_errors=True)
    recipe.mkdir(parents=True)
    with tarfile.open(source / f"{args.name}.tar") as tar:
        tar.extractall(recipe, filter="tar")
    settings = load_package_config(config.root / "packages" / args.name)
    build(config, settings, plan.items[args.name], plan, storage.load_state(), storage, recipe)
    return 0


def github_publish(config: Config, storage: Storage, _: argparse.Namespace) -> int:
    signer = Signer.create(None)
    if signer is None:
        raise Error("SIGNING_KEY is not set")
    plan = Plan.loads((config.work / "plan" / "plan.json").read_text())
    with signer:
        if missing := publish(config, plan, storage, signer):
            print(f"not published: {', '.join(missing)}", file=sys.stderr)
    return 0  # failed builds already mark the run as failed


def local_plan(config: Config, storage: Storage, args: argparse.Namespace) -> int:
    make_plan(config, storage, args.names, args.retry_failed)
    return 0


def local_build(config: Config, storage: Storage, args: argparse.Namespace) -> int:
    plan = make_plan(config, storage, args.names, args.retry_failed)
    return 1 if build_all(config, plan, storage.load_state(), storage, args.jobs) else 0


def local_run(config: Config, storage: Storage, args: argparse.Namespace) -> int:
    plan = make_plan(config, storage, args.names, args.retry_failed)
    build_all(config, plan, storage.load_state(), storage, args.jobs)
    if signer := Signer.create(args.sign_key):
        with signer:
            missing = publish(config, plan, storage, signer)
    else:
        missing = publish(config, plan, storage, None)
    missing += [i.name for i in plan.with_status(FAILED)]
    if missing:
        print(f"failed: {', '.join(sorted(missing))}", file=sys.stderr)
    return 1 if missing else 0


def _parse_checked(text: str) -> dict[str, str]:
    try:
        checked = json.loads(text)
    except ValueError as e:
        raise Error(f"--checked: {e}") from e
    if not isinstance(checked, dict) or not all(
        isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit) for commit in checked.values()
    ):
        raise Error("--checked: expected package names and commits")
    return checked


def update_recipes(config: Config, _: Storage, args: argparse.Namespace) -> int:
    checked = None if args.checked is None else _parse_checked(args.checked)
    rows = []

    def report(candidate: Candidate, reason: str) -> None:
        reason = " ".join(reason.split())
        rows.append((candidate, reason))
        if os.environ.get("GITHUB_ACTIONS"):
            # The name is repeated because logs do not contain the title.
            text = f"{candidate.name}: {reason}".replace("%", "%25")
            print(f"::notice title={candidate.name} needs a review::{text}", flush=True)
        else:
            print(f"{candidate.name}: not updated, {reason}", flush=True)

    updates = update(config, args.names, args.dry_run, lambda recipes: generate_srcinfo(config, recipes), report,
                     to=args.to, checked=checked)
    if args.github_output:
        _set_outputs({"checked": json.dumps({update.name: update.candidate.head for update in updates})})
    if not updates and not rows:
        print("no updates")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        # With --github-output, another job does the update.
        verb = "Can be updated automatically" if args.dry_run or args.github_output else "Updated"
        rows += [(update.candidate, f"{verb} to {update.version}") for update in updates]
        with open(path, "a") as file:
            file.write(_update_summary(rows))
    return 0


def _update_summary(rows: list[tuple[Candidate, str]]) -> str:
    if not rows:
        return "No recipe updates.\n"
    # HTML, because reasons contain names chosen by others, which could contain Markdown.
    lines = ["<table>", "<tr><th>Package</th><th>Result</th><th>Recipe</th></tr>"]
    for candidate, result in sorted(rows, key=lambda row: row[0].name):
        link = f'<a href="{html.escape(candidate.changes)}">changes</a>'
        lines.append(f"<tr><td>{html.escape(candidate.name)}</td><td>{html.escape(result)}</td><td>{link}</td></tr>")
    return "\n".join([*lines, "</table>", ""])


def update_maintainers(config: Config, _: Storage, args: argparse.Namespace) -> int:
    for name in args.names:
        name = name.removeprefix("packages/").removesuffix("/recipe")  # Renovate only knows the path
        if name not in package_names(config):
            raise Error(f"unknown package: {name}")
        print(f"{name}: {refresh_maintainers(config, name)}")
        if reset_rebuild_in_pull_request(config, name):
            print(f"{name}: removed 'rebuild', the new version does not need it")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="archrepo", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="directory with config.yaml and packages/")
    parser.set_defaults(arch=None)
    commands = parser.add_subparsers(required=True, metavar="command")
    with_arch = argparse.ArgumentParser(add_help=False)
    with_arch.add_argument("--arch", help="architecture to build for (default: the one of this machine)")

    def local(name: str, function, description: str, required: bool = False) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=description, parents=[with_arch])
        command.add_argument("names", nargs="+" if required else "*", metavar="package")
        command.add_argument("--retry-failed", action="store_true", help="also retry unchanged failures")
        command.set_defaults(function=function, storage=LocalStorage)
        return command

    local("plan", local_plan, "show what would be built")
    command = local("build", local_build, "build packages and their dependencies", required=True)
    command.add_argument("--jobs", type=int, default=1, help="parallel builds")
    command = local("run", local_run, "build everything that changed and update the local repository")
    command.add_argument("--jobs", type=int, default=1, help="parallel builds")
    command.add_argument("--sign-key", help="key from your keyring (default: $SIGNING_KEY or unsigned)")

    command = commands.add_parser("update", help="commit recipe updates that need no review")
    command.add_argument("names", nargs="*", metavar="package")
    command.add_argument("--dry-run", action="store_true", help="only show what would be updated")
    command.add_argument("--to", metavar="commit",
                         help="check the recipes of this commit, e.g. of a pull request (needs --dry-run)")
    command.add_argument("--github-output", action="store_true",
                         help="used by the workflows: write the updates as an output for --checked")
    command.add_argument("--checked", metavar="json",
                         help="used by the workflows: only make these updates, without evaluating PKGBUILDs")
    command.set_defaults(function=update_recipes, storage=LocalStorage)

    command = commands.add_parser("maintainers", help="accept the current AUR maintainers and remove a rebuild "
                                                      "which is not needed anymore (used by Renovate)")
    command.add_argument("names", nargs="+", metavar="package", help="name or path of the recipe")
    command.set_defaults(function=update_maintainers, storage=LocalStorage)

    command = commands.add_parser("github-architectures", help="used by the workflows")
    command.set_defaults(function=github_architectures, storage=LocalStorage)
    command = commands.add_parser("github-plan", help="used by the workflows", parents=[with_arch])
    command.add_argument("--retry-failed", action="store_true")
    command.set_defaults(function=github_plan, storage=GitHubStorage)
    command = commands.add_parser("github-build", help="used by the workflows", parents=[with_arch])
    command.add_argument("name")
    command.set_defaults(function=github_build, storage=GitHubStorage)
    command = commands.add_parser("github-publish", help="used by the workflows", parents=[with_arch])
    command.set_defaults(function=github_publish, storage=GitHubStorage)

    args = parser.parse_args()
    if getattr(args, "jobs", 1) < 1:
        parser.error("--jobs must be at least 1")
    try:
        config = load_config(args.root.resolve(), args.arch)
        return args.function(config, args.storage(config), args)
    except (Error, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
