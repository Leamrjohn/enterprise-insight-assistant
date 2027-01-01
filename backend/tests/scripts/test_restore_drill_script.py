import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
RESTORE_SCRIPT = PROJECT_ROOT / "scripts" / "ops" / "restore-drill.ps1"


def _run_restore_script(
    backup_path: Path, target_database: str, *, dry_run: bool = False
) -> subprocess.CompletedProcess[str]:
    escaped_script = str(RESTORE_SCRIPT).replace("'", "''")
    escaped_backup = str(backup_path).replace("'", "''")
    dry_run_flag = " -DryRun" if dry_run else ""
    command = (
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
        "$password = ConvertTo-SecureString 'test-only' -AsPlainText -Force; "
        f"& '{escaped_script}' -BackupPath '{escaped_backup}' "
        f"-TargetDatabase '{target_database}' -DatabasePassword $password -Confirm:$false{dry_run_flag}"
    )
    return subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _write_manifest(
    backup_path: Path,
    *,
    checksum: str,
    created_at: datetime | None = None,
    alembic_version: str = "u8f9a0b1c2d3",
) -> None:
    timestamp = created_at or datetime.now(timezone.utc)
    manifest = {
        "schema_version": "postgres-backup-manifest/v1",
        "created_at_utc": timestamp.isoformat(),
        "database": "agent_platform",
        "dump_file": backup_path.name,
        "dump_bytes": backup_path.stat().st_size,
        "dump_sha256": checksum,
        "alembic_version": alembic_version,
        "public_table_count": 1,
        "critical_table_counts": {"analysis_tasks": 3},
    }
    backup_path.with_suffix(backup_path.suffix + ".manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )


def test_restore_drill_rejects_checksum_mismatch_before_database_access(
    tmp_path: Path,
) -> None:
    backup_path = tmp_path / "corrupt.dump"
    backup_path.write_bytes(b"not a PostgreSQL dump")
    _write_manifest(backup_path, checksum="0" * 64)

    result = _run_restore_script(backup_path, "agent_platform_restore_script_test")

    assert result.returncode != 0
    assert "Backup checksum does not match its manifest." in (
        result.stdout + result.stderr
    )


def test_restore_drill_rejects_application_database_before_database_access(
    tmp_path: Path,
) -> None:
    backup_path = tmp_path / "valid-integrity.dump"
    contents = b"integrity only; no database command should run"
    backup_path.write_bytes(contents)
    _write_manifest(backup_path, checksum=hashlib.sha256(contents).hexdigest())

    result = _run_restore_script(backup_path, "agent_platform")

    assert result.returncode != 0
    assert "Restore drill may not target an application database." in (
        result.stdout + result.stderr
    )


def test_restore_drill_dry_run_verifies_manifest_without_database_access(
    tmp_path: Path,
) -> None:
    backup_path = tmp_path / "valid-dry-run.dump"
    contents = b"dry-run integrity only"
    backup_path.write_bytes(contents)
    _write_manifest(backup_path, checksum=hashlib.sha256(contents).hexdigest())

    result = _run_restore_script(
        backup_path, "agent_platform_restore_script_test", dry_run=True
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["mode"] == "dry-run"
    assert payload["checksum_verified"] is True
    assert payload["database_accessed"] is False
    assert payload["alembic_version"] == "u8f9a0b1c2d3"
    assert payload["critical_tables"] == ["analysis_tasks"]


def test_restore_drill_rejects_stale_backup_in_dry_run(tmp_path: Path) -> None:
    backup_path = tmp_path / "stale.dump"
    contents = b"stale dump"
    backup_path.write_bytes(contents)
    _write_manifest(
        backup_path,
        checksum=hashlib.sha256(contents).hexdigest(),
        created_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )

    result = _run_restore_script(
        backup_path, "agent_platform_restore_script_test", dry_run=True
    )

    assert result.returncode != 0
    assert "exceeds the accepted RPO" in (result.stdout + result.stderr)
