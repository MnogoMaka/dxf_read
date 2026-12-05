"""Поток ответа: обрыв, неполные аргументы, incomplete. Разблокировать на этапе 1."""

from __future__ import annotations

import sys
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


@unittest.skip("этап 1")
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


if __name__ == "__main__":
    unittest.main()
