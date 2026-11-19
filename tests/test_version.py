"""
Tests for scripts/version.py — the release-version resolver.

This module is intentionally pure (no `gh`, no network) so the semver
logic that decides every release tag can be tested offline and locked in.
The two most important invariants:

  * stable lane: '0.1.0' -> 'v0.1.0', and rejects anything that is not a
    plain X.Y.Z (e.g. '0.1.0-pre.2' would mean the maintainer forgot to bump).
  * pre lane: '0.2.0' + existing prereleases -> next -pre.N, and only tags
    that are a prerelease of THIS base count (0.2.0-pre.9 must not affect
    the sequence for base 0.1.0).
"""

import importlib.util
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "version.py"


def _load():
    """Load scripts/version.py as a module (it has no importable name)."""
    spec = importlib.util.spec_from_file_location("deckcast_version", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load()


class StableLane(unittest.TestCase):
    def test_plain_version(self):
        self.assertEqual(V.stable_tag("0.1.0"), "v0.1.0")

    def test_other_versions(self):
        self.assertEqual(V.stable_tag("1.2.3"), "v1.2.3")
        self.assertEqual(V.stable_tag("0.0.1"), "v0.0.1")

    def test_rejects_prerelease_base(self):
        # Maintainer must not ship '0.2.0-pre.3' as a stable.
        with self.assertRaises(SystemExit):
            V.stable_tag("0.2.0-pre.3")

    def test_rejects_non_semver(self):
        for bad in ("0.2", "1.2.3.4", "abc", "", "v1.0.0", "1.0.0-beta"):
            with self.assertRaises(SystemExit, msg=f"should reject {bad!r}"):
                V.stable_tag(bad)


class PreLane(unittest.TestCase):
    def test_no_existing_starts_at_1(self):
        self.assertEqual(V.pre_tag("0.2.0", []), "v0.2.0-pre.1")

    def test_increments_past_existing(self):
        existing = ["v0.2.0-pre.1", "v0.2.0-pre.2"]
        self.assertEqual(V.pre_tag("0.2.0", existing), "v0.2.0-pre.3")

    def test_accepts_tags_without_v_prefix(self):
        # `gh release list` returns the tag as-is; be tolerant of both forms.
        existing = ["0.2.0-pre.1", "v0.2.0-pre.2"]
        self.assertEqual(V.pre_tag("0.2.0", existing), "v0.2.0-pre.3")

    def test_only_this_base_counts(self):
        # A prerelease of 1.0.0 must NOT advance the sequence for 0.2.0.
        existing = ["v1.0.0-pre.99", "v0.1.0-pre.5", "v0.2.0-pre.1"]
        self.assertEqual(V.pre_tag("0.2.0", existing), "v0.2.0-pre.2")

    def test_stable_releases_of_other_versions_ignored(self):
        existing = ["v0.2.0", "v0.3.0-pre.7", "v0.2.0-pre.4"]
        self.assertEqual(V.pre_tag("0.2.0", existing), "v0.2.0-pre.5")

    def test_gaps_are_filled_from_highest_not_count(self):
        # If pre.3 was deleted but pre.5 remains, next is pre.6 (not pre.3).
        existing = ["v0.2.0-pre.1", "v0.2.0-pre.5"]
        self.assertEqual(V.pre_tag("0.2.0", existing), "v0.2.0-pre.6")

    def test_rejects_non_semver_base(self):
        with self.assertRaises(SystemExit):
            V.pre_tag("0.2", [])
        with self.assertRaises(SystemExit):
            V.pre_tag("v0.2.0", [])


class IsStable(unittest.TestCase):
    def test_true(self):
        self.assertTrue(V.is_stable("0.1.0"))
        self.assertTrue(V.is_stable("9.9.9"))

    def test_false(self):
        self.assertFalse(V.is_stable("0.1"))
        self.assertFalse(V.is_stable("0.1.0-pre.1"))
        self.assertFalse(V.is_stable("v0.1.0"))
        self.assertFalse(V.is_stable(""))


if __name__ == "__main__":
    unittest.main()
