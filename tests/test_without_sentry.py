"""El paquete debe funcionar sin sentry-sdk ni pydantic instalados."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

SCRIPT = r"""
import os
import sys
import tempfile

class BlockSentry:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "sentry_sdk" or fullname.startswith("sentry_sdk."):
            raise ImportError("sentry bloqueado para test")
        return None

sys.meta_path.insert(0, BlockSentry())
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="leotelemetry_nosentry_")

import leotelemetry
import leotelemetry._core as core

assert not core._HAS_SENTRY, "sentry deberia estar bloqueado"
leotelemetry.init_telemetry("NoSentry", "1.0", dsn="https://public@example.invalid/1")
assert core._sentry_enabled is False
leotelemetry.report_bug("bug sin sentry", {"token": "x"})

try:
    raise ValueError("excepcion sin sentry")
except ValueError as exc:
    core._capture_exception(exc)

leotelemetry.shutdown_telemetry()
print("NO SENTRY OK")
"""


def test_package_works_without_sentry(tmp_path):
    script = tmp_path / "no_sentry.py"
    script.write_text(SCRIPT, encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(script)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "NO SENTRY OK" in result.stdout
