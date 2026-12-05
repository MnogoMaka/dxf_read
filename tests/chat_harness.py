"""Загрузчик чата без Blender и разбор SSE для тестов."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path


ADDON = Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay"


def load_scene_chat():
    """Ставит заглушку bpy и импортирует scene_chat так же, как прежний стенд."""
    bpy = types.ModuleType("bpy")
    props = types.ModuleType("bpy.props")
    props.BoolProperty = lambda **_kwargs: None
    props.StringProperty = lambda **_kwargs: None
    bpy_types = types.ModuleType("bpy.types")

    class Operator:
        pass

    bpy_types.Operator = Operator
    app = types.ModuleType("bpy.app")
    app.timers = types.SimpleNamespace(is_registered=lambda _fn: False)
    bpy.props = props
    bpy.types = bpy_types
    bpy.app = app
    sys.modules["bpy"] = bpy
    sys.modules["bpy.props"] = props
    sys.modules["bpy.types"] = bpy_types
    sys.modules["bpy.app"] = app

    package = types.ModuleType("dwgreader_underlay")
    package.__path__ = [str(ADDON)]
    package.__package__ = "dwgreader_underlay"
    sys.modules["dwgreader_underlay"] = package

    def load(name: str):
        spec = importlib.util.spec_from_file_location(
            f"dwgreader_underlay.{name}",
            ADDON / f"{name}.py",
        )
        module = importlib.util.module_from_spec(spec)
        module.__package__ = "dwgreader_underlay"
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    load("chatgpt_auth")
    load("mcp_bridge")
    load("scene_changes")
    return load("scene_chat")


def sse(event: str, payload) -> bytes:
    """Одно SSE-событие. payload — объект, который уходит в data:."""
    if isinstance(payload, str):
        data = payload
    else:
        data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


class FakeResponse:
    """Ответ urllib, который _completed_response читает построчно."""

    def __init__(self, body: bytes, headers: dict | None = None, status: int = 200) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = status
        self.fp = None
        self.closed = False

    def __iter__(self):
        yield from self._body.splitlines(keepends=True)

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False
