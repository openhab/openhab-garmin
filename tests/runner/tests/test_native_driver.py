"""The native driver: registration, paths, the lock sweep and the capability gate.

These tests never launch a simulator. The native build needs a Linux host, a
display and the licensed SDK, so the parts that can be proven here are the pure
and file-system ones; the launch, input and menu paths are contract cases on the
VM (see tests/docs/simulator-driver.md).
"""

from __future__ import annotations

import os
import time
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
    assert not any("Down" in command or "Right" in command or "KP_Enter" in command for command in sent)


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
        elif verb == "key" and command[-1] in ("Escape", "Return", "KP_Enter"):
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


def test_the_preparation_state_disconnects_wifi_without_uninitializing_it(
    tmp_path: Path, monkeypatch
) -> None:
    """``wifi-unavailable`` must keep the capability, so the app stays in Wi-Fi."""
    driver = create_driver("native", layout=_layout(tmp_path))
    state = {"open": False}

    def children():  # noqa: ANN202
        return [1] + ([99] if state["open"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        verb = command[1]
        if verb == "keydown" and command[-1] == "alt":
            state["open"] = True
        elif verb == "key" and command[-1] in ("Escape", "Return", "KP_Enter"):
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

    evidence = driver.set_connection_mode("wifi-unavailable")

    assert "WiFi -> Not Connected" in evidence
    assert "BLE -> Not Connected" in evidence
    assert "Not Initialized" not in evidence
    assert "must stay in its current mode" in driver._log_path.read_text(encoding="utf-8")


def _menu_driver(tmp_path: Path, monkeypatch, leak: str = ""):
    """A native driver whose simulated menu bar opens and closes on demand.

    ``leak`` is an app console line appended while the activation key is sent,
    which is how the app's own report of a device press looks.
    """
    driver = create_driver("native", layout=_layout(tmp_path))
    state = {"open": False}

    def children():
        return [1] + ([99] if state["open"] else [])

    def run(command, **kwargs):  # noqa: ANN001
        verb = command[1]
        if verb == "keydown" and command[-1] == "alt":
            state["open"] = True
        elif verb == "key" and command[-1] in ("Escape", "Return", "KP_Enter"):
            state["open"] = False
        elif verb == "keydown" and command[-1] in ("Escape", "Return", "KP_Enter"):
            state["open"] = False
            if leak and command[-1] == "KP_Enter":
                with driver._events_lock:
                    driver._events.append((time.monotonic(), leak))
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
    return driver


def test_a_menu_action_that_reaches_the_app_fails_and_names_the_leak(
    tmp_path: Path, monkeypatch
) -> None:
    """Measured at #458: `Return` is also SELECT, so the menu pressed the watch.

    A drained menu is only safe when the app receives nothing: an activation key
    the device maps runs the focused control, and the press the scenario sends
    next then meets an app that is already somewhere else.
    """
    driver = _menu_driver(
        tmp_path,
        monkeypatch,
        leak="E2E:INPUT;button=select;view=HomepageMenu;depth=1",
    )

    with pytest.raises(DriverError) as error:
        driver.set_connection_mode("wifi")

    message = str(error.value)
    assert "reached the app as device input" in message
    assert "INPUT x1" in message
    assert "`Return` is SELECT" in message
    assert "KP_Enter" in message


def test_a_menu_action_with_no_app_input_records_the_clean_line(
    tmp_path: Path, monkeypatch
) -> None:
    """The positive evidence a green run needs: the plan's key is not a button."""
    driver = _menu_driver(tmp_path, monkeypatch)

    evidence = driver.set_connection_mode("wifi")

    assert evidence.count("no app input during the action") == 2
    log = (tmp_path / "driver.log").read_text(encoding="utf-8")
    assert "connection menu: Settings -> Connection Type -> WiFi -> Connected" in log
    assert "KP_Enter" in log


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

    for mode in ("ble", "wifi", "offline", "wifi-unavailable"):
        plans = connection_menu_selections(mode)
        assert len(plans) == 2, "Wi-Fi state first, then the BLE state"
        for selection in plans:
            keys = menu_key_plan(selection)
            assert keys[0] == "alt+s"
            assert keys[-1] == "KP_Enter"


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


def test_the_native_launch_waits_twenty_seconds_for_input(tmp_path: Path) -> None:
    """The primer replaces the guest's 50 s input wait; 20 s is measured."""
    from e2e.sim.wine import WineSimulatorDriver

    driver = create_driver("native", layout=_layout(tmp_path))
    assert driver.launch_dwell_s == 20.0
    assert WineSimulatorDriver.launch_dwell_s == 50.0


def test_the_native_launch_sends_the_measured_one_page_down(tmp_path: Path) -> None:
    """From the glance the measured sequence is **one** page-down then select.

    Measured at #446 on the VM: after a primer, ``Down, Return`` opens the app
    and ``Down, Down, Return`` leaves it on the glance (16/16 lab forms matched
    their expectation, twice each). The old count of two only worked because the
    focused window dropped the first key event, so the launch silently sent one;
    the primer consumes that drop, so the count must be the measured one.
    """
    from e2e.sim.wine import WineSimulatorDriver

    driver = create_driver("native", layout=_layout(tmp_path))
    assert driver._launch_down_count() == 1
    assert WineSimulatorDriver.launch_downs == 2, (
        "Wine's count stays two: it does not prime, so the drop removes one"
    )


def test_the_page_down_count_keeps_its_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from e2e.sim.wine import ENV_LAUNCH_DOWNS

    driver = create_driver("native", layout=_layout(tmp_path))
    monkeypatch.setenv(ENV_LAUNCH_DOWNS, "3")
    assert driver._launch_down_count() == 3


def test_the_native_press_primes_before_the_first_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The primer must run after the focus change and before the real key."""
    from e2e.config import find_device

    driver = create_driver("native", layout=_layout(tmp_path))
    driver._started = True
    driver._device = find_device("fenix7")
    driver._window = "42"
    calls: list = []
    monkeypatch.setattr(driver, "_window_name", lambda window: "CIQ Simulator")
    monkeypatch.setattr(driver, "_focus_window", lambda window: calls.append("focus"))
    monkeypatch.setattr(
        driver, "_prime_key_delivery", lambda window: calls.append("prime")
    )
    monkeypatch.setattr(driver, "_send_keys", lambda *a, **k: calls.append("keys"))

    driver.press(Button.DOWN)

    assert calls == ["focus", "prime", "keys"]


def test_the_primer_taps_the_default_key_once_per_focus_target(
    tmp_path: Path,
) -> None:
    """The default primer is sent once until the focus target changes.

    The default is `Shift_L` (a mapped key, so no keymap remap); `F13` is the
    #446 lab key and is still selectable through the environment.
    """
    from e2e.sim.native import NATIVE_PRIME_KEYSYM

    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    commands: list = []

    class _Run:
        focus = "42"

        def __call__(self, command, **kwargs):  # noqa: ANN001
            commands.append(list(command))
            stdout = ""
            if command[:2] == ["xdotool", "getwindowfocus"]:
                stdout = self.focus
            return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    run = _Run()
    driver._run = run  # type: ignore[method-assign]

    driver._prime_key_delivery("42")
    driver._prime_key_delivery("42")
    assert [c for c in commands if c[-1] == NATIVE_PRIME_KEYSYM] == [
        ["xdotool", "key", "--clearmodifiers", NATIVE_PRIME_KEYSYM]
    ], "the same focus target is primed once"

    run.focus = "43"
    driver._prime_key_delivery("43")
    assert [c for c in commands if c[-1] == NATIVE_PRIME_KEYSYM] == [
        ["xdotool", "key", "--clearmodifiers", NATIVE_PRIME_KEYSYM],
        ["xdotool", "key", "--clearmodifiers", NATIVE_PRIME_KEYSYM],
    ], "a new focus target is primed again"
    log = driver._log_path.read_text(encoding="utf-8")
    assert log.count("drops the first key event") == 1, "logged once, not per key"


def test_the_primer_can_be_disabled_for_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from e2e.sim.native import ENV_NATIVE_NO_PRIME

    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    commands: list = []

    class _Run:
        def __call__(self, command, **kwargs):  # noqa: ANN001
            commands.append(list(command))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    driver._run = _Run()  # type: ignore[method-assign]
    monkeypatch.setenv(ENV_NATIVE_NO_PRIME, "1")

    driver._prime_key_delivery("42")

    assert commands == []
    log = driver._log_path.read_text(encoding="utf-8")
    assert "the primer is disabled" in log


def _paint_gate_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A driver whose base readiness, canvas and menu steps are stubbed out."""
    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    monkeypatch.setattr(
        "e2e.sim.wine.WineSimulatorDriver.wait_ready",
        lambda self, timeout_s=0.0: None,
    )
    monkeypatch.setattr(driver, "_detect_screen_rect", lambda: None)
    monkeypatch.setattr(driver, "_record_permanent_windows", lambda: None)
    monkeypatch.setattr(driver, "_require_window", lambda: "42")
    monkeypatch.setattr(driver, "_ensure_clean_menu_state", lambda *a, **k: None)
    return driver


def test_the_paint_gate_restarts_a_stalled_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stall is per process: a fresh simulator paints, so it is restarted."""
    driver = _paint_gate_driver(tmp_path, monkeypatch)
    painted = [False, True]
    restarts: list = []
    monkeypatch.setattr(driver, "_app_painted", lambda *args: painted.pop(0))
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )

    driver.wait_ready(0.1)

    assert len(restarts) == 1
    log = driver._log_path.read_text(encoding="utf-8")
    assert "the app is open but not painted" in log


def test_a_paint_gate_restart_reapplies_the_scenario_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-shot rule was consumed by the discarded app; the engine re-applies it."""
    driver = create_driver("native", layout=_layout(tmp_path))
    driver._device = object()
    driver._settings = object()
    driver._mode = "ble"
    driver._language = "eng"
    driver._language_value = None
    monkeypatch.setattr(driver, "_start_with", lambda *a, **k: None)
    calls: list = []
    driver.on_restart = lambda: calls.append(1)

    driver._restart_for_paint_gate()

    assert calls == [1]


def test_the_paint_gate_skips_the_configuration_error_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """edge540's config error view differs from the glance by only ~1132 px.

    The gate exists for the glance-to-app transition; the configuration error
    is the documented state shown directly, not a stall.
    """
    driver = _paint_gate_driver(tmp_path, monkeypatch)
    restarts: list = []
    monkeypatch.setattr(driver, "_last_view_category", lambda: "error")
    monkeypatch.setattr(driver, "_app_painted", lambda *args: False)
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )
    driver._events = [
        (0.0, "E2E:LANGUAGE;code=eng"),
        # The glance is a separate lifecycle view, traced before the app's
        # main view stack; it must not be mistaken for the initial main view.
        (0.0, "E2E:VIEW;category=glance;view=GlanceSitemapView;depth=1"),
        (0.0, "E2E:ERRORVIEW;id=UI:CONFIG;code=-"),
        (0.0, "E2E:VIEW;category=error;view=ErrorView;depth=1"),
    ]

    driver.wait_ready(0.1)

    assert restarts == []
    log = driver._log_path.read_text(encoding="utf-8")
    assert "error view" in log
    assert "no glance-to-app transition" in log


def test_the_paint_gate_restarts_an_error_view_that_is_not_the_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error after LoadingView went through the glance-to-app transition.

    `regression/unsupported-widget` reaches S:JSON from the LoadingView. A
    stalled launch leaves the screen on the glance (749 px, #462), while the
    painted error view is 8,609 px away, so the gate must still run.
    """
    driver = _paint_gate_driver(tmp_path, monkeypatch)
    painted = [False, True]
    restarts: list = []
    monkeypatch.setattr(driver, "_app_painted", lambda *args: painted.pop(0))
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )
    driver._events = [
        (0.0, "E2E:VIEW;category=glance;view=GlanceSitemapView;depth=1"),
        (0.0, "E2E:VIEW;category=sitemap;view=LoadingView;depth=1"),
        (0.0, "E2E:ERRORVIEW;id=S:JSON;code=-"),
        (0.0, "E2E:VIEW;category=error;view=ErrorView;depth=1"),
    ]

    driver.wait_ready(0.1)

    assert restarts == [1], "a stalled error view is still a stalled launch"
    log = driver._log_path.read_text(encoding="utf-8")
    assert "the app is open but not painted" in log
    assert "no glance-to-app transition to gate" not in log


def test_the_paint_gate_restarts_an_offline_initial_error_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S:OFFLINE is an initial view, but it is not the configuration error.

    `extended/connection-offline-ble` starts on the offline error view. Its
    painted screen is far from the glance on fenix7, so a launch that stays on
    the glance is a stall the gate must restart.
    """
    driver = _paint_gate_driver(tmp_path, monkeypatch)
    painted = [False, True]
    restarts: list = []
    monkeypatch.setattr(driver, "_app_painted", lambda *args: painted.pop(0))
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )
    driver._events = [
        (0.0, "E2E:VIEW;category=glance;view=GlanceSitemapView;depth=1"),
        (0.0, "E2E:ERRORVIEW;id=S:OFFLINE;code=-"),
        (0.0, "E2E:VIEW;category=error;view=ErrorView;depth=1"),
    ]

    driver.wait_ready(0.1)

    assert restarts == [1], "only UI:CONFIG is exempt"
    log = driver._log_path.read_text(encoding="utf-8")
    assert "the app is open but not painted" in log
    assert "configuration error" not in log


def test_the_paint_gate_fails_after_its_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from e2e.sim.native import NATIVE_PAINT_GATE_ATTEMPTS

    driver = _paint_gate_driver(tmp_path, monkeypatch)
    restarts: list = []
    monkeypatch.setattr(driver, "_app_painted", lambda *args: False)
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )

    with pytest.raises(DriverError) as error:
        driver.wait_ready(0.1)

    assert "was not painted" in str(error.value)
    assert len(restarts) == NATIVE_PAINT_GATE_ATTEMPTS - 1


def test_the_paint_gate_can_be_disabled_for_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from e2e.sim.native import ENV_NATIVE_PAINT_GATE

    driver = _paint_gate_driver(tmp_path, monkeypatch)
    restarts: list = []
    monkeypatch.setattr(driver, "_app_painted", lambda *args: False)
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )
    monkeypatch.setenv(ENV_NATIVE_PAINT_GATE, "0")

    driver.wait_ready(0.1)

    assert restarts == []


def test_the_paint_gate_measures_the_screen_against_the_prelaunch_glance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    prelaunch = tmp_path / "glance.png"
    prelaunch.write_bytes(b"glance")
    driver._prelaunch_screenshot = prelaunch
    monkeypatch.setattr(driver, "screenshot", lambda path: Path(path))

    monkeypatch.setattr(driver, "pixel_difference", lambda a, b: 197654)
    monkeypatch.setattr(driver, "_colour_count", lambda path: 2)
    assert driver._app_painted() is False, "a blank window is not a painted app"

    monkeypatch.setattr(driver, "_colour_count", lambda path: 2828)
    monkeypatch.setattr(driver, "pixel_difference", lambda a, b: 749)
    assert driver._app_painted() is False, "a glance-sized difference is a stall"

    monkeypatch.setattr(driver, "pixel_difference", lambda a, b: 4244)
    assert driver._app_painted() is True

    monkeypatch.setattr(driver, "pixel_difference", lambda a, b: None)
    assert driver._app_painted() is True, "an unmeasurable screen is not restarted"


# -- the app is stopped with its whole process tree ---------------------------


def test_the_paint_gate_measurement_is_exposed_for_the_golden_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The golden guards reuse the paint gate's measurement, not a second one."""
    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )
    capture = tmp_path / "capture.png"
    capture.write_bytes(b"capture")

    assert driver.glance_difference(capture) is None, (
        "with no pre-launch glance there is nothing to measure against"
    )

    glance = tmp_path / "glance.png"
    glance.write_bytes(b"glance")
    driver._prelaunch_screenshot = glance
    assert driver.glance_difference(tmp_path / "absent.png") is None, (
        "a capture that does not exist cannot be measured"
    )

    seen: list = []
    monkeypatch.setattr(
        driver,
        "pixel_difference",
        lambda before, after: seen.append((Path(before), Path(after))) or 749,
    )

    assert driver.glance_difference(capture) == 749
    assert seen == [(glance, capture)], "the capture is compared with the glance"
    assert driver.paint_gate_threshold == 2000, (
        "the guard uses the paint gate's threshold, measured on the VM"
    )


def test_the_paint_gate_surfaces_a_readiness_error_without_restarting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the not-painted stall is retried; a readiness error is a result.

    The configuration-error scenarios legitimately never connect, and a
    deterministic launch failure must not become four minutes of restarts.
    """
    driver = create_driver(
        "native", layout=_layout(tmp_path), artifact_dir=tmp_path / "artifacts"
    )

    def fail(self, timeout_s=0.0):  # noqa: ANN001
        raise DriverError(
            "the app started with no connection mode: no E2E:CONNECTION event"
        )

    monkeypatch.setattr("e2e.sim.wine.WineSimulatorDriver.wait_ready", fail)
    restarts: list = []
    monkeypatch.setattr(
        driver, "_restart_for_paint_gate", lambda: restarts.append(1)
    )

    with pytest.raises(DriverError) as error:
        driver.wait_ready(0.1)

    assert "no connection mode" in str(error.value)
    assert restarts == [], "a readiness error is surfaced, not retried"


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
            "\tlibwebkit2gtk-4.1.so.0 => not found",
            "\tlibsoup-3.0.so.0 => not found",
            "\tlibwebkit2gtk-4.1.so.0 => not found",
        ]
    )
    assert parse_missing_libraries(output) == (
        "libwebkit2gtk-4.1.so.0",
        "libsoup-3.0.so.0",
    )
    assert parse_missing_libraries("") == ()
    assert parse_missing_libraries("not a dynamic executable") == ()
