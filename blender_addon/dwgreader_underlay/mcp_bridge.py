"""Клиент сокета MCP for Blender. Без bpy, чтобы это можно было проверить отдельно."""

from __future__ import annotations

import codecs
import json
import socket
import threading
import time
from typing import Any


HOST = "127.0.0.1"
PORT = 9876
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_READ_SLICE = 0.2


class BridgeError(Exception):
    """Сокет MCP не ответил или вернул ошибку."""


def port_open(host: str = HOST, port: int = PORT, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_json(sock: socket.socket, timeout: float, cancel: threading.Event | None = None) -> dict[str, Any]:
    """Читает один JSON-объект. Срок общий на весь ответ, не на каждый пакет."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    parts: list[str] = []
    received = 0
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if cancel is not None and cancel.is_set():
            raise BridgeError("Отменено")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pending = decoder.getstate()[0]
            if parts or pending:
                raise BridgeError("Ответ MCP оборвался")
            raise BridgeError("MCP не ответил вовремя")
        try:
            sock.settimeout(min(_READ_SLICE, remaining))
        except OSError:
            pass
        try:
            chunk = sock.recv(8192)
        except socket.timeout as error:
            if cancel is not None and cancel.is_set():
                raise BridgeError("Отменено") from error
            continue
        if not chunk:
            try:
                tail = decoder.decode(b"", final=True)
            except UnicodeDecodeError as error:
                raise BridgeError("Ответ MCP оборвался на неполном символе") from error
            if tail:
                parts.append(tail)
            if not parts:
                raise BridgeError("Соединение с MCP закрыто")
            break
        received += len(chunk)
        if received > MAX_RESPONSE_BYTES:
            raise BridgeError("Ответ MCP слишком большой")
        try:
            parts.append(decoder.decode(chunk, final=False))
        except UnicodeDecodeError as error:
            raise BridgeError("MCP прислал неверный UTF-8") from error
        payload = _json_object("".join(parts))
        if payload is not None:
            return payload
    payload = _json_object("".join(parts))
    if payload is None:
        raise BridgeError("Ответ MCP оборвался")
    return payload


def _json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        raise BridgeError("MCP вернул не объект")
    return payload


def _watch_cancel(sock: socket.socket, cancel: threading.Event, stop: threading.Event) -> None:
    while not stop.wait(0.1):
        if not cancel.is_set():
            continue
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        return


def send_command(
    command_type: str,
    params: dict[str, Any] | None = None,
    host: str = HOST,
    port: int = PORT,
    timeout: float = 180.0,
    cancel: threading.Event | None = None,
) -> Any:
    """Один JSON-запрос и ответ до целого объекта. Формат BlenderMCP."""
    body = json.dumps(
        {"type": command_type, "params": params or {}},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        sock = socket.create_connection((host, port), timeout=min(timeout, 10.0))
    except OSError as error:
        raise BridgeError("Сервер MCP не запущен") from error
    stop = threading.Event()
    watcher = None
    if cancel is not None:
        watcher = threading.Thread(target=_watch_cancel, args=(sock, cancel, stop), daemon=True)
        watcher.start()
    try:
        try:
            sock.sendall(body)
            payload = _read_json(sock, timeout, cancel)
        except (OSError, BridgeError) as error:
            if cancel is not None and cancel.is_set():
                raise BridgeError("Отменено") from error
            if isinstance(error, BridgeError):
                raise
            raise BridgeError("Соединение с MCP закрыто") from error
    finally:
        stop.set()
        try:
            sock.close()
        except OSError:
            pass
        if watcher is not None:
            watcher.join(timeout=1.0)
    if payload.get("status") == "error":
        if cancel is not None and cancel.is_set() and str(payload.get("message") or "") == "Отменено":
            raise BridgeError("Отменено")
        raise BridgeError(str(payload.get("message") or "Ошибка MCP"))
    return payload.get("result", {})
