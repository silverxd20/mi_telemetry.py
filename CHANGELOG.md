# Changelog

Todas las versiones relevantes de `leotelemetry`.

El formato sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/)
y el versionado [SemVer](https://semver.org/lang/es/).

## [1.0.0] - 2026-12-10

### Añadido

- `init_telemetry()` idempotente con logs rotativos UTF-8 en
  `%LOCALAPPDATA%\<app>\logs`, `QueueHandler`/`QueueListener` y filtro de
  `request_id` + `threadName` + `task_name` en todas las líneas.
- Captura de excepciones del hilo principal, hilos secundarios,
  `__del__`/GC, callbacks de Tkinter, tareas asyncio y `Future`.
- `faulthandler` con `native_crash.log` y watchdog opcional de cuelgues.
- Integración opcional con Sentry 2.x/3.x: release, environment,
  `attach_stacktrace`, variables locales, breadcrumbs y `before_send`
  sanitizado.
- `sanitize_data()` recursiva con protección contra ciclos y secretos
  embebidos en texto (tokens, cookies, passwords, bearer...).
- `request_context()`, `validate_api_response()`, `report_bug()`,
  `@monitor_bugs` (sync y async) y `export_diagnostics_zip()`.
- Soporte de `requests`, `httpx` y objetos equivalentes por duck typing.
- Empaquetado con `pyproject.toml`, `py.typed`, tests y workflow de CI.
