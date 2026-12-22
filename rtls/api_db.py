from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import HTTPException

from . import config

log = logging.getLogger("rtls.api.db")

CONNECT_TIMEOUT_S = 3


@asynccontextmanager
async def db_cursor(server_side_name: str = "", *, transaction: bool = False):
    try:
        db = await psycopg.AsyncConnection.connect(
            config.DATABASE_URL, autocommit=not (server_side_name or transaction), connect_timeout=CONNECT_TIMEOUT_S,
        )
        try:
            async with db.cursor(server_side_name) as cur:
                yield cur
            if transaction:
                await db.commit()
        finally:
            await db.close()
    except psycopg.errors.QueryCanceled as error:
        log.warning("Consulta cancelada por tiempo: %s", error)
        raise HTTPException(status_code=503, detail="La consulta tarda demasiado. Elige un periodo más corto") from error
    except (psycopg.OperationalError, psycopg.InterfaceError) as error:
        log.warning("PostgreSQL no disponible: %s", error)
        raise HTTPException(status_code=503, detail="Base de datos no disponible") from error
    except psycopg.errors.UndefinedTable as error:
        log.warning("Faltan tablas en la base de datos: %s", error)
        raise HTTPException(
            status_code=503, detail="La base de datos no está actualizada. Arranca el motor para completarla") from error
