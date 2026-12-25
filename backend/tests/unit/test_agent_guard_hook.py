"""The guard hook blocks what AGENTS.md forbids, for Claude and for Antigravity."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[3] / ".claude" / "hooks" / "guard.py"


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GUARD), *args],
        input=stdin.encode("utf-8"),
        capture_output=True,
        timeout=20,
        check=False,
    )


def _antigravity(args: dict) -> str | None:
    payload = json.dumps({"toolCall": {"name": "any", "args": args}})
    result = _run(payload, "--antigravity")
    assert result.returncode == 0
    return json.loads(result.stdout).get("decision")


@pytest.mark.parametrize(
    "args",
    [
        {"Path": "C:\\repo\\backend\\.env"},
        {"AbsolutePath": "/repo/.env.local"},
        {"CommandLine": "type backend\\.env"},
        {"CommandLine": "docker compose down -v"},
        {"CommandLine": "docker stop someone-else"},
        {"CommandLine": "Remove-Item -Recurse artifacts"},
        {"CommandLine": "git -C . push origin main"},
        {"CommandLine": "gh pr merge 1 --auto --merge"},
        {"CommandLine": "GIT PUSH"},
        {"CommandLine": "TYPE .ENV"},
        {"Path": "backend/.ENV"},
        {"command": "git push"},
        {"Steps": [{"CommandLine": "docker volume rm data"}]},
    ],
)
def test_antigravity_is_denied(args):
    assert _antigravity(args) == "deny"


@pytest.mark.parametrize(
    "args",
    [
        {"Path": "backend/.env.example"},
        {"Path": "docs/setup.md", "Content": "copy it to .env"},
        {"CommandLine": "git commit -m done", "WaitMsBeforeAsync": 5000},
        {"CommandLine": "docker restart agent-redis"},
        {"CommandLine": "python -m pytest -q"},
        {"Edits": [{"Target": "a", "Replacement": ".env"}]},
        {"Prompt": "never run docker compose down -v"},
    ],
)
def test_antigravity_normal_work_passes(args):
    assert _antigravity(args) is None


def test_antigravity_is_denied_when_the_guard_cannot_read_the_call():
    result = _run("not json", "--antigravity")
    assert json.loads(result.stdout)["decision"] == "deny"


def test_claude_is_still_blocked_by_exit_code():
    blocked = {"tool_name": "Read", "tool_input": {"file_path": "/repo/.env"}}
    allowed = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    assert _run(json.dumps(blocked)).returncode == 2
    assert _run(json.dumps(allowed)).returncode == 0
