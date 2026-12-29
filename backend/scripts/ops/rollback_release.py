"""Safe code-only rollback rehearsal script.

Switches application services to a previously built image tag / git tag without
ever executing destructive ``alembic downgrade`` commands or touching database
volumes. Defaults to dry-run mode; pass ``--execute`` only during an approved
rollback window.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SAFE_TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
APP_SERVICES = ("api", "worker", "report-worker", "beat", "frontend")
FORBIDDEN_FRAGMENTS = ("downgrade", "down -v", "volume rm", "dropdb", "truncate")

OpenerFunc = Callable[[Request, float], Any]
RunnerFunc = Callable[[list[str]], subprocess.CompletedProcess[str]]


def validate_target_tag(tag: str) -> str:
    """Reject empty, shell-like, or path-traversal image/git tags."""
    cleaned = tag.strip()
    if not SAFE_TAG_PATTERN.match(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid target tag {tag!r}; expected [A-Za-z0-9._-] without '..'."
        )
    return cleaned


def build_rollback_commands(
    *,
    target_tag: str,
    compose_file: str,
    services: tuple[str, ...] = APP_SERVICES,
) -> list[list[str]]:
    """Build deterministic docker compose commands that only touch app services."""
    tag = validate_target_tag(target_tag)
    if not services:
        raise ValueError("At least one application service is required.")
    for service in services:
        if service in {"postgres", "redis", "localstack"}:
            raise ValueError(
                f"Refusing to include stateful service {service!r} in code rollback."
            )
    commands = [
        [
            "docker",
            "compose",
            "-f",
            compose_file,
            "pull",
            *services,
        ],
        [
            "docker",
            "compose",
            "-f",
            compose_file,
            "up",
            "-d",
            "--no-deps",
            *services,
        ],
    ]
    _assert_safe_commands(commands, tag)
    return commands


def _assert_safe_commands(commands: list[list[str]], target_tag: str) -> None:
    for cmd in commands:
        joined = " ".join(cmd).lower()
        for forbidden in FORBIDDEN_FRAGMENTS:
            if forbidden in joined:
                raise ValueError(
                    f"Unsafe rollback command blocked ({forbidden!r}) for tag {target_tag}."
                )


def verify_readiness(
    ready_url: str,
    *,
    timeout_seconds: float = 60.0,
    poll_interval_seconds: float = 2.0,
    request_timeout_seconds: float = 3.0,
    opener: OpenerFunc = urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, dict[str, Any]]:
    """Poll ``/health/ready`` until HTTP 200 with ``{\"status\": \"ok\"}`` or timeout."""
    deadline = monotonic_fn() + max(timeout_seconds, 0.0)
    last_detail: dict[str, Any] = {"url": ready_url, "status": "unreachable"}

    while True:
        req = Request(ready_url, method="GET")
        try:
            with opener(req, timeout=request_timeout_seconds) as resp:  # type: ignore[call-arg]
                raw_status = getattr(resp, "status", None)
                code = int(raw_status if raw_status is not None else resp.getcode())
                raw = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw[:200]}
            last_detail = {"url": ready_url, "http_status": code, "body": payload}
            if (
                code == 200
                and isinstance(payload, dict)
                and payload.get("status") == "ok"
            ):
                return True, last_detail
        except HTTPError as exc:
            last_detail = {
                "url": ready_url,
                "http_status": exc.code,
                "error": str(exc.reason),
            }
        except (URLError, TimeoutError, OSError) as exc:
            last_detail = {"url": ready_url, "error": str(exc)}

        if monotonic_fn() >= deadline:
            return False, last_detail
        sleep_fn(poll_interval_seconds)


def run_rollback(
    *,
    target_tag: str,
    compose_file: str = "docker-compose.yml",
    ready_url: str = "http://127.0.0.1:8000/health/ready",
    timeout_seconds: float = 60.0,
    execute: bool = False,
    runner: RunnerFunc | None = None,
    opener: OpenerFunc = urlopen,
) -> dict[str, Any]:
    """Build or execute a safe code-only rollback plan."""
    tag = validate_target_tag(target_tag)
    commands = build_rollback_commands(target_tag=tag, compose_file=compose_file)
    report: dict[str, Any] = {
        "mode": "execute" if execute else "dry-run",
        "target_tag": tag,
        "compose_file": compose_file,
        "services": list(APP_SERVICES),
        "schema_migration_policy": "never_auto_downgrade",
        "ready_url": ready_url,
        "commands": commands,
    }
    if not execute:
        report["ready_check_performed"] = False
        return report

    exec_runner: RunnerFunc = runner or (
        lambda cmd: subprocess.run(cmd, check=False, capture_output=True, text=True)
    )
    executed: list[dict[str, Any]] = []
    for cmd in commands:
        result = exec_runner(cmd)
        executed.append({"command": cmd, "returncode": result.returncode})
        if result.returncode != 0:
            report["executed"] = executed
            report["ready_check_performed"] = False
            report["status"] = "rollback_command_failed"
            return report

    report["executed"] = executed
    ready_ok, ready_detail = verify_readiness(
        ready_url, timeout_seconds=timeout_seconds, opener=opener
    )
    report["ready_check_performed"] = True
    report["ready_check"] = ready_detail
    report["status"] = "ok" if ready_ok else "readiness_check_failed"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe code-only rollback drill (never runs alembic downgrade)."
    )
    parser.add_argument("--target-tag", required=True, help="Target image or git tag.")
    parser.add_argument("--compose-file", default="docker-compose.yml")
    parser.add_argument("--ready-url", default="http://127.0.0.1:8000/health/ready")
    parser.add_argument("--timeout-seconds", type=float, default=60.0)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print plan without touching containers (default).",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Execute rollback commands against docker compose.",
    )
    parser.add_argument(
        "--allow-alembic-downgrade",
        action="store_true",
        help="Always rejected; kept only to fail loudly if passed by automation.",
    )
    args = parser.parse_args(argv)
    if args.allow_alembic_downgrade:
        raise SystemExit(
            "ERROR: automatic alembic downgrade is strictly forbidden during rollback."
        )

    report = run_rollback(
        target_tag=args.target_tag,
        compose_file=args.compose_file,
        ready_url=args.ready_url,
        timeout_seconds=args.timeout_seconds,
        execute=bool(args.execute),
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.execute and report.get("status") != "ok":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
