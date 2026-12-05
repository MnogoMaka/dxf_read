"""Выбор окна и сцены задания без bpy. Разблокировать на этапе 3."""

from __future__ import annotations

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


@unittest.skip("этап 3")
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
