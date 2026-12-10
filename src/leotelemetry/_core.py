"""Telemetría reutilizable para aplicaciones Python de escritorio en Windows.

Este módulo es **independiente de la lógica de negocio**: se configura una sola
vez con :func:`init_telemetry` y desde ese momento registra en local (y, si se
indica un DSN, en Sentry) cualquier error o anomalía:

* Excepciones no controladas en el hilo principal (``sys.excepthook``).
* Excepciones en hilos secundarios (``threading.excepthook``).
* Excepciones ignoradas al recolectar basura / ``__del__`` (``sys.unraisablehook``).
* Errores en callbacks de Tkinter / CustomTkinter (``report_callback_exception``).
* Tareas o corutinas ``asyncio`` sin ``await`` (``loop.set_exception_handler``).
* Excepciones ocultas en ``concurrent.futures.Future``.
* Crashes nativos / segfaults de librerías en C (``faulthandler``).
* Warnings de Python y de terceros (``logging.captureWarnings``).
* Respuestas de API cambiadas o redirecciones a login/captcha
  (:func:`validate_api_response`).
* Bugs de lógica sin excepción (:func:`report_bug`, ``@monitor_bugs``).

Dependencias
------------
Obligatorias: ninguna (todo con la biblioteca estándar).

Opcionales (muy recomendadas)::

    pip install sentry-sdk pydantic

* ``sentry-sdk``: solo se usa si se pasa un ``dsn`` válido.
* ``pydantic``: solo se usa si se pasa ``schema`` a
  :func:`validate_api_response`; es compatible con pydantic v1 y v2.

``requests`` y ``httpx`` no se importan: la validación de respuestas usa
duck typing, así que funciona con ambos (y con cualquier objeto parecido).

Uso mínimo
----------
::

    import os
    from telemetry import init_telemetry, request_context, monitor_bugs

    init_telemetry(
        app_name="MiApp",
        app_version="1.0.0",
        dsn=os.getenv("SENTRY_DSN"),          # opcional
        environment="production",
    )

    with request_context():                      # req=<uuid> en cada línea
        descargar_datos()

    @monitor_bugs
    def descargar_datos() -> None:
        ...

Nota de seguridad: :func:`sanitize_data` se aplica a los datos que este módulo
adjunta a los logs y a los eventos de Sentry (cabeceras, cuerpos de respuesta,
variables locales de los stack traces, argumentos de ``@monitor_bugs``...).
Aun así, evita loguear secretos a mano; la telemetría no puede adivinar todo.

El módulo está pensado para no tumbar nunca la app: todos los puntos de entrada
están protegidos y, si algo falla dentro de la telemetría, se escribe un aviso
en ``stderr`` y se continúa.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import ctypes
import faulthandler
import functools
import hashlib
import importlib.metadata
import inspect
import json
import logging
import logging.handlers
import os
import platform
import queue
import re
import sys
import tempfile
import threading
import traceback
import uuid
import zipfile
from collections.abc import Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "ApiValidationError",
    "attach_asyncio_hook",
    "attach_tkinter_hook",
    "capture_future_errors",
    "export_diagnostics_zip",
    "get_request_id",
    "init_telemetry",
    "install_all_hooks",
    "monitor_bugs",
    "report_bug",
    "request_context",
    "sanitize_data",
    "set_request_id",
    "shutdown_telemetry",
    "validate_api_response",
]

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# Dependencias opcionales
# ---------------------------------------------------------------------------

try:  # pragma: no cover - depende del entorno
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    _HAS_SENTRY = True
    try:
        _SENTRY_MAJOR = int(str(getattr(sentry_sdk, "VERSION", "0")).split(".")[0])
    except Exception:
        _SENTRY_MAJOR = 0
except Exception:  # pragma: no cover - sentry es opcional
    sentry_sdk = None  # type: ignore[assignment]
    LoggingIntegration = None  # type: ignore[assignment]
    _HAS_SENTRY = False
    _SENTRY_MAJOR = 0

# ---------------------------------------------------------------------------
# Constantes y estado global
# ---------------------------------------------------------------------------

_REDACTED = "***REDACTED***"
_LOGGER_NAME = "leotelemetry"
_DEFAULT_LOG_LEVEL = logging.INFO
_MAX_SANITIZE_DEPTH = 12
_MAX_CONTAINER_ITEMS = 200
_MAX_STRING_LENGTH = 4_000

#: Nombre del ``ContextVar`` tal y como se pide en la especificación.
_REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

#: Fragmentos de clave (normalizados) que se sustituyen por ``***REDACTED***``.
_SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "authorization",
    "cookie",
    "xapikey",
    "apikey",
    "token",
    "password",
    "passwd",
    "secret",
    "session",
    "csrf",
    "dsn",
    "privatekey",
)

_URL_HINTS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "/sign_in",
    "/auth/",
    "/auth?",
    "/authenticate",
    "/session/new",
    "/sso",
    "captcha",
    "challenge",
)

_BODY_HINTS: tuple[str, ...] = (
    "login required",
    "please log in",
    "please login",
    "sign in to continue",
    "you need to log in",
    "captcha",
    "g-recaptcha",
    "hcaptcha",
    "cf-challenge",
    "challenge-platform",
    "just a moment",
    "enable javascript and cookies to continue",
    "access denied",
)

_HTML_PREFIXES: tuple[str, ...] = ("<!doctype html", "<html", "<head", "<body", "<?xml")

#: Regex de redacción de secretos dentro de cadenas (cuerpos no JSON, URLs...).
_SECRET_STRING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]{8,}=*"),
    re.compile(
        r"(?i)"
        r"((?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|api[_-]?key|apikey|"
        r"x-api-key|password|passwd|secret|client[_-]?secret|authorization|cookie)"
        r"\s*['\"]?\s*[=:]\s*)"
        r"(\"[^\"]{1,500}\"|'[^']{1,500}'|[^\s&,;\"']{1,500})"
    ),
    re.compile(
        r"(?i)"
        r"(\"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|api[_-]?key|apikey|"
        r"x-api-key|password|passwd|secret|client[_-]?secret|authorization|cookie)\""
        r"\s*:\s*)"
        r"(\"(?:[^\"\\]|\\.){1,500}\")"
    ),
)

_thread_state = threading.local()
_lock = threading.RLock()

_initialized: bool = False
_atexit_registered: bool = False

_app_name: str = "app"
_app_version: str = "0.0.0"
_environment: str = "production"
_user_id: str | None = None
_log_level: int = _DEFAULT_LOG_LEVEL
_log_dir: Path | None = None
_log_file: Path | None = None
_native_crash_file: Path | None = None
_native_file_handle: Any = None
_faulthandler_enabled: bool = False
_hang_watchdog_enabled: bool = False

_log_queue: queue.SimpleQueue[Any] | None = None
_listener: logging.handlers.QueueListener | None = None
_queue_handler: logging.handlers.QueueHandler | None = None
_console_handler: logging.StreamHandler[Any] | None = None
_emergency_handler: logging.StreamHandler[Any] | None = None

_record_factory_installed: bool = False
_sentry_enabled: bool = False
_original_root_level: int | None = None

_ORIGINAL_RECORD_FACTORY = logging.getLogRecordFactory()
_ORIGINAL_SYS_EXCEPTHOOK = sys.excepthook
_ORIGINAL_UNRAISABLEHOOK = getattr(sys, "unraisablehook", None)
_ORIGINAL_THREADING_EXCEPTHOOK = getattr(threading, "excepthook", None)

_logger = logging.getLogger(_LOGGER_NAME)
if not _logger.handlers:
    _logger.addHandler(logging.NullHandler())


# ---------------------------------------------------------------------------
# Utilidades internas seguras
# ---------------------------------------------------------------------------


def _fallback_stderr(message: str, exc_text: str | None = None) -> None:
    """Escribe en stderr sin volver a usar ``logging`` (anti-recursión)."""
    try:
        sys.stderr.write(f"[telemetry] {message}\n")
        if exc_text:
            sys.stderr.write(f"{exc_text}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _truncate(value: Any, limit: int = _MAX_STRING_LENGTH) -> str:
    """Convierte a texto y recorta de forma segura."""
    try:
        text = value if isinstance(value, str) else str(value)
    except Exception:
        text = f"<{type(value).__name__}>"
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[+{len(text) - limit} chars]"


def _safe_repr(value: Any, limit: int = 500) -> str:
    """``repr`` que nunca lanza y nunca devuelve algo gigante."""
    try:
        return _truncate(repr(value), limit)
    except Exception:
        return f"<{type(value).__name__}>"


def _coerce_log_level(level: Any) -> int:
    """Acepta ``logging.INFO``, ``"INFO"``, ``"info"``... y cae en INFO."""
    if isinstance(level, int):
        return level
    try:
        value = logging.getLevelName(str(level).strip().upper())
        return int(value) if isinstance(value, int) else _DEFAULT_LOG_LEVEL
    except Exception:
        return _DEFAULT_LOG_LEVEL


def _current_task_name() -> str:
    """Nombre de la tarea asyncio actual (o ``"-"`` fuera de un loop)."""
    try:
        task = asyncio.current_task()
        if task is not None:
            try:
                return str(task.get_name())
            except Exception:
                return "task"
    except Exception:
        pass
    return "-"


def _request_id_from_context() -> str:
    try:
        value = _REQUEST_ID.get()
        return str(value) if value else "-"
    except Exception:
        return "-"


# ---------------------------------------------------------------------------
# Sanitización
# ---------------------------------------------------------------------------


def _normalize_key(key: Any) -> str:
    try:
        return re.sub(r"[\s_.\-]+", "", str(key).strip().lower())
    except Exception:
        return ""


def _is_sensitive_key(key: Any) -> bool:
    """True si la clave parece contener credenciales."""
    compact = _normalize_key(key)
    if not compact:
        return False
    return any(part in compact for part in _SENSITIVE_KEY_PARTS)


def _sanitize_string(text: str) -> str:
    """Redacta credenciales embebidas en texto libre y recorta."""
    try:
        for pattern in _SECRET_STRING_PATTERNS:
            text = pattern.sub(lambda match: f"{match.group(1)}{_REDACTED}", text)
    except Exception:
        pass
    return _truncate(text, _MAX_STRING_LENGTH)


def sanitize_data(data: Any, _depth: int = 0, _seen: set[int] | None = None) -> Any:
    """Devuelve una copia de ``data`` con credenciales redactadas.

    Recorre diccionarios y listas (también tuplas y conjuntos) de forma
    recursiva. Las claves sensibles (``authorization``, ``cookie``,
    ``set-cookie``, ``x-api-key``, ``token``, ``password``, ``secret`` y
    variantes como ``access_token``, ``client_secret`` o ``dsn``) se sustituyen
    por ``"***REDACTED***"``. También redacta secretos embebidos en cadenas
    (``Bearer ...``, ``token=...``) y protege contra referencias circulares,
    profundidad excesiva y estructuras enormes.

    Los objetos que no son contenedores se representan con ``repr`` truncado,
    sin introspección (evita ejecutar código o serializar objetos raros).

    Esta función nunca lanza: ante cualquier problema devuelve un marcador
    seguro.
    """
    try:
        if _depth > _MAX_SANITIZE_DEPTH:
            return "<max-depth>"

        if _seen is None:
            _seen = set()

        if isinstance(data, Mapping):
            object_id = id(data)
            if object_id in _seen:
                return "<circular>"
            _seen.add(object_id)
            try:
                result: dict[str, Any] = {}
                for index, (key, value) in enumerate(data.items()):
                    if index >= _MAX_CONTAINER_ITEMS:
                        result["..."] = f"<{len(data)} items>"
                        break
                    text_key = _truncate(str(key), 200)
                    if _is_sensitive_key(key):
                        result[text_key] = _REDACTED
                    else:
                        result[text_key] = sanitize_data(value, _depth + 1, _seen)
                return result
            finally:
                _seen.discard(object_id)

        if isinstance(data, (list, tuple, set, frozenset)):
            object_id = id(data)
            if object_id in _seen:
                return "<circular>"
            _seen.add(object_id)
            try:
                items = list(data)
                sanitized = [
                    sanitize_data(item, _depth + 1, _seen)
                    for item in items[:_MAX_CONTAINER_ITEMS]
                ]
                if len(items) > _MAX_CONTAINER_ITEMS:
                    sanitized.append(f"<{len(items)} items>")
                return sanitized
            finally:
                _seen.discard(object_id)

        if isinstance(data, (bytes, bytearray)):
            try:
                return _sanitize_string(bytes(data).decode("utf-8", "replace"))
            except Exception:
                return "<bytes>"

        if isinstance(data, str):
            return _sanitize_string(data)

        if data is None or isinstance(data, (bool, int, float)):
            return data

        # Cualquier otro objeto: repr truncado, sin inspeccionar atributos.
        return f"<{type(data).__name__}: {_safe_repr(data, 500)}>"
    except Exception:
        return "<unserializable>"


# ---------------------------------------------------------------------------
# Rutas y utilidades del sistema
# ---------------------------------------------------------------------------


def _sanitize_app_name(name: Any) -> str:
    """Convierte un nombre de app en un nombre de carpeta seguro."""
    try:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name or "app"))
        cleaned = cleaned.strip(" .")
        return cleaned[:60] or "app"
    except Exception:
        return "app"


def _resolve_log_dir(app_name: str) -> Path:
    """Devuelve (y crea) ``%LOCALAPPDATA%\\<app>\\logs`` con fallbacks."""
    safe_name = _sanitize_app_name(app_name)
    candidates: list[Path] = []

    local_appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / safe_name / "logs")

    candidates.append(Path.home() / "AppData" / "Local" / safe_name / "logs")
    candidates.append(Path(tempfile.gettempdir()) / "leotelemetry" / safe_name / "logs")

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return candidate
        except Exception as exc:  # pragma: no cover - depende del sistema
            last_error = exc

    raise OSError(f"No se pudo crear la carpeta de logs: {last_error}")


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _memory_info() -> tuple[int | None, int | None]:
    """(total_mb, disponible_mb) en Windows; ``(None, None)`` si no se puede."""
    if os.name != "nt":
        return None, None
    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None, None
        return (
            int(status.ullTotalPhys // (1024 * 1024)),
            int(status.ullAvailPhys // (1024 * 1024)),
        )
    except Exception:
        return None, None


def _desktop_dir() -> Path:
    """Escritorio real del usuario (respeta OneDrive y redirecciones)."""
    if os.name == "nt":
        try:
            buffer = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            result = ctypes.windll.shell32.SHGetFolderPathW(
                None, 0x0010, None, 0, buffer
            )
            if result == 0 and buffer.value:
                candidate = Path(buffer.value)
                if candidate.is_dir():
                    return candidate
        except Exception:
            pass

    for candidate in (
        Path.home() / "Desktop",
        Path.home() / "Escritorio",
        Path.home() / "OneDrive" / "Desktop",
        Path.home(),
    ):
        try:
            if candidate.is_dir():
                return candidate
        except Exception:
            continue
    return Path.cwd()


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return "no instalado"


def _anonymous_machine_id(seed: str = "") -> str:
    """ID anónimo estable por máquina (hash, nunca datos crudos)."""
    parts: list[str] = []
    try:
        import winreg  # solo Windows

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
        ) as key:
            parts.append(str(winreg.QueryValueEx(key, "MachineGuid")[0]))
    except Exception:
        pass
    try:
        parts.append(platform.node())
    except Exception:
        pass
    try:
        parts.append(str(uuid.getnode()))
    except Exception:
        pass
    parts.append(seed)
    raw = "|".join(part for part in parts if part)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Logging local concurrente
# ---------------------------------------------------------------------------


class RequestContextFilter(logging.Filter):
    """Inyecta ``request_id`` y ``task_name`` en cada ``LogRecord``.

    Importante: este filtro debe ejecutarse en el hilo que emite el registro
    (por eso se cuelga del ``QueueHandler`` y no del handler de archivo, que
    corre en el hilo del ``QueueListener`` y perdería el ``ContextVar``).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.request_id = _request_id_from_context()
        except Exception:
            record.request_id = "-"
        try:
            if not getattr(record, "task_name", None):
                record.task_name = _current_task_name()
        except Exception:
            record.task_name = "-"
        return True


def _install_record_factory() -> None:
    """Asegura que *todo* ``LogRecord`` nace con ``request_id`` y ``task_name``."""
    global _record_factory_installed
    if _record_factory_installed:
        return

    previous_factory = logging.getLogRecordFactory()

    def telemetry_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous_factory(*args, **kwargs)
        try:
            if not getattr(record, "request_id", None):
                record.request_id = _request_id_from_context()
        except Exception:
            record.request_id = "-"
        try:
            if not getattr(record, "task_name", None):
                record.task_name = _current_task_name()
        except Exception:
            record.task_name = "-"
        return record

    logging.setLogRecordFactory(telemetry_record_factory)
    _record_factory_installed = True


def _build_formatter() -> logging.Formatter:
    fmt = (
        "%(asctime)s | %(levelname)-8s | %(threadName)-20s | "
        "req=%(request_id)s | task=%(task_name)s | %(name)s | %(message)s"
    )
    try:
        return logging.Formatter(
            fmt,
            datefmt="%Y-%m-%d %H:%M:%S",
            defaults={"request_id": "-", "task_name": "-"},
        )
    except TypeError:  # Python < 3.10
        return logging.Formatter(fmt, datefmt="%Y-%m-%d %H:%M:%S")


def _owned(handler: logging.Handler) -> bool:
    return bool(getattr(handler, "_telemetry_owned", False))


def _remove_owned_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if _owned(handler):
            try:
                root.removeHandler(handler)
            except Exception:
                pass
            try:
                handler.close()
            except Exception:
                pass


def _add_emergency_handler() -> None:
    """Si no se puede escribir a disco, al menos dejar rastro en consola."""
    global _emergency_handler
    if _emergency_handler is not None:
        return
    try:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_build_formatter())
        handler.setLevel(logging.WARNING)
        handler._telemetry_owned = True  # type: ignore[attr-defined]
        logging.getLogger().addHandler(handler)
        _emergency_handler = handler
    except Exception:
        pass


# ---------------------------------------------------------------------------
# faulthandler (crashes nativos)
# ---------------------------------------------------------------------------


def _setup_faulthandler(log_dir: Path, hang_dump_interval: float | None) -> None:
    """Activa ``faulthandler`` escribiendo en ``native_crash.log``."""
    global _native_file_handle, _native_crash_file, _faulthandler_enabled
    global _hang_watchdog_enabled

    path = log_dir / "native_crash.log"
    try:
        handle = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
        header = (
            f"\n=== Sesión {datetime.now().astimezone().isoformat(timespec='seconds')} "
            f"| {_app_name} {_app_version} | pid={os.getpid()} | "
            f"python={platform.python_version()} ===\n"
        )
        os.write(handle.fileno(), header.encode("utf-8", "replace"))
        faulthandler.enable(file=handle, all_threads=True)
        _native_file_handle = handle
        _native_crash_file = path
        _faulthandler_enabled = True

        if hang_dump_interval and hang_dump_interval > 0:
            faulthandler.dump_traceback_later(
                float(hang_dump_interval), repeat=True, file=handle, exit=False
            )
            _hang_watchdog_enabled = True
    except Exception as exc:
        _faulthandler_enabled = False
        try:
            faulthandler.enable(all_threads=True)
        except Exception:
            pass
        _logger.warning("No se pudo activar faulthandler en archivo: %s", exc)


# ---------------------------------------------------------------------------
# Sentry (opcional)
# ---------------------------------------------------------------------------


def _sentry_level(level: int) -> str:
    if level >= logging.CRITICAL:
        return "fatal"
    if level >= logging.ERROR:
        return "error"
    if level >= logging.WARNING:
        return "warning"
    if level >= logging.INFO:
        return "info"
    return "debug"


def _scrub_frames(event: dict[str, Any]) -> None:
    """Sanitiza las variables locales que Sentry adjunta a los frames."""
    exception = event.get("exception")
    if not isinstance(exception, dict):
        return
    values = exception.get("values")
    if not isinstance(values, list):
        return
    for value in values:
        if not isinstance(value, dict):
            continue
        if isinstance(value.get("value"), str):
            value["value"] = _sanitize_string(_truncate(value["value"], 2_000))
        stacktrace = value.get("stacktrace")
        if not isinstance(stacktrace, dict):
            continue
        frames = stacktrace.get("frames")
        if not isinstance(frames, list):
            continue
        for frame in frames:
            if isinstance(frame, dict) and "vars" in frame:
                frame["vars"] = sanitize_data(frame["vars"])


def _before_send(event: Any, hint: Any) -> Any:
    """Sanitiza un evento de Sentry antes de enviarlo. Nunca lanza."""
    try:
        if not isinstance(event, dict):
            return event

        request_id = _request_id_from_context()
        if request_id and request_id != "-":
            tags = event.setdefault("tags", {})
            if isinstance(tags, dict):
                tags.setdefault("request_id", request_id)
        tags = event.get("tags")
        if isinstance(tags, dict):
            event["tags"] = sanitize_data(tags)

        for key in ("extra", "contexts"):
            if key in event:
                event[key] = sanitize_data(event[key])

        _scrub_frames(event)

        request = event.get("request")
        if isinstance(request, dict):
            if "cookies" in request:
                # Aunque llegue como cadena ("sid=..."), se redacta entera.
                request["cookies"] = _REDACTED
            for key in ("headers", "data", "query_string", "env"):
                if key in request:
                    request[key] = sanitize_data(request[key])
            if isinstance(request.get("url"), str):
                request["url"] = _sanitize_string(_truncate(request["url"], 2_000))

        breadcrumbs = event.get("breadcrumbs")
        if isinstance(breadcrumbs, dict):
            for crumb in breadcrumbs.get("values", []) or []:
                if isinstance(crumb, dict):
                    if "data" in crumb:
                        crumb["data"] = sanitize_data(crumb["data"])
                    if isinstance(crumb.get("message"), str):
                        crumb["message"] = _sanitize_string(
                            _truncate(crumb["message"], 1_000)
                        )

        if "logentry" in event:
            event["logentry"] = sanitize_data(event["logentry"])

        if isinstance(event.get("message"), str):
            event["message"] = _sanitize_string(_truncate(event["message"], 2_000))

        return event
    except Exception:
        return event


def _before_breadcrumb(crumb: Any, hint: Any) -> Any:
    """Sanitiza breadcrumbs (incluye mensajes de logs INFO)."""
    try:
        if not isinstance(crumb, dict):
            return crumb
        if "data" in crumb:
            crumb["data"] = sanitize_data(crumb["data"])
        if isinstance(crumb.get("message"), str):
            crumb["message"] = _sanitize_string(_truncate(crumb["message"], 1_000))
        return crumb
    except Exception:
        return crumb


def _ignore_internal_logger() -> None:
    """Evita que los ``ERROR`` internos generen eventos duplicados en Sentry."""
    candidates = ["ignore_logger", "ignore_logger_for_events"]
    for name in candidates:
        try:
            module = importlib.import_module("sentry_sdk.integrations.logging")
            function = getattr(module, name, None)
            if callable(function):
                function(_LOGGER_NAME)
        except Exception:
            continue


def _init_sentry(
    dsn: str,
    app_name: str,
    app_version: str,
    environment: str,
    user_id: str | None,
) -> bool:
    """Inicializa Sentry de forma defensiva. Devuelve ``True`` si quedó activo."""
    if not _HAS_SENTRY or sentry_sdk is None or not dsn:
        return False
    if LoggingIntegration is None:
        return False

    try:
        options: dict[str, Any] = {
            "dsn": dsn,
            "release": f"{app_name}@{app_version}",
            "environment": environment,
            "attach_stacktrace": True,
            "max_request_body_size": "medium",
            "traces_sample_rate": 0.0,
            "integrations": [
                LoggingIntegration(
                    level=None,
                    breadcrumb_level=logging.INFO,
                    event_level=logging.ERROR,
                )
            ],
            "before_send": _before_send,
            "before_breadcrumb": _before_breadcrumb,
        }

        # Desactivamos las integraciones que duplicarían lo que ya hacemos
        # nosotros con los hooks (excepthook, threading y asyncio).
        disabled: list[Any] = []
        for module_name, class_name in (
            ("sentry_sdk.integrations.excepthook", "ExcepthookIntegration"),
            ("sentry_sdk.integrations.threading", "ThreadingIntegration"),
            ("sentry_sdk.integrations.asyncio", "AsyncioIntegration"),
            ("sentry_sdk.integrations.atexit", "AtexitIntegration"),
        ):
            try:
                module = importlib.import_module(module_name)
                disabled.append(getattr(module, class_name))
            except Exception:
                continue
        if disabled:
            options["disabled_integrations"] = disabled

        if _SENTRY_MAJOR >= 3:
            # sentry-sdk 3.x sustituyó include_local_variables por data_collection.
            options["data_collection"] = {
                "stack_frame_variables": True,
                "user_info": True,
            }
        else:
            options["include_local_variables"] = True
            options["send_default_pii"] = False

        try:
            sentry_sdk.init(**options)
        except TypeError:
            # Versión antigua/nueva con opciones distintas: reintento mínimo.
            for key in (
                "data_collection",
                "include_local_variables",
                "send_default_pii",
                "max_request_body_size",
                "traces_sample_rate",
                "disabled_integrations",
            ):
                options.pop(key, None)
            sentry_sdk.init(**options)

        _ignore_internal_logger()

        try:
            sentry_sdk.set_user(
                {"id": user_id or _anonymous_machine_id(seed=str(app_name))}
            )
        except Exception:
            pass
        try:
            sentry_sdk.set_tag("app", str(app_name))
            sentry_sdk.set_tag("app_version", str(app_version))
            sentry_sdk.set_tag("platform", _truncate(platform.platform(), 120))
            sentry_sdk.set_tag("python_version", platform.python_version())
        except Exception:
            pass
        return True
    except Exception as exc:
        _logger.warning("Sentry no se pudo inicializar (se sigue sin él): %s", exc)
        return False


def _apply_scope(
    scope: Any,
    *,
    context: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> None:
    """Adjunta tags/contexto sanitizados a un ``Scope`` de Sentry."""
    try:
        scope.set_tag("request_id", _request_id_from_context())
        scope.set_tag("app", str(_app_name))
    except Exception:
        pass

    for key, value in (tags or {}).items():
        try:
            scope.set_tag(str(key)[:64], _truncate(value, 200))
        except Exception:
            continue

    if context:
        try:
            scope.set_context("telemetry", sanitize_data(dict(context)))
        except Exception:
            pass

    for key, value in (extras or {}).items():
        try:
            scope.set_extra(str(key)[:64], sanitize_data(value))
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Inicialización y cierre
# ---------------------------------------------------------------------------


def init_telemetry(
    app_name: str,
    app_version: str,
    dsn: str | None = None,
    environment: str = "production",
    user_id: str | None = None,
    log_level: int = logging.INFO,
    *,
    console: bool = False,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
    per_process_logs: bool = False,
    hang_dump_interval: float | None = None,
) -> None:
    """Configura toda la telemetría de la aplicación.

    Debe llamarse **una sola vez, lo antes posible** en el arranque. Es
    idempotente: si se vuelve a llamar, cierra la configuración anterior y
    crea una nueva sin duplicar handlers.

    Parámetros
    ----------
    app_name:
        Nombre de la app. Se usa para la carpeta de logs
        (``%LOCALAPPDATA%\\<app_name>\\logs``) y para el ``release`` de Sentry.
    app_version:
        Versión de la app, usada en ``release=f"{app_name}@{app_version}"``.
    dsn:
        DSN de Sentry. Si es ``None`` o cadena vacía, Sentry no se inicializa.
    environment:
        Entorno de Sentry (``production``, ``staging``...).
    user_id:
        Identificador del usuario. Si no se pasa, se usa un ID anónimo estable
        derivado de la máquina (hash SHA-256, nunca datos crudos).
    log_level:
        Nivel mínimo de los logs locales (por defecto ``logging.INFO``).

    Parámetros solo por nombre
    --------------------------
    console:
        Si es ``True``, además del archivo se escribe en ``stderr``.
    max_bytes / backup_count:
        Rotación del archivo de log (5 MB y 5 backups por defecto).
    per_process_logs:
        Si es ``True``, añade el PID al nombre del archivo. Útil si la app usa
        ``multiprocessing`` (``RotatingFileHandler`` no es seguro entre
        procesos).
    hang_dump_interval:
        Si se indica, ``faulthandler`` volcará los stacks cada N segundos para
        diagnosticar cuelgues. Desactivado por defecto.

    Nunca lanza: cualquier fallo se registra por ``stderr`` y la app sigue.
    """
    global _initialized, _atexit_registered
    global _app_name, _app_version, _environment, _user_id, _log_level
    global _log_dir, _log_file, _log_queue, _listener, _queue_handler
    global _console_handler, _sentry_enabled, _original_root_level

    try:
        with _lock:
            if _initialized:
                _shutdown_locked()

            _app_name = str(app_name or "app")
            _app_version = str(app_version or "0.0.0")
            _environment = str(environment or "production")
            _user_id = str(user_id) if user_id else None
            _log_level = _coerce_log_level(log_level)

            _install_record_factory()
            _remove_owned_handlers()

            formatter = _build_formatter()

            # --- Archivo rotativo protegido por cola -----------------------
            try:
                _log_dir = _resolve_log_dir(_app_name)
                suffix = f"_{os.getpid()}" if per_process_logs else ""
                _log_file = _log_dir / f"app{suffix}.log"
                file_handler = logging.handlers.RotatingFileHandler(
                    str(_log_file),
                    maxBytes=int(max_bytes),
                    backupCount=int(backup_count),
                    encoding="utf-8",
                    delay=False,
                )
                file_handler.setLevel(_log_level)
                file_handler.setFormatter(formatter)
                file_handler._telemetry_owned = True  # type: ignore[attr-defined]
            except Exception as exc:
                file_handler = None
                _log_dir = None
                _log_file = None
                _fallback_stderr(f"No se pudo abrir el log local: {exc}")
                _add_emergency_handler()

            local_queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
            queue_handler = logging.handlers.QueueHandler(local_queue)
            queue_handler.setLevel(_log_level)
            queue_handler.addFilter(RequestContextFilter())
            queue_handler._telemetry_owned = True  # type: ignore[attr-defined]

            listeners: list[logging.Handler] = []
            if file_handler is not None:
                listeners.append(file_handler)

            if console:
                console_handler = logging.StreamHandler(sys.stderr)
                console_handler.setLevel(_log_level)
                console_handler.setFormatter(formatter)
                console_handler._telemetry_owned = True  # type: ignore[attr-defined]
                listeners.append(console_handler)
                _console_handler = console_handler

            if listeners:
                listener = logging.handlers.QueueListener(
                    local_queue, *listeners, respect_handler_level=True
                )
                listener.start()
                try:
                    if listener._thread is not None:  # type: ignore[attr-defined]
                        listener._thread.name = "TelemetryLogListener"  # type: ignore[attr-defined]
                except Exception:
                    pass
                _listener = listener
                _log_queue = local_queue
                _queue_handler = queue_handler

                root = logging.getLogger()
                if _original_root_level is None:
                    _original_root_level = root.level
                root.addHandler(queue_handler)
                if root.level > _log_level:
                    root.setLevel(_log_level)
            else:
                _queue_handler = None
                _log_queue = None

            logging.captureWarnings(True)

            # --- Crashes nativos ------------------------------------------
            if _log_dir is not None:
                _setup_faulthandler(_log_dir, hang_dump_interval)

            # --- Hooks de excepciones -------------------------------------
            _install_global_hooks()

            # --- Sentry ----------------------------------------------------
            _sentry_enabled = _init_sentry(
                (dsn or "").strip(), _app_name, _app_version, _environment, _user_id
            )

            # --- Cierre limpio --------------------------------------------
            if not _atexit_registered:
                atexit.register(shutdown_telemetry)
                _atexit_registered = True

            _initialized = True
            _logger.info(
                "Telemetría inicializada | app=%s %s | entorno=%s | sentry=%s | "
                "logs=%s | nivel=%s",
                _app_name,
                _app_version,
                _environment,
                "on" if _sentry_enabled else "off",
                _log_dir or "stderr",
                logging.getLevelName(_log_level),
            )
    except Exception as exc:  # pragma: no cover - protección global
        _fallback_stderr("Error interno al inicializar la telemetría", traceback.format_exc())
        try:
            _logger.error(
                "Error interno al inicializar la telemetría: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        except Exception:
            pass


def _shutdown_locked() -> None:
    """Cierra listeners, vacía Sentry y desactiva faulthandler. Idempotente."""
    global _initialized, _listener, _log_queue, _queue_handler, _console_handler
    global _sentry_enabled, _native_file_handle, _faulthandler_enabled
    global _hang_watchdog_enabled, _original_root_level

    if _sentry_enabled and sentry_sdk is not None:
        try:
            sentry_sdk.flush(timeout=3)
        except Exception:
            pass
    _sentry_enabled = False

    listener = _listener
    _listener = None
    if listener is not None:
        try:
            listener.stop()
        except Exception:
            pass

    _remove_owned_handlers()
    _queue_handler = None
    _console_handler = None
    _log_queue = None

    if _original_root_level is not None:
        try:
            logging.getLogger().setLevel(_original_root_level)
        except Exception:
            pass
        _original_root_level = None

    if _hang_watchdog_enabled:
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass
        _hang_watchdog_enabled = False

    if _faulthandler_enabled:
        try:
            faulthandler.disable()
        except Exception:
            pass
        _faulthandler_enabled = False

    if _native_file_handle is not None:
        try:
            _native_file_handle.flush()
        except Exception:
            pass
        try:
            _native_file_handle.close()
        except Exception:
            pass
        _native_file_handle = None

    _initialized = False


def shutdown_telemetry() -> None:
    """Vacía Sentry y detiene el listener de logs. Se ejecuta vía ``atexit``.

    Es seguro llamarla varias veces o sin haber llamado a
    :func:`init_telemetry`.
    """
    try:
        with _lock:
            _shutdown_locked()
    except Exception:
        _fallback_stderr("Error al cerrar la telemetría")


# ---------------------------------------------------------------------------
# Núcleo de captura
# ---------------------------------------------------------------------------


def _capture_exception(
    exc: BaseException,
    *,
    log_message: str | None = None,
    context: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
    level: int = logging.ERROR,
) -> None:
    """Registra una excepción en local y en Sentry. Nunca lanza."""
    try:
        if not isinstance(exc, BaseException):
            _fallback_stderr(f"_capture_exception recibió algo que no es excepción: {exc!r}")
            return

        if getattr(_thread_state, "capturing", False):
            _fallback_stderr(f"Excepción recursiva ignorada: {type(exc).__name__}: {exc}")
            return

        _thread_state.capturing = True
        try:
            message = log_message or (
                f"Excepción no controlada: {type(exc).__name__}: {exc}"
            )
            exc_info = (type(exc), exc, exc.__traceback__)
            try:
                _logger.log(
                    level,
                    "%s",
                    _truncate(message, 4_000),
                    exc_info=exc_info,
                    extra={"context": sanitize_data(dict(context))} if context else None,
                )
            except Exception:
                _fallback_stderr(message, traceback.format_exc())

            if not _sentry_enabled or sentry_sdk is None:
                return

            try:
                with sentry_sdk.new_scope() as scope:
                    _apply_scope(scope, context=context, tags=tags, extras=extras)
                    sentry_sdk.capture_exception(exc)
            except Exception:
                pass
        finally:
            _thread_state.capturing = False
    except Exception:
        _fallback_stderr("Fallo interno de telemetría al capturar una excepción")


def _capture_message(
    message: str,
    *,
    level: int = logging.ERROR,
    context: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> None:
    """Registra un mensaje (sin excepción) en local y en Sentry."""
    try:
        text = _truncate(message, 2_000)
        try:
            _logger.log(
                level,
                "%s",
                text,
                extra={"context": sanitize_data(dict(context))} if context else None,
            )
        except Exception:
            _fallback_stderr(text)

        if not _sentry_enabled or sentry_sdk is None:
            return
        try:
            with sentry_sdk.new_scope() as scope:
                _apply_scope(scope, context=context, tags=tags, extras=extras)
                sentry_sdk.capture_message(text, level=_sentry_level(level))
        except Exception:
            pass
    except Exception:
        _fallback_stderr("Fallo interno de telemetría al capturar un mensaje")


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


def _exception_from_exc_info(
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    exc_tb: Any,
) -> BaseException | None:
    """Reconstruye una excepción con traceback a partir de un ``exc_info``."""
    try:
        if isinstance(exc_value, BaseException):
            if exc_value.__traceback__ is None and exc_tb is not None:
                try:
                    exc_value = exc_value.with_traceback(exc_tb)
                except Exception:
                    pass
            return exc_value
        if isinstance(exc_type, type) and issubclass(exc_type, BaseException):
            exc = exc_type()
            if exc_tb is not None:
                try:
                    exc = exc.with_traceback(exc_tb)
                except Exception:
                    pass
            return exc
    except Exception:
        pass
    return None


def _install_sys_excepthook() -> None:
    if getattr(sys.excepthook, "_telemetry_hook", False):
        return

    original = sys.excepthook

    def telemetry_excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: Any,
    ) -> None:
        try:
            try:
                is_control = isinstance(exc_type, type) and issubclass(
                    exc_type, (KeyboardInterrupt, SystemExit)
                )
            except Exception:
                is_control = False
            if not is_control:
                exc = _exception_from_exc_info(exc_type, exc_value, exc_tb)
                if exc is not None:
                    _capture_exception(
                        exc,
                        context={"hook": "sys.excepthook"},
                        tags={"mechanism": "unhandled"},
                    )
        except Exception:
            _fallback_stderr("Fallo en sys.excepthook de telemetría")
        try:
            original(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    telemetry_excepthook._telemetry_hook = True  # type: ignore[attr-defined]
    sys.excepthook = telemetry_excepthook


def _install_unraisable_hook() -> None:
    original = getattr(sys, "unraisablehook", None)
    if original is None:
        return
    if getattr(original, "_telemetry_hook", False):
        return

    def telemetry_unraisablehook(unraisable: Any) -> None:
        try:
            exc = _exception_from_exc_info(
                getattr(unraisable, "exc_type", None),
                getattr(unraisable, "exc_value", None),
                getattr(unraisable, "exc_traceback", None),
            )
            if exc is not None:
                _capture_exception(
                    exc,
                    context={
                        "hook": "sys.unraisablehook",
                        "err_msg": getattr(unraisable, "err_msg", None),
                        "object": _safe_repr(getattr(unraisable, "object", None), 300),
                    },
                    tags={"mechanism": "unraisable"},
                )
        except Exception:
            _fallback_stderr("Fallo en sys.unraisablehook de telemetría")
        try:
            original(unraisable)
        except Exception:
            pass

    telemetry_unraisablehook._telemetry_hook = True  # type: ignore[attr-defined]
    sys.unraisablehook = telemetry_unraisablehook


def _install_threading_hook() -> None:
    original = getattr(threading, "excepthook", None)
    if original is None:
        return
    if getattr(original, "_telemetry_hook", False):
        return

    def telemetry_threading_excepthook(args: Any) -> None:
        try:
            try:
                is_control = isinstance(getattr(args, "exc_type", None), type) and issubclass(
                    args.exc_type, (KeyboardInterrupt, SystemExit)
                )
            except Exception:
                is_control = False
            if not is_control:
                exc = _exception_from_exc_info(
                    getattr(args, "exc_type", None),
                    getattr(args, "exc_value", None),
                    getattr(args, "exc_traceback", None),
                )
                thread = getattr(args, "thread", None)
                thread_name = getattr(thread, "name", None) or threading.current_thread().name
                if exc is not None:
                    _capture_exception(
                        exc,
                        context={
                            "hook": "threading.excepthook",
                            "thread": thread_name,
                        },
                        tags={"mechanism": "thread", "thread": _truncate(thread_name, 64)},
                    )
        except Exception:
            _fallback_stderr("Fallo en threading.excepthook de telemetría")
        try:
            original(args)
        except Exception:
            pass

    telemetry_threading_excepthook._telemetry_hook = True  # type: ignore[attr-defined]
    threading.excepthook = telemetry_threading_excepthook


def _install_global_hooks() -> None:
    """Instala los hooks de proceso (idempotente y defensivo)."""
    for installer in (
        _install_sys_excepthook,
        _install_unraisable_hook,
        _install_threading_hook,
    ):
        try:
            installer()
        except Exception:
            _fallback_stderr(f"Fallo instalando hook {getattr(installer, '__name__', installer)}")


def attach_tkinter_hook(root: Any) -> None:
    """Captura errores en callbacks de Tkinter / CustomTkinter.

    Sustituye ``root.report_callback_exception`` (el punto por el que pasan
    todos los errores de callbacks visuales, incluidos los de CustomTkinter).

    Ejemplo::

        root = customtkinter.CTk()
        attach_tkinter_hook(root)

    Es idempotente: si ya está instalado en ese ``root``, no hace nada.
    """
    try:
        if root is None:
            return
        if getattr(root, "_telemetry_tk_hook", False):
            return

        original = getattr(root, "report_callback_exception", None)

        def report_callback_exception(
            exc_type: type[BaseException],
            exc_value: BaseException,
            exc_tb: Any,
        ) -> None:
            try:
                exc = _exception_from_exc_info(exc_type, exc_value, exc_tb)
                if exc is not None:
                    _capture_exception(
                        exc,
                        context={
                            "hook": "tkinter.report_callback_exception",
                            "widget": _safe_repr(getattr(root, "title", lambda: "?")(), 200),
                        },
                        tags={"mechanism": "tkinter_callback"},
                    )
            except Exception:
                _fallback_stderr("Fallo en report_callback_exception de telemetría")
            if callable(original):
                try:
                    original(exc_type, exc_value, exc_tb)
                except Exception:
                    pass

        root.report_callback_exception = report_callback_exception
        try:
            root._telemetry_tk_hook = True
        except Exception:
            pass
    except Exception:
        _fallback_stderr("No se pudo instalar el hook de Tkinter")


def attach_asyncio_hook(loop: Any = None) -> bool:
    """Captura excepciones no consumidas de tareas y callbacks ``asyncio``.

    Si ``loop`` es ``None`` usa el loop en ejecución. Si no hay ningún loop
    activo devuelve ``False`` y lo deja anotado en el log: en ese caso llama a
    esta función **dentro** de la corrutina principal o pásale el loop
    explícitamente.

    Devuelve ``True`` si el handler quedó instalado.
    """
    try:
        target_loop = loop
        if target_loop is None:
            try:
                target_loop = asyncio.get_running_loop()
            except RuntimeError:
                target_loop = None

        if target_loop is None:
            _logger.warning(
                "attach_asyncio_hook: no hay loop activo. Llámalo dentro de la "
                "corrutina principal o pásale el loop explícitamente."
            )
            return False

        if getattr(target_loop, "_telemetry_asyncio_hook", False):
            return True

        previous = None
        try:
            previous = target_loop.get_exception_handler()
        except Exception:
            previous = None

        def telemetry_exception_handler(active_loop: Any, context: Mapping[str, Any]) -> None:
            try:
                exc = context.get("exception")
                task = context.get("task") or context.get("future")
                task_name = "-"
                if task is not None:
                    try:
                        task_name = str(task.get_name())
                    except Exception:
                        task_name = type(task).__name__
                message = context.get("message") or "Excepción asyncio no controlada"
                handle = context.get("handle")
                details = {
                    "hook": "asyncio",
                    "asyncio_message": message,
                    "task": task_name,
                    "handle": _safe_repr(handle, 300),
                    "protocol": context.get("protocol"),
                    "transport": _safe_repr(context.get("transport"), 200),
                }
                tags = {"mechanism": "asyncio", "task": _truncate(task_name, 64)}
                if isinstance(exc, BaseException):
                    _capture_exception(
                        exc,
                        context=details,
                        tags=tags,
                        log_message=f"Excepción asyncio no controlada ({task_name}): {message}",
                    )
                else:
                    _capture_message(
                        f"Error asyncio sin excepción: {message}",
                        level=logging.ERROR,
                        context=details,
                        tags=tags,
                    )
            except Exception:
                _fallback_stderr("Fallo en el exception handler de asyncio")
            # Respetamos un handler previo del usuario, pero no el volcado
            # por defecto (ya hemos registrado el error nosotros).
            if callable(previous):
                try:
                    previous(active_loop, context)
                except Exception:
                    pass

        target_loop.set_exception_handler(telemetry_exception_handler)
        try:
            target_loop._telemetry_asyncio_hook = True  # type: ignore[attr-defined]
        except Exception:
            pass
        return True
    except Exception:
        _fallback_stderr("No se pudo instalar el hook de asyncio")
        return False


def capture_future_errors(future: Any) -> None:
    """Callback para ``ThreadPoolExecutor`` que reporta excepciones ocultas.

    Uso::

        executor.submit(tarea).add_done_callback(capture_future_errors)

    Marca la excepción como recuperada (``future.exception()``), evitando que
    se pierda silenciosamente, y la reporta antes de que el ``Future`` se
    recoja. Nunca lanza dentro del callback.
    """
    try:
        if future is None:
            return
        try:
            if future.cancelled():
                return
        except Exception:
            pass
        try:
            exc = future.exception()
        except Exception as inner:
            # En algunos casos exception() puede fallar antes de estar done.
            _capture_exception(inner, context={"hook": "future.exception()"})
            return
        if exc is None:
            return
        _capture_exception(
            exc,
            context={
                "hook": "future",
                "future": _safe_repr(future, 300),
            },
            tags={"mechanism": "future"},
        )
    except Exception:
        _fallback_stderr("Fallo en capture_future_errors")


def install_all_hooks(root: Any = None, loop: Any = None) -> None:
    """Atajo: instala los hooks de proceso y, si se pasan, Tkinter/asyncio."""
    _install_global_hooks()
    if root is not None:
        attach_tkinter_hook(root)
    if loop is not None:
        attach_asyncio_hook(loop)


# ---------------------------------------------------------------------------
# Contexto de petición
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def request_context(req_id: str | None = None) -> Iterator[str]:
    """Aísla un ``request_id`` para logs y eventos, incluso con concurrencia.

    Genera un ID si ``req_id`` es ``None``. Al salir restaura el valor anterior,
    por lo que es seguro con hilos, tareas asyncio y contextos anidados::

        with request_context("pedido-123"):
            logging.getLogger(__name__).info("...")   # req=pedido-123

    Nota: los hilos creados dentro del contexto **no** heredan el
    ``ContextVar``. Si necesitas trazabilidad en ellos, pasa el ``req_id`` y
    abre otro ``request_context`` dentro del hilo.
    """
    request_id = str(req_id) if req_id else uuid.uuid4().hex[:12]
    token = _REQUEST_ID.set(request_id)
    try:
        yield request_id
    finally:
        try:
            _REQUEST_ID.reset(token)
        except Exception:
            pass


def get_request_id() -> str:
    """Devuelve el ``request_id`` actual (``"-"`` si no hay contexto)."""
    return _request_id_from_context()


def set_request_id(req_id: str | None = None) -> contextvars.Token[str]:
    """Fija el ``request_id`` actual y devuelve el token para restaurarlo.

    Para casos avanzados; normalmente usa :func:`request_context`.
    """
    return _REQUEST_ID.set(str(req_id) if req_id else uuid.uuid4().hex[:12])


# ---------------------------------------------------------------------------
# Validación de respuestas de API
# ---------------------------------------------------------------------------


class ApiValidationError(RuntimeError):
    """Respuesta de API inesperada (status, redirección a login, HTML...).

    Lleva adjuntos ``status_code``, ``url``, ``body_preview`` y ``reasons`` para
    poder manejarla también en el código de negocio.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body_preview: str | None = None,
        reasons: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.body_preview = body_preview
        self.reasons = list(reasons or [])


def _response_status(resp: Any) -> int:
    try:
        value = getattr(resp, "status_code", None)
        return int(value) if value is not None else 0
    except Exception:
        return 0


def _response_url(resp: Any) -> str:
    try:
        value = getattr(resp, "url", "")
        return str(value) if value is not None else ""
    except Exception:
        return ""


def _response_headers(resp: Any) -> dict[str, str]:
    headers: dict[str, str] = {}
    try:
        raw = getattr(resp, "headers", None)
        if raw is None:
            return headers
        items = raw.items() if hasattr(raw, "items") else raw
        for key, value in items:
            try:
                headers[str(key)] = _truncate(value, 1_000)
            except Exception:
                continue
    except Exception:
        pass
    return headers


def _get_header(headers: Mapping[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def _response_text(resp: Any) -> str:
    try:
        text = resp.text
        if isinstance(text, str):
            return text
    except Exception:
        pass
    try:
        content = resp.content
        if isinstance(content, (bytes, bytearray)):
            return bytes(content).decode("utf-8", "replace")
        if isinstance(content, str):
            return content
    except Exception:
        pass
    try:
        return str(resp)
    except Exception:
        return ""


def _json_content_type(content_type: str) -> bool:
    normalized = content_type.split(";")[0].strip().lower()
    if not normalized:
        return False
    return (
        normalized in ("application/json", "text/json")
        or normalized.endswith("+json")
        or normalized == "application/problem+json"
    )


def _content_type_matches(content_type: str, expected: str) -> bool:
    normalized = content_type.split(";")[0].strip().lower()
    wanted = expected.split(";")[0].strip().lower()
    if not normalized:
        return True  # sin cabecera: se decide por el cuerpo
    if wanted == "application/json":
        return _json_content_type(normalized)
    return normalized == wanted or normalized.startswith(wanted)


def _validation_details(exc: BaseException) -> Any:
    try:
        errors = exc.errors() if hasattr(exc, "errors") else None  # pydantic
        if errors is not None:
            return sanitize_data(list(errors)[:10])
    except Exception:
        pass
    return _safe_repr(exc, 1_000)


def _report_api_error(
    exc: BaseException,
    error_type: str,
    payload: Mapping[str, Any],
    *,
    log_message: str,
) -> None:
    """Adjunta el contexto de la API a Sentry y lo registra en local."""
    _capture_exception(
        exc,
        log_message=f"[{error_type}] {log_message}",
        tags={"error_tipo": error_type, "mechanism": "api_validation"},
        extras={"api_response": payload},
        context={"api_response": payload},
    )


def validate_api_response(
    resp: Any,
    schema: Any = None,
    expected_content_type: str | None = "application/json",
    *,
    accepted_statuses: tuple[int, ...] | list[int] = (200,),
) -> Any:
    """Valida una respuesta de API y reporta cualquier anomalía.

    Compatible con ``requests``, ``httpx`` y objetos equivalentes (duck typing).

    Detecta:

    * ``status_code`` distinto de 200 (configurable con ``accepted_statuses``).
    * Redirecciones a login/SSO/captcha o cambios de URL.
    * Respuestas HTML, captchas o páginas de challenge (incluido Cloudflare).
    * ``Content-Type`` distinto del esperado.
    * Cuerpos que no son JSON o que no cumplen el ``schema`` de pydantic.

    En caso de anomalía: etiqueta ``error_tipo`` como
    ``"http_o_url_cambiada"`` o ``"schema_cambiado"`` en un scope nuevo de
    Sentry (si está activo), adjunta ``api_response`` sanitizado (``url_final``,
    ``status_code``, ``headers`` y ``body_preview[:2000]``), lo registra en el
    log local y **relanza**.

    Devuelve el modelo pydantic validado si se pasa ``schema``; si no, la
    propia respuesta.
    """
    body = _response_text(resp)
    status = _response_status(resp)
    url = _response_url(resp)
    headers = _response_headers(resp)
    content_type = _get_header(headers, "content-type")
    location = _get_header(headers, "location")

    preview = _sanitize_string(_truncate(body, 2_000))
    api_payload: dict[str, Any] = {
        "url_final": _truncate(url, 2_000),
        "status_code": status,
        "headers": sanitize_data(headers),
        "body_preview": preview,
    }

    reasons: list[str] = []
    accepted = tuple(accepted_statuses) if accepted_statuses else (200,)

    if status not in accepted:
        reasons.append(
            f"status_code inesperado: {status} (se esperaba {list(accepted)})"
        )

    lowered_target = f"{url} {location}".lower()
    if any(hint in lowered_target for hint in _URL_HINTS):
        reasons.append("redirección/URL apuntando a login, SSO o captcha")

    if 300 <= status < 400:
        reasons.append(f"redirección HTTP {status}")

    if expected_content_type:
        if content_type and not _content_type_matches(content_type, expected_content_type):
            reasons.append(
                f"content-type inesperado: {content_type!r} "
                f"(se esperaba {expected_content_type!r})"
            )

        if _json_content_type(expected_content_type):
            stripped = body.lstrip("\ufeff \t\r\n").lower()
            if stripped.startswith(_HTML_PREFIXES):
                reasons.append("respuesta HTML/XML en lugar de datos")
            lowered_body = body[:6_000].lower()
            if any(hint in lowered_body for hint in _BODY_HINTS):
                reasons.append("posible login/captcha/challenge en el cuerpo")

    if reasons:
        message = "Respuesta de API inesperada: " + "; ".join(reasons)
        exc = ApiValidationError(
            message,
            status_code=status,
            url=url,
            body_preview=preview,
            reasons=reasons,
        )
        _report_api_error(
            exc,
            "http_o_url_cambiada",
            api_payload,
            log_message=(
                f"{message} | url={api_payload['url_final']} | "
                f"body[:300]={_truncate(preview, 300)}"
            ),
        )
        raise exc

    if schema is None:
        return resp

    # --- Validación de esquema ------------------------------------------------
    try:
        parsed = json.loads(body) if body.strip() else None
    except Exception as exc:
        error = ApiValidationError(
            f"El cuerpo de la respuesta no es JSON válido: {exc}",
            status_code=status,
            url=url,
            body_preview=preview,
            reasons=["json_invalido"],
        )
        _report_api_error(
            error,
            "schema_cambiado",
            api_payload,
            log_message=(
                f"JSON inválido en respuesta de API | url={api_payload['url_final']} | "
                f"body[:300]={_truncate(preview, 300)}"
            ),
        )
        raise error from exc

    if parsed is None:
        error = ApiValidationError(
            "El cuerpo de la respuesta está vacío y se esperaba JSON",
            status_code=status,
            url=url,
            body_preview=preview,
            reasons=["body_vacio"],
        )
        _report_api_error(
            error,
            "schema_cambiado",
            api_payload,
            log_message=(
                f"Respuesta vacía donde se esperaba JSON | url={api_payload['url_final']}"
            ),
        )
        raise error

    try:
        if hasattr(schema, "model_validate"):  # pydantic v2
            return schema.model_validate(parsed)
        if hasattr(schema, "parse_obj"):  # pydantic v1
            return schema.parse_obj(parsed)
        if callable(schema):  # cualquier validador
            return schema(parsed)
        raise TypeError(f"Schema no soportado: {schema!r}")
    except Exception as exc:
        api_payload["validation_errors"] = _validation_details(exc)
        _report_api_error(
            exc,
            "schema_cambiado",
            api_payload,
            log_message=(
                "El esquema de la respuesta de API cambió | "
                f"url={api_payload['url_final']} | schema="
                f"{getattr(schema, '__name__', schema)!r} | error={type(exc).__name__} | "
                f"body[:300]={_truncate(preview, 300)}"
            ),
        )
        raise


# ---------------------------------------------------------------------------
# Bugs de lógica
# ---------------------------------------------------------------------------


_LOG_LEVEL_BY_NAME: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "fatal": logging.CRITICAL,
}


def report_bug(
    message: str,
    context: Mapping[str, Any] | None = None,
    level: str = "error",
) -> None:
    """Reporta una anomalía lógica o un estado imposible sin excepción.

    Útil para errores silenciosos: listas que deberían tener un elemento,
    respuestas vacías inesperadas, contadores incoherentes...::

        if not cuentas:
            report_bug("La lista de cuentas llegó vacía", {"slot": slot}, level="warning")

    El contexto se sanitiza antes de registrarse. Nunca lanza.
    """
    try:
        numeric_level = _LOG_LEVEL_BY_NAME.get(
            str(level or "error").strip().lower(), logging.ERROR
        )
        safe_context = sanitize_data(dict(context)) if context else None
        text = _truncate(str(message), 2_000)
        if safe_context:
            text = f"{text} | context={_truncate(safe_context, 600)}"
        _capture_message(
            f"BUG REPORT: {text}",
            level=numeric_level,
            context=safe_context,
            tags={"mechanism": "report_bug", "bug_level": _sentry_level(numeric_level)},
            extras={"bug_context": safe_context} if safe_context else None,
        )
    except Exception:
        _fallback_stderr("Fallo en report_bug")


def _report_function_error(
    func: Callable[..., Any],
    exc: BaseException,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> None:
    try:
        name = f"{getattr(func, '__module__', '?')}.{getattr(func, '__qualname__', getattr(func, '__name__', '?'))}"
        context = {
            "function": name,
            "args": sanitize_data(list(args)),
            "kwargs": sanitize_data(dict(kwargs)),
        }
        _capture_exception(
            exc,
            log_message=(
                f"Error en {name}: {type(exc).__name__}: {exc} | "
                f"args={_truncate(context['args'], 500)} | "
                f"kwargs={_truncate(context['kwargs'], 500)}"
            ),
            context=context,
            tags={"mechanism": "monitor_bugs", "function": _truncate(name, 120)},
        )
    except Exception:
        _fallback_stderr("Fallo al reportar error de @monitor_bugs")


def monitor_bugs(func: Callable[..., Any]) -> Callable[..., Any]:
    """Decorador que reporta cualquier excepción y la relanza.

    Compatible con funciones síncronas y ``async``. Adjunta los argumentos
    sanitizados (incluido ``self``, reducido a su ``repr`` truncado) y no
    altera la firma ni el comportamiento de la función::

        @monitor_bugs
        def procesar(datos: dict) -> None:
            ...

        @monitor_bugs
        async def descargar() -> None:
            ...
    """
    if func is None:
        return func  # type: ignore[return-value]

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await func(*args, **kwargs)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:
                _report_function_error(func, exc, args, kwargs)
                raise

        return async_wrapper

    @functools.wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:
            _report_function_error(func, exc, args, kwargs)
            raise

    return sync_wrapper


# ---------------------------------------------------------------------------
# Diagnóstico offline
# ---------------------------------------------------------------------------


def _dump_threads() -> str:
    """Volcado legible de los stacks de todos los hilos (sin faulthandler)."""
    lines: list[str] = []
    names: dict[int | None, str] = {}
    try:
        for thread in threading.enumerate():
            names[thread.ident] = thread.name
    except Exception:
        pass
    try:
        frames = sys._current_frames()
    except Exception:
        frames = {}
    for ident, frame in frames.items():
        lines.append(f"--- Hilo: {names.get(ident, '?')} (ident={ident}) ---")
        try:
            lines.append("".join(traceback.format_stack(frame)))
        except Exception:
            lines.append("<stack no disponible>")
    return "\n".join(lines) if lines else "<sin hilos activos>"


def _build_system_info() -> str:
    """Texto con el contexto del sistema para el zip de diagnóstico."""
    lines: list[str] = []

    def add(key: str, value: Any) -> None:
        lines.append(f"{key}: {value}")

    try:
        add("generado", datetime.now().astimezone().isoformat(timespec="seconds"))
        add("app", _app_name)
        add("app_version", _app_version)
        add("environment", _environment)
        add("telemetry_version", __version__)
        add("log_level", logging.getLevelName(_log_level))
        add("log_dir", _log_dir or "no disponible")
        add("log_file", _log_file or "no disponible")
        add("native_crash_log", _native_crash_file or "no disponible")
        add("sentry_activo", _sentry_enabled)
        add("user_id_configurado", bool(_user_id))
        add("anonymous_id", _anonymous_machine_id(seed=str(_app_name)))
        add("python", sys.version.replace("\n", " "))
        add("python_version", platform.python_version())
        add("ejecutable", sys.executable)
        add("plataforma", platform.platform())
        add("maquina", platform.machine())
        add("procesador", platform.processor())
        add("arquitectura", platform.architecture()[0])
        add("cwd", os.getcwd())
        add("cpu_count", os.cpu_count())
        total_mb, free_mb = _memory_info()
        add("memoria_total_mb", total_mb if total_mb is not None else "n/d")
        add("memoria_disponible_mb", free_mb if free_mb is not None else "n/d")
        try:
            add("locale", f"{_locale_encoding()}")
        except Exception:
            pass
        add("pid", os.getpid())

        for package in ("sentry-sdk", "pydantic", "requests", "httpx", "customtkinter"):
            add(f"version_{package.replace('-', '_')}", _package_version(package))

        add("hilos_activos", ", ".join(t.name for t in threading.enumerate()))
    except Exception as exc:
        lines.append(f"<error generando system_info: {exc!r}>")
    return "\n".join(lines)


def _locale_encoding() -> str:
    """Codificación preferida del sistema (helper para el diagnóstico)."""
    try:
        import locale

        return f"{locale.getpreferredencoding(False)} / {locale.getlocale()}"
    except Exception:
        return "n/d"


def export_diagnostics_zip(dest_dir: Path | None = None) -> Path:
    """Empaqueta los logs y la información del sistema en un ``.zip``.

    Incluye la carpeta completa de logs (``app.log`` y rotados,
    ``native_crash.log``...), un ``system_info.txt`` y un ``threads.txt`` con
    los stacks actuales de todos los hilos (muy útil para cuelgues).

    Parámetros
    ----------
    dest_dir:
        Carpeta destino. Por defecto, el Escritorio real del usuario.

    Devuelve la ruta del zip creado. Si no se puede escribir, lo registra y
    relanza el error (es una acción manual del usuario, debe saberlo).
    """
    try:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = Path(dest_dir).expanduser() if dest_dir is not None else _desktop_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = f"diagnostics_{_sanitize_app_name(_app_name)}_{timestamp}.zip"
        target = target_dir / filename

        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            if _log_dir is not None and _log_dir.is_dir():
                for file_path in sorted(_log_dir.rglob("*")):
                    if not file_path.is_file():
                        continue
                    try:
                        relative = file_path.relative_to(_log_dir)
                        archive.write(file_path, arcname=f"logs/{relative.as_posix()}")
                    except Exception as exc:
                        _logger.warning(
                            "No se pudo añadir %s al diagnóstico: %s", file_path, exc
                        )

            archive.writestr("system_info.txt", _build_system_info())
            archive.writestr("threads.txt", _dump_threads())

        try:
            _logger.info("Diagnóstico exportado: %s", target)
        except Exception:
            pass
        return target
    except Exception as exc:
        try:
            _logger.error(
                "No se pudo exportar el diagnóstico: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        except Exception:
            _fallback_stderr(f"No se pudo exportar el diagnóstico: {exc!r}")
        raise
