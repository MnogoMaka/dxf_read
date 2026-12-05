"""Аргументы инструментов и обрезка ответа. Разблокировать на этапе 1."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import FakeResponse, load_scene_chat, sse


scene_chat = load_scene_chat()


def _call_body(arguments: str, call_id: str = "c1") -> bytes:
    return sse("response.completed", {
        "type": "response.completed",
        "response": {"output": [{
            "type": "function_call",
            "call_id": call_id,
            "name": "execute_blender_code",
            "arguments": arguments,
        }]},
    })


class ToolArgTests(unittest.TestCase):
    def setUp(self) -> None:
        scene_chat._CANCEL.clear()
        self.seen: list = []

        def fake_command(*args, **kwargs):
            self.seen.append((args, kwargs))
            return {"ok": True}

        scene_chat.send_command = fake_command

    def test_invalid_json_does_not_reach_mcp(self) -> None:
        bodies = [
            _call_body('{"code": "print(1)"'),
            sse("response.completed", {
                "type": "response.completed",
                "response": {"output": [{
                    "type": "message",
                    "content": [{"type": "output_text", "text": "не стал"}],
                }]},
            }),
        ]
        captured: list[dict] = []

        def urlopen(request, _timeout):
            raw = request.data.decode("utf-8")
            captured.append(json.loads(raw))
            return FakeResponse(bodies[min(len(captured) - 1, len(bodies) - 1)])

        with patch.object(scene_chat, "_urlopen", urlopen):
            scene_chat.complete_turn("token", "gpt-test", [], "построй")
        self.assertEqual(self.seen, [])
        self.assertGreaterEqual(len(captured), 2, "после битых аргументов нужен следующий запрос")
        blob = json.dumps(captured[1], ensure_ascii=False)
        self.assertIn("invalid_arguments", blob)

    def test_empty_code_is_rejected(self) -> None:
        _args, error = scene_chat.parse_tool_args("execute_blender_code", '{"code": "   "}')
        self.assertIn("empty_code", error)

    def test_look_max_size_is_coerced(self) -> None:
        broken, error = scene_chat.parse_tool_args("look", '{"max_size": "abc"}')
        self.assertEqual(error, "")
        self.assertEqual(broken["max_size"], 1400)
        sized, error = scene_chat.parse_tool_args("look", '{"max_size": "2048"}')
        self.assertEqual(error, "")
        self.assertEqual(sized["max_size"], 2048)

    def test_failure_budget_stops_the_turn(self) -> None:
        calls = {"n": 0}

        def urlopen(_request, _timeout):
            calls["n"] += 1
            return FakeResponse(_call_body('{"code":'))

        with patch.object(scene_chat, "_urlopen", urlopen):
            with self.assertRaises(scene_chat.ChatError) as caught:
                scene_chat.complete_turn("token", "gpt-test", [], "построй")
        self.assertIn("несколько раз", str(caught.exception))
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self.seen, [])

    @unittest.skip("этап 1.4")
    def test_large_dict_is_valid_json(self) -> None:
        text = scene_chat._as_text({"value": "x" * 20000})
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            self.fail(f"обрезанный ответ не JSON: {error}")
        self.assertTrue(parsed["truncated"])
        self.assertGreater(parsed["length"], 8000)
        self.assertIsInstance(parsed["preview"], str)

    @unittest.skip("этап 1.4")
    def test_large_string_has_marker(self) -> None:
        text = scene_chat._as_text("a" * 9000)
        self.assertIn("обрезано", text)
        self.assertLess(len(text), 9000)


if __name__ == "__main__":
    unittest.main()
