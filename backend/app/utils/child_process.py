"""Run a parser of untrusted files as a child that cannot take this process down."""

import subprocess
import sys
import threading
from pathlib import Path


class ChildTimeoutError(Exception):
    """The child ran too long and was killed."""


class ChildOutputError(Exception):
    """The child printed too much and was killed."""


def run_isolated(
    script: Path,
    file_path: Path,
    *arguments: str,
    timeout_seconds: float,
    max_output_bytes: int,
) -> tuple[int, bytes]:
    """The exit code and standard output of ``python -I script file_path [arguments]``.

    No more than ``max_output_bytes`` are ever held here, and standard error is
    not read, so a script reports its reason for failing on standard output.
    """
    timed_out = threading.Event()
    with subprocess.Popen(
        [sys.executable, "-I", str(script.resolve()), str(file_path), *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:

        def stop() -> None:
            timed_out.set()
            child.kill()

        timer = threading.Timer(timeout_seconds, stop)
        timer.start()
        try:
            assert child.stdout is not None
            output = child.stdout.read(max_output_bytes + 1)
            if len(output) > max_output_bytes:
                raise ChildOutputError
            exit_code = child.wait()
        finally:
            timer.cancel()
            child.kill()
    if timed_out.is_set():
        raise ChildTimeoutError
    return exit_code, output
