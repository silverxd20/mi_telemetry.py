"""Fixtures compartidas por la suite de leotelemetry."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture()
def telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Aísla ``%LOCALAPPDATA%`` y garantiza el cierre al terminar cada test."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    import leotelemetry

    leotelemetry.shutdown_telemetry()
    try:
        yield leotelemetry
    finally:
        leotelemetry.shutdown_telemetry()
        os.environ.setdefault("LOCALAPPDATA", str(tmp_path / "LocalAppData"))


@pytest.fixture()
def core():
    """Módulo interno, para verificar estado privado en los tests."""
    import leotelemetry._core

    return leotelemetry._core


def app_dir(base: Path, app_name: str) -> Path:
    """Carpeta de logs que usa el paquete para una app concreta."""
    return base / "LocalAppData" / app_name / "logs"


def flush_logs(module) -> None:
    """Fuerza al QueueListener a vaciar la cola antes de leer el archivo."""
    listener = getattr(module, "_listener", None)
    if listener is not None:
        listener.stop()
        listener.start()
