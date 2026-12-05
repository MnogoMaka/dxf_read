"""Отмена, сокет MCP и сторож задания. Разблокировать на этапе 2."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import load_scene_chat


scene_chat = load_scene_chat()


class _Scene:
    def __init__(self) -> None:
        self._props: dict = {}
        self.dwgreader_chat_log = "[]"
        self.dwgreader_chat_id = "chat-stall"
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


def _bind(scene: _Scene) -> None:
    scene_chat.bpy.data = types.SimpleNamespace(scenes=[scene], filepath="one.blend", objects=[])
    scene_chat.bpy.context = types.SimpleNamespace(
        scene=scene,
        window_manager=types.SimpleNamespace(windows=[]),
    )


class CancelTests(unittest.TestCase):
    def setUp(self) -> None:
        scene_chat._CANCEL.clear()
        scene_chat.release_job(int(scene_chat._JOB.get("id") or 0))
        scene_chat._JOB["active"] = False
        scene_chat._JOB["done"] = False

    def tearDown(self) -> None:
        scene_chat._CANCEL.clear()
        scene_chat._JOB["active"] = False

    def test_retry_wait_returns_false_on_cancel(self) -> None:
        scene_chat._CANCEL.set()
        with patch.object(scene_chat.time, "sleep") as slept:
            result = scene_chat._retry_wait(0)
        slept.assert_not_called()
        self.assertIs(result, False)

    def test_retry_after_is_capped_at_thirty_seconds(self) -> None:
        headers = {"Retry-After": "120"}
        self.assertEqual(scene_chat._retry_delay(0, headers), 30.0)
        self.assertEqual(scene_chat._retry_delay(0, headers, remaining=10), 10.0)

    def test_retry_deadline_stops_before_another_pause(self) -> None:
        with self.assertRaises(scene_chat.ChatError) as caught:
            scene_chat._pause_retry(0, None, scene_chat.RETRY_DEADLINE, "ChatGPT не ответил после нескольких попыток")
        self.assertIn("нескольких попыток", str(caught.exception))
        self.assertNotEqual(caught.exception.code, "cancelled")

    def test_stream_request_aborts_on_cancel(self) -> None:
        hold = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                _raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                hold.wait(3)

            def log_message(self, _fmt, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        scene_chat.RESPONSES_URL = f"http://127.0.0.1:{server.server_address[1]}/v1/responses"
        previous = scene_chat.READ_TIMEOUT
        scene_chat.READ_TIMEOUT = 1.5
        threading.Timer(0.2, scene_chat._CANCEL.set).start()
        started = time.monotonic()
        try:
            try:
                scene_chat.complete_turn("token", "gpt-test", [], "жди")
            except scene_chat.ChatError as error:
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(error.code, "cancelled")
            except Exception as error:
                self.fail(f"отмена не прервала поток: {type(error).__name__}: {error}")
            else:
                self.fail("отмена не прервала поток")
        finally:
            scene_chat.READ_TIMEOUT = previous
            hold.set()
            scene_chat._CANCEL.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_mcp_socket_closes_on_cancel(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        stop = threading.Event()

        def accept_and_hold() -> None:
            try:
                conn, _addr = server.accept()
            except OSError:
                return
            try:
                while not stop.is_set():
                    try:
                        conn.settimeout(0.05)
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        thread = threading.Thread(target=accept_and_hold, daemon=True)
        thread.start()
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        started = time.monotonic()
        try:
            try:
                scene_chat.send_command(
                    "ping", {}, host="127.0.0.1", port=port, timeout=3, cancel=cancel,
                )
            except scene_chat.BridgeError as error:
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(str(error), "Отменено")
            except TypeError as error:
                self.fail(f"send_command не принимает отмену: {error}")
            else:
                self.fail("команда завершилась без отмены")
        finally:
            stop.set()
            cancel.set()
            server.close()
            thread.join(timeout=2)

    def test_cancelled_or_stale_command_is_refused(self) -> None:
        scene_chat._JOB["id"] = 3
        scene_chat._JOB["active"] = True
        scene_chat._CANCEL.clear()
        now = time.time()
        self.assertTrue(scene_chat.command_allowed(3, now))
        scene_chat._CANCEL.set()
        self.assertFalse(scene_chat.command_allowed(3, now))
        scene_chat._CANCEL.clear()
        self.assertFalse(scene_chat.command_allowed(9, now))
        self.assertFalse(scene_chat.command_allowed(3, now - 121))
        scene_chat._JOB["active"] = False

    def test_job_is_abandoned_after_stall(self) -> None:
        scene = _Scene()
        scene.dwgreader_chat_log = json.dumps([{"role": "user", "text": "вопрос"}], ensure_ascii=False)
        _bind(scene)
        job_id = scene_chat.begin_job(scene)
        scene.dwgreader_chat_busy = True
        scene_chat._JOB["beat"] = 0.0
        with patch.object(scene_chat.time, "monotonic", return_value=10_000.0):
            self.assertIsNone(scene_chat._finish_timer())
        self.assertFalse(scene.dwgreader_chat_busy)
        self.assertFalse(scene_chat._JOB["active"])
        self.assertIn("зависло", scene.dwgreader_status)
        self.assertIn("зависло", scene.dwgreader_chat_log)
        scene_chat.store_job(job_id, error="", text="поздно", image="", tools=[], entries=[])
        self.assertNotEqual(scene_chat._JOB.get("text"), "поздно")
        self.assertFalse(scene_chat._JOB.get("done"))


if __name__ == "__main__":
    unittest.main()
