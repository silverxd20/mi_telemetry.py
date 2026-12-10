"""leotelemetry - Telemetría reutilizable para apps Python de escritorio.

Configura una sola vez con :func:`init_telemetry` y el paquete se encarga de
capturar excepciones no controladas, errores silenciosos, crashes nativos y
anomalías de API, con logs locales rotativos y Sentry opcional.

Ejemplo::

    import os
    from leotelemetry import init_telemetry, request_context

    init_telemetry(
        app_name="MiApp",
        app_version="1.0.0",
        dsn=os.getenv("SENTRY_DSN"),
        environment="production",
    )

    with request_context():
        ...
"""

from ._core import *  # noqa: F401,F403
from ._core import __all__, __version__

__all__ = list(__all__)
