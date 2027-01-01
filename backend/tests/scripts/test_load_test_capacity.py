from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
LOAD_SCRIPT = PROJECT_ROOT / "backend" / "scripts" / "ops" / "load_test_capacity.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("load_test_capacity", LOAD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_load_test_mock_mode_reports_percentiles_and_status_buckets(
    tmp_path: Path,
) -> None:
    mod = _load_script()
    out_file = tmp_path / "capacity.json"
    exit_code = mod.main(
        [
            "--url",
            "http://127.0.0.1:8000/health/ready",
            "--concurrency",
            "10",
            "--requests",
            "40",
            "--mock",
            "--json-output",
            str(out_file),
        ]
    )
    assert exit_code == 0
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["schema_version"] == "capacity-load-test/v1"
    assert report["mode"] == "mock"
    assert report["total_requests"] == 40
    assert report["status_buckets"]["2xx"] == 36
    assert report["status_buckets"]["429"] == 2
    assert report["status_buckets"]["5xx"] == 2
    assert report["error_count"] == 4
    assert report["error_rate"] == pytest.approx(0.1)
    latency = report["latency_ms"]
    assert (
        latency["min"]
        <= latency["p50"]
        <= latency["p95"]
        <= latency["p99"]
        <= latency["max"]
    )


def test_load_test_rejects_post_without_allow_write() -> None:
    mod = _load_script()
    with pytest.raises(ValueError, match="allow-write"):
        mod.run_load_test(
            url="http://127.0.0.1:8000/conversations/1/messages",
            method="POST",
            concurrency=5,
            total_requests=10,
            mock=True,
        )
