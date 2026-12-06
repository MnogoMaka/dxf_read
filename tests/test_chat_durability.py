"""chats.json и Save As во время ответа. Битый файл — этап 7, Save As — этап 3."""

from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import load_scene_chat


scene_chat = load_scene_chat()


class _Scene:
    def __init__(self) -> None:
        self._props: dict = {}
        self.dwgreader_chat_log = "[]"
        self.dwgreader_chat_id = "chat-save"
        self.dwgreader_chat_busy = False
        self.dwgreader_status = ""
        self.objects = []
        self.session_uid = 3

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def keys(self):
        return self._props.keys()


def _chat(chat_id: str, text: str, updated: float) -> dict:
    return {
        "id": chat_id,
        "title": text,
        "updated": updated,
        "items": [{"role": "user", "text": text}],
    }


class DurabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.chats = self.root / "chats.json"
        self._path = patch.object(scene_chat, "chats_path", return_value=self.chats)
        self._path.start()
        scene_chat._JOB["active"] = False
        scene_chat._JOB["done"] = False

    def tearDown(self) -> None:
        self._path.stop()
        self.tmp.cleanup()
        scene_chat._JOB["active"] = False
        if hasattr(scene_chat, "_CHATS_BROKEN"):
            scene_chat._CHATS_BROKEN = False

    def test_corrupt_file_is_backed_up(self) -> None:
        bak = self.root / "chats.bak.json"
        bak.write_text(json.dumps({"chats": [_chat("old", "был", 1)]}), encoding="utf-8")
        self.chats.write_text("{", encoding="utf-8")
        scene_chat.store_chat("new", [{"role": "user", "text": "новый"}])
        corrupt = list(self.root.glob("chats.corrupt-*.json"))
        self.assertTrue(corrupt)
        self.assertEqual(corrupt[0].read_text(encoding="utf-8"), "{")
        ids = {chat["id"] for chat in scene_chat._read_chats()}
        self.assertIn("old", ids)
        self.assertIn("new", ids)

    def test_broken_file_is_not_overwritten(self) -> None:
        (self.root / "chats.bak.json").write_text("{", encoding="utf-8")
        self.chats.write_text("{", encoding="utf-8")
        result = scene_chat.store_chat("new", [{"role": "user", "text": "новый"}])
        self.assertIs(result, False)
        self.assertEqual(self.chats.read_text(encoding="utf-8"), "{")
        self.assertTrue(list(self.root.glob("chats.recovered-*.json")))

    def test_concurrent_merge_keeps_both(self) -> None:
        self.chats.write_text(json.dumps({"chats": [_chat("a", "первый", 1)]}), encoding="utf-8")
        real_read = scene_chat._read_chats
        state = {"reads": 0}

        def read_then_intruder():
            state["reads"] += 1
            if state["reads"] == 1:
                rows = real_read()
                disk = json.loads(self.chats.read_text(encoding="utf-8"))
                disk["chats"].append(_chat("b", "второй", 2))
                self.chats.write_text(json.dumps(disk), encoding="utf-8")
                return rows
            return real_read()

        with patch.object(scene_chat, "_read_chats", side_effect=read_then_intruder):
            scene_chat.store_chat("c", [{"role": "user", "text": "третий"}])
        ids = {chat["id"] for chat in real_read()}
        self.assertEqual(ids, {"a", "b", "c"})

    def test_stale_lock_does_not_block_the_save(self) -> None:
        lock = self.root / "chats.lock"
        lock.write_text("stale", encoding="utf-8")
        previous = scene_chat._CHATS_LOCK_WAIT
        scene_chat._CHATS_LOCK_WAIT = 0.0
        try:
            self.assertTrue(scene_chat.store_chat("a", [{"role": "user", "text": "привет"}]))
        finally:
            scene_chat._CHATS_LOCK_WAIT = previous
        self.assertIn("a", {chat["id"] for chat in scene_chat._read_chats()})
        self.assertFalse(lock.exists())

    def test_save_as_does_not_drop_the_reply(self) -> None:
        scene = _Scene()
        scene.dwgreader_chat_log = json.dumps([{"role": "user", "text": "вопрос"}], ensure_ascii=False)
        scene_chat.bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
        scene_chat.bpy.context = types.SimpleNamespace(
            scene=scene,
            window_manager=types.SimpleNamespace(windows=[]),
        )
        job_id = scene_chat.begin_job(scene)
        scene.dwgreader_chat_busy = True
        scene_chat.store_job(job_id, error="", text="ответ на месте", image="", tools=[], entries=[])
        scene_chat.bpy.data.filepath = "one-copy.blend"
        self.assertIsNone(scene_chat._finish_timer())
        log = json.loads(scene.dwgreader_chat_log)
        self.assertGreater(len(log), 0, scene.dwgreader_status)
        self.assertEqual(log[-1]["text"], "ответ на месте")
        self.assertNotIn("Файл сменился", scene.dwgreader_status)


if __name__ == "__main__":
    unittest.main()
