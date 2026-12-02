"""No harness module may reference a name it has not bound.

Measured at `42ff821`: every native scenario died at launch with
``unexpected NameError: name 'ENV_KEY_PREFIX' is not defined``. The name was used
in a press-refusal message and never imported, and 1036 passing tests did not see
it because the branch is only reached when that message is built. A rule that is
checked beats one that is remembered, so this is the guard.

Only undefined names fail the suite: pyflakes also reports unused imports, which
are a style question the project has not made a rule.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

RUNNER_ROOT = Path(__file__).resolve().parents[1]


def test_no_harness_module_references_an_undefined_name() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "pyflakes", "e2e"],
        cwd=RUNNER_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode in (0, 1), (
        f"pyflakes could not run: exit {completed.returncode}\n{completed.stderr}"
    )
    undefined = [
        line
        for line in completed.stdout.splitlines()
        if "undefined name" in line
    ]
    assert not undefined, (
        "a module uses a name it never bound, which fails at the moment that line "
        "runs (and only then):\n  " + "\n  ".join(undefined)
    )
