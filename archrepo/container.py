"""Throwaway podman containers.

Files are passed as tar streams instead of bind mounts. This keeps ownership correct no matter
whether podman runs rootless, as root or on a CI runner.
"""

import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO

from .util import Error


PLATFORMS = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}


class CommandFailed(Error):
    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


class CommandTimeout(Error):
    pass


def podman() -> list[str]:
    """The podman command, e.g. ARCHREPO_PODMAN='sudo podman'."""
    return shlex.split(os.environ.get("ARCHREPO_PODMAN", "podman"))


class Interrupted(Error):
    pass


class Container:
    running: set["Container"] = set()

    def __init__(self, image: str, arch: str, log: BinaryIO | None = None, network: bool = True):
        self.image = image
        self.arch = arch
        self.log = log or sys.stdout.buffer
        self.network = network
        self.id = ""
        self.interrupted = False

    def __enter__(self) -> "Container":
        args = [*podman(), "run", "--detach", "--rm", "--pull=newer", "--user=root", "--pids-limit=-1"]
        if platform := PLATFORMS.get(self.arch):
            args.append(f"--platform={platform}")
        if not self.network:
            args.append("--network=none")
        try:
            result = subprocess.run(
                [*args, self.image, "sleep", "infinity"], capture_output=True, text=True
            )
        except FileNotFoundError as e:
            raise Error("podman is not installed") from e
        if result.returncode != 0:
            raise Error(f"cannot start container: {result.stderr.strip()}")
        self.id = result.stdout.strip().splitlines()[-1]
        Container.running.add(self)
        try:
            self._check_arch()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _check_arch(self) -> None:
        """podman only warns if there is no image for the platform."""
        try:
            actual = self.output("uname -m").strip()
        except CommandFailed as e:
            raise Error(
                f"cannot run {self.arch} containers of {self.image} on this machine "
                f"(no such image, or qemu-user-static-binfmt is missing): {e}"
            ) from e
        if actual != self.arch:
            raise Error(f"{self.image} is not available for {self.arch}, got {actual}")

    def __exit__(self, *_) -> None:
        Container.running.discard(self)
        subprocess.run([*podman(), "rm", "--force", "--time=0", self.id], capture_output=True)

    def _exec(self, args: list[str], user: str, env: dict[str, str] | None = None, stdin: bool = False):
        options = [f"--user={user}", *(f"--env={k}={v}" for k, v in (env or {}).items())]
        if stdin:
            options.append("--interactive")
        return [*podman(), "exec", *options, self.id, *args]

    def run(
        self,
        script: str,
        *args: str,
        user: str = "root",
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        tries: int = 1,
    ) -> None:
        """Run a bash script; args are available as $1, $2, ..."""
        command = self._exec(["bash", "-euo", "pipefail", "-c", script, "archrepo", *args], user, env)
        for attempt in range(1, tries + 1):
            self.log.flush()
            # In its own session, so Ctrl+C reaches only us and caches can still be saved.
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                returncode = process.wait(timeout)
            except BaseException as e:
                self._kill_all()
                process.wait()
                if isinstance(e, subprocess.TimeoutExpired):
                    raise CommandTimeout(f"timed out after {timeout / 60:.0f} minutes") from e
                raise
            if returncode == 0:
                return
            if self.interrupted:
                raise Interrupted("interrupted")
        raise CommandFailed(f"command failed with exit code {returncode}", returncode)

    def interrupt(self) -> None:
        """Stop the current command, called from another thread."""
        self.interrupted = True
        self._kill_all()

    def _kill_all(self) -> None:
        """Kill everything but the container's main process."""
        subprocess.run(self._exec(["bash", "-c", "kill -KILL -1"], "root"), capture_output=True)

    def output(self, script: str, *args: str, user: str = "root") -> str:
        command = self._exec(["bash", "-euo", "pipefail", "-c", script, "archrepo", *args], user)
        result = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise CommandFailed(result.stderr.strip() or "command failed", result.returncode)
        return result.stdout

    def write(self, path: str, content: str) -> None:
        command = self._exec(["tee", path], "root", stdin=True)
        subprocess.run(command, input=content.encode(), stdout=subprocess.DEVNULL, check=True)

    def put(self, source: Path, dest: str, user: str = "root") -> None:
        """Copy the content of a directory into the container."""
        pack = subprocess.Popen(["tar", "-C", str(source), "-c", "."], stdout=subprocess.PIPE)
        script = 'mkdir -p "$1" && tar -C "$1" --no-same-owner -x'
        unpack = subprocess.run(
            self._exec(["bash", "-c", script, "put", dest], user, stdin=True), stdin=pack.stdout
        )
        pack.stdout.close()
        if pack.wait() != 0 or unpack.returncode != 0:
            raise Error(f"cannot copy {source} into the container")

    def get(self, source: str, dest: Path) -> None:
        """Copy the content of a directory out of the container."""
        dest.mkdir(parents=True, exist_ok=True)
        pack = subprocess.Popen(self._exec(["tar", "-C", source, "-c", "."], "root"), stdout=subprocess.PIPE)
        unpack = subprocess.run(["tar", "-C", str(dest), "--no-same-owner", "-x"], stdin=pack.stdout)
        pack.stdout.close()
        if pack.wait() != 0 or unpack.returncode != 0:
            raise Error(f"cannot copy {source} out of the container")

    def restore_archive(self, archive: Path, dest: str) -> None:
        with archive.open("rb") as f:
            command = self._exec(["tar", "-C", dest, "--zstd", "-xp"], "root", stdin=True)
            if subprocess.run(command, stdin=f).returncode != 0:
                raise Error("cannot restore cache")

    def save_archive(self, base: str, archive: Path) -> None:
        # The posix format keeps sub-second timestamps, which cargo relies on.
        script = 'tar -C "$1" --format=posix -c . | zstd -q -T0 -3'
        partial = archive.with_suffix(".part")
        with partial.open("wb") as f:
            command = self._exec(["bash", "-o", "pipefail", "-c", script, "save", base], "root")
            returncode = subprocess.run(command, stdout=f).returncode
        if returncode != 0:
            partial.unlink()
            raise Error("cannot save cache")
        partial.rename(archive)
