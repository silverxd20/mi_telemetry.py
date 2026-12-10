"""Pruebas del núcleo: init, sanitización, contexto, hooks y decoradores."""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from conftest import app_dir, flush_logs


def test_init_creates_log_files(telemetry, core, tmp_path):
    telemetry.init_telemetry(
        "Init App", "9.9.9", dsn="", environment="testing", log_level=logging.INFO
    )

    assert core._initialized is True
    assert core._sentry_enabled is False
    assert telemetry.get_request_id() == "-"

    log_dir = app_dir(tmp_path, "Init App")
    assert log_dir.is_dir()
    assert (log_dir / "app.log").is_file()
    assert (log_dir / "native_crash.log").is_file()


def test_sanitize_data_redacts_keys_and_text():
    data = {
        "Authorization": "Bearer abcdefghijklmnop",
        "nested": {"access_token": "xyz", "ok": 1, "passwords": ["p1"]},
        "list": [{"password": "p"}, {"x-api-key": "k"}],
        "text": "https://x.test/?token=abc123&a=1 password=hunter2",
        "headers": {"Set-Cookie": "sid=1", "Content-Type": "application/json"},
    }

    import leotelemetry

    clean = leotelemetry.sanitize_data(data)

    assert clean["Authorization"] == "***REDACTED***"
    assert clean["nested"]["access_token"] == "***REDACTED***"
    assert clean["nested"]["ok"] == 1
    assert clean["list"][0]["password"] == "***REDACTED***"
    assert clean["list"][1]["x-api-key"] == "***REDACTED***"
    assert "abc123" not in clean["text"]
    assert "hunter2" not in clean["text"]
    assert clean["headers"]["Set-Cookie"] == "***REDACTED***"
    assert clean["headers"]["Content-Type"] == "application/json"


def test_sanitize_data_handles_cycles_and_depth():
    import leotelemetry

    cyclic: dict = {}
    cyclic["self"] = cyclic
    assert leotelemetry.sanitize_data(cyclic) is not None

    deep: dict = {}
    node = deep
    for _ in range(60):
        node["next"] = {}
        node = node["next"]
    assert isinstance(leotelemetry.sanitize_data(deep), dict)


def test_request_context_nested_and_exception_safe(telemetry):
    import leotelemetry

    telemetry.init_telemetry("Ctx App", "1.0", dsn="")

    with leotelemetry.request_context("A") as outer:
        assert outer == "A"
        assert leotelemetry.get_request_id() == "A"
        with leotelemetry.request_context("B"):
            assert leotelemetry.get_request_id() == "B"
        assert leotelemetry.get_request_id() == "A"

    assert leotelemetry.get_request_id() == "-"

    with pytest.raises(RuntimeError):
        with leotelemetry.request_context("C"):
            raise RuntimeError("boom contexto")

    assert leotelemetry.get_request_id() == "-"


def test_threads_have_independent_request_ids(telemetry, core, tmp_path):
    telemetry.init_telemetry("Thread App", "1.0", dsn="")

    def worker(index: int) -> None:
        with telemetry.request_context(f"req-{index}"):
            logging.getLogger("app.worker").warning("hola desde %s", index)
            time.sleep(0.02)

    threads = [
        threading.Thread(target=worker, args=(i,), name=f"Worker-{i}") for i in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    flush_logs(core)
    text = (app_dir(tmp_path, "Thread App") / "app.log").read_text(encoding="utf-8")

    for index in range(3):
        assert f"req=req-{index}" in text
        assert f"Worker-{index}" in text


@pytest.mark.filterwarnings("ignore")
def test_global_hooks_capture_errors(telemetry, core, tmp_path):
    telemetry.init_telemetry("Hooks App", "1.0", dsn="")

    try:
        raise RuntimeError("fallo principal")
    except RuntimeError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)

    try:
        raise ValueError("fallo en hilo")
    except ValueError as exc:
        threading.excepthook(
            SimpleNamespace(
                exc_type=type(exc),
                exc_value=exc,
                exc_traceback=exc.__traceback__,
                thread=threading.current_thread(),
            )
        )

    try:
        raise KeyError("fallo unraisable")
    except KeyError as exc:
        sys.unraisablehook(
            SimpleNamespace(
                exc_type=type(exc),
                exc_value=exc,
                exc_traceback=exc.__traceback__,
                err_msg="durante __del__",
                object=None,
            )
        )

    flush_logs(core)
    text = (app_dir(tmp_path, "Hooks App") / "app.log").read_text(encoding="utf-8")

    assert "fallo principal" in text
    assert "fallo en hilo" in text
    assert "fallo unraisable" in text


def test_tkinter_hook_is_idempotent(telemetry, core, tmp_path):
    telemetry.init_telemetry("Tk App", "1.0", dsn="")

    class FakeRoot:
        def __init__(self):
            self.calls = 0

        def report_callback_exception(self, exc_type, exc_value, exc_tb):
            self.calls += 1

    root = FakeRoot()
    telemetry.attach_tkinter_hook(root)
    telemetry.attach_tkinter_hook(root)

    try:
        raise KeyError("fallo tk")
    except KeyError as exc:
        root.report_callback_exception(type(exc), exc, exc.__traceback__)

    assert root.calls == 1

    flush_logs(core)
    text = (app_dir(tmp_path, "Tk App") / "app.log").read_text(encoding="utf-8")
    assert text.count("Excepción no controlada: KeyError: 'fallo tk'") == 1


def test_future_errors_are_captured(telemetry, core, tmp_path):
    telemetry.init_telemetry("Future App", "1.0", dsn="")

    with ThreadPoolExecutor(max_workers=2) as executor:
        future = executor.submit(lambda: 1 / 0)
        future.add_done_callback(telemetry.capture_future_errors)
        while not future.done():
            time.sleep(0.01)

    flush_logs(core)
    text = (app_dir(tmp_path, "Future App") / "app.log").read_text(encoding="utf-8")
    assert "ZeroDivisionError" in text


def test_monitor_bugs_sync_and_async(telemetry, core, tmp_path):
    telemetry.init_telemetry("Monitor App", "1.0", dsn="")

    @telemetry.monitor_bugs
    def bad_sync(value, token="super-secreto"):
        raise ValueError(f"fallo sync {value}")

    with pytest.raises(ValueError):
        bad_sync(1)

    @telemetry.monitor_bugs
    async def bad_async():
        raise RuntimeError("fallo async")

    async def main():
        await bad_async()

    with pytest.raises(RuntimeError):
        asyncio.run(main())

    flush_logs(core)
    text = (app_dir(tmp_path, "Monitor App") / "app.log").read_text(encoding="utf-8")

    assert "fallo sync" in text
    assert "fallo async" in text
    assert "super-secreto" not in text


def test_asyncio_hook(telemetry, core, tmp_path):
    telemetry.init_telemetry("Async App", "1.0", dsn="")

    async def scenario():
        loop = asyncio.get_running_loop()
        assert telemetry.attach_asyncio_hook(loop) is True
        assert telemetry.attach_asyncio_hook(loop) is True  # idempotente

        handler = loop.get_exception_handler()
        assert handler is not None
        handler(
            loop,
            {
                "message": "excepcion asyncio",
                "exception": ValueError("boom asyncio"),
                "task": asyncio.current_task(),
                "handle": None,
            },
        )

    asyncio.run(scenario())

    flush_logs(core)
    text = (app_dir(tmp_path, "Async App") / "app.log").read_text(encoding="utf-8")
    assert "boom asyncio" in text


@pytest.mark.filterwarnings("ignore")
def test_unraisablehook_from_real_gc(telemetry, core, tmp_path):
    telemetry.init_telemetry("GC App", "1.0", dsn="")

    class Destructor:
        def __del__(self):
            raise RuntimeError("fallo en __del__")

    obj = Destructor()
    del obj
    gc.collect()

    flush_logs(core)
    text = (app_dir(tmp_path, "GC App") / "app.log").read_text(encoding="utf-8")
    assert "fallo en __del__" in text


def test_report_bug_sanitizes_context(telemetry, core, tmp_path):
    telemetry.init_telemetry("Bug App", "1.0", dsn="")

    telemetry.report_bug(
        "estado imposible", {"cuentas": [], "token": "secreto123"}, level="warning"
    )

    flush_logs(core)
    text = (app_dir(tmp_path, "Bug App") / "app.log").read_text(encoding="utf-8")
    assert "estado imposible" in text
    assert "secreto123" not in text
