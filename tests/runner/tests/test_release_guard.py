"""Guards for the debug-only sitemap-age seam.

The E2E scenarios force the cached sitemap's age through
``e2eSitemapAgeOffsetSeconds``, but the seam must not reach a release build or
the app's shipped settings. These tests pin both sides:

- the source of the release path returns a constant zero, performs no property
  read and no offset arithmetic, and the property is not declared in
  ``resources/settings/settings.xml``;
- a compiled release PRG cannot contain the property name or the debug trace
  prefix, because ``build_prg(release=True)`` scans the binary it produced.

The PRG cases run against a fake ``monkeyc``, so they need no SDK.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from e2e import build as build_module
from e2e.build import (
    BuildError,
    assert_release_prg_is_clean,
    build_prg,
)
from e2e.paths import repo_root
from e2e.sdk import SdkLayout
from e2e.settings import HARNESS_ONLY_PROPERTIES

PROPERTY = "e2eSitemapAgeOffsetSeconds"
INSTANT = "e2eInstantTransitions"
SITEMAP_STORE = (
    repo_root() / "source" / "main" / "data" / "storage" / "SitemapStore.mc"
)
APP_SETTINGS_SOURCE = (
    repo_root() / "source" / "main" / "infrastructure" / "settings" / "AppSettings.mc"
)
APP_SETTINGS = repo_root() / "resources" / "settings" / "settings.xml"


def _function_body(source: str, qualifier: str, name: str) -> str:
    """The body of one ``(:qualifier) static function name`` in Monkey C.

    A declaration can carry several annotation lines (``(:debug)`` and
    ``(:typecheck(...))``), so the qualifier is matched against the contiguous
    annotation block immediately above the declaration, not against any earlier
    function with the same name.
    """
    lines = source.splitlines()
    for line_index, line in enumerate(lines):
        if f"static function {name}(" not in line:
            continue
        annotations = []
        cursor = line_index - 1
        while cursor >= 0:
            stripped = lines[cursor].strip()
            if stripped.startswith("(:"):
                annotations.append(stripped)
                cursor -= 1
                continue
            if not stripped:
                cursor -= 1
                continue
            break
        if f"(:{qualifier})" not in annotations:
            continue
        marker = sum(len(entry) + 1 for entry in lines[:line_index])
        opening = source.find("{", marker)
        depth = 0
        for index in range(opening, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    return source[opening + 1 : index]
        raise AssertionError(f"unbalanced body for (:{qualifier}) {name}")
    raise AssertionError(f"no (:{qualifier}) {name} found in {SITEMAP_STORE}")


def test_the_age_offset_is_harness_only() -> None:
    assert PROPERTY in HARNESS_ONLY_PROPERTIES
    assert HARNESS_ONLY_PROPERTIES[PROPERTY] is int

    assert APP_SETTINGS.is_file()
    assert PROPERTY not in APP_SETTINGS.read_text(encoding="utf-8")
    # Nothing in the app's shipped resources may declare it: settings.xml is
    # what surfaces properties in Garmin's app settings.
    for path in (repo_root() / "resources").rglob("*.xml"):
        assert PROPERTY not in path.read_text(encoding="utf-8"), path


def test_the_property_is_read_only_by_the_debug_arm() -> None:
    source = SITEMAP_STORE.read_text(encoding="utf-8")
    debug_body = _function_body(source, "debug", "sitemapAgeOffsetSeconds")
    literal = f'"{PROPERTY}"'
    assert literal in debug_body
    # One string literal in the source, in the debug arm only. The name also
    # appears in prose comments, which do not reach a compiled PRG.
    assert source.count(literal) == 1


def test_the_release_offset_returns_zero_without_a_property_read() -> None:
    source = SITEMAP_STORE.read_text(encoding="utf-8")
    release_body = _function_body(source, "release", "sitemapAgeOffsetSeconds")
    assert re.search(r"return\s+0\s*;", release_body)
    assert "Properties" not in release_body
    assert PROPERTY not in release_body


def test_the_release_age_path_performs_no_offset_arithmetic() -> None:
    source = SITEMAP_STORE.read_text(encoding="utf-8")

    effective = _function_body(source, "release", "effectiveSitemapAgeSeconds")
    assert "sitemapAgeOffsetSeconds" not in effective
    assert "+" not in effective

    fresh = _function_body(source, "release", "isSitemapAgeFresh")
    assert "sitemapAgeOffsetSeconds" not in fresh
    assert "+" not in fresh


def test_the_pure_age_helpers_are_debug_only() -> None:
    """Release keeps no offset arithmetic at all, not even dead helpers."""
    source = SITEMAP_STORE.read_text(encoding="utf-8")
    for name in ("applySitemapAgeOffset", "isAgeWithinExpiry"):
        prefix = source[: source.index(f"public static function {name}(")]
        annotations = [
            line.strip()
            for line in prefix.splitlines()[-4:]
            if line.strip().startswith("(:")
        ]
        assert "(:debug)" in annotations, f"{name} must be (:debug)"
        assert "(:release)" not in annotations


def test_the_release_prg_scan_rejects_the_property_name(tmp_path: Path) -> None:
    prg = tmp_path / "app.prg"
    prg.write_bytes(b"PRG" + PROPERTY.encode("utf-8"))
    with pytest.raises(BuildError) as error:
        assert_release_prg_is_clean(prg)
    assert PROPERTY in str(error.value)


# ---------------------------------------------------------------------------
# the E2E-only instant-transition seam (#446)
# ---------------------------------------------------------------------------


def test_the_instant_transition_flag_is_harness_only() -> None:
    assert INSTANT in HARNESS_ONLY_PROPERTIES
    assert HARNESS_ONLY_PROPERTIES[INSTANT] is bool

    assert APP_SETTINGS.is_file()
    assert INSTANT not in APP_SETTINGS.read_text(encoding="utf-8")
    for path in (repo_root() / "resources").rglob("*.xml"):
        assert INSTANT not in path.read_text(encoding="utf-8"), path


def test_the_instant_flag_is_read_only_by_the_debug_arm() -> None:
    source = APP_SETTINGS_SOURCE.read_text(encoding="utf-8")
    debug_body = _function_body(source, "debug", "readInstantViewTransitions")
    literal = f'"{INSTANT}"'
    assert literal in debug_body
    assert source.count(literal) == 1, "the name may appear in the debug arm only"

    release_body = _function_body(source, "release", "readInstantViewTransitions")
    assert re.search(r"return\s+false\s*;", release_body)
    assert "Properties" not in release_body
    assert INSTANT not in release_body


def test_the_release_prg_scan_rejects_the_instant_flag(tmp_path: Path) -> None:
    prg = tmp_path / "app.prg"
    prg.write_bytes(b"PRG" + INSTANT.encode("utf-8"))
    with pytest.raises(BuildError) as error:
        assert_release_prg_is_clean(prg)
    assert INSTANT in str(error.value)


def test_the_release_prg_scan_rejects_e2e_trace_text(tmp_path: Path) -> None:
    prg = tmp_path / "app.prg"
    prg.write_bytes(b"PRG E2E:ERROR;kind=critical")
    with pytest.raises(BuildError) as error:
        assert_release_prg_is_clean(prg)
    assert "E2E:" in str(error.value)


def test_the_release_prg_scan_accepts_a_clean_binary(tmp_path: Path) -> None:
    prg = tmp_path / "app.prg"
    prg.write_bytes(b"PRG")
    assert_release_prg_is_clean(prg)


# ---------------------------------------------------------------------------
# build_prg(release=True) runs the scan on the binary it just produced
# ---------------------------------------------------------------------------


class _Completed:
    returncode = 0
    stdout = ""
    stderr = ""


def _layout(tmp_path: Path) -> SdkLayout:
    monkeyc = tmp_path / "sdk" / "linux" / "bin" / "monkeyc"
    monkeyc.parent.mkdir(parents=True)
    monkeyc.write_text("#!/bin/sh\n", encoding="utf-8")
    jungle = tmp_path / "monkey.jungle"
    jungle.write_text("base.resourcePath = resources\n", encoding="utf-8")
    return SdkLayout(
        root=tmp_path / "sdk",
        version="9.3.0",
        version_file=tmp_path / "sdk" / "version.txt",
        monkeyc=monkeyc,
        monkeydo=None,
        simulator=None,
    )


def _fake_monkeyc(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    def fake_run(command, **kwargs):  # noqa: ANN001 - subprocess signature
        output = Path(command[command.index("-o") + 1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(payload)
        return _Completed()

    monkeypatch.setattr(build_module.subprocess, "run", fake_run)


def test_build_prg_scans_the_release_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_monkeyc(monkeypatch, b"PRG" + PROPERTY.encode("utf-8"))
    with pytest.raises(BuildError) as error:
        build_prg(
            _layout(tmp_path),
            "fenix7",
            tmp_path / "out",
            jungle=tmp_path / "monkey.jungle",
            release=True,
        )
    assert "debug-only text" in str(error.value)


def test_build_prg_accepts_a_clean_release_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_monkeyc(monkeypatch, b"PRG")
    result = build_prg(
        _layout(tmp_path),
        "fenix7",
        tmp_path / "out",
        jungle=tmp_path / "monkey.jungle",
        release=True,
    )
    assert result.prg.is_file()
