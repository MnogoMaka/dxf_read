"""Поток ответа: обрыв, неполные аргументы, incomplete. Разблокировать на этапе 1."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import FakeResponse, load_scene_chat, sse


scene_chat = load_scene_chat()


def _events(*payloads: tuple[str, dict]) -> bytes:
    return b"".join(sse(event, payload) for event, payload in payloads)


def _turn(body: bytes):
    seen: list = []

    def fake_command(*args, **kwargs):
        seen.append((args, kwargs))
        return {"ok": True}

    scene_chat.send_command = fake_command
    scene_chat._CANCEL.clear()
    scene_chat._TRANSCRIPT = []

    def urlopen(_request, _timeout):
        return FakeResponse(body)

    with patch.object(scene_chat, "_urlopen", urlopen):
        try:
            result = scene_chat.complete_turn("token", "gpt-test", [], "сделай")
        except scene_chat.ChatError as error:
            return error, seen
    return result, seen


class StreamTests(unittest.TestCase):
    def test_partial_text_is_preserved_on_failure(self) -> None:
        body = _events(
            ("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"type": "message", "id": "m1", "role": "assistant", "content": []},
            }),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "Сначала удалю "}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "старый куб"}),
            ("response.failed", {
                "type": "response.failed",
                "error": {"code": "server_error", "message": "boom"},
            }),
        )
        result, seen = _turn(body)
        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "Сначала удалю старый куб")
        self.assertEqual(seen, [])
        self.assertTrue(any(item.get("truncated") for item in scene_chat._TRANSCRIPT))

    def test_partial_function_call_is_not_executed(self) -> None:
        body = _events(
            ("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc1",
                    "call_id": "c1",
                    "name": "execute_blender_code",
                    "arguments": "",
                },
            }),
            ("response.function_call_arguments.delta", {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc1",
                "delta": '{"code": "pri',
            }),
            ("response.failed", {
                "type": "response.failed",
                "error": {"code": "server_error", "message": "boom"},
            }),
        )
        error, seen = _turn(body)
        self.assertIsInstance(error, scene_chat.ChatError)
        self.assertEqual(error.code, "truncated")
        self.assertEqual(seen, [])
        self.assertFalse(any(item.get("role") == "tool" for item in scene_chat._TRANSCRIPT))

    def test_incomplete_response_marks_truncated(self) -> None:
        body = _events(
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "часть ответа"}),
            ("response.incomplete", {
                "type": "response.incomplete",
                "response": {"incomplete_details": {"reason": "max_output_tokens"}},
            }),
        )
        result, _seen = _turn(body)
        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "часть ответа")
        self.assertTrue(any(item.get("truncated") for item in scene_chat._TRANSCRIPT))

    def test_text_done_without_deltas_is_used(self) -> None:
        body = _events(
            ("response.output_text.done", {"type": "response.output_text.done", "text": "Готово"}),
        )
        result, _seen = _turn(body)
        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "Готово")


def _api_turn(payload: dict):
    seen: list = []

    def fake_command(*args, **kwargs):
        seen.append((args, kwargs))
        return {"ok": True}

    scene_chat.send_command = fake_command
    scene_chat._CANCEL.clear()
    scene_chat._TRANSCRIPT = []
    raw = json.dumps(payload).encode("utf-8")

    def urlopen(_request, _timeout):
        return FakeResponse(raw)

    api = {"base_url": "http://stub/v1", "model": "m", "api_key": "k", "timeout": 5}
    with patch.object(scene_chat, "_urlopen", urlopen):
        try:
            result = scene_chat.complete_turn("", "m", [], "сделай", api=api)
        except scene_chat.ChatError as error:
            return error, seen
    return result, seen


def _choice(content: str, finish: str, calls: list | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"finish_reason": finish, "message": message}]}


class ApiCutTests(unittest.TestCase):
    def test_length_without_tools_is_truncated(self) -> None:
        result, seen = _api_turn(_choice("часть ответа", "length"))
        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "часть ответа")
        self.assertEqual(seen, [])
        self.assertTrue(scene_chat._TRANSCRIPT[-1].get("truncated"))

    def test_content_filter_without_tools_is_truncated(self) -> None:
        result, seen = _api_turn(_choice("нельзя продолжать", "content_filter"))
        self.assertEqual(result[0], "нельзя продолжать")
        self.assertEqual(seen, [])
        self.assertTrue(scene_chat._TRANSCRIPT[-1].get("truncated"))

    def test_length_with_tool_call_is_not_executed(self) -> None:
        payload = _choice("сейчас", "length", [{
            "id": "c1",
            "type": "function",
            "function": {"name": "execute_blender_code", "arguments": "{\"code\":\"print(1)\"}"},
        }])
        error, seen = _api_turn(payload)
        self.assertIsInstance(error, scene_chat.ChatError)
        self.assertEqual(error.code, "truncated")
        self.assertEqual(seen, [])
        self.assertFalse(any(item.get("role") == "tool" for item in scene_chat._TRANSCRIPT))
        self.assertTrue(scene_chat._TRANSCRIPT[-1].get("truncated"))


class _Scene:
    def __init__(self) -> None:
        self._props: dict = {}
        self.dwgreader_chat_log = "[]"
        self.dwgreader_chat_id = "chat-cut"
        self.dwgreader_chat_busy = False
        self.dwgreader_status = ""
        self.objects = []
        self.session_uid = 4

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def keys(self):
        return self._props.keys()


class FinishTests(unittest.TestCase):
    def tearDown(self) -> None:
        scene_chat._JOB["active"] = False
        scene_chat._JOB["done"] = False

    def _finish(self, *, error: str, entries: list) -> _Scene:
        scene = _Scene()
        scene.dwgreader_chat_log = json.dumps([{"role": "user", "text": "вопрос"}], ensure_ascii=False)
        scene_chat.bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
        scene_chat.bpy.context = types.SimpleNamespace(
            scene=scene,
            window_manager=types.SimpleNamespace(windows=[]),
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "chats.json"
            with patch.object(scene_chat, "chats_path", return_value=path):
                job_id = scene_chat.begin_job(scene)
                scene.dwgreader_chat_busy = True
                scene_chat.store_job(
                    job_id, error=error, text="", image="", tools=[], entries=entries,
                )
                self.assertIsNone(scene_chat._finish_timer())
        return scene

    def test_truncated_reply_sets_the_status(self) -> None:
        scene = self._finish(error="", entries=[{
            "role": "assistant", "text": "часть", "call_ids": [], "truncated": True,
        }])
        self.assertEqual(scene.dwgreader_status, "Ответ оборван (поток прерван)")
        log = json.loads(scene.dwgreader_chat_log)
        self.assertTrue(log[-1]["truncated"])

    def test_truncated_tool_stop_keeps_the_same_status(self) -> None:
        scene = self._finish(
            error="Ответ оборвался. Команды не выполнены.",
            entries=[{
                "role": "assistant",
                "text": "Поток оборвался до вызова инструмента.",
                "call_ids": [],
                "truncated": True,
            }],
        )
        self.assertEqual(scene.dwgreader_status, "Ответ оборван (поток прерван)")
        log = json.loads(scene.dwgreader_chat_log)
        self.assertTrue(any(item.get("truncated") for item in log))


def _load_chat_view():
    bpy = sys.modules.get("bpy")
    if bpy is None:
        bpy = types.ModuleType("bpy")
        sys.modules["bpy"] = bpy
    props = getattr(bpy, "props", None)
    if props is None:
        props = types.ModuleType("bpy.props")
        sys.modules["bpy.props"] = props
        bpy.props = props
    for name in ("CollectionProperty", "StringProperty", "BoolProperty"):
        if not hasattr(props, name):
            setattr(props, name, lambda **_kwargs: None)
    bpy_types = getattr(bpy, "types", None)
    if bpy_types is None:
        bpy_types = types.ModuleType("bpy.types")
        sys.modules["bpy.types"] = bpy_types
        bpy.types = bpy_types
    if not hasattr(bpy_types, "Operator"):
        class Operator:
            pass

        bpy_types.Operator = Operator

    class _FileHandler:
        pass

    bpy_types.FileHandler = _FileHandler
    blf = types.ModuleType("blf")
    gpu = types.ModuleType("gpu")
    gpu.state = types.SimpleNamespace()
    extras = types.ModuleType("gpu_extras")
    batch = types.ModuleType("gpu_extras.batch")
    batch.batch_for_shader = lambda *_args, **_kwargs: None
    extras.batch = batch
    sys.modules["blf"] = blf
    sys.modules["gpu"] = gpu
    sys.modules["gpu_extras"] = extras
    sys.modules["gpu_extras.batch"] = batch
    spec = importlib.util.spec_from_file_location(
        "dwgreader_underlay.chat_view",
        Path(scene_chat.__file__).resolve().parent / "chat_view.py",
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "dwgreader_underlay"
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class NoteTests(unittest.TestCase):
    def test_truncated_row_carries_the_note(self) -> None:
        view = _load_chat_view()
        scene = _Scene()
        scene.dwgreader_chat_log = json.dumps([
            {"role": "assistant", "text": "часть", "truncated": True},
        ], ensure_ascii=False)
        context = types.SimpleNamespace(scene=scene)
        rows = view._items(context)
        self.assertEqual(rows[0]["text"], "часть")
        self.assertTrue(rows[0]["truncated"])
        source = Path(view.__file__).read_text(encoding="utf-8")
        self.assertIn('blf.draw(0, "ответ оборван")', source)


if __name__ == "__main__":
    unittest.main()
