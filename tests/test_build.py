"""
Tests for the packaging step (build.py).

The most important thing to guarantee is that the produced .zip satisfies
Decky's installer contract, because a violation aborts the whole install
silently (the plugin is downloaded but never registered).  In particular:

  * Decky's plugin_loader/browser.py checks for `package.json` in the
    extracted plugin folder.  If that file is ABSENT the check returns
    False and the install is aborted with "Could not download remote
    binaries".  So the zip MUST always contain deckcast/package.json with
    an empty remote_binary list.

  * The zip must have the single top-level folder `deckcast/` containing
    main.py and plugin.json (Decky locates the plugin by plugin.json's name).
"""

import json
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = PROJECT_ROOT / "build.py"
# Make build.py importable so tests can call package_zip() directly.
sys.path.insert(0, str(PROJECT_ROOT))


class TestPackaging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Build the plugin once for the whole class (skips tests)."""
        # Build the frontend first (rollup) so dist/index.js exists; build.py
        # does this, but we call it directly with --skip-tests for speed.
        subprocess.run(
            [sys.executable, str(BUILD_SCRIPT), "--skip-tests"],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        zips = list((PROJECT_ROOT / "dist").glob("deckcast-*.zip"))
        if not zips:
            raise AssertionError("build.py did not produce a deckcast-*.zip in dist/")
        cls.zip_path = max(zips, key=lambda p: p.stat().st_mtime)
        cls.zf = zipfile.ZipFile(cls.zip_path)
        cls.names = cls.zf.namelist()

    # ------------------------------------------------------------------ #
    #  structure
    # ------------------------------------------------------------------ #

    def test_top_level_folder_is_deckcast(self):
        """Decky expects a single top-level folder `deckcast/`."""
        tops = {n.split("/")[0] for n in self.names if "/" in n}
        self.assertEqual(
            tops,
            {"deckcast"},
            f"Expected all files under deckcast/, got top-level entries: {tops}",
        )

    def test_required_files_present(self):
        """The files Decky needs to load the plugin must all be present."""
        for required in (
            "deckcast/main.py",
            "deckcast/plugin.json",
            "deckcast/package.json",
            "deckcast/requirements.txt",
            "deckcast/dist/index.js",
        ):
            self.assertIn(
                required,
                self.names,
                f"Missing required file in zip: {required}",
            )

    def test_backend_package_present(self):
        """backend/ must be a real package (has __init__.py) and the modules."""
        for required in (
            "deckcast/backend/__init__.py",
            "deckcast/backend/cast_transport.py",
            "deckcast/backend/cast_session.py",
            "deckcast/backend/cast_discovery.py",
            "deckcast/backend/stream_server.py",
        ):
            self.assertIn(
                required,
                self.names,
                f"Missing backend file in zip: {required}",
            )

    # ------------------------------------------------------------------ #
    #  Decky installer contract
    # ------------------------------------------------------------------ #

    def test_package_json_present_with_empty_remote_binary(self):
        """CRITICAL: Decky aborts install if package.json is missing or has
        a non-downloadable remote_binary.  We ship one with an empty array.
        """
        self.assertIn("deckcast/package.json", self.names)
        data = json.loads(self.zf.read("deckcast/package.json"))
        self.assertIn("remote_binary", data)
        self.assertEqual(
            data["remote_binary"],
            [],
            "remote_binary must be an empty list so Decky takes the "
            "'No Remote Binaries to Download' success path",
        )

    def test_package_json_declares_es_module(self):
        """CRITICAL (frontend load): Decky reads the plugin's package.json to
        pick the frontend load_type.  Without "type": "module" it defaults the
        ESM dist/index.js to the LEGACY_EVAL_IIFE path, which evaluates it in a
        non-module scope and the top-level `export { index as default }` becomes
        a syntax error -> "SyntaxError: Unexpected token 'export'" thrown at
        PluginLoader.importReactPlugin.  Locking this in so the packaging step
        can never silently drop it again.
        """
        data = json.loads(self.zf.read("deckcast/package.json"))
        self.assertEqual(
            data.get("type"),
            "module",
            "package.json must declare \"type\": \"module\" so Decky uses the "
            "ESMODULE_V1 load path (import()) for the ESM bundle. Without it "
            "the loader falls back to legacy IIFE eval and chokes on `export`.",
        )

    def test_plugin_json_valid_and_named(self):
        data = json.loads(self.zf.read("deckcast/plugin.json"))
        self.assertEqual(data.get("name"), "DeckCast")
        self.assertTrue(data.get("author"))
        self.assertIn("api_version", data)

    def test_no_pycache_or_pyc_in_zip(self):
        for n in self.names:
            self.assertNotIn("__pycache__", n, f"__pycache__ leaked into zip: {n}")
            self.assertFalse(n.endswith(".pyc"), f".pyc leaked into zip: {n}")


class TestBundledGrim(unittest.TestCase):
    """When build.py is given --bin-dir, the grim helper + its libs must land
    under deckcast/assets/bin/ inside the zip — so the plugin needs no network
    at first run (the Deck's TLS/proxy environment breaks the downloader).
    """

    def test_bin_dir_is_bundled_under_assets_bin(self):
        import tempfile
        import os
        import build as b

        # Make a fake grim dir: grim + lib/libwayland.so, mirroring the real
        # asset layout produced by scripts/build_grim.sh (./grim, ./lib/...).
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            (stage / "lib").mkdir(parents=True)
            grim = stage / "grim"
            grim.write_text("#!/bin/sh\necho grim\n")
            grim.chmod(0o755)
            (stage / "lib" / "libwayland.so").write_text("fake")

            out = Path(tmp) / "out"
            zip_path = b.package_zip("0.0.0-test", out, bin_dir=stage)
            zf = zipfile.ZipFile(zip_path)
            names = zf.namelist()
            info = zf.getinfo("deckcast/assets/bin/grim")
            zf.close()          # release the handle before the tmpdir cleanup

            self.assertIn("deckcast/assets/bin/grim", names)
            self.assertIn("deckcast/assets/bin/lib/libwayland.so", names)
            # The bundled grim must preserve its executable bit in the zip.
            # (Windows stores it differently, so only assert on POSIX — the
            # environment the Deck actually runs on.)
            if os.name == "posix":
                self.assertTrue(bool((info.external_attr >> 16) & 0o100))

    def test_no_bin_dir_is_fine(self):
        """Without --bin-dir the zip still builds (bundling is optional)."""
        import tempfile
        import build as b
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            zip_path = b.package_zip("0.0.0-test", out)
            zf = zipfile.ZipFile(zip_path)
            names = zf.namelist()
            zf.close()
            self.assertFalse(any(n.startswith("deckcast/assets/bin/") for n in names))


if __name__ == "__main__":
    unittest.main()
