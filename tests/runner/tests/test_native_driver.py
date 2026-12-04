"""The native driver: registration, paths, the lock sweep and the capability gate.

These tests never launch a simulator. The native build needs a Linux host, a
display and the licensed SDK, so the parts that can be proven here are the pure
and file-system ones; the launch, input and menu paths are contract cases on the
VM (see tests/docs/simulator-driver.md).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from e2e.sdk import SdkLayout
from e2e.sim import DRIVER_NAMES, Button, DriverError, NativeSimulatorDriver, create_driver
from e2e.sim.menus import menu_key_plan


def _layout(tmp_path: Path, *, native: bool = True, monkeydo: bool = True) -> SdkLayout:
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
        monkeydo=monitor if monkeydo else None,
        simulator=None,
        devices=None,
        native_simulator=binary if native else None,
    )


def test_native_is_a_selectable_driver() -> None:
    assert "native" in DRIVER_NAMES
    with pytest.raises(DriverError):
        create_driver("native")


def test_the_native_driver_advertises_the_connection_capability(tmp_path: Path) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    assert isinstance(driver, NativeSimulatorDriver)
    assert driver.name == "native"
    assert driver.supports_connection_switch is True
    assert driver.supports_events is True
    assert driver.supports_screenshots is True


def test_availability_needs_the_native_binary(tmp_path: Path) -> None:
    # Without linux/bin/simulator there is nothing to launch, whatever else exists.
    assert NativeSimulatorDriver.is_available(_layout(tmp_path, native=False)) is False


def test_prepare_names_the_missing_monkeydo(tmp_path: Path) -> None:
    prg = tmp_path / "app.prg"
    prg.write_bytes(b"prg")
    driver = create_driver("native", layout=_layout(tmp_path, monkeydo=False))
    with pytest.raises(DriverError) as error:
        driver.prepare(prg)
    assert "monkeydo" in str(error.value)


def test_an_unknown_mode_is_refused_before_any_window_is_needed(tmp_path: Path) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    with pytest.raises(DriverError) as error:
        driver.set_connection_mode("lte")
    assert "unknown mode" in str(error.value)


def test_the_environment_carries_the_gtk_requirements(tmp_path: Path) -> None:
    driver = create_driver("native", layout=_layout(tmp_path), display=":99")
    env = driver._env()
    assert env["DISPLAY"] == ":99"
    assert env["XDG_DATA_DIRS"]
    assert env["GTK_THEME"] == "Adwaita"
    assert env["GDK_BACKEND"] == "x11"


def test_the_lock_is_swept_when_its_pid_is_gone(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    lock = tmp_path / "Sim-root"
    # A PID this large cannot be running, so the sweep must remove the stale file
    # rather than assume a live simulator.
    lock.write_text("99999999\n", encoding="utf-8")
    driver = create_driver("native", layout=_layout(tmp_path))
    assert driver.lock_path == lock
    driver._sweep_existing_simulator()
    assert not lock.exists()


def test_the_lock_is_removed_even_when_its_pid_still_answers(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured on the VM: the lock held a PID, no simulator was alive, and the
    launch exited 255 before its window.

    ``kill(pid, 0)`` succeeds for a zombie and for an unrelated process that has
    taken the PID, so liveness cannot decide this: the file is removed anyway and
    the pid and its liveness are logged.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    lock = tmp_path / "Sim-root"
    lock.write_text("424242\n", encoding="utf-8")
    driver = create_driver("native", layout=_layout(tmp_path))
    records: List[str] = []
    driver._log = records.append
    driver._log_path = tmp_path / "driver.log"

    # "Alive" forever: the sweep must not hang on it.
    monkeypatch.setattr(driver, "_process_alive", staticmethod(lambda pid: True))
    monkeypatch.setattr("e2e.sim.native.LOCK_SWEEP_TERM_WAIT_S", 0.05)
    monkeypatch.setattr("e2e.sim.native.LOCK_SWEEP_KILL_WAIT_S", 0.05)
    monkeypatch.setattr("e2e.sim.native.os.kill", lambda pid, sig: None)
    driver._find_windows = lambda: []
    driver._error_windows = lambda: []

    driver._sweep_existing_simulator()

    assert not lock.exists(), "a stale lock must never survive the sweep"
    text = "\n".join(records)
    assert "names PID 424242: alive" in text
    assert "still answers after the sweep" in text
    assert "removed" in text


def test_a_lock_without_a_pid_is_removed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    lock = tmp_path / "Sim-root"
    lock.write_text("not a pid\n", encoding="utf-8")
    driver = create_driver("native", layout=_layout(tmp_path))
    assert driver._lock_pid() is None
    driver._sweep_existing_simulator()
    assert not lock.exists()


def test_app_data_is_cleared_under_the_measured_tmp_root(
    tmp_path: Path, monkeypatch
) -> None:
    """The native simulator writes /tmp/com.garmin.connectiq, not $HOME.

    Clearing the wrong tree left the sitemap cache in place, so a relaunched app
    answered `unchanged` and the isolation case failed. The property store is a
    separate delete, rooted the same way, and happens before the simulator starts.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    root = tmp_path / "tmp" / "com.garmin.connectiq"
    data = root / "GARMIN" / "APPS" / "DATA"
    data.mkdir(parents=True)
    store = root / "GARMIN" / "APPS" / "SETTINGS"
    store.mkdir(parents=True)
    log = root / "GARMIN" / "APPS" / "LOGS" / "CIQ_LOG.YML"
    log.parent.mkdir(parents=True)
    log.write_text("---\n", encoding="utf-8")
    device_settings = root / "GARMIN" / "Settings"
    device_settings.mkdir(parents=True)

    driver = create_driver("native", layout=_layout(tmp_path))
    assert data in driver._app_data_dirs()
    assert store not in driver._app_data_dirs(), "the store is not a launch-time cache"
    assert store in driver._persisted_store_dirs()
    assert driver._ciq_log_source() == log
    assert device_settings not in driver._app_data_dirs()
    assert device_settings not in driver._persisted_store_dirs()
    assert all("LOGS" not in str(path) for path in driver._app_data_dirs())


def test_the_home_connectiq_layout_is_still_searched(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    data = tmp_path / "home" / ".Garmin" / "ConnectIQ" / "GARMIN" / "APPS" / "DATA"
    data.mkdir(parents=True)

    driver = create_driver("native", layout=_layout(tmp_path))
    assert data in driver._app_data_dirs()


def test_the_native_pointer_guard_accepts_a_point_inside_the_window(
    tmp_path: Path,
) -> None:
    """A GTK top-level reports window 0 under a pointer inside it.

    The rectangle decides for that case; a point outside still fails, so the
    guard keeps its purpose instead of being skipped.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._geometry = lambda window: {"x": 0, "y": 0, "width": 446, "height": 700}  # type: ignore[assignment]
    driver._root_window_id = lambda: "1"  # type: ignore[assignment]

    driver._verify_pointer_window("2097164", 0, 2, 2)

    driver._window_pid = lambda window: None  # type: ignore[assignment]
    driver._window_inside = lambda outer, inner: False  # type: ignore[assignment]
    with pytest.raises(DriverError):
        driver._verify_pointer_window("2097164", 0, 500, 900)


def test_the_pointer_fallback_is_native_only(tmp_path: Path) -> None:
    assert NativeSimulatorDriver.pointer_top_level_fallback is True
    from e2e.sim.wine import WineSimulatorDriver

    assert WineSimulatorDriver.pointer_top_level_fallback is False


def test_keys_are_held_on_native_and_tapped_on_wine(tmp_path: Path) -> None:
    """A plain XTEST tap is not delivered to this window; the hold is."""
    from e2e.sim.wine import WineSimulatorDriver

    assert NativeSimulatorDriver.keyboard_hold is True
    assert WineSimulatorDriver.keyboard_hold is False


VIEWABLE = """
xwininfo: Window id: 0x40100c

  Absolute upper-left X:  100
  Map State: IsViewable
  Override Redirect State: no
"""

UNMAPPED = """
xwininfo: Window id: 0x40101c

  Absolute upper-left X:  100
  Map State: IsUnMapped
  Override Redirect State: yes
"""


class _Windows:
    """A fake X server: child ids plus a map state per id."""

    def __init__(self, states: dict) -> None:
        self.states = dict(states)

    def children(self):
        return sorted(self.states) + [1]

    def run(self, command, **kwargs):  # noqa: ANN001
        if command[0] == "xwininfo":
            window = int(command[2])
            state = self.states.get(window, UNMAPPED)
        else:
            state = ""
        return type(
            "Completed",
            (),
            {"returncode": 0, "stdout": state, "stderr": ""},
        )()


def test_map_state_decides_whether_a_popup_is_open() -> None:
    """A closed GTK popup stays a child window; only IsViewable can take a click."""
    from e2e.sim.wine import is_viewable, parse_map_state

    assert parse_map_state(VIEWABLE) == "IsViewable"
    assert parse_map_state(UNMAPPED) == "IsUnMapped"
    assert parse_map_state("") is None
    assert is_viewable(VIEWABLE) is True
    assert is_viewable(UNMAPPED) is False


def test_a_listed_but_unmapped_popup_is_not_treated_as_open(
    tmp_path: Path, monkeypatch
) -> None:
    """The false negative from `5ecc168`: seven closed popups read as still open."""
    driver = create_driver("native", layout=_layout(tmp_path))
    server = _Windows({99: UNMAPPED, 100: UNMAPPED})
    driver._children_ids = server.children
    monkeypatch.setattr(driver, "_run", server.run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")

    assert driver._viewable_menu_windows([1]) == []

    evidence = driver._restore_input_after_menu("2097164", [1])
    assert "menu closed after 0 Escape(s)" in evidence


def test_a_viewable_menu_is_closed_and_its_state_reported(
    tmp_path: Path, monkeypatch
) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    server = _Windows({99: VIEWABLE})
    driver._children_ids = server.children

    def close(command, **kwargs):  # noqa: ANN001
        if command[0] == "xdotool":
            server.states[99] = UNMAPPED
            return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return server.run(command, **kwargs)

    monkeypatch.setattr(driver, "_run", close)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")

    evidence = driver._restore_input_after_menu("2097164", [1])

    assert "menu closed after 1 Escape(s)" in evidence


def test_a_menu_that_stays_viewable_fails_with_its_map_state(
    tmp_path: Path, monkeypatch
) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    server = _Windows({99: VIEWABLE})  # never changes
    driver._children_ids = server.children
    monkeypatch.setattr(driver, "_run", server.run)

    with pytest.raises(DriverError) as error:
        driver._restore_input_after_menu("2097164", [1])

    message = str(error.value)
    assert "still open" in message
    assert "99" in message
    assert "unmapped but not yet destroyed" in message


def test_a_transient_focus_mismatch_is_recorded_not_failed(
    tmp_path: Path, monkeypatch
) -> None:
    """`press` re-focuses the window, so a mismatch here must not fail the step."""
    driver = create_driver("native", layout=_layout(tmp_path))
    server = _Windows({})
    driver._children_ids = server.children
    monkeypatch.setattr(driver, "_run", server.run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "0")

    evidence = driver._restore_input_after_menu("2097164", [1])

    assert "'0'" in evidence
    assert "re-established on press" in evidence


def test_press_diagnostics_name_viewable_windows_and_focus(
    tmp_path: Path, monkeypatch
) -> None:
    """A failed press must say whether something covers the click point."""
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._window = "2097164"
    server = _Windows({99: VIEWABLE, 100: UNMAPPED})
    driver._children_ids = server.children
    monkeypatch.setattr(driver, "_run", server.run)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")

    text = driver.input_diagnostics()

    assert "viewable window(s) besides the simulator: [99]" in text
    assert "all child windows: 3" in text
    assert "2097164" in text


def test_a_menu_that_never_opens_fails_before_any_arrow(
    tmp_path: Path, monkeypatch
) -> None:
    """The VM failure: no popup, arrows sent blind, 120 s blamed on the app."""
    driver = create_driver("native", layout=_layout(tmp_path))
    server = _Windows({})  # nothing ever appears
    driver._children_ids = server.children
    driver._window_name = lambda window: "CIQ Simulator"
    sent: List[str] = []

    def run(command, **kwargs):  # noqa: ANN001
        sent.append(" ".join(command))
        return server.run(command, **kwargs)

    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.02)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)

    with pytest.raises(DriverError) as error:
        driver.set_connection_mode("offline")

    message = str(error.value)
    assert "did not open after 3 attempt" in message
    assert "no arrow was sent" in message
    assert "focus reports" in message
    # Every key sent was part of an open attempt: the mnemonic, Alt, Escape.
    assert not any("Down" in command or "Right" in command or "Return" in command for command in sent)


def test_the_menu_is_retried_until_it_opens(tmp_path: Path, monkeypatch) -> None:
    """An unreliable accelerator must be retried, and the working variant named."""
    driver = create_driver("native", layout=_layout(tmp_path))
    state = {"opens": 0}

    def children():  # noqa: ANN202
        return [1] + ([99] if state["opens"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        verb = command[1]
        if verb == "keydown" and command[-1] == "alt":
            state["opens"] = 1  # the held chord works
        elif verb == "keyup" and command[-1] == "alt":
            pass  # releasing Alt must not close the menu
        elif verb == "key" and "alt" in " ".join(command):
            pass  # a single-tap chord never opens the menu on this build
        if verb == "key" and command[-1] == "Escape":
            state["opens"] = 0
        window = int(command[2]) if command[0] == "xwininfo" else None
        text = VIEWABLE if window == 99 else ""
        return type("Completed", (), {"returncode": 0, "stdout": text, "stderr": ""})()

    driver._children_ids = children
    driver._window_name = lambda window: "CIQ Simulator"
    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.02)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)
    records: List[str] = []
    driver._log_path = tmp_path / "driver.log"

    variant, attempts = driver._open_menu("2097164", [1], "alt+s")

    assert variant == "hold", "the held chord is the one that works"
    assert attempts == 2, "the tap was tried first and failed"
    assert "menu opened by hold on attempt 2" in (tmp_path / "driver.log").read_text(
        encoding="utf-8"
    )


def test_two_selections_are_driven_and_closed_separately(
    tmp_path: Path, monkeypatch
) -> None:
    """The BLE leg used to report "popup none" and still be counted as done."""
    driver = create_driver("native", layout=_layout(tmp_path))
    state = {"open": False, "opens": 0, "closes": 0}

    def children():  # noqa: ANN202
        return [1] + ([99] if state["open"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        verb = command[1]
        if verb == "keydown" and command[-1] == "alt":
            state["open"] = True
            state["opens"] += 1
        elif verb == "key" and command[-1] == "Escape":
            state["open"] = False
            state["closes"] += 1
        elif verb == "key" and command[-1] == "Return":
            state["open"] = False
        window = int(command[2]) if command[0] == "xwininfo" else None
        text = VIEWABLE if window == 99 else ""
        return type("Completed", (), {"returncode": 0, "stdout": text, "stderr": ""})()

    driver._children_ids = children
    driver._window_name = lambda window: "CIQ Simulator"
    monkeypatch.setattr(driver, "_run", run)
    monkeypatch.setattr(driver, "_focus_window", lambda window: None)
    monkeypatch.setattr(driver, "_window_focus", lambda: "2097164")
    monkeypatch.setattr(driver, "_require_window", lambda: "2097164")
    monkeypatch.setattr("e2e.sim.native.MENU_OPEN_TIMEOUT_S", 0.02)
    monkeypatch.setattr("e2e.sim.native.time.sleep", lambda seconds: None)
    driver._log_path = tmp_path / "driver.log"

    evidence = driver.set_connection_mode("wifi")

    assert state["opens"] == 2, "each selection opened its own menu"
    assert "WiFi -> Connected" in evidence
    assert "BLE -> Not Connected" in evidence
    assert evidence.count("opened by") == 2
    assert "popup window(s) [99]" in evidence


@pytest.mark.skipif(os.name != "posix", reason="the X bit is not meaningful on Windows")
def test_the_simulator_is_made_executable_in_place(tmp_path: Path, monkeypatch) -> None:
    """Never copy the binary: its resources are resolved relative to it.

    The VM proved a lone copy asserts in InitFromImage. The staged SDK directory
    is writable, so the driver only sets the exec bit and returns the same path.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    driver = create_driver("native", layout=_layout(tmp_path))
    binary = driver.layout.native_simulator
    assert binary is not None
    binary.chmod(0o664)
    executable = driver._ensure_executable(binary)
    assert executable == binary
    assert os.access(executable, os.X_OK)
    assert not (driver.artifact_dir / "bin").exists(), "no copy is made"


def test_the_native_failure_hints_do_not_talk_about_a_wine_prefix(tmp_path: Path) -> None:
    driver = create_driver("native", layout=_layout(tmp_path))
    window = driver.stage_hint("simulator-window")
    assert "InitFromImage" in window
    assert "in place" in window
    assert "Wine prefix" not in window

    launch = driver.stage_hint("app-launch")
    assert "no Wine prefix" in launch
    assert "$HOME/.Garmin/ConnectIQ/Devices" in launch

    # The display advice is shared and still applies.
    assert "xdpyinfo" in driver.stage_hint("display")


def test_the_plan_targets_the_menu_for_every_transition() -> None:
    from e2e.sim.menus import connection_menu_selections

    for mode in ("ble", "wifi", "offline"):
        plans = connection_menu_selections(mode)
        assert len(plans) == 2, "Wi-Fi state first, then the BLE state"
        for selection in plans:
            keys = menu_key_plan(selection)
            assert keys[0] == "alt+s"
            assert keys[-1] == "Return"


def test_the_native_launch_uses_the_keyboard_only(tmp_path: Path) -> None:
    """Measured A/B: `635fb99` passed (49 requests) and `731e29c` failed (0).

    `731e29c` fixed the click arithmetic so the mouse variants actually pressed — and a
    **held MENU on the glance** (the `declared hit areas (hold)` variant presses `onMenu`)
    opens a menu, after which DOWN/DOWN/RETURN selects inside it instead of opening the
    app. Before that fix the mouse variants never landed, so the launch was silently
    carried by the keyboard. The launch therefore uses the keyboard only; scenario presses
    keep the pointer path, which is now correct.
    """
    from e2e.config import find_device

    driver = create_driver("native", layout=_layout(tmp_path))
    plans = driver._launch_plans(find_device("fenix7"))
    assert plans[0][0] == "keyboard keydown/keyup"
    assert {plan[0] for plan in plans} == {
        "keyboard keydown/keyup",
        "keyboard taps",
    }
    assert not any("declared hit areas" in plan[0] for plan in plans), (
        "no mouse variant may run during the launch"
    )


def test_a_touch_only_device_still_launches_with_a_tap(tmp_path: Path) -> None:
    """The keyboard-only rule must not strand a device that has no buttons."""
    from e2e.config import find_device

    driver = create_driver("native", layout=_layout(tmp_path))
    plans = driver._launch_plans(find_device("venu2"))
    assert plans and plans[0][1] == "tap"


def test_pixel_dump_parsing_and_canvas_detection() -> None:
    from e2e.sim.native import locate_canvas, parse_pixel_dump

    # 8x6 window, grey background, a 4x3 "canvas" at (2,2) with varied pixels.
    rows = []
    pixels = []
    for y in range(6):
        for x in range(8):
            colour = (10 + x, 20 + y, 30) if 2 <= x < 6 and 2 <= y < 5 else (200, 200, 200)
            pixels.append(colour)
            rows.append(f"{x},{y}: ({colour[0]},{colour[1]},{colour[2]})  #000000 srgb()")
    parsed = parse_pixel_dump("\n".join(["# ImageMagick pixel enumeration:"] + rows))
    assert parsed == tuple(pixels)
    found = locate_canvas(parsed, 8, 6, 4, 3, min_ink_fraction=0.0)
    assert found is not None
    assert (found.x, found.y, found.width, found.height) == (2, 2, 4, 3)
    assert found.ink == 12
    # A uniform window has no canvas, so the detector must refuse it.
    uniform = tuple((200, 200, 200) for _ in range(8 * 6))
    assert locate_canvas(uniform, 8, 6, 4, 3) is None
    # The declared screen size must fit inside the window.
    assert locate_canvas(parsed, 8, 6, 9, 3) is None


def test_a_failed_press_state_names_the_focused_window_and_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture must make a focus-id/content-child mismatch visible.

    It also writes the same text as an artifact, so the failing step's message
    and the bundle carry the same evidence.
    """
    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    driver._window = "4194316"
    driver._detected_screen_rect = None
    monkeypatch.setattr(driver, "_window_focus", lambda: "4194316")
    monkeypatch.setattr(driver, "_active_window", lambda: "4194316")
    monkeypatch.setattr(
        driver,
        "_geometry",
        lambda window: {"x": 0, "y": 0, "width": 446, "height": 700},
    )
    monkeypatch.setattr(driver, "_input_child", lambda window: "4194400")
    monkeypatch.setattr(
        driver, "_mouse_location", lambda: {"x": 100, "y": 100, "window": 0}
    )
    monkeypatch.setattr(driver, "_children_ids", lambda: [4194316])
    monkeypatch.setattr(driver, "_record", lambda message: None)

    class _Run:
        def __init__(self) -> None:
            self.commands: list = []

        def __call__(self, command, **kwargs):  # noqa: ANN001
            self.commands.append(list(command))
            stdout = ""
            if command[:3] == ["xwininfo", "-root", "-tree"]:
                stdout = (
                    'xwininfo: Window id: 0x1 (the root window)\n'
                    '  0x40000c "CIQ Simulator": ("simulator") 446x700+0+0\n'
                    '    0x400010 "canvas": ("simulator") 446x607+0+0'
                )
            return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    run = _Run()
    driver._run = run  # type: ignore[method-assign]

    driver._capture_press_x_state(Button.ENTER, 1)

    text = driver._press_x_states[0]
    assert "xdotool getwindowfocus: '4194316'" in text
    assert "xdotool getwindowgeometry 4194316" in text
    assert "xprop -root _NET_ACTIVE_WINDOW: 4194316" in text
    assert "content child 4194400" in text and "canvas not detected yet" in text
    assert "inside simulator=True" in text
    assert "xwininfo -root -tree:" in text and "0x400010 \"canvas\"" in text
    artifact = tmp_path / "artifacts" / "logs" / "press-x-state.txt"
    assert artifact.is_file()
    assert "=== ENTER attempt 1 ===" in artifact.read_text(encoding="utf-8")

    driver._capture_press_x_state(Button.DOWN, 2)
    saved = artifact.read_text(encoding="utf-8")
    assert "=== ENTER attempt 1 ===" in saved and "=== DOWN attempt 2 ===" in saved
    assert "x state artifact" in driver.input_diagnostics()


def test_a_one_by_one_child_is_not_the_content_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured at `bee02ff`: the build exposes ~55 1x1 helpers, not a content child.

    A 1x1 window that contains the canvas centre satisfies "covers the centre",
    so it must also be at least as large as the canvas. When no such child
    exists, the toplevel is the content window.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._detected_screen_rect = ScreenRect(x=960, y=382, width=260, height=260)
    stats = {
        100: (
            "  Absolute upper-left X:  1090\n  Absolute upper-left Y:  512\n"
            "  Width:  1\n  Height:  1\n  Map State: IsViewable"
        ),
        101: (
            "  Absolute upper-left X:  961\n  Absolute upper-left Y:  383\n"
            "  Width:  446\n  Height:  607\n  Map State: IsViewable"
        ),
    }
    monkeypatch.setattr(driver, "_viewable_children", lambda: [100, 101])
    monkeypatch.setattr(driver, "_map_state", lambda candidate: stats[candidate])

    assert driver._input_child("42") == "101"

    monkeypatch.setattr(driver, "_viewable_children", lambda: [100])
    assert driver._input_child("42") == "42", "a 1x1 helper is not the content window"


def test_the_focus_click_experiment_clicks_the_canvas_centre(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The click is opt-in, lands on the canvas centre, and reports app events.

    Until `contract-test` proves the click is focus-only, it must not run by
    default; when it does run, any app event it produces is recorded so a
    contaminated retry says so.
    """
    from e2e.sim.wine import ScreenRect

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._window = "42"
    monkeypatch.setattr(driver, "_require_window", lambda: "42")
    driver._detected_screen_rect = ScreenRect(x=960, y=382, width=260, height=260)
    monkeypatch.setattr(
        driver,
        "_geometry",
        lambda window: {"x": 960, "y": 382, "width": 446, "height": 607},
    )
    clicks: list = []
    monkeypatch.setattr(
        driver,
        "_click_at",
        lambda window, x, y, action: clicks.append((window, x, y, action)),
    )
    evidence: dict = {"events": {}}
    monkeypatch.setattr(
        driver, "_press_evidence_since", lambda started: dict(evidence["events"])
    )
    monkeypatch.setattr(driver, "_record", lambda message: None)
    monkeypatch.delenv("E2E_NATIVE_FOCUS_CLICK", raising=False)

    assert driver._grant_focus_before_retry(Button.ENTER, 2) == "plain re-send"
    assert clicks == [], "the click must be opt-in"

    monkeypatch.setenv("E2E_NATIVE_FOCUS_CLICK", "1")
    assert (
        driver._grant_focus_before_retry(Button.ENTER, 2)
        == "focus click (no app event)"
    )
    assert clicks == [("42", 130, 130, "focus click at the canvas centre")]

    evidence["events"] = {"INPUT": 1}
    assert "INPUT x1" in driver._grant_focus_before_retry(Button.ENTER, 2)

    driver._detected_screen_rect = None
    assert "no canvas yet" in driver._grant_focus_before_retry(Button.ENTER, 2)


def test_missing_libraries_are_read_from_ldd_output() -> None:
    from e2e.sim.native import parse_missing_libraries

    output = "\n".join(
        [
            "linux-vdso.so.1 (0x00007ffd)",
            "\tlibgtk-3.so.0 => /lib/x86_64-linux-gnu/libgtk-3.so.0 (0x00007f)",
            "\tlibwebkit2gtk-4.0.so.37 => not found",
            "\tlibjavascriptcoregtk-4.0.so.18 => not found",
            "\tlibwebkit2gtk-4.0.so.37 => not found",
        ]
    )
    assert parse_missing_libraries(output) == (
        "libwebkit2gtk-4.0.so.37",
        "libjavascriptcoregtk-4.0.so.18",
    )
    assert parse_missing_libraries("") == ()
    assert parse_missing_libraries("not a dynamic executable") == ()
