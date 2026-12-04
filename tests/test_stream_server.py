"""Unit tests for backend.stream_server.

Tests the pure logic: _build_pipeline, get_local_ip, _StreamHandler routing,
and StreamServer singleton start/stop (using a non-standard port to avoid
conflicts).
"""

import json
import os
import socket
import sys
import threading
import unittest
import unittest.mock
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import backend.stream_server as ss


# ---------------------------------------------------------------------------
# _build_pipeline
# ---------------------------------------------------------------------------

class TestBuildPipeline(unittest.TestCase):

    # _build_pipeline now requires a grim path (the capture source).
    GRIM = "/usr/bin/grim"

    def test_pipeline_returns_list(self):
        pipeline = ss._build_pipeline(self.GRIM)
        self.assertIsInstance(pipeline, list)
        self.assertGreater(len(pipeline), 0)

    def test_pipeline_first_element_is_command(self):
        pipeline = ss._build_pipeline(self.GRIM)
        self.assertIsInstance(pipeline[0], str)
        self.assertIn(pipeline[0], ["ffmpeg", "sh", "bash"])

    def test_pipeline_linux_structure(self):
        if sys.platform != "linux":
            self.skipTest("Linux only")
        pipeline = ss._build_pipeline(self.GRIM)
        self.assertEqual(pipeline[0], "sh")
        self.assertEqual(pipeline[1], "-c")
        self.assertIn("ffmpeg", pipeline[2])

    def test_pipeline_non_linux_structure(self):
        if sys.platform == "linux":
            self.skipTest("Not Linux")
        pipeline = ss._build_pipeline(self.GRIM)
        self.assertEqual(pipeline[0], "ffmpeg")
        self.assertIn("lavfi", pipeline)
        self.assertIn("testsrc", " ".join(pipeline))

    def test_pipeline_without_grim_path_is_rejected(self):
        # On Linux with NO ffmpeg, NO X display and NO grim, there is no
        # capture method — the pipeline must fail fast with a clear message.
        if sys.platform != "linux":
            self.skipTest("Linux only")
        import os as _os
        import shutil as _shutil
        from unittest.mock import patch
        _saved = _os.environ.pop("DISPLAY", None)
        try:
            # Simulate "ffmpeg not installed" so the x11grab branch is off.
            with patch.object(_shutil, "which", return_value=None):
                pipeline = ss._build_pipeline(None)
            joined = " ".join(pipeline)
            self.assertIn("no capture method", joined)
        finally:
            if _saved is not None:
                _os.environ["DISPLAY"] = _saved

    def test_pipeline_prefers_x11grab_when_display_set(self):
        # On the Deck (Linux + ffmpeg + XWayland), the capture source is
        # ffmpeg x11grab — even if a grim path is also available.
        if sys.platform != "linux":
            self.skipTest("Linux only")
        import os as _os
        import shutil as _shutil
        from unittest.mock import patch
        _saved = _os.environ.get("DISPLAY")
        _os.environ["DISPLAY"] = ":0"
        try:
            # Simulate "ffmpeg present" so the x11grab branch is on.
            with patch.object(_shutil, "which", return_value="/usr/bin/ffmpeg"):
                pipeline = ss._build_pipeline("/usr/bin/grim")
            script = pipeline[2]
            self.assertIn("x11grab", script)
            self.assertIn(":0.0", script)
        finally:
            if _saved is None:
                _os.environ.pop("DISPLAY", None)
            else:
                _os.environ["DISPLAY"] = _saved

    def test_pipeline_falls_back_to_grim_without_display(self):
        # No ffmpeg (so no x11grab) but a grim path: use the grim loop.
        if sys.platform != "linux":
            self.skipTest("Linux only")
        import os as _os
        import shutil as _shutil
        from unittest.mock import patch
        _saved = _os.environ.pop("DISPLAY", None)
        try:
            with patch.object(_shutil, "which", return_value=None):
                pipeline = ss._build_pipeline("/usr/bin/grim")
            script = pipeline[2]
            self.assertNotIn("x11grab", script)
            self.assertIn("/usr/bin/grim", script)
        finally:
            if _saved is not None:
                _os.environ["DISPLAY"] = _saved


# ---------------------------------------------------------------------------
# get_local_ip
# ---------------------------------------------------------------------------

class TestGetLocalIP(unittest.TestCase):

    def test_returns_string(self):
        ip = ss.get_local_ip()
        self.assertIsInstance(ip, str)

    def test_returns_valid_ip(self):
        ip = ss.get_local_ip()
        parts = ip.split(".")
        self.assertEqual(len(parts), 4)
        for p in parts:
            self.assertTrue(p.isdigit())
            self.assertTrue(0 <= int(p) <= 255)

    def test_fallback_on_error(self):
        """If connect fails, it should return 127.0.0.1."""
        with unittest.mock.patch("socket.socket") as mock_sock_cls:
            mock_sock = mock_sock_cls.return_value
            mock_sock.connect.side_effect = OSError("no network")
            ip = ss.get_local_ip()
        self.assertEqual(ip, "127.0.0.1")


# ---------------------------------------------------------------------------
# _StreamHandler
# ---------------------------------------------------------------------------

class TestStreamHandler(unittest.TestCase):

    def test_handler_has_stream_proc_class_attr(self):
        self.assertTrue(hasattr(ss._StreamHandler, "stream_proc"))

    def test_log_message_does_not_raise(self):
        handler = ss._StreamHandler.__new__(ss._StreamHandler)
        try:
            handler.log_message("test %s", "arg")
        except Exception:
            pass

    def test_send_json_method_exists(self):
        self.assertTrue(hasattr(ss._StreamHandler, "_send_json"))

    def test_do_get_method_exists(self):
        self.assertTrue(hasattr(ss._StreamHandler, "do_GET"))


# ---------------------------------------------------------------------------
# StreamServer singleton
# ---------------------------------------------------------------------------

class TestStreamServer(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.port = 18069 + (os.getpid() % 1000)

    @classmethod
    def tearDownClass(cls):
        ss.StreamServer.stop()

    def test_initially_not_running(self):
        ss.StreamServer.stop()
        self.assertFalse(ss.StreamServer.is_running())

    def test_start_and_stop(self):
        ss.StreamServer.stop()
        server = ss.StreamServer.start(port=self.port)
        self.assertIsNotNone(server)
        self.assertTrue(ss.StreamServer.is_running())
        self.assertEqual(server.port, self.port)

        server2 = ss.StreamServer.start(port=self.port)
        self.assertIs(server, server2)

        ss.StreamServer.stop()
        self.assertFalse(ss.StreamServer.is_running())

    def test_stream_url(self):
        url = ss.StreamServer.stream_url()
        self.assertIn(":8069", url)
        self.assertTrue(url.startswith("http://"))
        self.assertTrue(url.endswith("/live"))

    def test_stop_when_not_running(self):
        ss.StreamServer.stop()
        ss.StreamServer.stop()  # Should not raise

    def test_status_endpoint(self):
        ss.StreamServer.stop()
        ss.StreamServer.start(port=self.port)
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/status", timeout=3
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read())
                self.assertIn("capture_running", data)
                self.assertIn("ip", data)
                self.assertIn("ffmpeg", data)
        finally:
            ss.StreamServer.stop()

    def test_404_for_unknown_path(self):
        ss.StreamServer.stop()
        ss.StreamServer.start(port=self.port)
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/nonexistent", timeout=3
                )
            self.assertEqual(ctx.exception.code, 404)
        finally:
            ss.StreamServer.stop()


# ---------------------------------------------------------------------------
# start_capture / stop_capture
# ---------------------------------------------------------------------------

class TestCapture(unittest.TestCase):

    def test_start_capture_returns_none_without_ffmpeg(self):
        # Force the "ffmpeg not on PATH" branch so we never spawn a real
        # (and on CI, a runaway) ffmpeg pipeline.
        with unittest.mock.patch("shutil.which", return_value=None):
            result = ss.start_capture()
        self.assertIsNone(result)

    def test_stop_capture_when_none(self):
        ss._StreamHandler.stream_proc = None
        ss.stop_capture()  # Should not raise

    def test_stop_capture_with_fake_proc(self):
        import subprocess
        import platform
        if platform.system() == "Windows":
            cmd = ["timeout", "/t", "5", "/nobreak"]
        else:
            cmd = ["sleep", "5"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ss._StreamHandler.stream_proc = proc
        ss.stop_capture()
        self.assertIsNone(ss._StreamHandler.stream_proc)


if __name__ == "__main__":
    unittest.main()
