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

## Elegir versión

Hay dos formas de usar el paquete:

| | **Normal** | **Con Sentry** |
|---|---|---|
| Dependencias | ninguna (solo stdlib) | `sentry-sdk` (+ `pydantic` con `[full]`) |
| Dónde ves los errores | log local | log local + panel de Sentry |
| ¿Necesita DSN? | no | sí |
| Ideal para | una app en tu PC o en la del usuario | centralizar errores de varias apps o equipos |

La versión normal sirve para diagnosticar errores en la máquina donde corre la
app. La versión con Sentry añade el envío a la web de Sentry para verlos desde
cualquier sitio. Requisitos: Python 3.10 o superior.

## Instalación y puesta en marcha

### Opción A: versión normal (solo logs locales)

1. Instala el paquete:

```powershell
pip install "leotelemetry @ git+https://github.com/silverxd20/mi_telemetry.py@v1.0.0"
```

2. Inicialízalo al principio del programa, antes de crear la ventana y de
   lanzar hilos:

```python
from leotelemetry import init_telemetry

init_telemetry(app_name="MiApp", app_version="1.0.0")
```

3. Listo. Los errores se escriben en
   `%LOCALAPPDATA%\MiApp\logs\app.log`. No hay que configurar ninguna clave,
   cuenta ni conexión.

### Opción B: versión con Sentry (logs + panel web)

1. Instala el paquete con el extra de Sentry:

```powershell
# Solo Sentry
pip install "leotelemetry[sentry] @ git+https://github.com/silverxd20/mi_telemetry.py@v1.0.0"

# Sentry + pydantic para validar esquemas de API
pip install "leotelemetry[full] @ git+https://github.com/silverxd20/mi_telemetry.py@v1.0.0"
```

2. Crea un proyecto en [sentry.io](https://sentry.io) con plataforma
   **Python** y copia su **DSN**. También está en
   **Settings → Projects → tu proyecto → Client Keys (DSN)**.
   No necesitas ningún API key ni token: el DSN es lo único que usa la app.

3. Define el DSN en una variable de entorno (Crea en el editor de codigo un archivo .env):

```powershell
# Colocar dentro del archivo .env y sustituir el url por el DNS que te da sentry.io
SENTRY_DSN = "https://<clave_publica>@o<org_id>.ingest.sentry.io/<project_id>"

# O para tu usuario de Windows (abre una terminal nueva después)
[Environment]::SetEnvironmentVariable("SENTRY_DSN", "https://...", "User")
```

4. Pásalo al inicializar. Si la variable no existe, la app sigue funcionando
   solo con logs locales:

```python
import os
from leotelemetry import init_telemetry

init_telemetry(
    app_name="MiApp",
    app_version="1.0.0",
    dsn=os.getenv("SENTRY_DSN"),
    environment="production",
)
```

5. Comprueba que llega: provoca un error controlado, abre **Issues** en Sentry
   y verifica que aparece con `release=MiApp@1.0.0`.

### Instalar desde un wheel (alternativa)

Si descargas el wheel desde *Releases*, instálalo con el mismo criterio:

```powershell
# Normal
pip install "leotelemetry-1.0.0-py3-none-any.whl"

# Con Sentry (+ pydantic)
pip install "leotelemetry-1.0.0-py3-none-any.whl[full]"
```

## Uso básico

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
    dsn=os.getenv("SENTRY_DSN"),      # sin variable = modo normal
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

En la opción normal puedes omitir `dsn`, `environment` y `user_id`. En la
opción con Sentry, `dsn` toma el valor de `SENTRY_DSN` y el resto se queda
igual.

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

## Integrar en una app existente con un agente de IA

Copia el siguiente prompt en tu agente (Claude Code, Cursor, Codex, OpenCode,
etc.) con el repositorio de la app abierto. Si tu app usa otro nombre para la
variable del DSN, ajústalo antes de enviarlo.

```text
Actúa como ingeniero de software senior. Integra el paquete `leotelemetry` en
esta aplicación Python de escritorio existente para que empiece a capturar
errores y logs, sin refactorizar la lógica de negocio y con el diff mínimo.

Contexto del paquete
- Repo privado: https://github.com/silverxd20/mi_telemetry.py (tag v1.0.0)
- Hay dos modos:
  - normal: sin extras, solo logs locales, no necesita DSN;
  - con Sentry: extras `[sentry]` o `[full]`, requiere un DSN.
- Instalación normal:
  pip install "leotelemetry @ git+https://github.com/silverxd20/mi_telemetry.py@v1.0.0"
- Instalación con Sentry:
  pip install "leotelemetry[full] @ git+https://github.com/silverxd20/mi_telemetry.py@v1.0.0"
- Import:
  from leotelemetry import (
      init_telemetry, request_context, monitor_bugs, report_bug,
      attach_tkinter_hook, attach_asyncio_hook, capture_future_errors,
      validate_api_response, export_diagnostics_zip,
  )
- init_telemetry(app_name, app_version, dsn=None, environment="production",
  user_id=None, log_level=logging.INFO, *, console=False,
  per_process_logs=False, hang_dump_interval=None)
- init_telemetry es idempotente e instala los hooks globales, faulthandler y el
  cierre por atexit. No hace falta llamar a shutdown_telemetry salvo en un
  cierre explícito; llamarla dos veces es seguro.
- Los logs van a %LOCALAPPDATA%\<app_name>\logs\app.log.
- Sentry es opcional: si `dsn` es None o vacío, solo se escriben logs locales.

Tu tarea
1. Inspecciona el repo antes de tocar nada. Identifica: punto de entrada,
   nombre y versión reales de la app, framework de UI (Tkinter/CustomTkinter/
   PyQt/otro), hilos, asyncio, cliente HTTP (requests/httpx/otro), manejo
   actual de logging, configuración/secretos y empaquetado (PyInstaller/Nuitka).
2. Añade la dependencia al gestor que ya use el proyecto (requirements.txt,
   pyproject.toml, poetry, pipenv...). Instala sin extras si la app no usará
   Sentry, o con `[sentry]`/`[full]` si sí. No añadas otras dependencias.
3. Crea un único módulo de integración (por ejemplo `telemetry_setup.py`) con
   una función `setup_telemetry()` que:
   - llame a `init_telemetry` una sola vez y lo antes posible;
   - use el nombre y la versión reales de la app, sin duplicar la fuente de
     verdad;
   - lea el DSN de una variable de entorno existente o nueva, por ejemplo
     `SENTRY_DSN`, solo si la app usará Sentry; NUNCA escribas el DSN en el
     código ni en el repo;
   - use `environment` de la configuración existente o "production";
   - active `console=True` solo si la app ya mostraba logs por consola;
   - si el proyecto ya configura logging con basicConfig o manejadores propios,
     elimina solo la configuración duplicada y deja que leotelemetry sea el
     único dueño del logging raíz; conserva nombres y niveles de logger.
4. Llama a `setup_telemetry()` en el arranque, antes de crear la ventana
   principal y antes de lanzar hilos o tareas. Si ya existe un bloque de
   logging, sustitúyelo por esta llamada.
5. Integra los hooks donde corresponda, de forma idempotente y sin duplicar
   capturas:
   - Tkinter/CustomTkinter: `attach_tkinter_hook(root)` justo después de crear
     el root.
   - asyncio: `attach_asyncio_hook(loop)` dentro del loop en ejecución.
   - ThreadPoolExecutor/Future: añade `capture_future_errors` a los futures
     cuyo error hoy se pierde.
6. Añade `@monitor_bugs` solo en puntos de entrada que hoy atrapan y silencian
   errores (handlers de UI, workers, jobs programados). No lo pongas en todas
   las funciones ni donde ya haya un hook global, para evitar eventos
   duplicados.
7. En el lugar central donde la app parsea respuestas HTTP, usa
   `validate_api_response(resp, schema=...)`. Si la app acepta otros códigos a
   propósito, pásalos en `accepted_statuses`. No reescribas el cliente HTTP.
8. Envuelve los trabajos en segundo plano relevantes con
   `with request_context():` para que sus logs lleven un `req_id`. Recuerda que
   los hilos no heredan el contexto: abre el contexto dentro del hilo o pasa el
   id explícitamente.
9. Usa `report_bug(mensaje, contexto_sanitizado)` solo en fallos silenciosos
   que dejan estado inválido y no lanzan excepción; nunca incluyas contraseñas,
   tokens, cookies ni datos personales.
10. Empaquetado: si hay PyInstaller/Nuitka, actualiza la configuración para
    incluir `sentry_sdk`, sus integraciones de logging y `certifi`; verifica
    que el ejecutable congelado arranca y escribe logs.
11. Verifica:
    - `python -c "import leotelemetry"` funciona;
    - arrancar la app crea %LOCALAPPDATA%\<app>\logs\app.log;
    - un error controlado en un callback o hilo aparece en el log y, si hay
      DSN, en Sentry;
    - no se filtran secretos en el log;
    - la suite de tests existente sigue pasando.
12. Al terminar, entrega: lista de archivos tocados, diff resumido, variables
    de entorno necesarias, comandos para ejecutar/probar y cómo revertir. No
    hagas commit ni push salvo que se te pida.

Restricciones
- No cambies la lógica de negocio, la UI ni el comportamiento visible.
- No borres ni renombres módulos existentes.
- No hardcodees DSN, tokens ni rutas absolutas de tu máquina.
- No instales nada que no sea leotelemetry y sus extras.
- Si el repo no es accesible o falta información, detente y pregunta.
```

Si tu agente admite instrucciones más cortas, puedes recortar los puntos de
verificación, pero mantén siempre: instalar fijando el tag, inicializar antes
de la UI y los hilos, DSN por variable de entorno, y no tocar la lógica de
negocio.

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
