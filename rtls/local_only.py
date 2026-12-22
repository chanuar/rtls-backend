"""La API no tiene usuarios: solo responde a páginas abiertas desde este equipo."""
from urllib.parse import urlsplit

from starlette.responses import JSONResponse

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
LOCAL_ORIGIN = r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?"


def _is_local(url: str) -> bool:
    try:
        return urlsplit(url).hostname in LOCAL_HOSTS
    except ValueError:
        return False


class LocalOnly:
    """CORS no cubre los WebSocket ni un dominio ajeno que resuelva a 127.0.0.1."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket") and not self._allowed(scope):
            if scope["type"] == "websocket":
                await receive()
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse({"detail": "Solo se admiten peticiones desde este equipo"}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _allowed(scope) -> bool:
        headers = dict(scope["headers"])
        origin = headers.get(b"origin")
        return (_is_local("//" + headers.get(b"host", b"").decode("latin-1"))
                and (origin is None or _is_local(origin.decode("latin-1"))))
