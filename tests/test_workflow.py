"""
Tests for .github/workflows/build-release.yml — the CI release pipeline.

These do NOT run the workflow; they pin its *structure* so a future edit
can't silently:
  * drop the feat/* / fix/* prerelease trigger,
  * stop gating the release step on tests,
  * stop creating prereleases as prereleases,
  * point the resolver at the wrong branch set.
YAML is validated with PyYAML (already an installable dep in CI; on a dev box
without it the test is skipped rather than failing the suite).
"""

import os
import unittest
from pathlib import Path

try:
    import yaml
    HAVE_YAML = True
except ImportError:  # pragma: no cover - PyYAML is a normal dev dependency
    HAVE_YAML = False

HERE = Path(__file__).resolve().parent
WORKFLOW = HERE.parent / ".github" / "workflows" / "build-release.yml"


def _load_workflow():
    # In YAML 1.1 a bare `on:` is read as the boolean True, so accept both.
    data = yaml.safe_load(WORKFLOW.read_text())
    triggers = data.get("on", data.get(True))
    return data, triggers


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class WorkflowStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.triggers = _load_workflow()

    def test_file_exists(self):
        self.assertTrue(WORKFLOW.exists())

    def test_triggers_cover_main_and_feature_branches(self):
        push = (self.triggers or {}).get("push", {})
        branches = push.get("branches", [])
        self.assertIn("main", branches)
        self.assertTrue(any(b.startswith("feat/") for b in branches),
                        f"feat/* trigger missing from push.branches: {branches}")
        self.assertTrue(any(b.startswith("fix/") for b in branches),
                        f"fix/* trigger missing from push.branches: {branches}")

    def test_pull_request_lane_exists(self):
        self.assertIn("pull_request", self.triggers or {},
                      "pull_request lane missing (needed for PR artifacts)")

    def test_release_step_gated_on_a_resolved_tag(self):
        steps = self.data["jobs"]["build-and-release"]["steps"]
        rel = next((s for s in steps if s.get("name") == "Create Release"), None)
        self.assertIsNotNone(rel, "no 'Create Release' step")
        cond = rel.get("if", "")
        # The release must only fire when a tag was resolved (i.e. not on PRs).
        self.assertIn("steps.tag.outputs.tag", cond,
                      f"Create Release not gated on the resolved tag: {cond!r}")

    def test_prerelease_flag_set_for_pre_tags(self):
        steps = self.data["jobs"]["build-and-release"]["steps"]
        rel = next(s for s in steps if s.get("name") == "Create Release")
        # A real prerelease must pass --prerelease to `gh release create`,
        # otherwise GitHub shows it as a stable release.
        self.assertIn("--prerelease", rel["run"],
                      "Create Release does not pass --prerelease for -pre.N tags")

    def test_version_resolver_referenced(self):
        steps = self.data["jobs"]["build-and-release"]["steps"]
        tagstep = next(s for s in steps if s.get("id") == "tag")
        self.assertIn("scripts/version.py", tagstep["run"],
                      "Resolve release tag step does not call scripts/version.py")

    def test_uses_gh_for_release(self):
        steps = self.data["jobs"]["build-and-release"]["steps"]
        rel = next(s for s in steps if s.get("name") == "Create Release")
        self.assertIn("gh release create", rel["run"])

    def test_release_gates_on_the_grim_asset(self):
        # Regression guard (run #47256139856): the grim helper was built and
        # uploaded by build-grim, but `gh run download` in build-and-release
        # resolved to the wrong/empty artifact and the release shipped WITHOUT
        # the asset (silent `|| true`). The release job must now (a) pull the
        # grim artifact in via `actions/download-artifact` (the standard
        # cross-job transfer) and (b) fail hard if it ends up missing —
        # never ship a plugin with nothing to download.
        #
        # `needs` must stay a plain scalar (or list) so GitHub's workflow
        # schema validator accepts the file.
        needs = self.data["jobs"]["build-and-release"]["needs"]
        needs_list = needs if isinstance(needs, list) else [needs]
        self.assertIn("build-grim", needs_list,
                      "build-and-release must `needs` build-grim")

        steps = self.data["jobs"]["build-and-release"]["steps"]
        # (a) The standard cross-job transfer must be present (now used to
        # BUNDLE the grim into the zip, plus still keep the asset for upload).
        dl = next((s for s in steps if s.get("name") == "Download grim artifact"), None)
        self.assertIsNotNone(dl, "no 'Download grim artifact' step in build-and-release")
        self.assertIn("actions/download-artifact", dl.get("uses", ""),
                      "Download grim artifact must use actions/download-artifact")
        self.assertEqual(dl["with"]["name"], "grim-linux-x86_64",
                         "must download the artifact named 'grim-linux-x86_64'")

        # (b) A guard must hard-fail (not warn) when the asset is absent, so we
        # never ship a release without the grim asset (still uploaded alongside
        # the copy bundled inside the zip).
        guard = next(s for s in steps if s.get("name") == "Verify grim asset present")
        self.assertIn("grim-linux-x86_64.tar.gz", guard["run"],
                      "guard must reference the grim asset filename")
        self.assertIn("exit 1", guard["run"],
                      "guard must hard-fail if the grim asset is missing")

        # (c) The package step must pass --bin-dir so the grim is bundled into
        # the zip (the reliable path on the Deck, where the downloader is broken).
        pkg = next(s for s in steps if s.get("name") == "Package plugin")
        self.assertIn("--bin-dir", pkg["run"],
                      "Package plugin must bundle the grim via --bin-dir")

    def test_asset_named_after_release_tag(self):
        # The shipped asset must be named after the RELEASE TAG so a prerelease
        # reads deckcast-0.1.0-pre.1.zip and the stable reads
        # deckcast-0.1.0.zip (they must not collide).  The Create Release step
        # copies the base-named zip to the tag-named one before attaching.
        steps = self.data["jobs"]["build-and-release"]["steps"]
        rel = next(s for s in steps if s.get("name") == "Create Release")
        self.assertIn("deckcast-${TAG}.zip", rel["run"],
                      "Create Release does not name the asset after the release tag")
        self.assertIn("cp ", rel["run"],
                      "Create Release should copy the base-named zip to the tag-named one")


if __name__ == "__main__":
    unittest.main()
