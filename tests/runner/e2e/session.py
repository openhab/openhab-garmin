"""The native driver's X session: what accumulates, and the cheap reset (#461).

Measured in #461: after roughly 150 menu actions in one X session the native
simulator stops reporting app input for presses, while the app is painted, on a
normal sitemap view, and X reports the simulator focused.  `docker restart
openhab-garmin-e2e-runner-1` restores delivery.  The failure follows the
**session**, not the scenario or the simulator process: every scenario already
starts a fresh simulator, so the state that degrades lives in the display the
scenarios share.

This module owns the two things the harness can do about it without masking
anything:

* **Count** what the display has done - menu actions and simulator launches -
  in a small state file, keyed to the Xvfb process that is serving it.  The
  file lives across CLI invocations, so a day of repeated `e2e run` commands in
  one container is measured as one session, exactly like a `run --all`.
* **Reset the display** between scenarios - stop the simulator processes, the
  window manager and Xvfb, start Xvfb and the window manager again, and sweat
  the counters - when a measured proxy reaches its limit.  Nothing inside a
  scenario is ever touched, so a run is never interrupted.

What this module deliberately does not do:

* It never retries a press, changes `expect: input`, or adds a sleep.  A lost
  press still fails; this only keeps the display from reaching the state in
  which presses are lost.
* It never acts when there is no Xvfb for the display.  The Wine driver and a
  developer workstation have no session to reset, and the decision is then
  `None`, not a fake success.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

#: Default proxy: menu actions driven since the last reset.  The measured
#: failure appears at about 150 menu actions; a reset at 60 leaves most of that
#: as margin, while a clean `run --all` drives about 18 and never triggers it.
DEFAULT_MENU_LIMIT = 60

#: Default proxy: minutes of X server uptime since the last reset.  The two
#: measured degraded sessions were about 2 and 4 hours old, and the failed
#: block in the 2026-12-20 campaign started well inside the first two hours; a
#: 45-minute reset is the safety net for a symptom attributed to session age.
#: A two-hour campaign therefore resets twice, between scenarios, for a few
#: seconds each.  This is not the primary trigger: the menu count is the
#: measured correlate.
DEFAULT_MINUTE_LIMIT = 45

#: The counter file.  It must survive separate `e2e run` invocations, which is
#: why it is not per-artifacts, and it must be keyed to an Xvfb instance, which
#: is why it carries the pid and start time of the server it belongs to.
STATE_PATH = Path(os.environ.get("E2E_SESSION_STATE", "/tmp/e2e-session-state.json"))

#: The state file is rewritten by every menu action; a torn write must never be
#: read as counters, so writes go through a temporary file and `os.replace`.
_TMP_SUFFIX = ".tmp"

PROC = Path("/proc")

#: `Xvfb` must answer this before the driver may run; a reset that leaves no
#: display is a failure, not a slow start.
DISPLAY_READY_TIMEOUT_S = 30.0
#: A fresh Xvfb compiles its keymap before it can serve a window manager, and on
#: the 2-vCPU VM under a full campaign that took more than 30 s.  A reset between
#: scenarios is allowed to take a minute; returning before the WM owns the root
#: would leave the next scenario with no active window.
WM_READY_TIMEOUT_S = 60.0
TERM_WAIT_S = 8.0
KILL_WAIT_S = 4.0


class SessionError(RuntimeError):
    """The X session could not be reset; the caller must not pretend it was."""


@dataclass(frozen=True)
class XvfbIdentity:
    """The Xvfb process serving a display."""

    pid: int
    start_ticks: int
    display: str

    def same_process(self, other: Optional["XvfbIdentity"]) -> bool:
        return (
            other is not None
            and other.pid == self.pid
            and other.start_ticks == self.start_ticks
        )


@dataclass
class SessionState:
    """Counters that belong to one Xvfb process."""

    identity: Optional[XvfbIdentity]
    menu_actions: int = 0
    simulator_starts: int = 0
    resets: int = 0
    #: Wall-clock time the counters were first written, for a human log line.
    first_seen: float = 0.0

    def to_document(self) -> Dict[str, object]:
        return {
            "xvfb_pid": self.identity.pid if self.identity else None,
            "xvfb_start_ticks": self.identity.start_ticks if self.identity else None,
            "menu_actions": self.menu_actions,
            "simulator_starts": self.simulator_starts,
            "resets": self.resets,
            "first_seen": self.first_seen,
        }


@dataclass(frozen=True)
class ResetDecision:
    """Why the display is about to be reset, in the terms the summary prints."""

    reason: str
    menu_actions: int
    simulator_starts: int
    session_minutes: float


@dataclass
class ResetReport:
    """What a reset did, for the campaign summary and the log."""

    decision: ResetDecision
    xvfb_pid_before: int
    xvfb_pid_after: int
    windows_before: int
    windows_after: int
    openbox: str = "not running"
    simulators_stopped: int = 0

    def describe(self) -> str:
        return (
            f"restarted the X session: Xvfb {self.xvfb_pid_before} -> "
            f"{self.xvfb_pid_after}, window manager {self.openbox}, "
            f"{self.simulators_stopped} stray simulator process(es) stopped, "
            f"windows {self.windows_before} -> {self.windows_after}. "
            f"Trigger: {self.decision.reason}"
        )


# -- /proc helpers -----------------------------------------------------------
def _comm(pid: int) -> str:
    try:
        return (PROC / str(pid) / "comm").read_text(errors="replace").strip()
    except OSError:
        return ""


def _cmdline(pid: int) -> List[str]:
    try:
        raw = (PROC / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _start_ticks(pid: int) -> Optional[int]:
    """Field 22 of ``/proc/<pid>/stat``: the process start time in clock ticks."""
    try:
        text = (PROC / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    # `comm` can contain spaces and parentheses, so split on the last ')' and
    # count from the state field (field 3) that follows it.
    _head, _, tail = text.rpartition(")")
    fields = tail.split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def _environ(pid: int) -> Dict[str, str]:
    try:
        raw = (PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    values: Dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if b"=" not in entry:
            continue
        key, _, value = entry.partition(b"=")
        values[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return values


def _clock_ticks() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def _uptime_s() -> float:
    try:
        return float((PROC / "uptime").read_text().split()[0])
    except (OSError, IndexError, ValueError):
        return time.monotonic()


def _pids() -> List[int]:
    try:
        entries = os.listdir(PROC)
    except OSError:
        return []
    return sorted(int(entry) for entry in entries if entry.isdigit())


def xvfb_for(display: Optional[str] = None) -> Optional[XvfbIdentity]:
    """The Xvfb process serving ``display``, or ``None`` when there is none.

    ``None`` is a fact, not an error: the Wine driver, a developer workstation
    and a dry run have no session this module could reset.
    """
    target = display or os.environ.get("DISPLAY", "")
    if not target:
        # Without a display there is no session to count or reset.  Claiming one
        # would pick an unrelated Xvfb on a busy host.
        return None
    # Xvfb is named without a screen suffix; `:99.0` is the same server.
    target = target.split(".")[0]
    for pid in _pids():
        if _comm(pid) != "Xvfb":
            continue
        args = _cmdline(pid)
        if target and target not in args:
            # More than one Xvfb can exist on a busy host; only the one serving
            # this display is this run's session.
            continue
        ticks = _start_ticks(pid)
        if ticks is None:
            continue
        return XvfbIdentity(pid=pid, start_ticks=ticks, display=target or ":0")
    return None


def session_age_s(identity: XvfbIdentity) -> float:
    """Seconds since the X server started, from its /proc start time."""
    ticks = _clock_ticks()
    return max(0.0, _uptime_s() - (identity.start_ticks / float(ticks)))


# -- counters ----------------------------------------------------------------
def _state_path(value: Optional[Path]) -> Path:
    return Path(value) if value is not None else STATE_PATH


def _load(path: Path, identity: Optional[XvfbIdentity]) -> SessionState:
    if identity is None:
        return SessionState(identity=None)
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        document = {}
    stored = XvfbIdentity(
        pid=int(document.get("xvfb_pid") or 0),
        start_ticks=int(document.get("xvfb_start_ticks") or 0),
        display=identity.display,
    )
    if not identity.same_process(stored):
        # A different X server means a new session: the counters start again,
        # which is what makes "menu actions since container start" true.
        return SessionState(identity=identity, first_seen=time.time())
    return SessionState(
        identity=identity,
        menu_actions=int(document.get("menu_actions") or 0),
        simulator_starts=int(document.get("simulator_starts") or 0),
        resets=int(document.get("resets") or 0),
        first_seen=float(document.get("first_seen") or time.time()),
    )


def _save(path: Path, state: SessionState) -> None:
    document = state.to_document()
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + _TMP_SUFFIX)
        temporary.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        # Counting is a diagnostic and a trigger; a read-only /tmp must not
        # turn a correct scenario into a failure.  The next reset decision then
        # sees zero and cannot fire, which is honest: no counter, no claim.
        pass


def counters(state_path: Optional[Path] = None, display: Optional[str] = None) -> SessionState:
    path = _state_path(state_path)
    return _load(path, xvfb_for(display))


def record_menu_action(
    count: int = 1, state_path: Optional[Path] = None, display: Optional[str] = None
) -> SessionState:
    path = _state_path(state_path)
    identity = xvfb_for(display)
    state = _load(path, identity)
    if identity is None:
        return state
    state.menu_actions += max(0, int(count))
    _save(path, state)
    return state


def record_simulator_start(
    state_path: Optional[Path] = None, display: Optional[str] = None
) -> SessionState:
    path = _state_path(state_path)
    identity = xvfb_for(display)
    state = _load(path, identity)
    if identity is None:
        return state
    state.simulator_starts += 1
    _save(path, state)
    return state


# -- limits ------------------------------------------------------------------
def _limit_from_env(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def limits() -> Tuple[int, int]:
    """The effective ``(menu actions, minutes)`` limits; 0 disables one."""
    if os.environ.get("E2E_SESSION_RESET", "").strip() in ("0", "false", "no"):
        return (0, 0)
    return (
        _limit_from_env("E2E_SESSION_MENU_LIMIT", DEFAULT_MENU_LIMIT),
        _limit_from_env("E2E_SESSION_MINUTE_LIMIT", DEFAULT_MINUTE_LIMIT),
    )


def reset_decision(
    state_path: Optional[Path] = None,
    display: Optional[str] = None,
    menu_limit: Optional[int] = None,
    minute_limit: Optional[int] = None,
) -> Optional[ResetDecision]:
    """Whether this scenario boundary needs a reset, and on which proxy."""
    env_menu, env_minutes = limits()
    menu_limit = env_menu if menu_limit is None else menu_limit
    minute_limit = env_minutes if minute_limit is None else minute_limit
    identity = xvfb_for(display)
    if identity is None:
        return None
    state = _load(_state_path(state_path), identity)
    minutes = session_age_s(identity) / 60.0
    reasons: List[str] = []
    if menu_limit and state.menu_actions >= menu_limit:
        reasons.append(
            f"{state.menu_actions} menu actions since the last reset "
            f"(limit {menu_limit})"
        )
    if minute_limit and minutes >= minute_limit:
        reasons.append(f"the X session is {minutes:.0f} minutes old (limit {minute_limit})")
    if not reasons:
        return None
    reason = " and ".join(reasons)
    return ResetDecision(
        reason=reason,
        menu_actions=state.menu_actions,
        simulator_starts=state.simulator_starts,
        session_minutes=minutes,
    )


# -- the reset ---------------------------------------------------------------
def _root_windows(display: str) -> int:
    """How many windows the root currently has, or -1 when it cannot be read."""
    xwininfo = shutil.which("xwininfo")
    if xwininfo is None:
        return -1
    try:
        completed = subprocess.run(
            [xwininfo, "-root", "-children"],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "DISPLAY": display},
        )
    except (OSError, subprocess.SubprocessError):
        return -1
    count = 0
    for line in (completed.stdout or "").splitlines():
        if re.match(r"\s*0x[0-9a-fA-F]+\s", line):
            count += 1
    return count


def _display_answers(display: str, timeout_s: float = 2.0) -> bool:
    xdpyinfo = shutil.which("xdpyinfo")
    if xdpyinfo is None:
        return False
    try:
        completed = subprocess.run(
            [xdpyinfo, "-display", display],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env={**os.environ, "DISPLAY": display},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _window_manager(display: str) -> str:
    wmctrl = shutil.which("wmctrl")
    if wmctrl is None:
        return ""
    try:
        completed = subprocess.run(
            [wmctrl, "-m"],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "DISPLAY": display},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in (completed.stdout or "").splitlines():
        if line.lower().startswith("name:"):
            return line.split(":", 1)[1].strip()
    return ""


def _openbox_running(display: str) -> bool:
    """True when openbox owns the root, whatever case wmctrl prints.

    `wmctrl -m` reports ``Name: Openbox``; the entrypoint's own
    ``grep '^Name: openbox'`` missed that and printed a false warning on every
    start, so this comparison is deliberately case-insensitive.
    """
    return _window_manager(display).lower() == "openbox"


def _alive(pid: int) -> bool:
    """True while the process exists **and** is not a zombie.

    The container's window manager is a background child of the entrypoint, and
    the entrypoint ends in ``sleep infinity``: a killed openbox is reaped by
    nobody, so ``kill(pid, 0)`` keeps succeeding for a zombie.  That is dead, not
    running, and waiting on it would fail every reset.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    try:
        text = (PROC / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return False
    state = text.rpartition(")")[2].split()
    if state and state[0] == "Z":
        return False
    return True


def _terminate(pid: int, label: str) -> None:
    """SIGTERM, then SIGKILL, and say when neither worked."""
    for sig, wait_s in ((signal.SIGTERM, TERM_WAIT_S), (signal.SIGKILL, KILL_WAIT_S)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        except OSError as error:
            raise SessionError(f"could not signal {label} PID {pid}: {error}") from error
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if not _alive(pid):
                return
            time.sleep(0.1)
    raise SessionError(f"{label} PID {pid} did not exit after SIGTERM and SIGKILL")


def _pids_for(
    display: str,
    names: Sequence[str] = (),
    cmdline_needles: Sequence[str] = (),
) -> List[int]:
    """Processes on ``display`` matched by ``comm`` or by a command-line token."""
    found: List[int] = []
    wanted = set(names)
    for pid in _pids():
        comm = _comm(pid)
        args = _cmdline(pid)
        haystack = " ".join(args).lower()
        if comm not in wanted and not any(
            needle.lower() in haystack for needle in cmdline_needles
        ):
            continue
        environment = _environ(pid)
        owner_display = environment.get("DISPLAY")
        # An unreadable environment is not evidence of another display, so only
        # a *different* DISPLAY excludes the process.
        if owner_display and owner_display != display:
            continue
        found.append(pid)
    return found


def _start(
    argv: Sequence[str], label: str, log_path: Path, display: str
) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("a", encoding="utf-8")
    try:
        process = subprocess.Popen(
            list(argv),
            stdout=handle,
            stderr=subprocess.STDOUT,
            env={**os.environ, "DISPLAY": display},
            start_new_session=True,
        )
    except OSError as error:
        raise SessionError(f"could not start {label}: {error}") from error
    finally:
        handle.close()
    try:
        with Path("/tmp/e2e-session-start.log").open("a", encoding="utf-8") as record:
            record.write(
                f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                f"{label} DISPLAY={display} pid={process.pid} "
                f"argv={list(argv)}\n"
            )
    except OSError:
        pass
    return process


def _wait_for(predicate, timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise SessionError(f"{what} did not answer within {timeout_s:.0f}s")


def _reset_state(identity: XvfbIdentity, state_path: Path, prior: SessionState) -> None:
    _save(
        state_path,
        SessionState(
            identity=identity,
            resets=prior.resets + 1,
            first_seen=time.time(),
        ),
    )


def restart_x_session(
    display: Optional[str] = None,
    state_path: Optional[Path] = None,
    decision: Optional[ResetDecision] = None,
) -> ResetReport:
    """Restart the display and the window manager, keeping the container.

    The simulator and ``monkeydo`` are stopped too: a session reset between
    scenarios is exactly the moment no app should be running, and a stray
    process would hold a window on the new display and re-create the state this
    exists to remove.

    Raises :class:`SessionError` on anything that would leave the display
    unusable or half-reset.  Callers must surface that as a failure: continuing
    a campaign after a failed reset would attribute the next press loss to the
    app.
    """
    target = display or os.environ.get("DISPLAY", ":99")
    identity = xvfb_for(target)
    if identity is None:
        raise SessionError(
            f"no Xvfb is serving {target}, so there is no session to reset"
        )
    state_path = _state_path(state_path)
    prior = _load(state_path, identity)
    if decision is None:
        decision = ResetDecision(
            reason="manual reset",
            menu_actions=prior.menu_actions,
            simulator_starts=prior.simulator_starts,
            session_minutes=session_age_s(identity) / 60.0,
        )

    xvfb_args = _cmdline(identity.pid)[1:]
    xvfb_binary = ""
    try:
        xvfb_binary = os.readlink(PROC / str(identity.pid) / "exe")
    except OSError:
        xvfb_binary = shutil.which("Xvfb") or ""
    if not xvfb_binary or "deleted" in xvfb_binary:
        xvfb_binary = shutil.which("Xvfb") or ""
    if not xvfb_binary:
        raise SessionError("the running Xvfb names no executable to start again")

    openbox_pids = _pids_for(target, names=("openbox",))
    openbox_args: List[str] = []
    openbox_binary = ""
    if openbox_pids:
        openbox_args = _cmdline(openbox_pids[0])[1:]
        try:
            openbox_binary = os.readlink(PROC / str(openbox_pids[0]) / "exe")
        except OSError:
            openbox_binary = shutil.which("openbox") or ""
        if not openbox_binary:
            raise SessionError(
                "a window manager is running but names no executable to start "
                "again; the display would be left without one"
            )

    simulator_pids = _pids_for(
        target, names=("simulator",), cmdline_needles=("monkeydo",)
    )
    windows_before = _root_windows(target)

    for pid in simulator_pids:
        _terminate(pid, "simulator")
    for pid in openbox_pids:
        _terminate(pid, "window manager")
    _terminate(identity.pid, "Xvfb")

    display_number = target.split(":")[-1].split(".")[0]
    for path in (
        Path(f"/tmp/.X11-unix/X{display_number}"),
        Path(f"/tmp/.X{display_number}-lock"),
    ):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise SessionError(f"could not remove {path}: {error}") from error

    _start(
        [xvfb_binary, *xvfb_args],
        "Xvfb",
        Path("/tmp/e2e-session-xvfb.log"),
        target,
    )
    _wait_for(
        lambda: _display_answers(target),
        DISPLAY_READY_TIMEOUT_S,
        f"Xvfb on {target}",
    )

    openbox_state = "not running"
    if openbox_binary:
        openbox = _start(
            [openbox_binary, *openbox_args],
            "openbox",
            Path("/tmp/e2e-session-openbox.log"),
            target,
        )
        # The first window manager after a fresh Xvfb started before the server
        # finished its first keymap compile once in a probe, and openbox then
        # exited with "Failed to open the display" even though xdpyinfo had
        # already answered.  A dead child is not a window manager, so give it
        # one clean retry after the server settles instead of waiting 10 s for a
        # wmctrl that can never answer.
        time.sleep(0.3)
        if openbox.poll() is not None:
            time.sleep(0.7)
            openbox = _start(
                [openbox_binary, *openbox_args],
                "openbox",
                Path("/tmp/e2e-session-openbox.log"),
                target,
            )
        _wait_for(
            lambda: _openbox_running(target),
            WM_READY_TIMEOUT_S,
            "the window manager",
        )
        openbox_state = "openbox"

    new_identity = xvfb_for(target)
    if new_identity is None:
        raise SessionError("Xvfb started but no process serves the display")
    windows_after = _root_windows(target)
    report = ResetReport(
        decision=decision,
        xvfb_pid_before=identity.pid,
        xvfb_pid_after=new_identity.pid,
        windows_before=windows_before,
        windows_after=windows_after,
        openbox=openbox_state,
        simulators_stopped=len(simulator_pids),
    )
    _reset_state(new_identity, state_path, prior)
    return report
