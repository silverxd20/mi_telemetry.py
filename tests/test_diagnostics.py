"""Pruebas del ZIP de diagnóstico."""

from __future__ import annotations

import logging
import zipfile

from conftest import flush_logs


def test_export_zip_contains_logs_and_diagnostics(telemetry, core, tmp_path):
    telemetry.init_telemetry("Diag App", "2.3.4", dsn="")
    telemetry.report_bug("algo raro", {"detalle": "x"})
    flush_logs(core)

    destination = tmp_path / "diagnostics"
    zip_path = telemetry.export_diagnostics_zip(destination)

    assert zip_path.is_file()

    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
        assert any(name.startswith("logs/") for name in names)
        assert "system_info.txt" in names
        assert "threads.txt" in names
        info = archive.read("system_info.txt").decode("utf-8", "replace")
        assert "Diag App" in info


def test_export_zip_without_init(telemetry, tmp_path):
    telemetry.shutdown_telemetry()

    destination = tmp_path / "diagnostics_sin_init"
    zip_path = telemetry.export_diagnostics_zip(destination)

    assert zip_path.is_file()

    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
        assert "system_info.txt" in names
        assert "threads.txt" in names


def test_shutdown_is_idempotent(telemetry, core):
    telemetry.init_telemetry("Shutdown App", "1.0", dsn="")
    telemetry.shutdown_telemetry()
    assert core._initialized is False
    telemetry.shutdown_telemetry()
    assert core._initialized is False


def test_reinit_does_not_duplicate_handlers(telemetry):
    def owned_handlers():
        return [
            handler
            for handler in logging.getLogger().handlers
            if getattr(handler, "_telemetry_owned", False)
        ]

    telemetry.init_telemetry("Double App", "1.0", dsn="")
    assert len(owned_handlers()) == 1

    telemetry.init_telemetry("Double App", "1.0", dsn="")
    assert len(owned_handlers()) == 1
