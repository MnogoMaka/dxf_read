"""Журнал, повтор ответа, фото и черновик. Разблокировать на этапе 6."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import ADDON, load_scene_chat


scene_chat = load_scene_chat()


class _Scene:
    def __init__(self) -> None:
        self._props: dict = {}
        self.dwgreader_chat_log = "[]"
        self.dwgreader_chat_id = "chat-hist"
        self.dwgreader_chat_busy = False
        self.dwgreader_status = ""
        self.dwgreader_chat_draft = ""
        self.objects = []
        self.session_uid = 1

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def keys(self):
        return self._props.keys()


def _turns(count: int) -> list[dict]:
    items = [{"role": "user", "text": "Первый заголовок"}]
    for index in range(count):
        items.append({"role": "user", "text": f"позже {index}"})
        items.append({"role": "assistant", "text": f"ответ {index}", "call_ids": [f"c{index}"]})
        items.append({
            "role": "tool",
            "text": "look",
            "name": "look",
            "call_id": f"c{index}",
            "arguments": "{}",
            "output": "ok",
        })
    return items


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.chats = Path(self.tmp.name) / "chats.json"
        self._path = patch.object(scene_chat, "chats_path", return_value=self.chats)
        self._path.start()
        scene_chat._REPLAY._items.clear()
        scene_chat._CANCEL.clear()
        scene_chat._JOB["active"] = False

    def tearDown(self) -> None:
        self._path.stop()
        self.tmp.cleanup()
        scene_chat._CANCEL.clear()
        scene_chat._JOB["active"] = False

    def test_trim_keeps_whole_turns(self) -> None:
        items = []
        for index in range(20):
            items.append({"role": "user", "text": f"u{index}"})
            items.append({"role": "assistant", "text": f"a{index}", "call_ids": [f"c{index}"]})
            items.append({
                "role": "tool", "text": "look", "name": "look",
                "call_id": f"c{index}", "arguments": "{}", "output": "ok",
            })
        trimmed = scene_chat.trim_items(items, limit=30)
        self.assertLessEqual(len(trimmed), 30)
        self.assertGreater(len(trimmed), 0)
        self.assertEqual(trimmed[0]["role"], "user")
        self.assertEqual(len(trimmed) % 3, 0)
        self.assertNotIn("u0", [item.get("text") for item in trimmed])

    def test_orphan_tool_rows_are_attached(self) -> None:
        converted = scene_chat._history_items([
            {
                "role": "tool", "text": "look", "name": "look",
                "call_id": "c1", "arguments": "{}", "output": "ок",
            },
            {"role": "user", "text": "дальше"},
        ])
        blob = json.dumps(converted, ensure_ascii=False)
        self.assertIn("(предыдущий шаг)", blob)
        self.assertIn("function_call_output", blob)

    def test_title_survives_trim(self) -> None:
        scene = _Scene()
        scene_chat.save_log(scene, _turns(40))
        saved = scene_chat._read_chats()
        self.assertEqual(saved[0]["title"], "Первый заголовок")
        self.assertEqual(saved[0]["items"][0]["role"], "user")

    def test_replay_collision_uses_seq(self) -> None:
        scene_chat._REPLAY.put("одинаково", ["c1"], [{"type": "reasoning", "encrypted_content": "A"}], seq="1")
        scene_chat._REPLAY.put("одинаково", ["c1"], [{"type": "reasoning", "encrypted_content": "B"}], seq="2")
        first = scene_chat._REPLAY.get("одинаково", ["c1"], seq="1")
        second = scene_chat._REPLAY.get("одинаково", ["c1"], seq="2")
        self.assertEqual(first[0]["encrypted_content"], "A")
        self.assertEqual(second[0]["encrypted_content"], "B")

    def test_replay_lru_cap(self) -> None:
        for index in range(51):
            scene_chat._REPLAY.put(f"text-{index}", [], [{"type": "message", "n": index}], seq=str(index))
        self.assertLessEqual(len(scene_chat._REPLAY._items), 50)
        self.assertIsNone(scene_chat._REPLAY.get("text-0", [], seq="0"))
        self.assertIsNotNone(scene_chat._REPLAY.get("text-50", [], seq="50"))

    def test_replay_byte_cap_drops_the_oldest(self) -> None:
        scene_chat._REPLAY.clear()
        with patch.object(scene_chat, "_REPLAY_BYTES", 1000):
            scene_chat._REPLAY.put("старое", [], ["x" * 800], seq="old")
            scene_chat._REPLAY.put("новое", [], ["y" * 800], seq="new")
        self.assertIsNone(scene_chat._REPLAY.get("старое", [], seq="old"))
        self.assertEqual(scene_chat._REPLAY.get("новое", [], seq="new")[0], "y" * 800)

    def test_missing_photo_is_reported(self) -> None:
        missing = str(Path(self.tmp.name) / "gone.png")
        parts = scene_chat.user_parts("смотри", [missing])
        blob = json.dumps(parts, ensure_ascii=False)
        self.assertIn("Не удалось приложить фото", blob)
        self.assertEqual(blob.count("Не удалось приложить фото"), 1)
        again = scene_chat.user_parts("смотри", missing)
        self.assertEqual(json.dumps(again, ensure_ascii=False).count("Не удалось приложить фото"), 1)
        empty = json.dumps(scene_chat.user_parts("", None), ensure_ascii=False)
        self.assertNotIn("Смотри приложенное фото", empty)

    def test_attachment_is_copied(self) -> None:
        source = (ADDON / "chat_view.py").read_text(encoding="utf-8")
        start = source.index("def attach_images")
        end = source.index("\ndef _photo_timer")
        ui: dict = {"photos": []}
        photo = Path(self.tmp.name) / "shot.png"
        photo.write_bytes(b"\x89PNG\r\n")
        namespace = {
            "os": os,
            "time": time,
            "hashlib": __import__("hashlib"),
            "shutil": __import__("shutil"),
            "Path": Path,
            "_UI": ui,
            "_IMAGE_EXT": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"},
            "chatgpt_auth": types.SimpleNamespace(storage_dir=lambda: Path(self.tmp.name)),
            "bpy": scene_chat.bpy,
        }
        exec(source[start:end], namespace)
        namespace["attach_images"]([str(photo)])
        self.assertEqual(len(ui["photos"]), 1)
        stored = Path(ui["photos"][0])
        self.assertNotEqual(stored.resolve(), photo.resolve())
        self.assertIn("chat_photos", stored.as_posix())
        self.assertTrue(stored.is_file())

    def test_big_tool_image_is_not_attached(self) -> None:
        big = Path(self.tmp.name) / "viewport_big.png"
        big.write_bytes(b"x" * 4_000_001)
        output = scene_chat._tool_output("снимок", str(big))
        self.assertIsInstance(output, str)
        self.assertIn("слишком большой", output)
        self.assertNotIn("base64", output)
        gone = str(Path(self.tmp.name) / "gone.png")
        missing = scene_chat._tool_output("снимок", gone)
        self.assertIn("Не удалось приложить фото", missing)
        messages = scene_chat._completion_messages(
            [{"role": "assistant", "text": "смотрю", "call_ids": ["c1"]},
             {"role": "tool", "text": "look", "name": "look", "call_id": "c1", "output": "ок", "image": gone}],
            "",
            None,
        )
        self.assertIn("Не удалось приложить фото", json.dumps(messages, ensure_ascii=False))

    def test_failed_send_does_not_duplicate_message(self) -> None:
        scene = _Scene()
        scene.dwgreader_chat_draft = "привет"
        scene_chat.bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
        scene_chat.bpy.context = types.SimpleNamespace(scene=scene, preferences=types.SimpleNamespace(addons={}))
        operator = scene_chat.DWGREADER_OT_chat_send()
        operator.report = lambda *_args, **_kwargs: None

        class Boom(threading.Thread):
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def start(self) -> None:
                raise RuntimeError("поток не стартовал")

        with patch.object(scene_chat, "login_hint", return_value=""), \
                patch.object(scene_chat, "uses_chatgpt", return_value=False), \
                patch.object(scene_chat, "api_settings", return_value={"base_url": "http://x", "model": "m", "api_key": "", "timeout": 10}), \
                patch.object(scene_chat, "_refresh_stale_mcp", return_value=False), \
                patch.object(scene_chat, "port_open", return_value=True), \
                patch.object(scene_chat.threading, "Thread", Boom):
            try:
                result = operator.execute(scene_chat.bpy.context)
            except Exception as error:
                self.fail(f"отправка не откатила журнал: {type(error).__name__}: {error}")
        self.assertIn("CANCELLED", result)
        self.assertEqual(json.loads(scene.dwgreader_chat_log), [])
        self.assertEqual(scene.dwgreader_chat_draft, "привет")
        self.assertFalse(scene_chat.job_busy())

    def test_foreign_block_is_not_silently_erased(self) -> None:
        class _Line:
            def __init__(self, body: str) -> None:
                self.body = body

        class _Block:
            def __init__(self, text: str) -> None:
                self.lines = [_Line(line) for line in text.split("\n")]
                self.cleared = False

            def clear(self) -> None:
                self.cleared = True
                self.lines = [_Line("")]

        block = _Block("чужой текст")
        scene = _Scene()
        scene.dwgreader_chat_draft = "моё"
        scene_chat.bpy.data = types.SimpleNamespace(
            texts=types.SimpleNamespace(get=lambda name: block if name == scene_chat.DRAFT_NAME else None),
        )
        self.assertEqual(scene_chat._draft_value(scene), "моё")
        self.assertFalse(block.cleared)
        self.assertEqual(block.lines[0].body, "чужой текст")

    def test_draft_survives_cancelled_send(self) -> None:
        scene = _Scene()
        scene.dwgreader_chat_draft = "черновик"
        scene_chat.bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
        scene_chat.bpy.context = types.SimpleNamespace(scene=scene, preferences=types.SimpleNamespace(addons={}))
        operator = scene_chat.DWGREADER_OT_chat_send()
        operator.report = lambda *_args, **_kwargs: None
        with patch.object(scene_chat, "login_hint", return_value=""), \
                patch.object(scene_chat, "uses_chatgpt", return_value=False), \
                patch.object(scene_chat, "api_settings", return_value={"base_url": "http://x", "model": "m", "api_key": "", "timeout": 10}), \
                patch.object(scene_chat, "_refresh_stale_mcp", return_value=False), \
                patch.object(scene_chat, "port_open", return_value=False):
            result = operator.execute(scene_chat.bpy.context)
        self.assertIn("CANCELLED", result)
        self.assertEqual(scene.dwgreader_chat_draft, "черновик")
        self.assertEqual(scene.dwgreader_chat_log, "[]")


if __name__ == "__main__":
    unittest.main()
