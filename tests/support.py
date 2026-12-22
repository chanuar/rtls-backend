import json

from rtls import config


def anchor_rows(anchors, version=1, tag_height=None):
    """Filas de calibration.CURRENT_SQL para una calibracion ya registrada."""
    height = config.TAG_HEIGHT if tag_height is None else tag_height
    stored = {anchor: list(xyz) for anchor, xyz in anchors.items()}
    return [(anchor, *xyz, version, height, stored) for anchor, xyz in anchors.items()]


def _payloads(engine, topic):
    return [json.loads(call.args[1]) for call in engine.mqtt.publish.call_args_list
            if call.args[0].startswith(f"{topic}/")]


def sent_positions(engine):
    return _payloads(engine, config.TOPIC_POSITIONS)


def sent_diagnostics(engine):
    return _payloads(engine, config.TOPIC_DIAGNOSTICS)


async def request(method, path, body=None, *, origin=None, host="localhost:8000", database_url=None):
    """Peticion a la aplicacion ASGI. Devuelve estado y cuerpo (JSON si lo es)."""
    from unittest.mock import patch
    from urllib.parse import unquote

    from rtls import api

    path, _, query = path.partition("?")
    messages = []
    sent = iter([{"type": "http.request", "body": b"" if body is None else json.dumps(body).encode(),
                  "more_body": False}])

    async def receive():
        for message in sent:
            return message
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    headers = [(b"host", host.encode()), (b"content-type", b"application/json")] + ([(b"origin", origin.encode())] if origin else [])
    with patch.object(config, "DATABASE_URL", database_url or config.DATABASE_URL):
        await api.app({"type": "http", "asgi": {"spec_version": "2.3"}, "method": method, "scheme": "http",
                       "path": unquote(path), "raw_path": path.encode(), "root_path": "", "headers": headers,
                       "query_string": query.encode()}, receive, send)
    content = b"".join(message.get("body", b"") for message in messages).decode()
    is_json = any(name == b"content-type" and value.startswith(b"application/json")
                  for name, value in messages[0]["headers"])
    return messages[0]["status"], json.loads(content) if is_json and content else content
