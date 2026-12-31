"""Run a parser of untrusted files as a child that cannot take this process down."""

import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

# Tesseract with Chinese and English needs under 300 MB for a rendered page.
MAX_TOOL_MEMORY_BYTES = 1024**3
MAX_TOOL_OUTPUT_BYTES = 10_000_000


class ChildTimeoutError(Exception):
    """The child ran too long and was killed."""


class ChildOutputError(Exception):
    """The child printed too much and was killed."""


def run_isolated(
    script: Path, file_path: Path, *, timeout_seconds: float, max_output_bytes: int
) -> tuple[int, bytes]:
    """The exit code and standard output of ``python -I script file_path``.

    No more than ``max_output_bytes`` are ever held here, and standard error is
    not read, so a script reports its reason for failing on standard output.
    """
    return _run(
        [sys.executable, "-I", str(script.resolve()), str(file_path)],
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
    )


def run_tool(
    command: Sequence[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run an installed program such as Tesseract on an untrusted file.

    Like ``subprocess.run``, but its memory and what it prints are limited too.
    """
    try:
        exit_code, output = _run(
            command,
            timeout_seconds=timeout,
            max_output_bytes=MAX_TOOL_OUTPUT_BYTES,
            max_memory_bytes=MAX_TOOL_MEMORY_BYTES,
        )
    except ChildTimeoutError as exc:
        raise subprocess.TimeoutExpired(command, timeout) from exc
    text = output.decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(command, exit_code, text, "")


def _run(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    max_output_bytes: int,
    max_memory_bytes: int | None = None,
) -> tuple[int, bytes]:
    timed_out = threading.Event()
    with subprocess.Popen(
        command,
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
            if max_memory_bytes is not None and sys.platform == "linux":
                import resource

                limits = (max_memory_bytes, max_memory_bytes)
                with suppress(ProcessLookupError):  # it has ended already
                    resource.prlimit(child.pid, resource.RLIMIT_AS, limits)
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
