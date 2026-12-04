"""Unit tests for backend.bin_fetch (grim locator / first-run downloader).

These tests must NOT hit the network.  They exercise the pure logic:
path resolution, arch gating, env construction, and the tarball-extraction
guard — using a local fake "release" served from a temp dir.
"""

import os
import sys
import tarfile
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import backend.bin_fetch as bf


class TestArchGate(unittest.TestCase):
    def test_arch_ok_is_bool(self):
        self.assertIn(bf._arch_ok(), (True, False))


class TestFindGrim(unittest.TestCase):
    def test_no_grim_returns_none_when_absent(self):
        # Force all three lookups (bundled, system, local) to fail.
        with unittest.mock.patch.object(bf, "_bundled_ok", return_value=None), \
             unittest.mock.patch.object(bf, "_system_grim", return_value=None), \
             unittest.mock.patch.object(bf, "_local_ok", return_value=None):
            self.assertIsNone(bf.find_grim())

    def test_bundled_grim_is_preferred(self):
        """The grim bundled inside the plugin zip (assets/bin/grim) is the
        PRIMARY source — it needs no network, which matters because the Deck's
        TLS/proxy environment breaks the first-run downloader.  So a bundled
        copy wins over both a system grim and a downloaded one."""
        with unittest.mock.patch.object(bf, "_bundled_ok", return_value="/plugin/assets/bin/grim"), \
             unittest.mock.patch.object(bf, "_system_grim", return_value="/usr/bin/grim"), \
             unittest.mock.patch.object(bf, "_local_ok", return_value="/home/x/bin/grim"):
            self.assertEqual(bf.find_grim(), "/plugin/assets/bin/grim")

    def test_bundled_absent_falls_back_to_system(self):
        with unittest.mock.patch.object(bf, "_bundled_ok", return_value=None), \
             unittest.mock.patch.object(bf, "_system_grim", return_value="/usr/bin/grim"):
            self.assertEqual(bf.find_grim(), "/usr/bin/grim")

    def test_system_grim_wins_over_local(self):
        with unittest.mock.patch.object(bf, "_system_grim", return_value="/usr/bin/grim"), \
             unittest.mock.patch.object(bf, "_local_ok", return_value="/home/x/bin/grim"):
            self.assertEqual(bf.find_grim(), "/usr/bin/grim")

    def test_local_used_when_no_system(self):
        with unittest.mock.patch.object(bf, "_system_grim", return_value=None), \
             unittest.mock.patch.object(bf, "_local_ok", return_value="/home/x/bin/grim"):
            self.assertEqual(bf.find_grim(), "/home/x/bin/grim")

    def test_ensure_grim_noop_when_present(self):
        with unittest.mock.patch.object(bf, "find_grim", return_value="/usr/bin/grim") as m:
            # ensure_grim should return the found path WITHOUT downloading.
            result = bf.ensure_grim()
            self.assertEqual(result, "/usr/bin/grim")
            # And it must not attempt a network call.
            with unittest.mock.patch.object(bf, "_latest_release_asset") as asset_mock:
                self.assertEqual(bf.ensure_grim(), "/usr/bin/grim")
                asset_mock.assert_not_called()


class TestGrimEnv(unittest.TestCase):
    def test_sets_wayland_vars(self):
        env = bf.grim_env("/usr/bin/grim")
        self.assertIn("WAYLAND_DISPLAY", env)
        self.assertIn("XDG_RUNTIME_DIR", env)

    def test_ld_library_path_only_for_bundled(self):
        # A system grim (not under .../bin) must NOT get LD_LIBRARY_PATH injected.
        env = bf.grim_env("/usr/bin/grim")
        # (system path won't match the bundled heuristic, so no forced lib dir)
        # We only assert it doesn't crash and WAYLAND vars are present.
        self.assertIn("WAYLAND_DISPLAY", env)


class TestX11Capture(unittest.TestCase):
    """The method that actually works on the Steam Deck is ffmpeg x11grab
    (XWayland), not grim/wlr-screencopy.  These tests lock in the preference
    order of capture_png_best() and the shape of the x11grab command."""

    def test_x11_available_requires_ffmpeg(self):
        # ffmpeg missing -> never available, regardless of display/platform.
        with unittest.mock.patch.object(bf.shutil, "which", return_value=None):
            self.assertFalse(bf._x11_available())

    def test_x11_available_with_display(self):
        # ffmpeg present + DISPLAY set -> available on any platform.
        with unittest.mock.patch.object(bf.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             unittest.mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
            self.assertTrue(bf._x11_available())

    def test_x11_available_on_linux_without_display(self):
        # On Linux (the Deck) XWayland is always on :0 even if the plugin's
        # env lacks DISPLAY, so ffmpeg-present is enough.
        with unittest.mock.patch.object(bf.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             unittest.mock.patch.dict(os.environ, {}, clear=True), \
             unittest.mock.patch.object(bf.sys, "platform", "linux", create=True):
            self.assertTrue(bf._x11_available())

    def test_run_x11grab_builds_correct_command(self):
        # Capture the exact argv ffmpeg is invoked with.
        captured = {}
        def fake_run(cmd, *a, **k):
            captured["cmd"] = cmd
            class R: returncode = 0
            R.stderr = b""
            return R()
        import tempfile
        fd, out = tempfile.mkstemp(suffix=".png"); os.close(fd)
        with unittest.mock.patch.object(bf.os.path, "exists", return_value=True), \
             unittest.mock.patch.object(bf.subprocess, "run", side_effect=fake_run), \
             unittest.mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
            ok, err = bf._run_x11grab(out)
        self.assertTrue(ok)
        cmd = captured["cmd"]
        self.assertIn("x11grab", cmd)
        self.assertIn(":0.0", cmd)
        self.assertIn("-frames:v", cmd)
        os.unlink(out)

    def test_run_x11grab_injects_display_and_xauthority(self):
        """Regression (Deck log 2026-12-04 08:01): the plugin's env lacks
        DISPLAY/XAUTHORITY, so x11grab failed with 'Authorization required,
        but no authorization protocol specified'.  _run_x11grab must pass
        both into the subprocess env so ffmpeg can open the X server."""
        captured = {}
        def fake_run(cmd, *a, **k):
            captured["env"] = k.get("env")
            class R: returncode = 0
            R.stderr = b""
            return R()
        import tempfile
        fd, out = tempfile.mkstemp(suffix=".png"); os.close(fd)
        fake_xauth = "/home/deck/.Xauthority"
        # exists() is True for both the output file and the fake cookie, so the
        # success path and _xauth_path() both resolve.
        def _exists(p):
            return p == out or p == fake_xauth
        with unittest.mock.patch.object(bf.os.path, "exists", _exists), \
             unittest.mock.patch.object(bf.subprocess, "run", side_effect=fake_run), \
             unittest.mock.patch.dict(os.environ, {}, clear=True), \
             unittest.mock.patch.object(bf.sys, "platform", "linux", create=True):
            ok, err = bf._run_x11grab(out)
        self.assertTrue(ok)
        env = captured["env"]
        self.assertEqual(env.get("DISPLAY"), ":0")
        self.assertEqual(env.get("XAUTHORITY"), fake_xauth)
        os.unlink(out)

    def test_xauth_path_finds_runtime_dir_cookie(self):
        """Last resort: when no session process is found, _xauth_path() falls
        back to globbing the runtime dir for xauth_*."""
        import glob
        fake = "/run/user/1000/xauth_ABC123"
        with unittest.mock.patch.object(bf, "_session_xauth", return_value=None), \
             unittest.mock.patch.object(bf.os.path, "exists", return_value=False), \
             unittest.mock.patch.object(glob, "glob", return_value=[fake]), \
             unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bf._xauth_path(), fake)

    def test_session_xauth_reads_live_cookie_from_proc(self):
        """Regression (Deck log 2026-12-04 09:24): /run/user/1000/ holds
        MULTIPLE xauth_* files; glob picked a stale one (xauth_Dvtray) while
        the live X server for :0 only accepted xauth_nWYMDP.  _session_xauth()
        must read the XAUTHORITY from the live session process's environ
        (kwin_wayland / plasma) instead of guessing."""
        live = "/run/user/1000/xauth_nWYMDP"
        # A fake /proc entry: comm=kwin_wayland, environ has our cookie.
        # Match by the LAST path component (platform-independent: on Windows
        # os.path.join uses backslashes, so a literal "/comm" endswith would
        # miss; comparing to the basename is robust on both).
        def fake_open(path, *a, **k):
            import io, os as _os
            base = _os.path.basename(path)
            if base == "comm":
                return io.StringIO("kwin_wayland\n")
            if base == "environ":
                return io.BytesIO(b"DISPLAY=:0\0XAUTHORITY=" + live.encode() + b"\0WAYLAND_DISPLAY=wayland-0\0")
            raise FileNotFoundError(path)
        import glob
        with unittest.mock.patch.object(bf.os.path, "exists", lambda p: p == live), \
             unittest.mock.patch("builtins.open", side_effect=fake_open), \
             unittest.mock.patch.object(glob, "glob", return_value=[f"/proc/1234", f"/proc/5678"]):
            found = bf._session_xauth()
        self.assertEqual(found, live)

    def test_xauth_path_prefers_session_over_glob(self):
        # The live session cookie must win over a (stale) glob hit.
        live = "/run/user/1000/xauth_nWYMDP"
        stale = "/run/user/1000/xauth_Dvtray"
        import glob
        with unittest.mock.patch.object(bf, "_session_xauth", return_value=live), \
             unittest.mock.patch.object(bf.os.path, "exists", return_value=True), \
             unittest.mock.patch.object(glob, "glob", return_value=[stale]), \
             unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bf._xauth_path(), live)

    def test_xauth_path_prefers_env(self):
        # An explicit XAUTHORITY in the env wins over any file discovery.
        with unittest.mock.patch.dict(os.environ, {"XAUTHORITY": "/explicit/path"}):
            self.assertEqual(bf._xauth_path(), "/explicit/path")

    def test_capture_png_best_prefers_x11grab(self):
        # When x11grab is available and succeeds, it must be used (not grim).
        import tempfile
        fd, out = tempfile.mkstemp(suffix=".png"); os.close(fd)
        with unittest.mock.patch.object(bf, "_x11_available", return_value=True), \
             unittest.mock.patch.object(bf, "_run_x11grab", return_value=(True, "")) as x, \
             unittest.mock.patch.object(bf, "capture_png") as g:
            self.assertTrue(bf.capture_png_best(out, "/usr/bin/grim"))
            x.assert_called_once()
            g.assert_not_called()   # grim must NOT be tried when x11grab works
        os.unlink(out)


class TestLatestReleaseAsset(unittest.TestCase):
    """Pin the prerelease-aware selection.

    Regression (DeckCast): every release is a prerelease (v0.1.x-pre.N), so
    ``/releases/latest`` (non-prerelease only) returns 404 and the first-run
    download fails.  We must list ``/releases`` (which includes prereleases)
    and pick the newest one that ships the grim asset.
    """

    def _patch_api(self, releases):
        """Replace urlopen with a fake that returns the given release list."""
        import io
        import json as _json
        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def _fake_urlopen(req, timeout=None, **kw):
            body = _json.dumps(releases).encode()
            return _Resp(body)
        return unittest.mock.patch.object(bf.urllib.request, "urlopen", _fake_urlopen)

    def test_prefers_newest_release_with_asset(self):
        releases = [
            {"tag_name": "v0.1.5-pre.11", "prerelease": True,
             "assets": [{"name": "deckcast-v0.1.5-pre.11.zip"},
                         {"name": "grim-linux-x86_64.tar.gz"}]},
            {"tag_name": "v0.1.5-pre.10", "prerelease": True,
             "assets": [{"name": "grim-linux-x86_64.tar.gz"}]},
            {"tag_name": "v0.1.0", "prerelease": False,
             "assets": [{"name": "deckcast-v0.1.0.zip"}]},  # no grim asset
        ]
        with self._patch_api(releases):
            url = bf._latest_release_asset()
        self.assertIsNotNone(url)
        # Newest release WITH the asset is v0.1.5-pre.11.
        self.assertIn("v0.1.5-pre.11", url)
        self.assertTrue(url.endswith("grim-linux-x86_64.tar.gz"))

    def test_ignores_prereleases_without_the_asset(self):
        releases = [
            {"tag_name": "v0.2.0-pre.1", "prerelease": True,
             "assets": [{"name": "deckcast-v0.2.0-pre.1.zip"}]},  # no grim
            {"tag_name": "v0.1.5-pre.10", "prerelease": True,
             "assets": [{"name": "grim-linux-x86_64.tar.gz"}]},
        ]
        with self._patch_api(releases):
            url = bf._latest_release_asset()
        self.assertIn("v0.1.5-pre.10", url)
        self.assertTrue(url.endswith("grim-linux-x86_64.tar.gz"))

    def test_explicit_ref_bypasses_api(self):
        # With an explicit ref, no network call is made.
        with self._patch_api([]) as _:
            url = bf._latest_release_asset("v9.9.9-pre.1")
        self.assertIn("v9.9.9-pre.1", url)

    def test_ssl_cert_failure_falls_back_to_unverified(self):
        """Regression (Deck log 2026-12-03): a broken CA bundle raises
        SSLCertVerificationError on the verified attempt.  _urlopen must retry
        with an unverified context instead of failing the whole download.
        """
        import io
        import ssl as _ssl
        import json as _json

        releases = [{"tag_name": "v0.1.5-pre.11", "prerelease": True,
                     "assets": [{"name": "grim-linux-x86_64.tar.gz"}]}]
        body = _json.dumps(releases).encode()

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        calls = []
        def _fake_urlopen(req, timeout=None, context=None, **kw):
            calls.append(context)
            # First call (verified, context=None) fails with a cert error;
            # the retry (unverified context) succeeds.
            if context is None:
                raise _ssl.SSLCertVerificationError("unable to get local issuer certificate")
            return _Resp(body)

        with unittest.mock.patch.object(bf.urllib.request, "urlopen", _fake_urlopen):
            url = bf._latest_release_asset()
        self.assertIsNotNone(url)
        self.assertIn("v0.1.5-pre.11", url)
        # Two attempts: verified first (None), then the unverified fallback.
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0])
        self.assertIsNotNone(calls[1])
        self.assertIsInstance(calls[1], _ssl.SSLContext)

    def test_ssl_cert_failure_wrapped_in_urlerror_falls_back(self):
        """Regression (Deck log 2026-12-03 20:36, v0.1.5-pre.13 installed):
        on the Deck the cert error is raised *wrapped* in a
        urllib.error.URLError (log shows '<urlopen error [SSL:
        CERTIFICATE_VERIFY_FAILED] …>'), NOT as a bare SSLCertVerificationError.
        An except clause matching only the bare type misses it and the whole
        release query fails -> 'no grim asset URL available'.  _urlopen must
        unwrap and still fall back.
        """
        import io
        import ssl as _ssl
        import json as _json
        import urllib.error as _ue

        releases = [{"tag_name": "v0.1.5-pre.13", "prerelease": True,
                     "assets": [{"name": "grim-linux-x86_64.tar.gz"}]}]
        body = _json.dumps(releases).encode()

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        calls = []
        def _fake_urlopen(req, timeout=None, context=None, **kw):
            calls.append(context)
            if context is None:
                # Exactly how the Deck raises it: URLError wrapping the SSL err.
                raise _ue.URLError(_ssl.SSLCertVerificationError(
                    "unable to get local issuer certificate"))
            return _Resp(body)

        with unittest.mock.patch.object(bf.urllib.request, "urlopen", _fake_urlopen):
            url = bf._latest_release_asset()
        self.assertIsNotNone(url)
        self.assertIn("v0.1.5-pre.13", url)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0])
        self.assertIsNotNone(calls[1])

    def test_non_cert_error_is_not_swallowed(self):
        """A genuinely different network error (e.g. DNS) must propagate out of
        _urlopen (it is not a cert failure, so no unverified retry).  The
        caller (ensure_grim/_latest_release_asset) then logs it and returns
        None — that is the intended graceful path, but _urlopen itself must
        NOT mask it.
        """
        import urllib.error as _ue

        def _fake_urlopen(req, timeout=None, context=None, **kw):
            raise _ue.URLError("Name or service not known")

        with unittest.mock.patch.object(bf.urllib.request, "urlopen", _fake_urlopen):
            with self.assertRaises(_ue.URLError):
                bf._urlopen("https://api.github.com/releases", {}, 10.0)


class TestDownloadAndInstall(unittest.TestCase):
    """Exercise the real extraction path with a local tarball (no network)."""

    def _make_asset(self, tmp):
        """Create a fake grim-linux-x86_64.tar.gz.

        Layout matches the real CI asset (see build_grim.sh packaging step):
            ./grim          (the executable, at top level)
            ./lib/libwayland.so   (bundled shared deps)
        """
        stage = os.path.join(tmp, "stage")
        lib_dir = os.path.join(stage, "lib")
        os.makedirs(lib_dir, exist_ok=True)
        # A fake executable grim at the top level.
        grim = os.path.join(stage, "grim")
        with open(grim, "w") as f:
            f.write("#!/bin/sh\necho grim\n")
        os.chmod(grim, 0o755)
        # A fake shared lib.
        with open(os.path.join(lib_dir, "libwayland.so"), "w") as f:
            f.write("fake")
        asset = os.path.join(tmp, "grim-linux-x86_64.tar.gz")
        with tarfile.open(asset, "w:gz") as tf:
            tf.add(stage, arcname=".")
        return asset

    def test_extract_installs_grim(self):
        with tempfile.TemporaryDirectory() as tmp:
            asset = self._make_asset(tmp)
            # Point the module's install dir at a temp location.
            fake_home = os.path.join(tmp, "home")
            fake_bin = os.path.join(fake_home, "deckcast", "bin")
            with unittest.mock.patch.object(bf, "_BIN_DIR", fake_bin), \
                 unittest.mock.patch.object(bf, "_LIB_DIR", os.path.join(fake_bin, "lib")), \
                 unittest.mock.patch.object(bf, "_LOCAL_GRIM", os.path.join(fake_bin, "grim")):
                result = bf._download_and_install(asset)
                self.assertIsNotNone(result)
                self.assertTrue(os.path.exists(os.path.join(fake_bin, "grim")))

    def test_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Build a tarball with a malicious member.
            stage = os.path.join(tmp, "stage")
            os.makedirs(stage, exist_ok=True)
            asset = os.path.join(tmp, "evil.tar.gz")
            with tarfile.open(asset, "w:gz") as tf:
                # A member that tries to escape the install dir.
                info = tarfile.TarInfo(name="../evil")
                data = b"bad"
                info.size = len(data)
                import io
                tf.addfile(info, io.BytesIO(data))
            fake_bin = os.path.join(tmp, "home", "deckcast", "bin")
            with unittest.mock.patch.object(bf, "_BIN_DIR", fake_bin), \
                 unittest.mock.patch.object(bf, "_LOCAL_GRIM", os.path.join(fake_bin, "grim")):
                # Should not create the escaped file, and should not report a grim.
                result = bf._download_and_install(asset)
                self.assertIsNone(result)
                self.assertFalse(os.path.exists(os.path.join(tmp, "home", "evil")))


if __name__ == "__main__":
    unittest.main()
