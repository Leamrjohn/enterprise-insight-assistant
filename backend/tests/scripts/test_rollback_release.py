from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any, Self

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ROLLBACK_SCRIPT = PROJECT_ROOT / "backend" / "scripts" / "ops" / "rollback_release.py"


def _load_rollback() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rollback_release", ROLLBACK_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def test_rollback_dry_run_never_touches_stateful_services_or_downgrades() -> None:
    mod = _load_rollback()
    report = mod.run_rollback(target_tag="v1.2.3", execute=False)
    assert report["mode"] == "dry-run"
    assert report["schema_migration_policy"] == "never_auto_downgrade"
    assert report["ready_check_performed"] is False
    assert "postgres" not in report["services"]
    assert "redis" not in report["services"]
    flat = " ".join(" ".join(cmd) for cmd in report["commands"]).lower()
    assert "downgrade" not in flat
    assert "down -v" not in flat


def test_rollback_rejects_invalid_tag_and_downgrade_flag() -> None:
    mod = _load_rollback()
    with pytest.raises(ValueError, match="Invalid target tag"):
        mod.validate_target_tag("v1.0;rm -rf /")
    with pytest.raises(SystemExit, match="forbidden"):
        mod.main(["--target-tag", "v1.0.0", "--allow-alembic-downgrade"])


def test_rollback_execute_checks_readiness_ok_and_failure() -> None:
    mod = _load_rollback()
    ok_runner = lambda cmd: subprocess.CompletedProcess(cmd, 0, "", "")
    ok_report = mod.run_rollback(
        target_tag="v1.2.2",
        execute=True,
        timeout_seconds=0.0,
        runner=ok_runner,
        opener=lambda _req, timeout=3.0: _FakeResponse(200, {"status": "ok"}),
    )
    assert ok_report["status"] == "ok"
    assert ok_report["ready_check_performed"] is True

    fail_report = mod.run_rollback(
        target_tag="v1.2.2",
        execute=True,
        timeout_seconds=0.0,
        runner=ok_runner,
        opener=lambda _req, timeout=3.0: _FakeResponse(503, {"status": "degraded"}),
    )
    assert fail_report["status"] == "readiness_check_failed"
