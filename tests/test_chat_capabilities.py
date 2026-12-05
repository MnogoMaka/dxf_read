"""Возможности запроса: точный 400, срок отключения, смена модели."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import load_scene_chat, sse


scene_chat = load_scene_chat()


def _ok() -> bytes:
    return sse(
        "response.completed",
        {"type": "response.completed", "response": {"output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ок"}]},
        ]}},
    )


def _error(status: int, error: dict) -> bytes:
    return json.dumps({"error": error}, ensure_ascii=False).encode("utf-8")


class _Server:
    def __init__(self, handler) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        scene_chat.RESPONSES_URL = f"http://127.0.0.1:{self.server.server_address[1]}/v1/responses"
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _reply(status: int, payload: bytes, content_type: str):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            seen.append(json.loads(raw.decode("utf-8")))
            body = payload
            code = status
            kind = content_type
            if decide is not None:
                code, kind, body = decide(seen[-1])
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt, *_args):
            return

    return Handler


seen: list[dict] = []
decide = None


class CapabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        global seen, decide
        seen = []
        decide = None
        scene_chat._DISABLED.clear()
        scene_chat._DISABLED_AT.clear()
        scene_chat._TURN_STATE.clear()
        scene_chat._REPLAY.clear()
        scene_chat._CAP_KEY = ()
        scene_chat._ACTIVE_CHAT = ""
        scene_chat._CAP_NOTICE = False

    def test_summary_budget_does_not_disable_anything(self) -> None:
        payload = _error(400, {"message": "summary budget exceeded"})

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _fmt, *_args):
                return

        with _Server(Handler):
            with self.assertRaises(scene_chat.ChatError):
                scene_chat.complete_turn("token", "gpt-budget", [], "привет")
        self.assertEqual(scene_chat._DISABLED, set())

    def test_summary_param_disables_only_summary(self) -> None:
        global decide
        bodies = []

        def choose(body: dict):
            bodies.append(body)
            summary = (body.get("reasoning") or {}).get("summary")
            if summary:
                raw = _error(400, {
                    "message": "Unsupported parameter: reasoning.summary",
                    "param": "reasoning.summary",
                    "code": "unsupported_parameter",
                })
                return 400, "application/json", raw
            return 200, "text/event-stream", _ok()

        decide = choose
        with _Server(_reply(200, _ok(), "text/event-stream")):
            text, _image = scene_chat.complete_turn("token", "gpt-summary", [], "привет")
        self.assertEqual(text, "ок")
        self.assertEqual(bodies[0]["reasoning"]["summary"], "auto")
        self.assertEqual(bodies[0]["reasoning"]["effort"], "high")
        self.assertNotIn("summary", bodies[1]["reasoning"])
        self.assertEqual(bodies[1]["reasoning"]["effort"], "high")
        self.assertEqual(scene_chat._DISABLED, {"reasoning_summary"})

    def test_exact_parameter_name_not_a_substring(self) -> None:
        self.assertIsNone(scene_chat._feature_for(json.dumps({
            "error": {"message": "summary budget exceeded", "code": "invalid_value"},
        })))
        self.assertIsNone(scene_chat._feature_for(json.dumps({
            "error": {"message": "function output failed", "code": "invalid_value"},
        })))
        self.assertEqual(
            scene_chat._feature_for(json.dumps({
                "error": {
                    "message": "Unknown parameter: reasoning.summary",
                    "code": "unknown_parameter",
                },
            })),
            "reasoning_summary",
        )
        self.assertEqual(
            scene_chat._feature_for(json.dumps({
                "error": {"message": "Item not found in store", "code": "not_found"},
            })),
            "replay_ids",
        )

    def test_server_error_mentioning_image_keeps_tool_images(self) -> None:
        items = [{
            "type": "function_call_output",
            "output": [
                {"type": "input_text", "text": "снимок"},
                {"type": "input_image", "image_url": "data:image/png;base64,xx"},
            ],
        }]
        error = scene_chat.ChatError(
            "image exploded",
            http=500,
            raw=json.dumps({"error": {"message": "image exploded"}}),
        )
        with patch.object(scene_chat, "_post", side_effect=error):
            with self.assertRaises(scene_chat.ChatError):
                scene_chat._ask("token", "gpt-image", items, None, None, None)
        self.assertNotIn("tool_images", scene_chat._DISABLED)
        self.assertIsInstance(items[0]["output"], list)

    def test_input_image_refusal_detaches_with_ttl(self) -> None:
        items = [{
            "type": "function_call_output",
            "output": [
                {"type": "input_text", "text": "снимок"},
                {"type": "input_image", "image_url": "data:image/png;base64,xx"},
            ],
        }]
        calls = {"n": 0}

        def post(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise scene_chat.ChatError(
                    "bad",
                    http=400,
                    raw=json.dumps({"error": {
                        "message": "bad input_image",
                        "param": "input_image",
                        "code": "invalid_value",
                    }}),
                )
            return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ок"}]}]}

        with patch.object(scene_chat, "_post", side_effect=post):
            scene_chat._ask("token", "gpt-image", items, None, None, None)
        self.assertEqual(calls["n"], 2)
        self.assertIsInstance(items[0]["output"], str)
        self.assertIn("tool_images", scene_chat._DISABLED)
        self.assertIn("tool_images", scene_chat._DISABLED_AT)

    def test_model_change_clears_disabled_and_replay(self) -> None:
        scene_chat._bind_capabilities("gpt-old", None, "chat-a")
        scene_chat._disable_feature("include")
        scene_chat._REPLAY.put("было", ["call"], [{"type": "message", "id": "r1"}])

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = _ok()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt, *_args):
                return

        with _Server(Handler):
            scene_chat.complete_turn("token", "gpt-new", [], "привет", chat_id="chat-a")
        self.assertEqual(scene_chat._DISABLED, set())
        self.assertIsNone(scene_chat._REPLAY.get("было", ["call"]))

    def test_turn_state_is_kept_per_chat(self) -> None:
        scene_chat._bind_capabilities("gpt-test", None, "chat-a")
        scene_chat._TURN_STATE[("chat-a", 1)] = "state-a"
        headers = scene_chat._request_headers("token", [{"role": "user", "content": "привет"}])
        self.assertEqual(headers.get("x-codex-turn-state"), "state-a")
        scene_chat._bind_capabilities("gpt-test", None, "chat-b")
        self.assertEqual(scene_chat._TURN_STATE, {})

    def test_ttl_allows_one_more_try(self) -> None:
        with patch.object(scene_chat.time, "monotonic", return_value=10_000.0):
            scene_chat._disable_feature("reasoning_summary")
            self.assertTrue(scene_chat._feature_off("reasoning_summary"))
        with patch.object(scene_chat.time, "monotonic", return_value=13_602.0):
            self.assertFalse(scene_chat._feature_off("reasoning_summary"))
        self.assertNotIn("reasoning_summary", scene_chat._DISABLED)

        scene_chat._bind_capabilities("gpt-ttl", None, "")
        scene_chat._disable_feature("reasoning_summary")
        scene_chat._DISABLED_AT["reasoning_summary"] = time.monotonic() - 3601
        bodies = []

        def choose(body: dict):
            bodies.append(body)
            if (body.get("reasoning") or {}).get("summary"):
                raw = _error(400, {
                    "message": "Unsupported parameter: reasoning.summary",
                    "param": "reasoning.summary",
                    "code": "unsupported_parameter",
                })
                return 400, "application/json", raw
            return 200, "text/event-stream", _ok()

        global decide
        decide = choose
        with _Server(_reply(200, _ok(), "text/event-stream")):
            text, _image = scene_chat.complete_turn("token", "gpt-ttl", [], "привет")
        self.assertEqual(text, "ок")
        self.assertIn("summary", bodies[0]["reasoning"])
        self.assertNotIn("summary", bodies[1]["reasoning"])
        self.assertIn("reasoning_summary", scene_chat._DISABLED)

    def test_notice_is_written_once(self) -> None:
        class _Scene:
            def __init__(self) -> None:
                self._props: dict = {}
                self.name = "A"
                self.dwgreader_chat_log = "[]"
                self.dwgreader_chat_id = "chat-a"
                self.dwgreader_chat_busy = True
                self.dwgreader_status = ""
                self.objects = []
                self.session_uid = 1

            def get(self, key, default=None):
                return self._props.get(key, default)

            def __setitem__(self, key, value) -> None:
                self._props[key] = value

        scene = _Scene()
        bpy = scene_chat.bpy
        bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
        bpy.context = types.SimpleNamespace(scene=scene, window_manager=types.SimpleNamespace(windows=[]))
        scene_chat.release_job(int(scene_chat._JOB.get("id") or 0))
        scene_chat._JOB["active"] = False
        job_id = scene_chat.begin_job(scene)
        scene_chat._disable_feature("include")
        scene_chat.store_job(job_id, error="", text="ок", image="", tools=[], entries=[
            {"role": "assistant", "text": "ок"},
        ])
        scene_chat._finish_timer()
        self.assertEqual(scene.dwgreader_status, scene_chat._CAP_STATUS)
        self.assertFalse(scene_chat._CAP_NOTICE)


if __name__ == "__main__":
    unittest.main()
