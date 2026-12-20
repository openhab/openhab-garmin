"""The session proxies and the preventive X reset (#461).

The reset itself needs a live Xvfb and is validated on the VM; these tests cover
the parts that decide behaviour: what is counted, when a reset is due, that a
display-less host never pretends to count, and that the campaign summary names
the scenario a restart happened before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from e2e import reporting, session
from e2e.sim.native import NativeSimulatorDriver
from e2e.sim.menus import MenuSelection


def _stat_line(pid: int, start_ticks: int) -> str:
    # fields after the last ')' are state (field 3) onwards; the 20th entry is
    # field 22, the start time.  `comm` keeps a space and a parenthesis so the
    # parser's "split on the last )" is exercised.
    tail = ["S", *[str(index) for index in range(1, 20)], str(start_ticks)]
    return f"{pid} (Xvfb :99) " + " ".join(tail) + "\n"


def _fake_proc(tmp_path: Path, pid: int = 123, start_ticks: int = 19) -> Path:
    root = tmp_path / "proc"
    root.mkdir(parents=True)
    (root / "uptime").write_text("1000.00 1000.00\n", encoding="utf-8")
    entry = root / str(pid)
    entry.mkdir()
    (entry / "comm").write_text("Xvfb\n", encoding="utf-8")
    (entry / "cmdline").write_bytes(b"Xvfb\0:99\0-screen\00\01920x1080x24\0")
    (entry / "stat").write_text(_stat_line(pid, start_ticks), encoding="utf-8")
    (entry / "environ").write_bytes(b"DISPLAY=:99\0")
    return root


@pytest.fixture()
def proc(tmp_path: Path, monkeypatch) -> Path:
    root = _fake_proc(tmp_path)
    monkeypatch.setattr(session, "PROC", root)
    monkeypatch.setenv("DISPLAY", ":99")
    return root


def test_a_live_xvfb_is_found_and_its_age_read(tmp_path: Path, proc: Path) -> None:
    identity = session.xvfb_for(":99")
    assert identity is not None
    assert (identity.pid, identity.start_ticks) == (123, 19)
    # uptime 1000 s minus 19 ticks (0.19 s at CLK_TCK=100).
    assert session.session_age_s(identity) == pytest.approx(999.81, abs=0.1)


def test_menu_actions_are_counted_per_x_server(
    tmp_path: Path, proc: Path, monkeypatch
) -> None:
    state = tmp_path / "state.json"
    session.record_menu_action(3, state_path=state)
    session.record_menu_action(state_path=state)
    counters = session.counters(state_path=state)
    assert counters.menu_actions == 4
    assert counters.simulator_starts == 0

    # A new Xvfb is a new session: the counters start again rather than
    # carrying one server's menu volume into the next.
    monkeypatch.setattr(
        session, "PROC", _fake_proc(tmp_path / "second", pid=124, start_ticks=5000)
    )
    assert session.counters(state_path=state).menu_actions == 0


def test_simulator_starts_are_counted(tmp_path: Path, proc: Path) -> None:
    state = tmp_path / "state.json"
    session.record_simulator_start(state_path=state)
    session.record_simulator_start(state_path=state)
    assert session.counters(state_path=state).simulator_starts == 2


def test_without_an_x_server_nothing_is_counted_or_claimed(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "empty-proc"
    root.mkdir()
    (root / "uptime").write_text("10.00 10.00\n", encoding="utf-8")
    monkeypatch.setattr(session, "PROC", root)
    monkeypatch.setenv("DISPLAY", ":99")
    state = tmp_path / "state.json"

    assert session.xvfb_for(":99") is None
    assert session.record_menu_action(5, state_path=state).identity is None
    assert not state.exists(), "a display-less host must not write a session file"
    assert session.reset_decision(state_path=state, display=":99") is None
    with pytest.raises(session.SessionError):
        session.restart_x_session(display=":99", state_path=state)


def test_the_decision_names_the_proxy_that_fired(tmp_path: Path, proc: Path) -> None:
    state = tmp_path / "state.json"
    session.record_menu_action(105, state_path=state)
    session.record_simulator_start(state_path=state)

    decision = session.reset_decision(
        state_path=state, menu_limit=100, minute_limit=90
    )
    assert decision is not None
    assert "105 menu actions" in decision.reason
    assert decision.menu_actions == 105
    assert decision.simulator_starts == 1

    # Under the limits: no reset, so a normal campaign is never restarted.
    assert (
        session.reset_decision(state_path=state, menu_limit=200, minute_limit=90)
        is None
    )
    # 0 disables a proxy, and both disabled means no decision at all.
    assert session.reset_decision(state_path=state, menu_limit=0, minute_limit=0) is None


def test_the_time_proxy_fires_on_an_old_display(
    tmp_path: Path, monkeypatch
) -> None:
    root = _fake_proc(tmp_path, pid=7, start_ticks=0)
    (root / "uptime").write_text("7200.00 7200.00\n", encoding="utf-8")
    # 7200 s - 0 = 120 minutes, over the 90-minute limit.
    monkeypatch.setattr(session, "PROC", root)
    monkeypatch.setenv("DISPLAY", ":99")
    state = tmp_path / "state.json"
    decision = session.reset_decision(
        state_path=state, menu_limit=1000, minute_limit=90
    )
    assert decision is not None
    assert "minutes old" in decision.reason


def test_environment_can_disable_the_reset(monkeypatch) -> None:
    monkeypatch.setenv("E2E_SESSION_RESET", "0")
    assert session.limits() == (0, 0)
    monkeypatch.delenv("E2E_SESSION_RESET")
    monkeypatch.setenv("E2E_SESSION_MENU_LIMIT", "42")
    assert session.limits() == (42, session.DEFAULT_MINUTE_LIMIT)


def test_the_stray_sweep_matches_the_java_child_and_the_display(
    tmp_path: Path, proc: Path, monkeypatch
) -> None:
    """`monkeydo` is bash around MonkeyDoDeux; both must be swept, per display."""

    def add(pid: int, comm: str, cmdline: bytes, environ: bytes) -> None:
        entry = proc / str(pid)
        entry.mkdir()
        (entry / "comm").write_text(comm + "\n", encoding="utf-8")
        (entry / "cmdline").write_bytes(cmdline)
        (entry / "stat").write_text(_stat_line(pid, 19), encoding="utf-8")
        (entry / "environ").write_bytes(environ)

    add(200, "java", b"java\0com.garmin.MonkeyDoDeux\0-f\0app.prg\0", b"DISPLAY=:99\0")
    add(201, "java", b"java\0com.garmin.MonkeyDoDeux\0-f\0app.prg\0", b"DISPLAY=:98\0")

    found = session._pids_for(
        ":99", names=("simulator",), cmdline_needles=("monkeydo",)
    )
    assert 200 in found, "the Java child's class name must match case-insensitively"
    assert 201 not in found, "another display's process must not be swept"


def test_the_window_manager_check_accepts_the_case_wmctrl_prints(
    monkeypatch,
) -> None:
    """`wmctrl -m` prints `Name: Openbox`; a lowercase compare once never matched.

    The entrypoint's own `grep '^Name: openbox'` missed it too and printed a
    false "openbox did not take the root" warning on every start.
    """
    monkeypatch.setattr(session, "_window_manager", lambda display: "Openbox")
    assert session._openbox_running(":99") is True
    monkeypatch.setattr(session, "_window_manager", lambda display: "openbox")
    assert session._openbox_running(":99") is True
    monkeypatch.setattr(session, "_window_manager", lambda display: "")
    assert session._openbox_running(":99") is False


# -- the app is stopped with its whole process tree ---------------------------
def test_the_app_process_group_is_stopped_with_its_child(tmp_path: Path) -> None:
    """`monkeydo` is a bash wrapper around Java; the JVM must not survive it.

    Measured on the VM: after a scenario passed, a `java ... MonkeyDoDeux`
    process with PPID 1 was still alive 53 minutes later, holding a console pipe
    and 60 MB. Repeated in a campaign, those are session state nothing else
    clears.
    """
    import os
    import subprocess
    import time

    if os.name != "posix":
        pytest.skip("process groups are a POSIX behaviour")

    from e2e.sim.wine import _group_members

    driver = _bare_native_driver(tmp_path)
    process = subprocess.Popen(
        ["bash", "-c", "sleep 60 & sleep 60"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert process.pid is not None
        group = os.getpgid(process.pid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(_group_members(group)) < 2:
            time.sleep(0.05)
        assert len(_group_members(group)) >= 2, "the fixture must have a child"

        driver._stop_process_group(process)
        assert _group_members(group) == [], "the child outlived the wrapper"
        process.wait(timeout=5)
    finally:
        try:
            process.kill()
        except OSError:
            pass


# -- the driver records the action it drives ---------------------------------
class _Recorder:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, count: int = 1) -> None:
        self.calls += count


def _bare_native_driver(tmp_path: Path) -> NativeSimulatorDriver:
    return NativeSimulatorDriver(
        layout=object(),
        artifact_dir=tmp_path / "artifacts",
        log=lambda message: None,
    )


def test_a_driven_menu_action_is_counted(tmp_path: Path, monkeypatch) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(session, "record_menu_action", recorder)
    driver = _bare_native_driver(tmp_path)

    monkeypatch.setattr(
        driver,
        "_ensure_clean_menu_state",
        lambda window, where: ("menu baseline: clean", []),
    )
    monkeypatch.setattr(driver, "_open_menu", lambda window, baseline, mnemonic: ("tap", 1))
    monkeypatch.setattr(driver, "_viewable_menu_windows", lambda baseline, quiet=False: [])
    monkeypatch.setattr(driver, "_send_menu_key", lambda window, keysym: None)
    monkeypatch.setattr(
        driver, "_close_menu_windows", lambda window, baseline: "menu closed"
    )
    monkeypatch.setattr(driver, "_menu_app_input", lambda started: {})

    selection = MenuSelection(("Settings", "Connection Type", "BLE", "Connected"))
    detail = driver._drive_menu("2097164", selection)
    assert recorder.calls == 1
    assert "Settings -> Connection Type -> BLE -> Connected" in detail


def test_every_repeated_key_is_primed_for_a_focus_change(
    tmp_path: Path, monkeypatch
) -> None:
    """A press with count > 1 must prime each key, not just the first.

    Measured in the 2026-12-20 baseline: `localisation-settings-menu-spa`
    pressed DOWN x4, the app moved its focus three times, and ENTER then opened
    the frame the fourth key should have left.  The drop is re-armed by a focus
    change between keys of the same press.
    """
    from e2e.sim.base import Button

    driver = _bare_native_driver(tmp_path)
    primed: list = []
    focused: list = []

    monkeypatch.setattr(driver, "_focus_window", lambda window: focused.append(window))
    monkeypatch.setattr(
        driver, "_prime_key_delivery", lambda window: primed.append(window)
    )
    monkeypatch.setattr(
        driver,
        "_run",
        lambda command, **kwargs: type(
            "Completed", (), {"returncode": 0, "stdout": "", "stderr": ""}
        )(),
    )
    monkeypatch.setattr("e2e.sim.wine.time.sleep", lambda seconds: None)

    driver._send_keys("2097164", Button.ENTER, "Return", 4, "test", hold=True)
    assert len(focused) == 4
    assert len(primed) == 4, "each key must get the primer, not only the first"


# -- the campaign summary says where it happened -----------------------------
def test_the_summary_names_no_restart_when_none_was_needed(tmp_path: Path) -> None:
    report = reporting.Report()
    report.maintenance_applies = True
    report.session_final = {
        "menu_actions": 12,
        "simulator_starts": 3,
        "resets": 0,
    }
    text = report.write_markdown(tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "No preventive X session reset was needed" in text
    assert "menu actions since the last reset: 12" in text
    document = json.loads(
        report.write_json(tmp_path / "report.json").read_text(encoding="utf-8")
    )
    assert document["maintenance"]["events"] == []
    assert document["maintenance"]["applicable"] is True


def test_a_wine_or_dry_run_summary_makes_no_session_claim(tmp_path: Path) -> None:
    report = reporting.Report()  # maintenance_applies is False by default
    text = report.write_markdown(tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "Session maintenance" not in text
    assert report.maintenance_summary() == []


def test_the_summary_names_the_scenario_and_the_trigger(tmp_path: Path) -> None:
    report = reporting.Report()
    report.add_maintenance(
        reporting.MaintenanceEvent(
            before_scenario="extended/localisation-glyphs-eng",
            reason="104 menu actions since the last reset (limit 100)",
            detail="Xvfb 15 -> 900, window manager openbox, windows 1 -> 1.",
            menu_actions=104,
            simulator_starts=11,
            session_minutes=63.0,
        )
    )
    text = report.write_markdown(tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "## Session maintenance" in text
    assert "extended/localisation-glyphs-eng" in text
    assert "104 menu actions since the last reset (limit 100)" in text
    assert "Xvfb 15 -> 900" in text

    document = json.loads(
        report.write_json(tmp_path / "report.json").read_text(encoding="utf-8")
    )
    event = document["maintenance"]["events"][0]
    assert event["before_scenario"] == "extended/localisation-glyphs-eng"
    assert event["ok"] is True

    console = "\n".join(report.maintenance_summary())
    assert "restarted before extended/localisation-glyphs-eng" in console


def test_a_failed_reset_is_reported_and_never_looks_like_a_pass(tmp_path: Path) -> None:
    report = reporting.Report()
    report.add_maintenance(
        reporting.MaintenanceEvent(
            before_scenario="smoke/nested-text",
            reason="120 menu actions since the last reset (limit 100)",
            detail="Xvfb did not answer within 20s",
            ok=False,
        )
    )
    text = report.write_markdown(tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "FAILED to restart" in text
    assert "Xvfb did not answer" in text
    assert "FAILED" in "\n".join(report.maintenance_summary())
