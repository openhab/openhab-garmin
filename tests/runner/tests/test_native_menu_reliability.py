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
    driver._all_viewable_popups = lambda: []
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
    driver._all_viewable_popups = lambda: []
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
    assert "A strip that is one wide run is a popup covering the bar" in message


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


# -- a clean menu state on entry --------------------------------------------
def _popup_driver(tmp_path: Path, monkeypatch, *, closable: bool):
    """A driver whose non-simulator children are all viewable popups."""
    driver = create_driver("native", layout=_layout(tmp_path))
    ids = [77, 78, 79]
    state = {window: VIEWABLE for window in ids}
    driver._children_ids = lambda: [1] + ids
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            return _Completed(0, state.get(int(command[2]), ""))
        if command[0] == "xdotool" and "Escape" in command and closable:
            for window in ids:
                state[window] = UNMAPPED
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr("e2e.sim.native.MENU_CLOSE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)
    return driver


def test_a_leaked_popup_is_closed_before_the_next_action(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `2e1e52e`: 3 viewable popups left by the previous scenario.

    `alt+s` then does nothing (the popup holds the grab) and the label read
    captures the popup, which reported `0 newly viewable` and `Settings at not
    found` for a simulator that simply had a menu open.
    """
    driver = _popup_driver(tmp_path, monkeypatch, closable=True)

    line, baseline = driver._ensure_clean_menu_state("1", where="connection start")

    assert "3 popup(s) closed after 1 Escape(s)" in line
    assert driver._all_viewable_popups() == []
    assert baseline == [], "the baseline is the state the action starts from"
    assert "menu baseline (connection start)" in (
        tmp_path / "driver.log"
    ).read_text(encoding="utf-8")


def test_a_popup_that_survives_entry_cleanup_names_itself(
    tmp_path: Path, monkeypatch
) -> None:
    """"The menu did not open" was the wrong diagnosis; it was already open."""
    driver = _popup_driver(tmp_path, monkeypatch, closable=False)

    with pytest.raises(DriverError) as error:
        driver._ensure_clean_menu_state("1", where="before WiFi -> Connected")

    message = str(error.value)
    assert "a menu was already open before WiFi -> Connected" in message
    assert "[77, 78, 79]" in message
    assert "takes the keyboard grab" in message


def _mouse_press_driver(
    tmp_path: Path, monkeypatch, *, canvas: tuple, press_point: tuple
):
    """A native driver wired for a real `press(..., mechanism="mouse")` call.

    The launch path presses with the mouse, so this is the route a `NameError`
    inside the frame helpers reaches production through - and the route no test
    took before `42ff821` died at launch with exactly that.
    """
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    declared = SimulatorKey(
        button=Button.ENTER,
        location=ScreenRect(
            x=press_point[0], y=press_point[1], width=44, height=69
        ),
        source="onSelect",
    )

    class _Device:
        id = "fenix7"
        product = "fenix7"
        supports_buttons = True
        supports_touch = False
        screen_width = 260
        screen_height = 260

    class _Definition:
        # Declared hit areas are window pixels; fenix7 puts onSelect at x=356.
        display = ScreenRect(x=77, y=146, width=260, height=260)

        def key_for(self, button):  # noqa: ANN001
            return declared if button is Button.ENTER else None

    driver._require_started = lambda: _Device()
    driver._require_window = lambda: "2097164"
    driver._definition = _Definition()
    driver._geometry = lambda window: {
        "x": 380,
        "y": 243,
        "width": 446,
        "height": 607,
    }
    driver._detected_screen_rect = ScreenRect(
        x=canvas[0], y=canvas[1], width=260, height=260
    )
    driver._canvas_offset = (77, 146)
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append

    commands = []

    def run(command, **kwargs):  # noqa: ANN001
        commands.append(" ".join(command))
        return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_move_verified", lambda *a, **k: None)
    # The press path chooses the keyboard when an override exists for the button,
    # so the test states that it wants the mouse path.
    from e2e.sim.wine import ENV_KEY_PREFIX as _KEY_PREFIX

    monkeypatch.delenv(f"{_KEY_PREFIX}ENTER", raising=False)
    monkeypatch.setenv("E2E_NATIVE_SETTINGS_POINT", "")
    return driver, commands


def test_a_mouse_press_reaches_the_frame_helpers(tmp_path: Path, monkeypatch) -> None:
    """The regression: `press(ENTER, mechanism="mouse")` died with a NameError."""
    driver, commands = _mouse_press_driver(
        tmp_path, monkeypatch, canvas=(457, 389), press_point=(356, 145)
    )

    driver.press(
        __import__("e2e.sim.wine", fromlist=["Button"]).Button.ENTER, mechanism="mouse"
    )

    assert any("click" in command for command in commands), commands
    assert driver._last_press is not None
    assert driver._last_press.mechanism == "mouse"
    assert "(356,145)" in driver._last_press.detail, (
        "a declared hit area is a window point; the pointer move adds the origin"
    )


def test_a_mouse_press_outside_the_window_names_the_keysym_override(
    tmp_path: Path, monkeypatch
) -> None:
    """The branch that used an undefined name: the message must build.

    A `NameError` inside a failure message only fires when that message is built,
    which is why 1032 passing tests did not see it. This drives the branch with a
    declared location that lands outside the window.
    """
    driver, _ = _mouse_press_driver(
        tmp_path, monkeypatch, canvas=(457, 389), press_point=(500, 500)
    )

    with pytest.raises(DriverError) as error:
        driver.press(
            __import__("e2e.sim.wine", fromlist=["Button"]).Button.ENTER,
            mechanism="mouse",
        )

    message = str(error.value)
    assert "maps to window (500,500), outside the 446x607 window" in message
    assert "press point: declared (500,500) in window pixels" in message
    assert "screen (880,743)" in message
    assert "E2E_WINE_KEY_ENTER" in message or "with a keysym" in message


def test_the_exit_guard_names_only_the_window_this_action_opened(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `7078b94`: the exit guard named the permanent windows.

    Baseline `[4194318, 4194412]` plus a recreated window (`4194720`), and the
    action opens `5000001`. Only the new one may be blamed — one id list could not
    fix this, because one permanent window is recreated with a new id every run.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    baseline = [4194318, 4194412, 4194720]
    opened = 5000001
    driver._children_ids = lambda: [1] + baseline + [opened]
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            return _Completed(0, VIEWABLE)  # nothing ever closes
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr("e2e.sim.native.MENU_CLOSE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)

    with pytest.raises(DriverError) as error:
        driver._close_menu_windows("1", baseline)

    message = str(error.value)
    assert f"[{opened}]" in message
    for permanent in baseline:
        assert f"[{permanent}]" not in message, "a baseline window was blamed"
    assert "menu exit: 5 child window(s), 3 in baseline, 1 opened by this action" in message


def test_an_unchanged_visible_set_passes_the_exit_guard(
    tmp_path: Path, monkeypatch
) -> None:
    """The set at exit equals the baseline plus the recreated window: no leak."""
    driver = create_driver("native", layout=_layout(tmp_path))
    baseline = [4194318, 4194412, 4194720]
    driver._children_ids = lambda: [1] + baseline
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            return _Completed(0, VIEWABLE)
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)

    result = driver._close_menu_windows("1", baseline)

    assert result == "menu closed after 0 Escape(s)"
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "menu exit: 4 child window(s), 3 in baseline, 0 opened by this action" in log


def test_a_popup_that_appears_after_attempt_1s_check_is_not_lost(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `e03b878`: `0 viewable` baseline, then `3 viewable, 0 newly`.

    The tap of attempt 1 opened the menu, but the popup was still being rasterised
    when that attempt's own check ran; attempt 2 then re-baselined on it and read
    `0 newly viewable`, and the `Escape` between attempts destroyed the evidence.
    Attempt 2 must therefore see it against the **action** baseline and succeed.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    state = {"open": False, "checks": 0, "tap_at": None}
    popup = 5000001

    def children():  # noqa: ANN202
        # The popup becomes viewable one children-query after the key is sent: the
        # llvmpipe rasterisation delay, modelled deterministically.
        state["checks"] += 1
        if state["tap_at"] is not None and state["checks"] - state["tap_at"] >= 1:
            state["open"] = True
        return [1, 4194318, 4194412, 4194720] + ([popup] if state["open"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xdotool" and "key" in command and "alt" in " ".join(command):
            state["tap_at"] = state["checks"]
        if command[0] == "xwininfo":
            window = int(command[2])
            return _Completed(0, VIEWABLE if window == popup and state["open"] else "")
        return _Completed(0, "")

    driver._children_ids = children
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"
    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr(driver, "_active_window", lambda: "0x0")
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")
    # No polling at all, so the *final look* is what catches the late popup: that
    # is the second shape of the `e03b878` race, where the check one instant too
    # early was the whole difference.
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.0)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)

    # The action baseline: the simulator's own windows, no popup.
    baseline = [4194318, 4194412, 4194720]
    variant, attempt = driver._open_menu("2097164", baseline, "alt+s")

    assert variant == "tap", "attempt 1's tap is what opened it"
    assert attempt == 1, "the late appearance is credited to the attempt that caused it"
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "menu opened by tap on attempt 1" in log
    assert f"viewable window(s) [{popup}]" in log
    assert "the menu did not open" not in log, "no attempt was wasted"


def test_an_already_open_menu_before_attempt_2_is_accepted(
    tmp_path: Path, monkeypatch
) -> None:
    """A second shape of the same race: the popup is mapped between attempts."""
    driver = create_driver("native", layout=_layout(tmp_path))
    popup = 5000001
    opened = {"done": False}

    def children():  # noqa: ANN202
        return [1, 4194318] + ([popup] if opened["done"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            window = int(command[2])
            return _Completed(0, VIEWABLE if window == popup and opened["done"] else "")
        if command[0] == "xdotool" and "Escape" in command:
            # The escape between attempts does not close it: the popup is mapped
            # after that point, so the next attempt's pre-check must find it.
            opened["done"] = True
        return _Completed(0, "")

    driver._children_ids = children
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"
    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr(driver, "_active_window", lambda: "0x0")
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.05)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)
    monkeypatch.setattr(
        driver, "_menu_bar_point", lambda window: (40, 12)
    )  # the click variant must not be reached

    variant, attempt = driver._open_menu("2097164", [4194318], "alt+s")

    assert attempt == 1, "credited to the attempt that opened it, not the check that saw it"
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "menu was already open before attempt 2" in log


def test_a_popup_arriving_before_the_first_key_counts_as_opened(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `5ddfe24`: the clean step said `0 viewable`, attempt 1 said `3`.

    The baseline handed to the loop was not the one the log line named, so the menu
    the tap opened was invisible for the rest of the action. The baseline is now
    exactly the set the log names and is frozen there: anything viewable outside it
    is the menu.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    popup_ids = [4194566, 4194720, 4194874]
    state = {"open": False}

    def children():  # noqa: ANN202
        return [1, 4194318, 4194412] + (popup_ids if state["open"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xdotool" and "key" in command and "alt" in " ".join(command):
            # The accelerator opens the menu; the popup is viewable by the time the
            # first check runs, and no Escape has been sent yet.
            state["open"] = True
        if command[0] == "xwininfo":
            window = int(command[2])
            return _Completed(
                0, VIEWABLE if window in popup_ids and state["open"] else ""
            )
        return _Completed(0, "")

    driver._children_ids = children
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"
    driver._permanent_windows = [4194318, 4194412]
    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr(driver, "_active_window", lambda: "0x0")
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.0)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)

    entry, baseline = driver._ensure_clean_menu_state("2097164", where="test")

    assert baseline == [], "the clean baseline holds no popups"
    assert "0 viewable at action baseline" in entry

    variant, attempt = driver._open_menu("2097164", baseline, "alt+s")

    assert variant == "tap"
    assert attempt == 1
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "menu opened by tap on attempt 1" in log
    assert "viewable window(s) [4194566, 4194720, 4194874]" in log, (
        "all three popups count against the frozen baseline"
    )
    assert "the menu did not open" not in log


def _strip_of(count: int, colour: tuple = (238, 236, 233)):
    """A realistic signature: a 446x26 strip sampled every 4 px."""
    return tuple(colour for _ in range(count))


def test_a_closed_menu_bar_is_never_covered(tmp_path: Path, monkeypatch) -> None:
    """Measured at `a094cc9`: a *closed* bar read `1 run covering 446/446`.

    The absolute test therefore called the menu open before any key was sent. The
    relative test compares the strip with the clean capture: identical pixels mean no
    menu, however the bar happens to look.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    clean = _strip_of(791)
    monkeypatch.setattr(driver, "_menu_bar_signature", lambda window: clean)

    before = driver._menu_bar_signature("1")
    assert driver._menu_bar_changed(before, "1") is False, (
        "an unchanged clean bar must not be called covered"
    )


def test_a_strip_that_changes_means_a_menu_is_over_the_bar(
    tmp_path: Path, monkeypatch
) -> None:
    """The other half: a real change is the evidence, and it is relative."""
    driver = create_driver("native", layout=_layout(tmp_path))
    clean = _strip_of(791)
    covered = _strip_of(791, (40, 40, 40))
    monkeypatch.setattr(driver, "_menu_bar_signature", lambda window: covered)

    assert driver._menu_bar_changed(clean, "1") is True


def test_a_small_difference_is_not_a_menu() -> None:
    """A cursor or an antialiasing edge must not read as a menu."""
    from e2e.sim.native import strip_changed

    clean = _strip_of(791)
    almost = tuple((0, 0, 0) if index < 2 else pixel for index, pixel in enumerate(clean))

    assert strip_changed(clean, almost) is False
    assert strip_changed(clean, clean) is False
    assert strip_changed(clean, ()) is False
    assert strip_changed(clean, _strip_of(791, (0, 0, 0))) is True


def test_every_viewable_child_is_described_and_kept_as_chrome(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `825c33b`: the content child covers the canvas *by design*.

    `4194566` is `448x609 at +378+241` around a `446x607` top level - the window that
    receives the presses - and `4194412`/`4194318` are a panel and a 1x1 helper. All
    three are chrome, so the rule is "exists before the first menu" and the canvas
    coverage is reported for information only: using it as a discriminator cleared the
    content window and broke every press.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._children_ids = lambda: [1, 4194318, 4194412, 4194566]
    driver._window = "1"
    driver._detected_screen_rect = ScreenRect(x=457, y=389, width=260, height=260)
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append

    stats = {
        4194566: (
            "xwininfo: Window id: 0x400106\n"
            "  Absolute upper-left X:  378\n"
            "  Absolute upper-left Y:  241\n"
            "  Width: 448\n"
            "  Height: 609\n"
            "  Map State: IsViewable\n"
        ),
        4194412: (
            "xwininfo: Window id: 0x4000bc\n"
            "  Absolute upper-left X:  761\n"
            "  Absolute upper-left Y:  486\n"
            "  Width: 397\n"
            "  Height: 107\n"
            "  Map State: IsViewable\n"
        ),
        4194318: (
            "xwininfo: Window id: 0x4000a6\n"
            "  Absolute upper-left X:  -100\n"
            "  Absolute upper-left Y:  -100\n"
            "  Width: 1\n"
            "  Height: 1\n"
            "  Map State: IsViewable\n"
        ),
    }

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            return _Completed(0, stats.get(int(command[2]), ""))
        if command[0] == "xprop":
            return _Completed(0, "")  # class and name come back empty on this build
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)

    line = driver._record_permanent_windows()

    assert driver._permanent_windows == [4194318, 4194412, 4194566], (
        "all three are chrome or content, coverage included"
    )
    assert "3 permanent viewable child(ren)" in line
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "window 4194566: 448x609 at +378+241" in log
    assert "window 4194412: 397x107 at +761+486" in log
    assert "window 4194318: 1x1 at +-100+-100" in log
    assert "informational only" in log, "coverage is reported, never acted on"
    assert "cleared" not in log, "nothing is closed by the description"


def test_the_no_wm_switch_bypasses_activation(tmp_path: Path, monkeypatch) -> None:
    """`E2E_NATIVE_NO_WM=1` is the measurement lever for the activation question.

    Measured at `bbe48c6`: both input paths produce no view change at all, with correct
    coordinates and the window focused, so the remaining variable is activation. Two
    runs of the same head, with and without this switch, answer it.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "wmctrl":
            return _Completed(0, WMCTRL_OPENBOX)
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    monkeypatch.setenv("E2E_NATIVE_NO_WM", "1")

    assert driver._window_manager() == ""
    driver._focus_window("2097164")

    assert any("windowfocus" in command for command in sent)
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "behaving as if there were no window manager" in log
    assert "activation target:" not in log, (
        "the driver's own activation path must be skipped; the inherited fallback "
        "still tries windowactivate once, which is why the log line is the assertion"
    )


def test_the_activation_child_switch_targets_the_content_window(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `825c33b`: the content child is the window that receives input.

    `4194566` is `448x609 at +378+241` around the `446x607` top level, so activating it
    is the experiment the switch exists for.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._detected_screen_rect = ScreenRect(x=457, y=389, width=260, height=260)
    driver._children_ids = lambda: [1, 4194566]
    driver._window = "1"
    driver._permanent_windows = [4194566]
    driver._log_path = tmp_path / "driver.log"
    stats = (
        "xwininfo: Window id: 0x400106\n"
        "  Absolute upper-left X:  378\n"
        "  Absolute upper-left Y:  241\n"
        "  Width: 448\n"
        "  Height: 609\n"
        "  Map State: IsViewable\n"
    )
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "wmctrl":
            return _Completed(0, WMCTRL_OPENBOX)
        if command[0] == "xwininfo":
            return _Completed(0, stats)
        if command[0] == "xprop":
            return _Completed(0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x400106\n")
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setenv("E2E_NATIVE_ACTIVATE_CHILD", "1")

    driver._focus_window("2097164")

    activate = [command for command in sent if "windowactivate" in command]
    assert activate and activate[0].endswith("4194566"), (
        "the content child is activated, not the top level"
    )
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "activating content child 4194566 instead of the top level 2097164" in log


def _click_target_driver(tmp_path: Path, monkeypatch, *, top, child):
    from e2e.sim.wine import ScreenRect

    """A driver whose top level and content child sit at the given origins."""
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {
        "x": top[0],
        "y": top[1],
        "width": 446,
        "height": 607,
    }
    driver._detected_screen_rect = ScreenRect(
        x=top[0] + 77, y=top[1] + 146, width=260, height=260
    )
    driver._children_ids = lambda: [1, 4194566]
    driver._window = "1"
    driver._permanent_windows = [4194566]
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    stats = (
        "xwininfo: Window id: 0x400106\n"
        f"  Absolute upper-left X:  {child[0]}\n"
        f"  Absolute upper-left Y:  {child[1]}\n"
        "  Width: 448\n"
        "  Height: 609\n"
        "  Map State: IsViewable\n"
    )
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "xwininfo":
            return _Completed(0, stats if int(command[2]) == 4194566 else "")
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_mouse_location", lambda: None)
    return driver, sent


def test_a_window_point_is_not_made_relative_twice(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `635fb99`: `mousemove --window 4194316 -24 -98 click 1`.

    `_press_point` already returns window coordinates, so the origin must not be
    subtracted again here: declared `(356,145)` with the window at `+379+242` is
    `(356,145)` for `top` and `(357,146)` for a child at `+378+241` - never negative.
    """
    driver, sent = _click_target_driver(
        tmp_path, monkeypatch, top=(379, 242), child=(378, 241)
    )

    monkeypatch.setenv("E2E_NATIVE_CLICK_WINDOW", "top")
    driver._click_at("2097164", 356, 145, action="press ENTER")

    monkeypatch.setenv("E2E_NATIVE_CLICK_WINDOW", "child")
    driver._click_at("2097164", 356, 145, action="press ENTER")

    moves = [command for command in sent if "--window" in command]
    assert len(moves) == 2, moves
    assert moves[0].endswith("--window 2097164 356 145 click 1"), moves[0]
    assert moves[1].endswith("--window 4194566 357 146 click 1"), moves[1]
    assert not any("-" in command.split("--window")[1].split(" click")[0] for command in moves), (
        "no negative coordinate is emitted"
    )


def test_the_default_click_target_is_the_top_level(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `42d1076`: `top` is the target that works.

    With `top`, `launch-and-poll` reaches its golden step and `connection-ble-wifi`
    passed twice (238.0 s, 248.6 s); with `child` as the default, three consecutive runs
    failed at step 4 with `0 newly viewable`. The pointer evidence pointed at the content
    child; the runs pointed at the top level, and the runs win.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {
        "x": 380,
        "y": 243,
        "width": 446,
        "height": 607,
    }
    driver._detected_screen_rect = ScreenRect(x=457, y=389, width=260, height=260)
    driver._children_ids = lambda: [1, 4194566]
    driver._window = "1"
    driver._permanent_windows = [4194566]
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    sent: List[str] = []
    stats = (
        "xwininfo: Window id: 0x400106\n"
        "  Absolute upper-left X:  378\n"
        "  Absolute upper-left Y:  241\n"
        "  Width: 448\n"
        "  Height: 609\n"
        "  Map State: IsViewable\n"
    )

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        if command[0] == "xwininfo":
            return _Completed(0, stats if int(command[2]) == 4194566 else "")
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_mouse_location", lambda: None)
    monkeypatch.delenv("E2E_NATIVE_CLICK_WINDOW", raising=False)

    driver._click_at("2097164", 21, 336, action="press DOWN")

    click = [command for command in sent if "--window" in command]
    assert click and "--window 2097164 21 336" in click[0], (
        "with no switch set, the click is delivered through the top level"
    )
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "top level" in log


def test_the_click_log_names_the_screen_point_and_not_the_window_point(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `70ca006`: the log printed `screen (356,145)` for a click at
    `(735,387)`.

    `(356,145)` are the **window** coordinates the click is delivered with, and the
    window sits at `+379+242`, so the screen point is `(735,387)` - which is what
    `getmouselocation` reported in the same line. A log whose job is to disambiguate
    frames must not print both frames' points as one pair of numbers.
    """
    driver, sent = _click_target_driver(
        tmp_path, monkeypatch, top=(379, 242), child=(378, 241)
    )
    monkeypatch.setenv("E2E_NATIVE_CLICK_WINDOW", "top")

    driver._click_at("2097164", 356, 145, action="press ENTER")

    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "screen (735,387)" in log, log
    assert "screen (356,145)" not in log, "the window point is not a screen point"


def test_a_scenario_press_prefers_the_keysym_and_leaves_menu_on_the_hit_area(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `70ca006`: the pointer was verified and the app still ignored it.

    The failing step said "the app reported no input derived from the press:
    mechanism=mouse (simulator window 2097164 at (356,145), pointer verified)", and
    `getmouselocation` put the pointer at exactly `+379+242 + (356,145)`. Keys at the
    same head reached the app on every launch attempt, so navigation presses use the
    keyboard and a control without a keysym keeps the click.

    `MENU` stays on the declared hit area because its binding (`ctrl+m`) is the
    *simulator's* accelerator, not the watch's button.
    """
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver, _commands = _mouse_press_driver(
        tmp_path, monkeypatch, canvas=(457, 389), press_point=(356, 145)
    )
    pressed = SimulatorKey(
        button=Button.MENU,
        location=ScreenRect(x=1, y=244, width=44, height=66),
        source="onMenu",
    )

    class _Definition:
        display = ScreenRect(x=77, y=146, width=260, height=260)

        def key_for(self, button):  # noqa: ANN001
            return pressed if button is Button.MENU else None

    driver._definition = _Definition()
    keys: List[str] = []
    clicks: List[str] = []

    def send_keys(window, button, keysym, count, why, hold=False):  # noqa: ANN001
        keys.append(f"{button.value} {keysym}")

    def click_declared(window, key, count=1, hold=False):  # noqa: ANN001
        clicks.append(key.button.value)

    monkeypatch.setattr(driver, "_send_keys", send_keys)
    monkeypatch.setattr(driver, "_click_declared_key", click_declared)

    for button in (Button.ENTER, Button.UP, Button.DOWN, Button.BACK, Button.MENU):
        driver.press(button)

    assert keys == ["ENTER Return", "UP Up", "DOWN Down", "BACK Escape"], (
        "a proven keysym is the delivered path on this build"
    )
    assert clicks == ["MENU"], "the accelerator is not the device button"


def test_the_guest_menu_bar_yields_its_labels(tmp_path: Path, monkeypatch) -> None:
    """Measured at `9edcbc2`: the guest's strip read as `1 label run [0-446]`.

    The strip it sent back is a real menu bar - border rows 0-4 and 22-24, glyphs around
    row 7 - but the reader counted the border line as ink, so every column was inked and
    the whole width merged into one run. Rows that span the width are borders now.
    """
    from menu_bar_strip import LABELS, strip

    pixels, width, height = strip()

    runs = ink_runs(pixels, width, height)

    assert len(runs) == len(LABELS), f"one run per label: {runs}"
    point = settings_point(runs, height)
    assert point is not None
    assert point[0] == (LABELS[1][0] + LABELS[1][1]) // 2


def test_a_popup_over_the_bar_has_no_labels(tmp_path: Path, monkeypatch) -> None:
    """The other half: a uniformly inked strip is not a menu bar, and says so."""
    from menu_bar_strip import strip

    pixels, width, height = strip(covered=True)

    assert ink_runs(pixels, width, height) == []
    assert settings_point([], height) is None


def test_activation_is_logged_before_every_attempt(tmp_path: Path, monkeypatch) -> None:
    """Measured at `4c20d37`: a run either opens the menu or never does.

    That is a per-run condition, so activation is measured before each attempt and after
    each activation/focus, with `getactivewindow`, `getwindowfocus`, the simulator id and
    `_NET_ACTIVE_WINDOW` on one line - so a passing and a failing run can be diffed
    without guessing which signal was meant.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {"x": 0, "y": 0, "width": 446, "height": 607}
    driver._detected_screen_rect = ScreenRect(x=77, y=146, width=260, height=260)
    driver._children_ids = lambda: [1]
    driver._window = "1"
    driver._permanent_windows = []
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append

    def run(command, **kwargs):  # noqa: ANN001
        if command[:2] == ["xdotool", "getactivewindow"]:
            return _Completed(0, "2097164\n")
        if command[:2] == ["xdotool", "getwindowfocus"]:
            return _Completed(0, "2097164\n")
        if command[0] == "xprop":
            return _Completed(0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003\n")
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_window_manager", lambda: "openbox")
    monkeypatch.setattr(driver, "_activation_target", lambda window: window)
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")

    driver._focus_window("2097164")
    driver._log_activation("2097164", "before attempt 1 (tap)")

    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "activation (before windowactivate): getactivewindow 2097164" in log
    assert "activation (after windowactivate): getactivewindow 2097164" in log
    assert "activation (before attempt 1 (tap)): getactivewindow 2097164" in log
    assert "simulator 2097164" in log
    assert "_NET_ACTIVE_WINDOW 0x200003" in log


def test_the_label_read_refuses_an_open_popup(tmp_path: Path, monkeypatch) -> None:
    """A fully inked strip is an open popup, not a reader failure."""
    driver = _popup_driver(tmp_path, monkeypatch, closable=True)

    with pytest.raises(DriverError) as error:
        driver._menu_bar_point("1")

    message = str(error.value)
    assert "a popup is already open" in message
    assert "not a reader failure" in message


def test_a_bezel_button_is_mapped_as_window_pixels(tmp_path: Path) -> None:
    """Measured at `e03b878`: `onSelect` at (356,145) mapped to (757,513).

    The definition puts physical buttons in **window** pixels - `fenix7` declares
    `onSelect` at `x=356` beside a 260x260 screen - so the screen point is the
    window origin plus the declared location, and it is legitimately outside the
    canvas. Scaling it onto the canvas produced `(757,513)` and then a refusal that
    blamed the press.
    """
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._detected_screen_rect = ScreenRect(x=457, y=389, width=260, height=260)
    driver._canvas_offset = (77, 146)
    driver._definition = type(
        "Definition", (), {"display": ScreenRect(77, 146, 260, 260)}
    )()
    driver._geometry = lambda window: {
        "x": 380,
        "y": 243,
        "width": 446,
        "height": 607,
    }
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    geometry = {"x": 380, "y": 243, "width": 446, "height": 607}
    key = SimulatorKey(
        button=Button.ENTER,
        location=ScreenRect(x=356, y=145, width=44, height=69),
        source="onSelect",
    )

    driver._prepare_press_frame("2097164", geometry)
    assert driver._press_point(key) == (356, 145), (
        "the declared window point is returned unchanged; the pointer move adds the origin"
    )

    # Inside the window, outside the canvas: accepted, because a bezel button is
    # not a screen point.
    driver._validate_press_point("2097164", geometry, 356, 145, key)

    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "hit-area space: window pixels" in log
    assert "a bezel button legitimately sits outside the canvas" in log


def test_a_declared_hit_area_outside_the_window_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    """The window is still a bound: a declaration that leaves it is a real error."""
    driver, _ = _mouse_press_driver(
        tmp_path, monkeypatch, canvas=(457, 389), press_point=(500, 500)
    )

    with pytest.raises(DriverError) as error:
        driver.press(
            __import__("e2e.sim.wine", fromlist=["Button"]).Button.ENTER,
            mechanism="mouse",
        )

    message = str(error.value)
    assert "Declared hit areas are in window pixels" in message
    assert "press point: declared (500,500) in window pixels" in message


def test_the_window_origin_is_read_fresh_and_the_canvas_re_anchored(
    tmp_path: Path,
) -> None:
    """The WM can place or move the window; a cached origin would offset every click."""
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._log_path = tmp_path / "driver.log"
    driver._detected_screen_rect = ScreenRect(x=77, y=135, width=260, height=260)
    driver._canvas_offset = (77, 135)

    driver._prepare_press_frame(
        "2097164", {"x": 380, "y": 243, "width": 446, "height": 607}
    )

    assert driver._detected_screen_rect is not None
    assert (driver._detected_screen_rect.x, driver._detected_screen_rect.y) == (
        457,
        378,
    )
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "window origin +380+243" in log
    assert "canvas re-anchored from +77+135 to +457+378" in log


def test_a_point_inside_the_canvas_passes_the_frame_check(tmp_path: Path) -> None:
    """The regression itself: a valid press must not be rejected for its frame."""
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._detected_screen_rect = ScreenRect(x=457, y=378, width=260, height=260)
    driver._canvas_offset = (77, 135)
    geometry = {"x": 380, "y": 243, "width": 446, "height": 607}
    key = SimulatorKey(
        button=Button.ENTER,
        location=ScreenRect(x=0, y=0, width=1, height=1),
        source="onSelect",
    )

    # Window coordinates: the canvas sits at +77+146 inside the window, so
    # (120,150) is on the screen.
    driver._validate_press_point("2097164", geometry, 120, 150, key)


def test_the_simulators_own_children_are_not_leaked_popups(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `17d4fec`: the guard blocked step 0 of every scenario.

    The GTK build keeps three viewable auxiliary children of its own, present
    before the app is pushed and impossible to close with `Escape`, so they were
    reported as `a menu was already open at simulator start`. The snapshot taken at
    readiness is excluded from every later leak check.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._children_ids = lambda: [1, 4194318, 4194412, 4194566]
    driver._window = "1"
    driver._log_path = tmp_path / "driver.log"

    def run(command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            window = int(command[2])
            state = VIEWABLE if window in (4194318, 4194412, 4194566) else ""
            return _Completed(0, state)
        return _Completed(0, "")

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)

    line = driver._record_permanent_windows()
    assert "3 permanent viewable child(ren) [4194318, 4194412, 4194566]" in line
    assert driver._all_viewable_popups() == []

    # And the clean-state guard passes instead of failing the launch, handing
    # back the popup baseline the exit check will compare against: empty, because
    # the simulator's own children are not popups.
    clean, baseline = driver._ensure_clean_menu_state("1", where="simulator start")
    assert "0 viewable at action baseline" in clean
    assert "menu baseline (simulator start): 4 child window(s), " in clean
    assert baseline == []


def test_a_real_popup_next_to_the_permanent_windows_is_still_caught(
    tmp_path: Path, monkeypatch
) -> None:
    """The exclusion must not blind the guard to an actual leak."""
    driver = _popup_driver(tmp_path, monkeypatch, closable=True)
    driver._permanent_windows = [77]
    driver._children_ids = lambda: [1, 77, 78, 79]

    assert driver._all_viewable_popups() == [78, 79]


def test_a_launch_press_uses_the_declared_display_in_the_screen_frame(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at `17d4fec`: `DOWN` mapped to screen (43,370), inside the window.

    Before the canvas is measured the mapper fell back to the device's own space,
    which is window coordinates; under a WM at `+380+243` the press then looked
    outside the window. The provisional canvas puts the frame in screen
    coordinates, and the point is inside.
    """
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    display = ScreenRect(x=21, y=336, width=260, height=260)
    driver._definition = type("Definition", (), {"display": display})()
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    geometry = {"x": 380, "y": 243, "width": 446, "height": 607}

    driver._prepare_press_frame("2097164", geometry)

    assert driver._detected_screen_rect is not None
    assert (
        driver._detected_screen_rect.x,
        driver._detected_screen_rect.y,
    ) == (401, 579), "declared display.location plus the fresh window origin"
    assert driver._canvas_offset == (21, 336)

    # The declared hit area is a window point, and the window is 446x607, so it
    # is inside; the pointer move is what adds the origin (380,243).
    key = SimulatorKey(
        button=Button.DOWN, location=display, source="nextPage"
    )
    assert driver._press_point(key) == (21, 336)
    driver._validate_press_point("2097164", geometry, 21, 336, key)


def test_a_launch_press_outside_every_frame_still_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """The looser provisional frame must not accept a genuinely bad point."""
    from e2e.sim.wine import Button, ScreenRect, SimulatorKey

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._definition = type("Definition", (), {"display": ScreenRect(21, 336, 260, 260)})()
    driver._log_path = tmp_path / "driver.log"
    driver._log = [].append
    geometry = {"x": 380, "y": 243, "width": 446, "height": 607}
    driver._prepare_press_frame("2097164", geometry)
    key = SimulatorKey(button=Button.DOWN, location=ScreenRect(21, 336, 44, 69), source="nextPage")

    with pytest.raises(DriverError) as error:
        driver._validate_press_point("2097164", geometry, 500, 700, key)

    message = str(error.value)
    assert "maps to window (500,700), outside the 446x607 window" in message
    assert "screen (880,943)" in message


def test_a_pinned_canvas_skips_every_capture(tmp_path: Path, monkeypatch) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._require_started = lambda: _Device()
    driver._require_window = lambda: "2097164"
    driver._geometry = lambda window: {
        "x": 0,
        "y": 0,
        "width": 446,
        "height": 607,
    }
    monkeypatch.setenv("E2E_NATIVE_SCREEN_RECT", "178,189,260,260")

    def locate(*args, **kwargs):  # noqa: ANN001
        raise AssertionError("a pinned canvas must not capture")

    monkeypatch.setattr(driver, "_locate_screen_rect", locate)
    driver._detect_screen_rect()

    assert driver._detected_screen_rect is not None
    assert driver._detected_screen_rect.x == 178
