"""Runs the whole pipeline on this machine."""

import os
import sys
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from .build import build
from .config import Config, load_package_config
from .container import Container
from .plan import BUILD, Plan
from .state import State
from .storage import Storage
from .util import Error


def build_all(config: Config, plan: Plan, state: State, storage: Storage, jobs: int) -> dict[str, str]:
    """Build in parallel, each package as soon as its dependencies are done. Returns errors."""
    logs = config.work / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cpus = max(1, (os.cpu_count() or 1) // jobs)
    waiting = {i.name: i for i in plan.with_status(BUILD)}
    errors: dict[str, str] = {}
    running: dict[Future, str] = {}

    def work(name: str) -> None:
        settings = load_package_config(config.root / "packages" / name)
        recipe = config.work / "recipes" / name
        with (logs / f"{name}.log").open("wb", buffering=0) as log:
            build(config, settings, plan.items[name], plan, state, storage, recipe, log, cpus)

    with ThreadPoolExecutor(jobs) as pool:
        while waiting or running:
            unfinished = {*waiting, *running.values()}
            for name, item in list(waiting.items()):
                if broken := [d for d in item.deps if d in errors]:
                    errors[name] = f"dependency {broken[0]} failed"
                    print(f"{name}: {errors[name]}", flush=True)
                    del waiting[name]
                elif len(running) < jobs and not any(d in unfinished for d in item.deps):
                    print(f"{name}: building, log: {logs / name}.log", flush=True)
                    running[pool.submit(work, name)] = name
                    del waiting[name]
            if not running:
                continue
            try:
                done, _ = wait(running, return_when=FIRST_COMPLETED)
            except KeyboardInterrupt:
                print("interrupted, saving caches", file=sys.stderr, flush=True)
                for container in list(Container.running):
                    container.interrupt()
                raise  # leaving the pool waits for the builds to end
            for future in done:
                name = running.pop(future)
                try:
                    future.result()
                    print(f"{name}: done", flush=True)
                except Error as e:
                    errors[name] = str(e)
                    print(f"{name}: failed: {e}", file=sys.stderr, flush=True)
    return errors
