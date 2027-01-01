"""The manual rollback steps must stay in step with docker-compose.yml."""

import json
import re
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def test_runbook_rollback_rebuilds_every_backend_service() -> None:
    compose = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    # Long-running services built from the checkout; one-shot and test jobs have no restart.
    services = {
        name
        for name, spec in compose["services"].items()
        if "build" in spec and spec.get("restart") == "unless-stopped"
    }
    runbook = (PROJECT_ROOT / "docs" / "ops" / "production_runbook.md").read_text(
        encoding="utf-8"
    )
    lines = [line.split() for line in runbook.splitlines()]
    for command in (["build"], ["up", "-d", "--no-deps"]):
        prefix = ["docker", "compose", *command]
        listed = [set(w[len(prefix) :]) for w in lines if w[: len(prefix)] == prefix]
        assert services in listed, command
    assert "git switch --detach <target>" in runbook
    assert "rollback_release.py" not in runbook


def test_runbook_launch_checklist_covers_production_mode_and_proxy_format() -> None:
    runbook = (PROJECT_ROOT / "docs" / "ops" / "production_runbook.md").read_text(
        encoding="utf-8"
    )
    checklist = runbook.split("## 二、")[0]
    for name in ("APP_ENV=production", "JWT_SECRET", "TOOL_CONTEXT_SIGNING_KEY"):
        assert name in checklist
    example = re.search(r"TRUSTED_PROXY_CIDRS=(\[[^`]*\])", checklist)
    assert example and json.loads(example[1])
