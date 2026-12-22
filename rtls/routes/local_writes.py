from urllib.parse import urlsplit

from fastapi import Header, HTTPException

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


async def require_local_origin(origin: str | None = Header(None)) -> None:
    """La API no tiene usuarios: impide que otra web abierta en el navegador cambie la instalación."""
    if origin is not None and urlsplit(origin).hostname not in LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail="Solo se admiten cambios desde este equipo")
