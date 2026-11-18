"""Integration tests: verify the backend modules work together.

We test the full Plugin class from main.py using a fake Decky environment.
"""

import asyncio
import sys
import unittest
import os
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


class TestPluginInit(unittest.TestCase):
    """Verify the Plugin class can be constructed and its methods are callable."""

    def setUp(self):
        import main
        self.main = main

    def test_plugin_class_exists(self):
        self.assertTrue(hasattr(self.main, "Plugin"))

    def test_plugin_methods_exist(self):
        p = self.main.Plugin()
        for method in [
            "_main", "_unload", "_uninstall", "_migration",
            "start_discovery", "stop_discovery",
            "list_devices", "get_active_device",
            "start_casting", "stop_casting",
            "_safe_close_session", "_device_to_dict",
        ]:
            self.assertTrue(hasattr(p, method), f"Plugin missing method: {method}")
            self.assertTrue(callable(getattr(p, method)), f"Plugin.{method} not callable")

    def test_device_to_dict(self):
        import backend.cast_discovery as cd
        d = cd.CastDevice(
            name="dev",
            full_name="dev._googlecast._tcp.local.",
            host="192.168.1.42",
            port=8009,
            model="Chromecast",
            friendly_name="Living Room",
        )
        out = self.main.Plugin._device_to_dict(d)
        self.assertEqual(out["name"], "dev")
        self.assertEqual(out["full_name"], "dev._googlecast._tcp.local.")
        self.assertEqual(out["host"], "192.168.1.42")
        self.assertEqual(out["port"], 8009)
        self.assertEqual(out["model"], "Chromecast")
        self.assertEqual(out["friendly_name"], "Living Room")

    def test_device_to_dict_minimal(self):
        import backend.cast_discovery as cd
        d = cd.CastDevice(name="x", full_name="x", host="1.1.1.1")
        out = self.main.Plugin._device_to_dict(d)
        self.assertEqual(out["host"], "1.1.1.1")
        self.assertEqual(out["port"], 8009)


class TestPluginFlow(unittest.IsolatedAsyncioTestCase):
    """Test the Plugin's casting flow with mocked backend modules."""

    def setUp(self):
        import main
        self.plugin = main.Plugin()

    async def test_start_and_stop_casting(self):
        import backend.cast_transport as ct
        import backend.cast_session as cs
        import backend.stream_server as ss

        plugin = self.plugin

        with patch.object(ss.StreamServer, "is_running", return_value=True), \
             patch.object(ss.StreamServer, "start"), \
             patch.object(ss.StreamServer, "stream_url", return_value="http://192.168.1.10:8069/live"), \
             patch.object(ss.StreamServer, "stop") as mock_stop:

            mock_tr = AsyncMock()
            mock_tr.connect = AsyncMock()
            mock_tr.close = AsyncMock()
            mock_tr.request = AsyncMock(return_value={"status": 0, "sessionId": 1, "mediaSessionId": 42})
            mock_tr.fire_and_forget = AsyncMock(return_value={"status": 0})
            mock_tr.on = MagicMock()

            with patch.object(ct, "CastTransport", return_value=mock_tr), \
                 patch.object(cs, "CastSession") as mock_session_cls:
                mock_session = AsyncMock()
                mock_session.start = AsyncMock(return_value=1)
                mock_session.load_live = AsyncMock()
                mock_session.play = AsyncMock()
                mock_session.stop = AsyncMock()
                mock_session.close = AsyncMock()
                mock_session_cls.return_value = mock_session

                device = {
                    "name": "dev",
                    "friendly_name": "Living Room",
                    "full_name": "dev._googlecast._tcp.local.",
                    "host": "192.168.1.42",
                    "port": 8009,
                }

                await plugin.start_casting(device)

                self.assertEqual(plugin._active_device_name, "Living Room")
                self.assertIsNotNone(plugin.session)
                self.assertIsNotNone(plugin.transport)

                mock_session.load_live.assert_called_once()
                mock_session.play.assert_called_once()

                await plugin.stop_casting()
                self.assertEqual(plugin._active_device_name, "")
                self.assertIsNone(plugin.session)
                self.assertIsNone(plugin.transport)
                mock_stop.assert_called()

    async def test_stop_casting_when_not_casting(self):
        import backend.stream_server as ss
        plugin = self.plugin
        with patch.object(ss.StreamServer, "stop"):
            await plugin.stop_casting()
        self.assertEqual(plugin._active_device_name, "")

    async def test_unload_stops_everything(self):
        import backend.stream_server as ss
        plugin = self.plugin

        mock_browser = AsyncMock()
        mock_browser.stop = AsyncMock()
        plugin.browser = mock_browser

        with patch.object(ss.StreamServer, "stop"):
            await plugin._unload()

        mock_browser.stop.assert_called()
        self.assertIsNone(plugin.browser)

    async def test_list_devices_returns_list(self):
        import backend.cast_discovery as cd
        plugin = self.plugin

        mock_browser = MagicMock()
        mock_browser.start = AsyncMock()
        mock_browser.list_devices = lambda: []

        with patch.object(cd, "CastBrowser", return_value=mock_browser), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            devices = await plugin.list_devices()
            self.assertIsInstance(devices, list)

    async def test_list_devices_with_devices(self):
        import backend.cast_discovery as cd
        plugin = self.plugin

        dev = cd.CastDevice(
            name="dev", full_name="dev._googlecast._tcp.local.",
            host="10.0.0.1", port=8009, model="Chromecast",
            friendly_name="Test Cast",
        )

        mock_browser = MagicMock()
        mock_browser.start = AsyncMock()
        mock_browser.list_devices = lambda: [dev]

        with patch.object(cd, "CastBrowser", return_value=mock_browser), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            devices = await plugin.list_devices()
            self.assertEqual(len(devices), 1)
            self.assertEqual(devices[0]["friendly_name"], "Test Cast")
            self.assertEqual(devices[0]["host"], "10.0.0.1")

    async def test_get_active_device(self):
        plugin = self.plugin
        self.assertIsNone(await plugin.get_active_device())

        plugin._active_device_name = "Living Room"
        plugin.session = MagicMock()
        result = await plugin.get_active_device()
        self.assertEqual(result["name"], "Living Room")

    async def test_start_discovery_idempotent(self):
        import backend.cast_discovery as cd
        plugin = self.plugin

        mock_browser = MagicMock()
        mock_browser.start = AsyncMock()

        with patch.object(cd, "CastBrowser", return_value=mock_browser):
            await plugin.start_discovery()
            self.assertIsNotNone(plugin.browser)
            # Second call should be a no-op
            await plugin.start_discovery()
            mock_browser.start.assert_called_once()


class TestDeckyStub(unittest.TestCase):
    """Verify the decky stub created by main.py has the expected interface."""

    def setUp(self):
        import main
        self.main = main

    def test_decky_module_exists(self):
        self.assertTrue(hasattr(self.main, "decky"))

    def test_decky_has_required_attrs(self):
        d = self.main.decky
        for attr in ["logger", "emit", "DECKY_HOME", "DECKY_USER_HOME",
                      "DECKY_PLUGIN_SETTINGS_DIR", "DECKY_PLUGIN_RUNTIME_DIR",
                      "DECKY_PLUGIN_LOG_DIR"]:
            self.assertTrue(hasattr(d, attr), f"decky stub missing: {attr}")

    def test_decky_emit_is_callable(self):
        self.main.decky.emit("test_event", {})

    def test_decky_migrate_functions(self):
        self.main.decky.migrate_settings()
        self.main.decky.migrate_runtime()
        self.main.decky.migrate_logs()


class TestEndToEnd(unittest.IsolatedAsyncioTestCase):
    """Full end-to-end: discovery → list → cast → stop, all mocked at the
    module boundary (no real network, no real ffmpeg)."""

    async def test_full_lifecycle(self):
        import main
        import backend.cast_discovery as cd
        import backend.cast_transport as ct
        import backend.cast_session as cs
        import backend.stream_server as ss

        plugin = main.Plugin()

        # 1. Discovery
        mock_dev = cd.CastDevice(
            name="dev", full_name="dev._googlecast._tcp.local.",
            host="10.0.0.1", port=8009, model="Chromecast",
            friendly_name="Bedroom Cast",
        )
        mock_browser = MagicMock()
        mock_browser.start = AsyncMock()
        mock_browser.stop = AsyncMock()
        mock_browser.list_devices = lambda: [mock_dev]

        with patch.object(cd, "CastBrowser", return_value=mock_browser), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            devices = await plugin.list_devices()
            self.assertEqual(len(devices), 1)
            self.assertEqual(devices[0]["friendly_name"], "Bedroom Cast")

        # 2. Start casting
        mock_tr = AsyncMock()
        mock_tr.connect = AsyncMock()
        mock_tr.close = AsyncMock()
        mock_tr.request = AsyncMock(return_value={
            "status": 0, "sessionId": 1, "mediaSessionId": 99,
        })
        mock_tr.fire_and_forget = AsyncMock(return_value={"status": 0})
        mock_tr.on = MagicMock()

        mock_session = AsyncMock()
        mock_session.start = AsyncMock(return_value=1)
        mock_session.load_live = AsyncMock()
        mock_session.play = AsyncMock()
        mock_session.stop = AsyncMock()
        mock_session.close = AsyncMock()

        with patch.object(ss.StreamServer, "is_running", return_value=False), \
             patch.object(ss.StreamServer, "start") as mock_ss_start, \
             patch.object(ss.StreamServer, "stream_url", return_value="http://10.0.0.5:8069/live"), \
             patch.object(ss.StreamServer, "stop") as mock_ss_stop, \
             patch.object(ct, "CastTransport", return_value=mock_tr), \
             patch.object(cs, "CastSession", return_value=mock_session):

            await plugin.start_casting(devices[0])
            self.assertEqual(plugin._active_device_name, "Bedroom Cast")
            mock_ss_start.assert_called()
            mock_session.load_live.assert_called_once()
            mock_session.play.assert_called_once()

            # 3. Stop casting
            await plugin.stop_casting()
            self.assertEqual(plugin._active_device_name, "")
            mock_ss_stop.assert_called()
            mock_session.stop.assert_called()
            mock_session.close.assert_called()

            # 4. Unload
            await plugin._unload()
            mock_browser.stop.assert_called()


if __name__ == "__main__":
    unittest.main()
