"""
scripts/version.py — resolve the release version for a given push.

Two release lanes (Model A, confirmed with the maintainer):

  * Push/merge to MAIN   -> a STABLE release.  The version is read verbatim
                            from package.json (maintainer bumps it in a commit).
  * Push to feat/* or fix/* -> a PRERELEASE of that base version:
                            "<base>-pre.<N>" where N is auto-incremented.

The tricky part is N: it must be (highest existing pre.N for this base) + 1,
but ONLY across prereleases that this script is going to *create or see*.
We do NOT do the GitHub call here (so this is unit-testable offline); the
workflow reads existing tags with `gh release list` and passes them in.

Usage (from the workflow):
    python scripts/version.py stable  --base 0.1.0
    python scripts/version.py pre     --base 0.2.0 --existing 0.2.0-pre.1 0.2.0-pre.2

Each prints the tag (e.g. "v0.1.0" or "v0.2.0-pre.3") on stdout, one per line,
and exits non-zero on invalid input.  No network, no gh, no side effects.
"""

from __future__ import annotations

import argparse
import re
import sys

# Canonical stable semver: X.Y.Z  (no prerelease, no build metadata).
_STABLE_RE = re.compile(r"^\d+\.\d+\.\d+$")
# A prerelease of THIS base: <base>-pre.<N>
_PRE_RE_TMPL = r"^{base}-pre\.(\d+)$"


def _fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def is_stable(base: str) -> bool:
    return bool(_STABLE_RE.match(base))


def stable_tag(base: str) -> str:
    """Stable lane: '0.1.0' -> 'v0.1.0'."""
    if not is_stable(base):
        _fail(f"stable lane requires a plain X.Y.Z base, got {base!r}")
    return f"v{base}"


def pre_tag(base: str, existing_tags: list[str]) -> str:
    """Prerelease lane: '0.2.0' + existing ['v0.2.0-pre.1','v0.2.0-pre.2']
    -> 'v0.2.0-pre.3'.  Existing tags may be given with or without the 'v'
    prefix; both forms are accepted.  Only tags that are a prerelease of THIS
    base (exactly '<base>-pre.<N>') count toward N.
    """
    if not is_stable(base):
        _fail(f"pre lane requires a plain X.Y.Z base, got {base!r}")
    pat = re.compile(_PRE_RE_TMPL.format(base=re.escape(base)))
    highest = 0
    for raw in existing_tags or []:
        t = raw
        if t.startswith("v"):
            t = t[1:]
        m = pat.match(t)
        if m:
            highest = max(highest, int(m.group(1)))
    return f"v{base}-pre.{highest + 1}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("lane", choices=["stable", "pre"], help="Which release lane to resolve for.")
    p.add_argument("--base", required=True, help="Base version from package.json, e.g. 0.2.0")
    p.add_argument(
        "--existing",
        nargs="*",
        default=[],
        help=(
            "Existing release tag names (from `gh release list`), for the "
            "pre lane to pick the next -pre.N.  Ignored for the stable lane."
        ),
    )
    args = p.parse_args(argv)

    if args.lane == "stable":
        print(stable_tag(args.base))
    else:
        print(pre_tag(args.base, args.existing))
    return 0


if __name__ == "__main__":
    sys.exit(main())
