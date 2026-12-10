# leotelemetry

Telemetría reutilizable para aplicaciones Python de escritorio en Windows.
Pensada para apps con hilos, Tkinter/CustomTkinter y APIs no oficiales: captura
los errores visibles **y los silenciosos**, sin acoplarse a la lógica de negocio.

## Qué captura

- Excepciones no controladas del hilo principal (`sys.excepthook`).
- Excepciones en hilos secundarios (`threading.excepthook`).
- Errores en `__del__` / recolección de basura (`sys.unraisablehook`).
- Errores en callbacks de Tkinter / CustomTkinter (`report_callback_exception`).
- Tareas y corrutinas `asyncio` sin `await` (`loop.set_exception_handler`).
- Excepciones ocultas en `concurrent.futures.Future`.
- Crashes nativos / access violations (`faulthandler`).
- Warnings de Python y de terceros (`logging.captureWarnings`).
- Respuestas de API cambiadas, redirecciones a login o captchas.
- Bugs de lógica sin excepción (`report_bug`, `@monitor_bugs`).

Además escribe logs rotativos en
`%LOCALAPPDATA%\<app_name>\logs\app.log` y, si se indica un DSN, envía los
errores a Sentry con datos personales y secretos sanitizados.

## Instalación

El paquete vive en un repositorio privado de GitHub. Instálalo fijando una
etiqueta (recomendado) o una rama:

```powershell
# Núcleo (solo stdlib)
pip install "leotelemetry @ git+https://github.com/TU-USUARIO/leotelemetry@v1.0.0"

# Con Sentry y validación de esquemas
pip install "leotelemetry[full] @ git+https://github.com/TU-USUARIO/leotelemetry@v1.0.0"
```

También puedes instalar desde un wheel descargado de *Releases*:

```powershell
pip install "leotelemetry-1.0.0-py3-none-any.whl[full]"
```

Requisitos: Python 3.10 o superior. `sentry-sdk` y `pydantic` son opcionales.

## Uso

```python
import os
from leotelemetry import (
    init_telemetry,
    attach_tkinter_hook,
    request_context,
    monitor_bugs,
)

init_telemetry(
    app_name="MiApp",
    app_version="1.0.0",
    dsn=os.getenv("SENTRY_DSN"),      # opcional
    environment="production",
    user_id=None,                      # opcional
)

# root = customtkinter.CTk()
# attach_tkinter_hook(root)

with request_context():               # genera y propaga un req_id
    ...

@monitor_bugs
def descargar(url: str) -> None:
    ...
```

### Validar respuestas de API

```python
from leotelemetry import validate_api_response

resp = sesion.get(url)
datos = validate_api_response(resp, schema=MiModelo)
```

Etiqueta el fallo como `http_o_url_cambiada` (status, redirects a login,
HTML/captcha, content-type) o `schema_cambiado` (JSON inválido o schema
incorrecto), y adjunta una versión sanitizada de la respuesta.

### Exportar diagnóstico

```python
from leotelemetry import export_diagnostics_zip

ruta = export_diagnostics_zip()      # Escritorio
# ruta = export_diagnostics_zip(r"C:\temp")
```

Genera un ZIP con los logs, `system_info.txt` y `threads.txt` (stacks de todos
los hilos) para que un usuario te lo envíe sin instalar nada.

## Configuración avanzada

`init_telemetry` acepta parámetros extra solo por palabra clave:

| Parámetro | Por defecto | Descripción |
|---|---|---|
| `console` | `False` | Duplica los logs a stderr. |
| `max_bytes` | `5 MB` | Tamaño máximo de cada log antes de rotar. |
| `backup_count` | `5` | Número de backups rotados. |
| `per_process_logs` | `False` | Un `app_<pid>.log` por proceso (multiprocessing). |
| `hang_dump_interval` | `None` | Vuelca stacks cada N segundos para diagnosticar cuelgues. |

## Notas

- Los hilos creados dentro de un `request_context` **no heredan** el `req_id`;
  pásalo y abre otro contexto dentro del hilo.
- El watchdog de cuelgues está apagado por defecto porque genera archivos
  grandes.
- Para PyInstaller/Nuitka incluye `sentry_sdk` y `certifi` en el ejecutable.
- El DSN y el `user_id` deben venir de variables de entorno o configuración de
  cada app, nunca escritos en el código.

## Desarrollo

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[full,dev]"
pytest
python -m build
twine check dist\*
```

Licencia MIT.
