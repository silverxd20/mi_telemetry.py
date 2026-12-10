"""Pruebas básicas de la superficie pública del paquete."""

from __future__ import annotations

import re


def test_version_is_semver():
    import leotelemetry

    assert re.match(r"^\d+\.\d+\.\d+", leotelemetry.__version__)


def test_public_api_is_complete():
    import leotelemetry

    expected = {
        "init_telemetry",
        "shutdown_telemetry",
        "request_context",
        "get_request_id",
        "set_request_id",
        "sanitize_data",
        "validate_api_response",
        "report_bug",
        "monitor_bugs",
        "attach_tkinter_hook",
        "attach_asyncio_hook",
        "capture_future_errors",
        "install_all_hooks",
        "export_diagnostics_zip",
        "ApiValidationError",
    }

    assert expected <= set(leotelemetry.__all__)
    for name in expected:
        assert callable(getattr(leotelemetry, name))
