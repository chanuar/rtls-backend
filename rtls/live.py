from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from fastapi import WebSocket, WebSocketDisconnect

log = logging.getLogger("rtls.api.live")

CLIENT_BACKLOG = 256


class LiveFeed:
    """Reparte mensajes a los WebSocket abiertos y desconecta a quien no los recibe a tiempo."""

    def __init__(self) -> None:
        self.clients: dict[asyncio.Queue[str], asyncio.Task] = {}

    def broadcast(self, data: str) -> None:
        for backlog, sender in list(self.clients.items()):
            try:
                backlog.put_nowait(data)
            except asyncio.QueueFull:
                log.warning("Cliente en directo desconectado: %d mensajes sin recibir", CLIENT_BACKLOG)
                del self.clients[backlog]
                sender.cancel()

    async def serve(self, ws: WebSocket, first: Iterable[str] = ()) -> None:
        backlog: asyncio.Queue[str] = asyncio.Queue(CLIENT_BACKLOG)
        for data in list(first)[:CLIENT_BACKLOG]:
            backlog.put_nowait(data)
        sender = asyncio.create_task(_send(ws, backlog))
        receiver = asyncio.create_task(_wait_for_disconnect(ws))
        self.clients[backlog] = sender
        try:
            await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.clients.pop(backlog, None)
            sender.cancel()
            receiver.cancel()
            for result in await asyncio.gather(sender, receiver, return_exceptions=True):
                if isinstance(result, Exception) and not isinstance(result, WebSocketDisconnect):
                    log.warning("Directo interrumpido para un cliente: %r", result)


async def _send(ws: WebSocket, backlog: asyncio.Queue[str]) -> None:
    while True:
        await ws.send_text(await backlog.get())


async def _wait_for_disconnect(ws: WebSocket) -> None:
    while (await ws.receive())["type"] != "websocket.disconnect":
        pass
