#!/usr/bin/env python3
"""Build and package DeckCast into a distributable .zip for Decky.

Usage:
    python build.py [--skip-tests] [--version X.Y.Z]

Steps:
    1. Build the frontend (rollup) → dist/index.js
    2. (Optional) Run the Python test suite
    3. Assemble the plugin directory and zip it to deckcast-<version>.zip
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("build")


def run(cmd: list[str], cwd: Path | None = None) -> None:
    """Run a command, streaming output and raising on failure."""
    LOG.info("$ %s", " ".join(cmd))
    result = subprocess.run(cmd, cwd=cwd or PROJECT_ROOT, check=False, shell=(os.name == "nt"))
    if result.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {result.returncode}: {' '.join(cmd)}")


def build_frontend() -> None:
    """Run the Rollup build to produce dist/index.js."""
    run(["npm", "run", "build"])
    dist_js = PROJECT_ROOT / "dist" / "index.js"
    if not dist_js.exists():
        raise RuntimeError("Frontend build did not produce dist/index.js")
    LOG.info("Frontend build complete: %s (%d bytes)", dist_js, dist_js.stat().st_size)


def run_tests() -> None:
    """Run the Python test suite."""
    run([sys.executable, "tests/run_tests.py"])
    LOG.info("Test suite passed")


def read_version() -> str:
    """Read the version from package.json (or plugin.json)."""
    import json
    for candidate in ("package.json", "plugin.json"):
        path = PROJECT_ROOT / candidate
        if path.exists():
            with open(path) as f:
                data = json.load(f)
            ver = data.get("version")
            if ver:
                return ver
    return "0.0.0"


def package_zip(version: str, output_dir: Path) -> Path:
    """Assemble the plugin into a zip archive."""
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / f"deckcast-{version}.zip"

    # Files/folders to include in the zip
    include_files = [
        "main.py",
        "plugin.json",
        "requirements.txt",
        "dist/index.js",
    ]
    include_dirs = [
        "backend",
    ]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Decky's installer (plugin_loader/browser.py) checks for a package.json
        # in the extracted plugin folder. If the file is ABSENT, that check
        # returns False and the whole install is aborted with
        # "Could not download remote binaries" - even though we have no remote
        # binaries. So we must always ship a package.json. We write a minimal
        # one with an explicit empty remote_binary list (cleaner than reusing
        # the repo's npm package.json, which Decky doesn't need and we don't
        # want its dev-dependencies sitting in the plugin folder).
        #
        # "type": "module" is REQUIRED, not optional. Decky's backend reads the
        # plugin's package.json to pick the frontend load_type. When "type" is
        # absent it defaults our dist/index.js to the LEGACY_EVAL_IIFE path,
        # which evaluates the file in a non-module scope where the top-level
        # `export { index as default };` is a syntax error ->
        #   "SyntaxError: Unexpected token 'export'"  (PluginLoader.importReactPlugin)
        # Setting "type": "module" makes the loader use the ESMODULE_V1 path
        # (dynamic import() + plugin_exports.default()), which is exactly the
        # shape our @decky/rollup ESM bundle has. Omitting this is the root
        # cause of the frontend load failure; keep it in the shipped package.json.
        zf.writestr(
            "deckcast/package.json",
            json.dumps(
                {
                    "name": "deckcast",
                    "version": version,
                    "description": "Cast your Steam Deck screen to a standard Chromecast",
                    "type": "module",
                    "remote_binary": [],
                },
                indent=2,
            )
            + "\n",
        )

        # Add individual files
        for rel in include_files:
            abs_path = PROJECT_ROOT / rel
            if not abs_path.exists():
                LOG.warning("Skipping missing file: %s", rel)
                continue
            zf.write(abs_path, arcname=f"deckcast/{rel}")

        # Add backend/ directory (all .py files)
        for dir_rel in include_dirs:
            dir_abs = PROJECT_ROOT / dir_rel
            if not dir_abs.exists():
                LOG.warning("Skipping missing dir: %s", dir_rel)
                continue
            for file in dir_abs.rglob("*"):
                if file.is_file() and "__pycache__" not in file.parts and not file.name.endswith(".pyc"):
                    arcname = f"deckcast/{file.relative_to(PROJECT_ROOT)}"
                    zf.write(file, arcname=arcname)

    size = zip_path.stat().st_size
    LOG.info("Packaged: %s (%d bytes)", zip_path, size)
    return zip_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and package DeckCast")
    parser.add_argument("--skip-tests", action="store_true", help="Skip the Python test suite")
    parser.add_argument("--version", type=str, default=None, help="Override the version string")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "dist", help="Output directory for the zip")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")

    version = args.version or read_version()
    LOG.info("Building DeckCast v%s", version)

    # 1. Frontend build
    build_frontend()

    # 2. Tests (optional)
    if not args.skip_tests:
        run_tests()
    else:
        LOG.info("Skipping tests (--skip-tests)")

    # 3. Package
    zip_path = package_zip(version, args.output)
    LOG.info("Done. Plugin is ready to install: %s", zip_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
