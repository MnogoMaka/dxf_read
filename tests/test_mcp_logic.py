"""Выбор окна и сцены задания без bpy. Разблокировать на этапе 3."""

from __future__ import annotations

import json
import unittest
from pathlib import Path


ADDON = Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay" / "mcp_for_blender" / "addon.py"

CLOSED = "Сцена задания закрыта. Команды остановлены."
NO_WINDOW = "Сцена задания не открыта ни в одном окне. Откройте её и повторите."


def load_pick():
    """Чистая функция dwg_pick_window(scene_key, scenes, windows) из addon.py.

    scenes: [{"key", "uid", "name"}]
    windows: [{"scene_key", "chat"}]
    Возврат как у _dwg_target: (scene, window, "") если исполнять можно,
    иначе (None, None, reason). Окно чата (chat=True) окном задания не считается.
    """
    source = ADDON.read_text(encoding="utf-8")
    marker = "def dwg_pick_window"
    if marker not in source:
        raise AssertionError("dwg_pick_window ещё не вынесена")
    start = source.index(marker)
    rest = source[start + 1:]
    nxt = rest.find("\ndef ")
    end = start + 1 + nxt if nxt != -1 else len(source)
    namespace: dict = {}
    exec(source[start:end], namespace)
    return namespace["dwg_pick_window"]


def load_scene_info():
    source = ADDON.read_text(encoding="utf-8")
    marker = "def scene_info_payload"
    start = source.index(marker)
    rest = source[start + 1:]
    nxt = rest.find("\ndef ")
    end = start + 1 + nxt if nxt != -1 else len(source)
    namespace: dict = {}
    exec(source[start:end], namespace)
    return namespace["scene_info_payload"]


class _Point:
    def __init__(self, x: float, y: float = 0.0, z: float = 0.0) -> None:
        self.x = x
        self.y = y
        self.z = z


class _Material:
    def __init__(self, name: str) -> None:
        self.name = name

    def as_pointer(self) -> int:
        return id(self)


class _Slot:
    def __init__(self, material) -> None:
        self.material = material


class _Obj:
    def __init__(self, name: str, material=None) -> None:
        self.name = name
        self.type = "MESH"
        self.location = _Point(len(name), 0.0, 0.0)
        self.material_slots = [] if material is None else [_Slot(material)]


class SceneInfoPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = load_scene_info()

    def test_lists_ten_and_counts_scene_materials(self) -> None:
        shared = _Material("Штукатурка")
        other = _Material("Стекло")
        objects = [_Obj(f"O{index}", shared if index < 3 else other) for index in range(12)]
        objects.append(_Obj("Пустой"))
        info = self.payload("Двор", objects)
        self.assertEqual(info["name"], "Двор")
        self.assertEqual(info["object_count"], 13)
        self.assertEqual(info["shown"], 10)
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["objects"]), 10)
        self.assertEqual(info["objects"][0]["name"], "O0")
        self.assertEqual(info["materials_count"], 2)

    def test_short_scene_is_not_truncated(self) -> None:
        info = self.payload("Пусто", [_Obj("Куб", _Material("Бетон"))])
        self.assertFalse(info["truncated"])
        self.assertEqual(info["object_count"], 1)
        self.assertEqual(info["shown"], 1)
        self.assertEqual(len(info["objects"]), 1)
        self.assertEqual(info["materials_count"], 1)


def load_transport():
    source = ADDON.read_text(encoding="utf-8")
    start = source.index("EXECUTE_OUTPUT_LIMIT")
    end = source.index("def scene_info_payload")
    namespace = {"json": __import__("json"), "traceback": __import__("traceback")}
    exec(source[start:end], namespace)
    return namespace


class TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.code = load_transport()

    def test_several_commands_are_split(self) -> None:
        raw = b'{"type": "ping"}{"type": "look"}'
        commands, rest, bad = self.code["take_json_commands"](raw)
        self.assertFalse(bad)
        self.assertEqual(rest, b"")
        self.assertEqual([item["type"] for item in commands], ["ping", "look"])

    def test_incomplete_json_waits(self) -> None:
        commands, rest, bad = self.code["take_json_commands"](b'{"type": "ping"}{')
        self.assertFalse(bad)
        self.assertEqual(len(commands), 1)
        self.assertTrue(rest.startswith(b"{"))

    def test_bad_json_is_rejected(self) -> None:
        commands, rest, bad = self.code["take_json_commands"](b"not json")
        self.assertTrue(bad)
        self.assertEqual(commands, [])
        self.assertEqual(rest, b"")

    def test_failure_trace_and_output_are_capped(self) -> None:
        try:
            raise RuntimeError("x" * 9000)
        except RuntimeError as error:
            payload = json.loads(self.code["execute_failure"](error, "y" * (64 * 1024 + 20)))
        self.assertEqual(payload["exception_type"], "RuntimeError")
        self.assertLessEqual(len(payload["traceback"]), 8000)
        self.assertLessEqual(len(payload["message"]), 8000)
        self.assertIn("[вывод обрезан]", payload["output"])
        self.assertLess(len(payload["output"]), 64 * 1024 + 40)


class WindowPickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pick = load_pick()

    def test_scene_and_window_present(self) -> None:
        scenes = [{"key": "job", "uid": 1, "name": "Job"}]
        windows = [{"scene_key": "job", "chat": False}]
        scene, window, reason = self.pick("job", scenes, windows)
        self.assertEqual(reason, "")
        self.assertEqual(scene["key"], "job")
        self.assertEqual(window["scene_key"], "job")

    def test_scene_without_window(self) -> None:
        scenes = [{"key": "job", "uid": 1, "name": "Job"}]
        scene, window, reason = self.pick("job", scenes, [])
        self.assertIsNone(scene)
        self.assertIsNone(window)
        self.assertEqual(reason, NO_WINDOW)

    def test_missing_scene(self) -> None:
        scene, window, reason = self.pick("job", [], [{"scene_key": "job", "chat": False}])
        self.assertIsNone(scene)
        self.assertIsNone(window)
        self.assertEqual(reason, CLOSED)

    def test_other_scene_active_but_job_window_exists(self) -> None:
        scenes = [{"key": "job", "uid": 1, "name": "Job"}, {"key": "other", "uid": 2, "name": "Other"}]
        windows = [
            {"scene_key": "other", "chat": False},
            {"scene_key": "job", "chat": False},
        ]
        scene, window, reason = self.pick("job", scenes, windows)
        self.assertEqual(reason, "")
        self.assertEqual(window["scene_key"], "job")
        self.assertEqual(scene["key"], "job")

    def test_chat_window_only_is_rejected(self) -> None:
        scenes = [{"key": "job", "uid": 1, "name": "Job"}]
        windows = [{"scene_key": "job", "chat": True}]
        scene, window, reason = self.pick("job", scenes, windows)
        self.assertIsNone(scene)
        self.assertIsNone(window)
        self.assertEqual(reason, NO_WINDOW)


if __name__ == "__main__":
    unittest.main()
