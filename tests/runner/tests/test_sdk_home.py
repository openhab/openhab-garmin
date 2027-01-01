"""Guards for the CI SDK home.

``$HOME/.Garmin/ConnectIQ`` is where ``.github/scripts/monkeyc-build`` downloads
the pinned SDK, so it may hold downloaded SDKs and nothing from the checkout
except the reduced device definitions. Two files keep it that way, and both are
asserted here without Docker and without an SDK:

- ``.github/scripts/monkeyc-build`` copies only ``Devices`` into that home. A
  committed ``Sdks/<archive>/bin/default.jungle`` would otherwise be merged
  next to the real SDK's generated jungle, and would become a phantom
  candidate for the ``connectiq-sdk-*`` lookup in ``tests/unit/run``.
- ``.gitignore`` refuses everything else under ``.github/ConnectIQ/`` so such a
  fragment cannot be committed in the first place, while ``Devices/`` and
  ``NOTICE`` stay tracked.

The ignore rules are evaluated with ``git check-ignore --no-index`` against
this checkout: it uses git's own matcher (anchoring, negation, directory
patterns) instead of a re-implementation, needs no temporary repository, and
``--no-index`` also answers for paths that are already tracked.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from e2e.paths import repo_root

BUILD_SCRIPT = repo_root() / ".github" / "scripts" / "monkeyc-build"

VENDORED_SDK_FILE = (
    ".github/ConnectIQ/Sdks/connectiq-sdk-lin-9.3.0-2026-10-20-95888f262"
    "/bin/default.jungle"
)
LICENSED_FONT = ".github/ConnectIQ/Fonts/FNT_SYSTEM_REGULAR.cft"
TRACKED = [
    ".github/ConnectIQ/Devices/fenix847mm/compiler.json",
    ".github/ConnectIQ/NOTICE",
]

needs_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git is required to evaluate .gitignore",
)


def _ignored(*paths: str) -> set[str]:
    """The subset of ``paths`` that ``.gitignore`` ignores."""
    assert paths
    # -z keeps git from quoting the paths and keeps the stdin list NUL-separated,
    # so Windows text-mode line translation cannot corrupt what git matches.
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-z", "--stdin"],
        cwd=repo_root(),
        input="\0".join(paths) + "\0",
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        pytest.skip(f"cannot evaluate .gitignore here: {result.stderr.strip()}")
    return {entry for entry in result.stdout.split("\0") if entry}


def test_the_ci_home_receives_only_the_device_definitions() -> None:
    script = BUILD_SCRIPT.read_text(encoding="utf-8")

    assert 'cp -r .github/ConnectIQ/Devices "$HOME/.Garmin/ConnectIQ/"' in script
    # The narrow copy is what keeps a repository fragment out of the SDK home;
    # copying the whole directory is the injection path this guards.
    assert 'cp -r .github/ConnectIQ "$HOME/.Garmin/"' not in script
    # ... and the reason it matters: the download target shares that home.
    assert 'SDK_ROOT="$HOME/.Garmin/ConnectIQ/Sdks/$SDK_ARCHIVE"' in script


@needs_git
def test_a_vendored_sdk_tree_cannot_be_committed() -> None:
    assert _ignored(VENDORED_SDK_FILE) == {VENDORED_SDK_FILE}


@needs_git
def test_the_licensed_font_pack_cannot_be_committed() -> None:
    """Fonts/ lives in the same Connect IQ home and is not redistributable."""
    assert _ignored(LICENSED_FONT) == {LICENSED_FONT}


@needs_git
def test_the_device_definitions_and_the_notice_stay_tracked() -> None:
    assert _ignored(*TRACKED) == set()
