"""
DeckCast — locate or fetch a working `grim` binary for screen capture.

Why this module exists
----------------------
On the Steam Deck (KDE Plasma on Wayland) the only fast, low-level screen
capture path is the Wayland `wlr-screencopy` protocol, which `grim` speaks.
`grim` is a tiny program but it is *not* preinstalled on a stock Deck, and
SteamOS is read-only (no `pacman` without devmode, which we avoid).

So the plugin ships `grim` as a **release asset** (built by CI — see
`scripts/build_grim.sh`) and, on first run, downloads it to a per-user
writable location:

    ~/.local/share/deckcast/bin/grim
    ~/.local/share/deckcast/bin/lib/...   (its shared-library deps)

This module does three things:

  * find_grim()      -> return a usable grim path, or None
      1. `grim` already on PATH                      (system install wins)
      2. the downloaded copy under ~/.local/share/deckcast/bin
  * ensure_grim()    -> find_grim(), downloading the release asset if absent
  * grim_env()       -> the env dict to run grim with (LD_LIBRARY_PATH for
                        the bundled libs, plus the Wayland session vars)

No third-party dependencies: uses the standard library only (urllib,
subprocess, os, json).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.request

log = logging.getLogger(__name__)

# Where a downloaded grim lives (per-user, writable even on SteamOS).
_DECKCAST_HOME = os.path.join(
    os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
    "deckcast",
)
_BIN_DIR = os.path.join(_DECKCAST_HOME, "bin")
_LIB_DIR = os.path.join(_BIN_DIR, "lib")
_LOCAL_GRIM = os.path.join(_BIN_DIR, "grim")

# The grim helper bundled INSIDE the plugin zip (preferred — no network).
# build.py places it under <plugin_root>/assets/bin/ when --bin-dir is given.
# This file lives at <plugin_root>/backend/bin_fetch.py, so the plugin root
# is one directory up from this file's own directory.
_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BUNDLED_BIN_DIR = os.path.join(_PLUGIN_ROOT, "assets", "bin")
_BUNDLED_GRIM = os.path.join(_BUNDLED_BIN_DIR, "grim")
_BUNDLED_LIB_DIR = os.path.join(_BUNDLED_BIN_DIR, "lib")

# The GitHub release asset that carries grim + its libs (see build_grim.sh).
# We fetch the *latest* release by default so the plugin never pins a stale
# binary; set DECKCAST_GRIM_REF to a tag/branch to pin.
_REPO = "https://github.com/carnageX/DeckCast"
_ASSET_NAME = "grim-linux-x86_64.tar.gz"


def _arch_ok() -> bool:
    """We only ship an x86_64 build today."""
    return platform.machine() in ("x86_64", "amd64")


# ------------------------------------------------------------------ #
#  HTTPS with a safe fallback for a broken CA bundle
#
# On some SteamOS/Deck installs Python's bundled CA bundle is missing or
# incomplete, so `urlopen` fails with
#     [SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate
# before we even reach GitHub.  We first try a *verified* connection (the
# correct default).  If that fails specifically with a certificate error, we
# retry WITHOUT verification so the first-run download can still succeed on
# the Deck, and log a loud warning (the asset is still fetched over TLS; only
# the certificate *check* is skipped).  This is a fallback, not the default.
# ------------------------------------------------------------------

def _is_cert_error(exc: Exception) -> bool:
    """True if `exc` is (or wraps) an SSL certificate-verification failure.

    On the Deck the error surfaces wrapped:  ``urllib.error.URLError`` whose
    ``reason`` is an ``ssl.SSLCertVerificationError``.  We must unwrap before
    comparing types, or the fallback below never triggers."""
    e = exc
    for _ in range(3):          # peel at most a few wrapper layers
        if isinstance(e, ssl.SSLCertVerificationError):
            return True
        reason = getattr(e, "reason", None)      # URLError.reason
        if reason is not None:
            e = reason
        else:
            break
    return False


def _urlopen(url: str, headers: dict, timeout: float) -> "urllib.request.addinfourl":
    """Open `url`, falling back to an unverified TLS context if the CA bundle
    is broken.  Returns the open response (caller closes it)."""
    req = urllib.request.Request(url, headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as e:      # URLError(SSL) or bare SSLCertVerificationError
        if not _is_cert_error(e):
            raise
        log.warning(
            "ensure_grim: TLS cert verification failed (%s); "
            "retrying with certificate check disabled (Deck CA bundle is "
            "missing/incomplete).  The download is still over TLS; only the "
            "certificate *check* is skipped.", e,
        )
        ctx = ssl._create_unverified_context()
        return urllib.request.urlopen(req, context=ctx, timeout=timeout)


def _system_grim() -> str | None:
    """Return the PATH grim if it actually runs, else None."""
    path = shutil.which("grim")
    if not path:
        return None
    try:
        # Cheap check that it's really grim (some systems ship a different tool).
        out = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=5
        )
        if out.returncode == 0 and "grim" in (out.stdout + out.stderr).lower():
            return path
    except Exception:
        pass
    return None


def _bundled_ok() -> str | None:
    """The grim helper shipped inside the plugin zip (assets/bin/grim).

    This is the PRIMARY source: it needs no network at all, which matters
    because the Deck's TLS/proxy environment breaks the downloader (broken
    CA bundle, then 406, then a non-JSON body).  Return the path if present
    and executable.
    """
    if os.path.isfile(_BUNDLED_GRIM) and os.access(_BUNDLED_GRIM, os.X_OK):
        return _BUNDLED_GRIM
    return None


def _local_ok() -> str | None:
    if os.path.isfile(_LOCAL_GRIM) and os.access(_LOCAL_GRIM, os.X_OK):
        return _LOCAL_GRIM
    return None


def find_grim() -> str | None:
    """Best available grim, in order of preference:

      1. bundled in the plugin zip (assets/bin/grim)   — no network
      2. `grim` already on PATH (a system install)      — fine if present
      3. the downloaded copy under ~/.local/share/deckcast/bin

    1 is first because it is the most reliable on the Deck; a system grim is
    equally good if one exists.  The download is only needed when neither is
    present (older plugin zips that predate bundling).
    """
    return _bundled_ok() or _system_grim() or _local_ok()


# ------------------------------------------------------------------ #
#  first-run download
# ------------------------------------------------------------------ #

def _latest_release_asset(ref: str | None = None) -> str | None:
    """Return the download URL for the grim asset from a DeckCast release.

    If `ref` is given (tag or branch), use it directly.  Otherwise query the
    GitHub API for the newest release that *actually* has the asset attached.

    Important: we must NOT use `/releases/latest`.  That endpoint returns the
    most recent *non-prerelease* release, and every DeckCast release is a
    prerelease (``v0.1.x-pre.N``) — so ``/releases/latest`` returns 404 and
    the first-run download silently fails.  We therefore list ``/releases``
    (which *includes* prereleases) and pick the newest one that ships
    ``grim-linux-x86_64.tar.gz``.
    """
    tag = ref or None
    if tag is None:
        try:
            # Send the GitHub API Accept header so the response is JSON
            # (verified: HTTP 200 + JSON both with and without it from a
            # normal client, so keep it for portability).  User-Agent is
            # required by GitHub.
            with _urlopen(f"{_REPO}/releases",
                          headers={"User-Agent": "deckcast",
                                  "Accept": "application/vnd.github+json"},
                          timeout=20) as resp:
                raw = resp.read()
                try:
                    releases = json.loads(raw.decode())
                except json.JSONDecodeError as je:
                    # The response was not JSON (HTML error page, a proxy
                    # intercept, or a short error body).  Log exactly what we
                    # got so the cause is visible in the plugin log instead
                    # of guessing.
                    snippet = raw[:300].decode("utf-8", "replace")
                    log.warning(
                        "ensure_grim: release response was not JSON "
                        "(%s); body starts with: %r", je, snippet,
                    )
                    raise
            # `releases` is a list, newest first, and includes prereleases.
            # Prefer the newest release that has the grim asset; if none do,
            # fall back to the newest release overall.
            for rel in releases:
                if not rel.get("assets"):
                    continue
                if any(a.get("name") == _ASSET_NAME for a in rel["assets"]):
                    tag = rel.get("tag_name")
                    break
            if not tag:
                tag = (releases or [{}])[0].get("tag_name")
        except Exception as e:
            log.warning("ensure_grim: could not query releases: %s", e)
            return None
    if not tag:
        return None

    # The asset is attached to the release; build the canonical URL.
    url = (f"{_REPO}/releases/download/{tag}/{_ASSET_NAME}")
    return url


def _download_and_install(url: str) -> str | None:
    """Download (or copy, for a local path) the grim asset tarball and extract it."""
    try:
        os.makedirs(_BIN_DIR, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(
            prefix="deckcast_grim_", suffix=".tar.gz", delete=False
        )
        tmp.close()

        # Support both a real URL (production) and a local file path (tests).
        if url.startswith(("http://", "https://")):
            log.info("ensure_grim: downloading %s -> %s", url, tmp.name)
            # Use our _urlopen so the broken-CA-bundle fallback also applies to
            # the actual download (urlretrieve has no way to pass a context).
            with _urlopen(url, headers={"User-Agent": "deckcast"}, timeout=120) as resp:
                with open(tmp.name, "wb") as out:
                    shutil.copyfileobj(resp, out)
        else:
            # Local file (test path): just copy it.
            shutil.copyfile(url, tmp.name)
            log.info("ensure_grim: copied local asset %s -> %s", url, tmp.name)

        import tarfile
        with tarfile.open(tmp.name, "r:gz") as tf:
            # Extract into _BIN_DIR but guard against path traversal.
            safe_members = []
            for member in tf.getmembers():
                target = os.path.realpath(os.path.join(_BIN_DIR, member.name))
                if not target.startswith(os.path.realpath(_BIN_DIR)):
                    log.warning("ensure_grim: skipping unsafe path %s", member.name)
                    continue
                safe_members.append(member)
            tf.extractall(_BIN_DIR, members=safe_members)
        os.unlink(tmp.name)
    except Exception as e:
        log.warning("ensure_grim: download/extract failed: %s", e)
        return None

    grim = _local_ok()
    if grim:
        try:
            os.chmod(grim, 0o755)
        except OSError:
            pass
        log.info("ensure_grim: installed grim at %s", grim)
    return grim


def ensure_grim(ref: str | None = None, timeout: int = 60) -> str | None:
    """Return a usable grim path, downloading it on first run if needed.

    Safe to call repeatedly: it no-ops when a working grim is already present.
    Returns None if no grim could be obtained (caller should surface an error).
    """
    existing = find_grim()
    if existing:
        return existing

    if not _arch_ok():
        log.warning("ensure_grim: no prebuilt grim for arch=%s", platform.machine())
        return None

    url = _latest_release_asset(ref)
    if not url:
        log.warning("ensure_grim: no grim asset URL available (ref=%s)", ref)
        return None

    return _download_and_install(url)


def grim_env(grim_path: str, use_bundled_libs: bool = False) -> dict:
    """Environment to run `grim` with.

    `use_bundled_libs=False` (default): rely on the *system's* shared libraries.
    On the Deck (a Wayland/Arch system) all of grim's deps — libwayland-client,
    libpixman, libpng, libz, libjpeg — are already present and mutually
    consistent, so this is the correct and safest path.

    `use_bundled_libs=True`: prepend the bundled lib/ dir to LD_LIBRARY_PATH.
    Used only as a *fallback* when the system run fails (e.g. a minimal Linux
    box missing one of the libs).  We never bundle libc/ld-linux, so the target
    system always supplies the C runtime.
    """
    env = dict(os.environ)
    # Wayland session (the Deck's KWin).
    env.setdefault("WAYLAND_DISPLAY", os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
    env.setdefault("HOME", os.environ.get("HOME", "/home/deck"))

    # Which lib/ dir to use: the one next to the grim we're running (bundled
    # in assets/bin/ or downloaded to ~/.local/share/deckcast/bin/), rather
    # than a single hard-coded dir.
    def _libdir_for(g: str) -> str | None:
        cand = os.path.join(os.path.dirname(os.path.abspath(g)), "lib")
        if os.path.isdir(cand) and os.path.exists(os.path.join(cand, "libwayland-client.so.0")):
            return cand
        return None

    libdir = _libdir_for(grim_path)
    if not libdir and use_bundled_libs:
        libdir = _LIB_DIR if (os.path.isdir(_LIB_DIR)
                              and os.path.exists(os.path.join(_LIB_DIR, "libwayland-client.so.0"))) else None
    if libdir:
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = libdir + (os.pathsep + existing if existing else "")
    return env


def _run_grim(grim_path: str, out_path: str, env: dict, timeout: float):
    """Run grim once. Returns (ok, stderr_text)."""
    try:
        proc = subprocess.run(
            [grim_path, out_path],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        return False, "grim not found"
    except subprocess.TimeoutExpired:
        return False, f"grim timed out after {timeout}s"
    except Exception as e:
        return False, str(e)
    if proc.returncode != 0 or not os.path.exists(out_path):
        return False, proc.stderr.decode(errors="replace")[:300]
    return True, ""


def capture_png(grim_path: str, out_path: str, timeout: float = 8.0) -> bool:
    """Take one full-screen PNG using grim. Returns True on success.

    Tries the system's shared libraries first (correct on the Deck), and only
    falls back to the bundled lib/ dir if that fails (e.g. a missing dep on a
    minimal box).  This avoids ever forcing a mismatched libc onto the process.
    """
    ok, err = _run_grim(grim_path, out_path, grim_env(grim_path, use_bundled_libs=False), timeout)
    if ok:
        return True
    log.info("capture_png: system-lib run failed (%s); retrying with bundled libs", err)
    ok2, err2 = _run_grim(grim_path, out_path, grim_env(grim_path, use_bundled_libs=True), timeout)
    if ok2:
        return True
    log.warning("capture_png: grim failed both ways. system: %s | bundled: %s", err, err2)
    return False


# ------------------------------------------------------------------ #
#  x11grab capture (the method that WORKS on the Steam Deck)
# ------------------------------------------------------------------ #
# The Deck runs KDE Plasma on Wayland (kwin_wayland) WITH XWayland running
# (DISPLAY :0).  The Deck's compositor does NOT serve the wlr-screencopy
# protocol that grim needs ("compositor doesn't support wlr-screencopy-
# unstable-v1"), but XWayland's X server DOES accept ffmpeg's x11grab.  So on
# the Deck the reliable capture path is: ffmpeg -f x11grab -i :0.0.  This is
# verified working (produces a real PNG) on the user's Deck.

def _x11_available() -> bool:
    """True if ffmpeg is on PATH and an X display is usable.

    On the Steam Deck XWayland always runs on display :0, but the plugin's
    process environment does NOT inherit DISPLAY (Decky launches it from a
    non-interactive context).  So on Linux we treat "ffmpeg present" as
    "x11grab usable" and default the display to :0 — matching how the user's
    manual test worked (their shell had DISPLAY=:0).
    """
    if not shutil.which("ffmpeg"):
        return False
    if os.environ.get("DISPLAY"):
        return True
    # No DISPLAY in the env, but on Linux (the Deck) XWayland is on :0.
    return sys.platform == "linux"


def _session_xauth() -> str | None:
    """Read XAUTHORITY from the LIVE desktop session's process environment.

    The plugin's env lacks XAUTHORITY (Decky launches non-interactively), so
    x11grab fails with 'Authorization required, but no authorization protocol
    specified'.  Worse, /run/user/1000/ can hold MULTIPLE xauth_* files (one
    per X server session), so globbing and taking the first is unreliable — on
    the user's Deck that picked a stale cookie (xauth_Dvtray) while the live
    X server for :0 only accepted xauth_nWYMDP.  The authoritative source is
    the XAUTHORITY of the process that OWNS the session.  Find the X session
    process (kwin/plasma-wayland-shell/xinit etc.) and read its environ.
    """
    import glob as _glob
    import re as _re
    # Candidate session processes that carry XAUTHORITY in their env.
    markers = ("kwin", "plasma", "wayland", "xinit", "startplasma", "xfce", "gnome-session")
    for pid_dir in _glob.glob("/proc/[0-9]*"):
        try:
            with open(os.path.join(pid_dir, "comm"), "r") as f:
                comm = f.read().strip().lower()
            if not any(m in comm for m in markers):
                continue
            with open(os.path.join(pid_dir, "environ"), "rb") as f:
                env = f.read().decode(errors="replace")
        except (OSError, PermissionError):
            continue
        # environ is NUL-separated KEY=VALUE pairs.
        m = _re.search(r"(?:^|\0)XAUTHORITY=([^\0]+)", env)
        if m and os.path.exists(m.group(1)):
            return m.group(1)
    return None


def _xauth_path() -> str | None:
    """Locate the X authority cookie so ffmpeg can open the display.

    Order (most authoritative first):
      1. XAUTHORITY already in our env (rare for a plugin, but honor it).
      2. The LIVE desktop session's XAUTHORITY (read from the X session
         process's /proc/<pid>/environ) — the cookie the running X server
         actually accepts.  THIS is the one that works on the Deck.
      3. Classic ~/.Xauthority / /home/deck/.Xauthority.
      4. Last resort: glob the runtime dir for xauth_* (may pick a stale one).
    """
    if os.environ.get("XAUTHORITY"):
        return os.environ["XAUTHORITY"]

    live = _session_xauth()
    if live:
        return live

    for cand in (
        os.path.join(os.path.expanduser("~"), ".Xauthority"),
        "/home/deck/.Xauthority",
    ):
        if os.path.exists(cand):
            return cand

    # Last resort: discover a runtime-dir cookie.
    import glob
    rt = os.environ.get("XDG_RUNTIME_DIR")
    search_dirs = [rt] if rt else ["/run/user/1000"]
    for d in search_dirs:
        for pat in (os.path.join(d, "xauth_*"), os.path.join(d, ".mutter-Xwaylandauth.*")):
            hits = sorted(glob.glob(pat))
            if hits:
                return hits[0]
    return None


def _run_x11grab(out_path: str, display: str | None = None,
                 timeout: float = 8.0) -> tuple[bool, str]:
    """Capture one full-screen PNG via ffmpeg x11grab (XWayland)."""
    # DISPLAY is the form ":0" (colon + display number).  x11grab's input is
    # "<display>.<screen>", i.e. ":0" -> ":0.0".  (Not ":0:0.0" — that would be
    # a syntax error; the display number already carries the leading colon.)
    # Default to ":0" on Linux (the Deck) because the plugin's env may lack
    # DISPLAY even though XWayland is running there.
    display = display or os.environ.get("DISPLAY")
    if not display and sys.platform == "linux":
        display = ":0"
    if display and not display.startswith(":"):
        display = ":" + display

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "x11grab",
        "-video_size", "1280x800",       # the Deck's native resolution
        "-framerate", "1",
        "-i", f"{display}.0",
        "-frames:v", "1",
        "-y", out_path,
    ]
    # The plugin's env lacks DISPLAY/XAUTHORITY, so set them explicitly so
    # ffmpeg can authenticate to the X server.
    env = dict(os.environ)
    env["DISPLAY"] = display
    xauth = _xauth_path()
    if xauth:
        env["XAUTHORITY"] = xauth
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, env=env,
        )
    except FileNotFoundError:
        return False, "ffmpeg not found"
    except subprocess.TimeoutExpired:
        return False, "x11grab timed out"
    except Exception as e:
        return False, str(e)
    if proc.returncode != 0 or not os.path.exists(out_path):
        # Include the DISPLAY/XAUTHORITY we used so the log is self-diagnosing
        # (a wrong XAUTHORITY is the #1 cause of 'Authorization required').
        err = proc.stderr.decode(errors="replace")[:300]
        detail = f"DISPLAY={env.get('DISPLAY')} XAUTHORITY={env.get('XAUTHORITY') or '(none)'}"
        return False, f"{err}  [{detail}]"
    return True, ""


def capture_png_best(out_path: str, grim_path: str | None = None,
                     timeout: float = 8.0) -> bool:
    """Take one full-screen PNG using the best method available.

    Order (chosen because this is what actually works on the Steam Deck):
      1. ffmpeg x11grab (XWayland) — VERIFIED working on the Deck
      2. grim (wlr-screencopy)    — works on wlroots compositors, but the
                                     Deck's KWin does NOT serve that protocol
    Returns True if a PNG was produced.
    """
    if _x11_available():
        ok, err = _run_x11grab(out_path, timeout=timeout)
        if ok:
            return True
        log.info("capture_png_best: x11grab failed (%s); trying grim", err)
    if grim_path:
        if capture_png(grim_path, out_path, timeout=timeout):
            return True
    log.warning("capture_png_best: all capture methods failed")
    return False
