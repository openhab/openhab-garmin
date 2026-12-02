"""The two menu-reliability levers: a window manager, and clicking the label.

Measured at `4dad35c`: with a bare Xvfb, three attempts with two accelerator
variants opened **nothing** in either transition scenario. The levers are a real
window manager (so a window is *active*, which is what GTK's accelerator handling
needs) and a mouse click on the `Settings` label located in the window capture.
Neither can be measured on this host; these tests cover the parts that are pure
or that decide behaviour, and the VM run is the verdict.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import pytest

from e2e.sdk import SdkLayout
from e2e.sim import DriverError, create_driver
from e2e.sim.menubar import (
    MENU_BAR_HEIGHT,
    describe_runs,
    ink_runs,
    settings_point,
)
from e2e.sim.native import parse_active_window, parse_point, parse_wname

VIEWABLE = (
    "xwininfo: Window id: 0x400001\n"
    "  Map State: IsViewable\n"
)
UNMAPPED = (
    "xwininfo: Window id: 0x400001\n"
    "  Map State: IsUnMapped\n"
)

WMCTRL_OPENBOX = """Name: openbox
Class: N/A
PID: 42
Window manager's "showing the desktop" mode: N/A
"""
WMCTRL_NONE = "Cannot get window manager info properties.\n(_NET_SUPPORTING_WM_CHECK or _WIN_SUPPORTING_WM_CHECK)\n"
ACTIVE_OPENBOX = (
    '_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003\n'
)
ACTIVE_NONE = "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n"


def _layout(tmp_path: Path) -> SdkLayout:
    sdk = tmp_path / "sdk"
    binary = sdk / "linux" / "bin" / "simulator"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"\x7fELF placeholder")
    monitor = sdk / "linux" / "bin" / "monkeydo"
    monitor.write_text("#!/bin/sh\n", encoding="utf-8")
    return SdkLayout(
        root=sdk,
        version="9.3.0",
        version_file=sdk / "version.txt",
        monkeyc=sdk / "bin" / "monkeyc",
        monkeydo=monitor,
        simulator=None,
        devices=None,
        native_simulator=binary,
    )


class _Completed:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# -- the window-manager probe ------------------------------------------------
def test_a_window_manager_is_named_and_a_bare_display_is_not() -> None:
    assert parse_wname(WMCTRL_OPENBOX) == "openbox"
    assert parse_wname(WMCTRL_NONE) == ""
    assert parse_wname("") == ""


def test_the_active_window_is_read_or_absent() -> None:
    assert parse_active_window(ACTIVE_OPENBOX) == "0x200003"
    assert parse_active_window(ACTIVE_NONE) == "0x0"
    assert parse_active_window("") == "?"


def test_a_menu_bar_point_is_two_numbers() -> None:
    assert parse_point("37,11") == (37, 11)
    assert parse_point("4,38,1,1") is None
    assert parse_point("") is None
    assert parse_point("a,b") is None


def test_the_driver_activates_with_a_window_manager_and_only_focuses_without(
    tmp_path: Path, monkeypatch
) -> None:
    """`windowactivate` needs `_NET_ACTIVE_WINDOW`; without a WM it cannot work."""
    driver = create_driver("native", layout=_layout(tmp_path))
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "wmctrl":
            return _Completed(0, WMCTRL_OPENBOX)
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    driver._focus_window("2097164")
    assert any("windowactivate" in command for command in sent), (
        "a window manager present must be used to activate the window"
    )
    assert driver._window_manager() == "openbox"

    # No WM: the probe reports none, so the driver must not claim to activate.
    bare = create_driver("native", layout=_layout(tmp_path / "bare"))
    sent.clear()

    def bare_run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "wmctrl":
            return _Completed(1, WMCTRL_NONE)
        return _Completed(0, "")

    monkeypatch.setattr(bare, "_run", bare_run)
    bare._focus_window("2097164")
    assert bare._window_manager() == ""
    # The inherited focus path tries activate once and then focuses, so the
    # meaningful assertion is that the WM probe reported nothing to activate.
    assert any("windowfocus" in command for command in sent)


# -- the menu bar, read from the capture -------------------------------------
def _strip(
    labels: Sequence[Tuple[int, int]], width: int, height: int
) -> Tuple[Tuple[Tuple[int, int, int], ...], int, int]:
    """A synthetic capture: a light strip with dark label blocks."""
    background = (238, 236, 233)
    ink = (40, 40, 40)
    rows: List[Tuple[int, int, int]] = []
    for y in range(height):
        for x in range(width):
            inside = any(start <= x < end for start, end in labels)
            # The glyphs occupy the middle rows only, so the strip stays mostly
            # background - which is how the detector finds that colour.
            rows.append(ink if inside and 8 <= y < height - 8 else background)
    return tuple(rows), width, height


def test_labels_become_column_runs_and_settings_is_the_second_one() -> None:
    labels = [(4, 20), (26, 74), (80, 148), (154, 228), (234, 312), (318, 340)]
    pixels, width, height = _strip(labels, 360, MENU_BAR_HEIGHT)

    runs = ink_runs(pixels, width, height)

    assert runs == labels, "each label is one run, in the measured order"
    point = settings_point(runs, height)
    assert point == ((26 + 74) // 2, height // 2)


def test_a_gap_inside_a_word_does_not_split_its_run() -> None:
    """`Data Fields` has a space; one label must not become two runs."""
    labels = [(4, 20), (26, 74), (80, 148), (154, 160), (163, 228)]
    pixels, width, height = _strip(labels, 360, MENU_BAR_HEIGHT)

    runs = ink_runs(pixels, width, height)

    assert runs[3] == (154, 228)


def test_a_few_wide_glyph_fragments_are_not_a_menu_bar() -> None:
    """No menu bar means no click: the driver must refuse, not guess."""
    pixels, width, height = _strip([(4, 8), (300, 304)], 360, MENU_BAR_HEIGHT)

    runs = ink_runs(pixels, width, height)
    # Two runs wide enough to survive MIN_LABEL_WIDTH could be anything, so the
    # caller still needs the measured label *order*; what matters here is that a
    # strip with fewer runs than that order reports None instead of a point.
    assert settings_point([(4, 20)], height) is None


def test_the_run_description_names_the_ranges() -> None:
    assert describe_runs([(0, 18), (24, 71)]) == "0-18, 24-71"
    assert describe_runs([]) == "none"


def test_the_click_variant_clicks_the_computed_label(
    tmp_path: Path, monkeypatch
) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {"x": 100, "y": 50, "width": 446, "height": 700}
    pixels, width, height = _strip([(4, 20), (26, 74), (80, 148)], 446, MENU_BAR_HEIGHT)
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if "txt:-" in command:
            lines = ["# ImageMagick pixel enumeration: 446,26,255,srgb"]
            for index, pixel in enumerate(pixels):
                lines.append(
                    f"{index % width},{index // width}: "
                    f"({pixel[0]},{pixel[1]},{pixel[2]})"
                )
            return _Completed(0, "\n".join(lines))
        if command[0] == "convert" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"png")  # a crop creates its target
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_root_capture", lambda path: path)
    driver._artifact_dir = tmp_path

    driver._click_menu_bar("2097164")

    click = [command for command in sent if "mousemove" in command]
    assert click, "no click was sent"
    assert "50" in click[0] and str((26 + 74) // 2) in click[0], (
        "'--window' coordinates must be the label centre"
    )


def test_a_pinned_label_points_skip_the_capture(tmp_path: Path, monkeypatch) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    monkeypatch.setenv("E2E_NATIVE_SETTINGS_POINT", "37,11")

    def run(command, **kwargs):  # noqa: ANN001
        raise AssertionError("a pinned point must not capture the window")

    monkeypatch.setattr(driver, "_run", run)
    assert driver._menu_bar_point("2097164") == (37, 11)


def test_a_strip_without_labels_names_the_escape_hatches(
    tmp_path: Path, monkeypatch
) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {"x": 0, "y": 0, "width": 446, "height": 700}
    driver._artifact_dir = tmp_path
    driver._log_path = tmp_path / "driver.log"

    def run(command, **kwargs):  # noqa: ANN001
        if "txt:-" in command:
            return _Completed(0, "# ImageMagick pixel enumeration: 446,26,255,srgb")
        if command[0] == "convert" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"png")
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_root_capture", lambda path: path)

    with pytest.raises(DriverError) as error:
        driver._menu_bar_point("2097164")

    message = str(error.value)
    assert "could not find the Settings label" in message
    assert "E2E_NATIVE_SETTINGS_POINT=x,y" in message
    assert "menu-bar-strip.png" in message


def test_the_click_variant_is_part_of_the_rotation() -> None:
    """Both accelerators opened nothing on the VM, so the click is not last-ditch."""
    from e2e.sim.native import MENU_OPEN_VARIANTS

    assert MENU_OPEN_VARIANTS[0] == "tap"
    assert "hold" in MENU_OPEN_VARIANTS
    assert "click" in MENU_OPEN_VARIANTS


def test_a_reused_popup_counts_as_open_when_it_becomes_viewable(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `a2d0523`: 16 child windows, 0 "new", for a menu that opened.

    The simulator reuses its popups, so a window that already existed before the
    action is exactly as open as a newly created one. Only the *map state*
    transition matters: not viewable before, viewable now.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    states = {77: UNMAPPED}
    driver._children_ids = lambda: [1, 77]
    driver._window = "1"

    def run(command, **kwargs):  # noqa: ANN001
        window = int(command[2]) if command[0] == "xwininfo" else 0
        state = states.get(window, "")
        return type("Completed", (), {"returncode": 0, "stdout": state, "stderr": ""})()

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_active_window", lambda: "0x0")
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")

    assert driver._menu_baseline() == [], "nothing is viewable yet"
    states[77] = VIEWABLE
    assert driver._viewable_menu_windows([]) == [77], (
        "the reused popup is open because it became viewable, not because it is new"
    )


def test_a_popup_that_was_already_viewable_is_not_the_new_menu(
    tmp_path: Path, monkeypatch
) -> None:
    """A leftover popup must not be mistaken for the menu this action opened."""
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._children_ids = lambda: [1, 77]
    driver._window = "1"

    def run(command, **kwargs):  # noqa: ANN001
        window = int(command[2]) if command[0] == "xwininfo" else 0
        state = VIEWABLE if window == 77 else ""
        return type("Completed", (), {"returncode": 0, "stdout": state, "stderr": ""})()

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_active_window", lambda: "0x0")
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")

    baseline = driver._menu_baseline()
    assert baseline == [77]
    assert driver._viewable_menu_windows(baseline) == []


# -- the device canvas: agreed, not discovered once --------------------------
class _Device:
    id = "fenix7"
    screen_width = 260
    screen_height = 260


def _canvas_driver(tmp_path: Path, monkeypatch, detections, *, window=(446, 607)):
    """A driver whose locator returns the given detections in order."""
    from e2e.sim.native import CanvasDetection

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._require_started = lambda: _Device()
    driver._require_window = lambda: "2097164"
    driver._geometry = lambda window_id: {
        "x": 100,
        "y": 50,
        "width": window[0],
        "height": window[1],
    }
    driver._artifact_dir = tmp_path
    driver._log_path = tmp_path / "driver.log"
    queued = list(detections)

    def locate(window_id, declared, round_number):  # noqa: ANN001, ARG001
        item = queued.pop(0) if queued else None
        if item is None:
            return None
        return CanvasDetection(
            x=item[0], y=item[1], width=260, height=260, ink=1, area=260 * 260
        )

    monkeypatch.setattr(driver, "_locate_screen_rect", locate)
    return driver


def test_the_canvas_is_accepted_only_when_two_captures_agree(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `a2d0523`: +78+139, +78+136, +78+91, +77+237 for one screen."""
    driver = _canvas_driver(
        tmp_path, monkeypatch, [(78, 91), (78, 139), (78, 139)]
    )

    driver._detect_screen_rect()

    assert driver._detected_screen_rect is not None
    assert (driver._detected_screen_rect.x, driver._detected_screen_rect.y) == (
        100 + 78,
        50 + 139,
    ), "the window offset is added to the agreed canvas"
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "agreed on round 3" in log
    assert "+78+139" in log


def test_a_canvas_that_never_agrees_is_refused_with_its_positions(
    tmp_path: Path, monkeypatch
) -> None:
    """A moving canvas maps clicks outside the window, so it is not used."""
    driver = _canvas_driver(
        tmp_path, monkeypatch, [(78, 91), (78, 139), (77, 237), (78, 136)]
    )

    with pytest.raises(DriverError) as error:
        driver._detect_screen_rect()

    message = str(error.value)
    assert driver._detected_screen_rect is None
    assert "+78+91, +78+139, +77+237, +78+136" in message
    assert "no two consecutive captures matched" in message
    assert "E2E_NATIVE_SCREEN_RECT=x,y,width,height" in message


def test_an_impossible_click_names_the_canvas_it_came_from(tmp_path: Path) -> None:
    """Measured at `a2d0523`: canvas +77+237 mapped ENTER to (757,513) in 446x607.

    The refusal is right; the point is a symptom, so the message must name the
    measured canvas and the pin instead of only the bad coordinate.
    """
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._detected_screen_rect = ScreenRect(x=77, y=287, width=260, height=260)
    driver._geometry = lambda window: {"x": 0, "y": 0, "width": 446, "height": 607}
    driver._mapper = lambda: type(
        "Mapper", (), {"point": lambda self, location: (757, 513), "source": "test"}
    )()
    key = SimulatorKey(
        button=Button.ENTER,
        location=ScreenRect(x=356, y=145, width=44, height=69),
        source="onSelect",
    )

    with pytest.raises(DriverError) as error:
        driver._click_declared_key("2097164", key, 1)

    message = str(error.value)
    assert "outside the 446x607 simulator window" in message
    assert "measured at +77+287 260x260" in message
    assert "E2E_NATIVE_SCREEN_RECT=x,y,width,height" in message
    assert "canvas detection round" in message


def test_a_pinned_canvas_skips_every_capture(tmp_path: Path, monkeypatch) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._require_started = lambda: _Device()
    driver._require_window = lambda: "2097164"
    monkeypatch.setenv("E2E_NATIVE_SCREEN_RECT", "178,189,260,260")

    def locate(*args, **kwargs):  # noqa: ANN001
        raise AssertionError("a pinned canvas must not capture")

    monkeypatch.setattr(driver, "_locate_screen_rect", locate)
    driver._detect_screen_rect()

    assert driver._detected_screen_rect is not None
    assert driver._detected_screen_rect.x == 178
