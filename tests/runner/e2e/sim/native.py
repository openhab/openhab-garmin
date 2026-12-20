"""The native (GTK) Linux simulator driver.

Why this driver exists
----------------------

The suite needs a connection-mode change **while the app runs**, and the only
route to it is the simulator's own menu. Under Wine the menu popups are drawn
inside the simulator window, so X cannot see their geometry and automation there
is pixel probing. The native build's menus are GTK widgets and therefore real X
windows; the whole interaction is a mnemonic plus arrow keys
(``sim/menus.py`` records the measured model). That is the capability, and it is
why ``native`` is the target driver rather than a second equal to ``wine``.

What is measured, and what is not
---------------------------------

Measured on the Windows SDK 9.3.0 ``simulator.exe`` (2026-11-28, the same binary
the guest runs under Wine): the menu bar is a real Win32 menu, its items have
stable ids, and selecting one changes the menu's check state — so the *model*
the key plan navigates is real.

Not measured anywhere yet: the native GTK build itself. The #402 spike proved
launch, input, text and HTTP for it, but not the menu plan, and this change was
written without a Linux host. Everything that could be made a pure function is
one and is unit-tested; :meth:`NativeSimulatorDriver.set_connection_mode` and the
transition scenarios must be validated on the dedicated VM before ``native``
replaces ``wine`` as the default. Until then ``wine`` stays the default and
``native`` is opt-in with ``--driver native``.

Setup requirements (from ``tests/docs/simulator-driver.md``, all load-bearing):

* ubuntu:24.04: the SDK 9.3.1 binary links ``webkit2gtk-4.1`` and
  ``libsoup-3.0``, which 24.04 ships (SDK 9.3.0's ``webkit2gtk-4.0`` pinned the
  image to 22.04, whose Wine cannot push the app). `prepare` checks ``ldd`` so
  a custom base without that stack fails with the library names instead of an
  opaque start failure;
* a regenerated gdk-pixbuf ``loaders.cache``, or the first draw aborts on an
  Adwaita SVG;
* ``XDG_DATA_DIRS=/usr/local/share:/usr/share``, ``GTK_THEME=Adwaita`` and
  ``GDK_BACKEND=x11``, or GTK never maps a window;
* no window manager; ``Xvfb`` alone is enough and ``matchbox`` breaks the
  display rectangle;
* device definitions under ``$HOME/.Garmin/ConnectIQ/Devices`` and the device
  font pack under ``$HOME/.Garmin/ConnectIQ/Fonts``;
* the simulator runs **in place** from the staged SDK. Its resources are
  resolved relative to the binary, and copying the binary alone makes its first
  image load assert (`image.IsOk()` in `InitFromImage`). The driver only sets
  the exec bit on the staged copy; it never copies the binary out;
* the native window is 446x700 for fenix7 on this build (Wine's is 409x600), so
  a whole-window golden is driver-specific and is re-captured, not compared;
* the single-instance lock ``$HOME/Sim-root``, which a simulator that died
  without being reaped leaves behind as a zombie PID.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .. import session
from ..sdk import require_native_simulator
from ..trace import parse_line, parse_lines
from .base import Button, CONNECTION_TRACE_MODES, DriverError
from .menubar import MENU_BAR_HEIGHT, describe_runs, ink_runs, settings_point
from .menus import (
    connection_menu_selections,
    menu_key_plan,
)
from .wine import (
    DEFAULT_KEY_DELAY_MS,
    DEFAULT_READY_TIMEOUT,
    ENV_KEY_PREFIX,
    KEY_HOLD_S,
    PROVEN_KEYSYMS,
    ScreenRect,
    WineSimulatorDriver,
    coordinate_mapper,
    crop_command,
    import_command,
    is_viewable,
    parse_ciq_log,
    parse_map_state,
    parse_screen_rect,
    png_problem,
    point_inside,
    tail,
    xdotool_key_command,
    xdotool_keydown_command,
    xdotool_keyup_command,
    xwininfo_id_command,
)

#: The native simulator's single-instance lock: a file in ``$HOME`` holding the
#: PID of the running instance. A simulator that died without being reaped stays
#: a zombie, ``kill(pid, 0)`` still succeeds, and every later start exits with
#: code 255 after only an AT-SPI warning. Sweeping the file is the recovery.
NATIVE_LOCK_NAME = "Sim-root"

DEFAULT_ARTIFACT_DIR = Path(tempfile.gettempdir()) / "openhab-garmin-e2e" / "native"

#: Where the native simulator keeps per-run data. Measured on the VM: it writes
#: ``/tmp/com.garmin.connectiq/GARMIN/APPS/...`` — the same layout as Wine's
#: prefix tree, rooted at ``$TMPDIR`` instead of the prefix. The app's sitemap
#: cache lives under ``APPS/DATA``, and its persisted property table under
#: ``APPS/SETTINGS``. The store is deleted **before the simulator process
#: starts**: the simulator reads and caches its settings state at start-up, so
#: deleting it under a running process leaves ``Properties.getValue()`` with a
#: dangling table and the app dies with ``Unexpected Type Error``
#: (``AppSettings.mc:159``, measured at `75d548d`). With no simulator running the
#: simulator recreates ``<APP>.SET`` from the PRG's compiled properties at push.
#: ``GARMIN/Settings`` is device state the harness provisions, so it is never
#: cleared.
NATIVE_PERSISTENCE_DIR = "com.garmin.connectiq"

#: Directories the native simulator uses, relative to its persistence root (and
#: to ``$HOME/.Garmin/ConnectIQ`` for a build that keeps its data there). The
#: cache and TEMP are cleared before each app launch; ``GARMIN/Settings`` and
#: ``LOGS`` are never touched.
NATIVE_APP_DATA_HINTS = (
    "GARMIN/APPS/DATA",
    "GARMIN/APPS/TEMP",
)

#: The persisted property table, cleared before the simulator process starts
#: (see :data:`NATIVE_PERSISTENCE_DIR`); it must never be cleared while one runs.
NATIVE_PERSISTED_STORE_HINTS = ("GARMIN/APPS/SETTINGS",)
NATIVE_CIQ_LOG_HINTS = ("GARMIN/APPS/LOGS/CIQ_LOG.YML",)
NATIVE_INI_HINT = "simulator.ini"

#: Pin the device canvas instead of detecting it, in screen coordinates:
#: ``x,y,width,height``. The native build draws the canvas at a different offset
#: than the device definition's art-space ``display.location``; the escape hatch
#: exists for a build the detector cannot read.
ENV_NATIVE_SCREEN_RECT = "E2E_NATIVE_SCREEN_RECT"

#: How many ``Escape`` presses are used to close a menu window that is still
#: **viewable** after the connection menu was driven, and how long each is
#: waited for.
MENU_CLOSE_ATTEMPTS = 3
MENU_CLOSE_TIMEOUT_S = 2.0

#: How many times the Settings action is tried before the menu is declared not to
#: have opened, and how long each attempt waits for a viewable popup. The
#: accelerator is unreliable without a window manager, so it is retried rather
#: than trusted, and no arrow is ever sent into a menu that is not open. The wait
#: polls in 100 ms steps up to this bound because the popup is rasterised on a
#: software renderer: measured at `e03b878`, a tap that *did* open the menu was
#: still not viewable when its own check ran.
MENU_OPEN_ATTEMPTS = 3
MENU_OPEN_TIMEOUT_S = 3.0

#: How the mnemonic is sent, cycled per attempt: a single ``key`` tap, then Alt
#: held around the letter, then a **mouse click on the ``Settings`` label**. The
#: first two are ordinary GTK activation paths and both failed on a bare Xvfb
#: (measured at ``4dad35c``: three attempts, two variants, no popup in either
#: transition scenario), which is why the click variant exists: a person opens
#: this menu with the pointer, and clicks demonstrably reach this window.
MENU_OPEN_VARIANTS: Tuple[str, ...] = ("tap", "hold", "click")

#: App events a driven menu must never produce. Both are emitted only from the
#: input delegate, so either one proves a key reached the app as a real device
#: press while the menu was being driven. Measured at #458: with `Return` as the
#: activation key (it is the device's SELECT) the app received INPUT/SELECT
#: during each action, acted on a press the scenario never sent, and the press
#: after the menu was then reported as lost because the app was sitting on the
#: system sync screen its own spurious command had opened.
MENU_LEAK_EVENTS: Tuple[str, ...] = ("INPUT", "SELECT")

#: Pin the menu-bar click point in window coordinates (``x,y``) instead of
#: computing it from the capture. Emergency escape hatch for a build whose menu
#: bar the run detector cannot read.
ENV_NATIVE_SETTINGS_POINT = "E2E_NATIVE_SETTINGS_POINT"

#: Height of the window's menu-bar strip, pinned when the default does not match
#: the build. The labels are the only ink in that strip.
ENV_NATIVE_MENU_BAR_HEIGHT = "E2E_NATIVE_MENU_BAR_HEIGHT"

#: Measurement switch: behave as if there were no window manager - skip
#: ``windowactivate`` and use ``windowfocus`` only. Two runs of the same head, with
#: and without it, answer whether activation is what makes input ineffective on the
#: glance (measured at `bbe48c6`: both the keyboard and the mouse press produce no
#: view change at all, with correct coordinates and the window focused).
ENV_NATIVE_NO_WM = "E2E_NATIVE_NO_WM"

#: Measurement switch: activate the simulator's **content child** instead of its top
#: level. Measured at `825c33b`, the content child is `448x609 at +378+241` around the
#: `446x607` top level, and it is the window the pointer actually resolves to.
ENV_NATIVE_ACTIVATE_CHILD = "E2E_NATIVE_ACTIVATE_CHILD"

#: Measurement switch: which window receives the click. ``""`` (or ``absolute``) keeps
#: the absolute move, where X delivers the event to whatever window is under the
#: pointer; ``top`` and ``child`` move **and click** through
#: ``xdotool mousemove --window <id> ... click 1`` so the target is explicit.
#:
#: Measured at `285a945`: with the absolute default the launch works
#: (`smoke/launch-and-poll` reaches its golden, `connection-ble-wifi` passed twice,
#: 181.1 s and 184.6 s). A later revision converted the coordinates per target and made
#: ``top`` the default; both targets then failed at step 0, so that conversion is
#: reverted and this stays a measurement switch rather than the default.
ENV_NATIVE_CLICK_WINDOW = "E2E_NATIVE_CLICK_WINDOW"

#: The window a click is delivered to when the switch is unset: ``top``.
#:
#: **Not established as a fix.** At `42d1076`, `top` passed twice and `child` failed
#: three times - but at `4c20d37` the default ``top`` failed `connection-ble-wifi` twice
#: with the *same* signature as `child` (`menu bar strip: unchanged`, `0 newly
#: viewable`), so that was a small-sample coincidence. The variable is per **run**, not
#: per target: a run either opens the menu on attempt 1 or never opens it in three
#: attempts with two input mechanisms. ``top`` stays the default only because it is an
#: explicit target and the absolute move never worked at any head; ``child`` and
#: ``absolute`` remain escape hatches, and activation is now logged before every attempt
#: so a passing and a failing run can be compared directly.
DEFAULT_CLICK_WINDOW = "top"

#: Opt-in measurement: ``1`` clicks button 1 at the canvas centre before a press
#: retry, as the GTK widget-focus experiment.
#:
#: GTK's widget focus is invisible from X. This click is the way a user would
#: hand it to the draw area, but it must be proven focus-only first: a click that
#: selects would send a command. ``contract-test --driver native`` has the
#: ``canvas-click-focus-only`` case for that proof; until it passes, this switch
#: is an experiment, not a default.
ENV_NATIVE_FOCUS_CLICK = "E2E_NATIVE_FOCUS_CLICK"

#: The keysym the driver taps to consume the key event the simulator drops after
#: its window gains focus.
#:
#: #446 measured the drop with `F13`, an unmapped spare key that has no device
#: binding and no simulator accelerator.  `F13` is sent by `xdotool` through a
#: **temporary keymap remap**, which makes Xvfb recompile its XKB keymap on every
#: primer.  Measured on the VM (2026-12-20), a menu- and press-heavy session
#: logged 117 of those compiles, and the remap is the only thing a primer does
#: that is visible to every client on the display - the kind of session state
#: #461 tracks.  `Shift_L` consumes the same dropped key event with no keymap
#: change, and the measurement recorded in `simulator-driver.md` has it working:
#: 3/3 `smoke/input-delivery-first-press` and 2/2
#: `extended/localisation-settings-menu-eng`.  It is the default now; `F13`
#: stays available through `E2E_NATIVE_PRIME_KEYSYM=F13` for an A/B.
NATIVE_PRIME_KEYSYM = "Shift_L"

#: Measurement switch: ``1`` disables the primer so the same head can be run with
#: and without it. The primer is the default because the drop is measured and
#: deterministic (see ``_prime_key_delivery``).
ENV_NATIVE_NO_PRIME = "E2E_NATIVE_NO_PRIME"

#: Measurement switch: the keysym the primer taps. The default is `Shift_L`,
#: which needs no keymap remap; `F13` (the #446 lab) and any other keysym can be
#: compared with this override.
ENV_NATIVE_PRIME_KEYSYM = "E2E_NATIVE_PRIME_KEYSYM"

#: How many fresh simulator starts the paint gate allows before it fails. The
#: stall is a per-process condition, measured in roughly two runs in five, so a
#: restart is the retry. Six attempts leave about one run in two hundred, but
#: they do **not** fit a 300 s scenario budget: an attempt costs 41-57 s on the
#: guest (the 20 s dwell plus the launch and the first poll), so six fresh starts
#: are 246-344 s before any other step. A scenario that can need them must budget
#: for them; `extended/localisation-toast-offline-command.yaml` has the measured
#: arithmetic.
NATIVE_PAINT_GATE_ATTEMPTS = 6

#: Measurement switch: ``0`` disables the paint gate so the same head can be run
#: with and without it. The gate is on by default because the stall is measured
#: and the restart is the only recovery that works.
ENV_NATIVE_PAINT_GATE = "E2E_NATIVE_PAINT_GATE"

#: A screen with this few colours is blank (a painted view has thousands; the
#: simulator's blank window has 2). Blank is a third post-launch state, next to
#: "painted" and "still the glance", and it is equally unusable.
NATIVE_BLANK_SCREEN_COLOURS = 10

#: The one error view the paint gate leaves alone: the configuration error is
#: shown directly and can be only ~1132 px from the glance on edge540 (#446).
#: Any other error view does go through the glance-to-app transition.
CONFIG_ERROR_ID = "UI:CONFIG"


def _paint_gate_enabled() -> bool:
    return os.environ.get(ENV_NATIVE_PAINT_GATE, "").strip() not in ("0", "false", "no")


#: Keysyms this build has proven, on top of the two the shared Driver proved.
#:
#: Measured at `70ca006`: the launch reached the app on every run through
#: `keydown/keyup` on `Down` and `Return`, and at the same head a scenario press
#: of `ENTER` failed with "the app reported no input derived from the press:
#: mechanism=mouse ... pointer verified" while the pointer sat at the right point
#: (`(735,387)` for window `+379+242` and a declared `(356,145)`). Keys are
#: delivered on this build; synthetic clicks at device coordinates are not.
#:
#: `MENU` and `START` are absent on purpose. Their bindings (`ctrl+m`, `ctrl+s`)
#: are the simulator's own accelerators, not the watch's buttons, so pressing
#: them opens the simulator's menu rather than the device's — they stay on the
#: declared hit area, and their clicks are measured like any other.
NATIVE_PROVEN_KEYSYMS: Mapping[Button, str] = {
    **PROVEN_KEYSYMS,
    Button.ENTER: "Return",
    Button.BACK: "Escape",
}

#: The strip comparison that says "a menu opened over the bar": sample every Nth
#: pixel of the strip and require this fraction of the samples to have changed
#: between the capture before the key and the one after. Absolute tests are wrong in
#: both directions - a clean bar is one continuous run, and a covered one is too
#: (measured at `a094cc9`: "1 run covering 446/446" for a *closed* bar, which made an
#: absolute test report the menu open before any key was sent) - so only a change
#: relative to the clean strip can mean anything.
MENU_STRIP_SAMPLE_STEP = 4
MENU_STRIP_CHANGE_THRESHOLD = 0.05


#: How long the lock sweep waits after TERM and after KILL before removing the
#: lock anyway. A stale lock makes the simulator exit with code 255, so the file
#: is never left behind waiting for a process that will not die.
LOCK_SWEEP_TERM_WAIT_S = 5.0
LOCK_SWEEP_KILL_WAIT_S = 2.0

#: ``SIGKILL`` does not exist on Windows, where the unit tests run; the driver
#: itself is Linux-only, so falling back to TERM there changes nothing at run time.
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)

#: Minimum fraction of non-background pixels a screen-sized region must contain
#: before the detector calls it the device canvas.
MIN_CANVAS_INK = 0.005

#: How many captures the canvas detector may take before it gives up. Two
#: consecutive captures must agree: the same screen located at two different
#: offsets in one session is a false premise, not a canvas (measured at
#: `a2d0523`: `+78+139`, `+78+136`, `+78+91` and `+77+237` for one screen).
CANVAS_DETECT_ROUNDS = 4

_PIXEL_LINE = re.compile(r"^\s*(\d+),(\d+):\s*\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)")


@dataclass(frozen=True)
class CanvasDetection:
    """A screen-sized region found in a window capture."""

    x: int
    y: int
    width: int
    height: int
    ink: int
    area: int

    @property
    def fraction(self) -> float:
        return self.ink / self.area if self.area else 0.0


def parse_pixel_dump(text: str) -> Tuple[Tuple[int, int, int], ...]:
    """Row-major RGB tuples from ImageMagick's ``txt:-`` output.

    ``convert -depth 8 txt:-`` writes ``x,y: (r,g,b) #hex name`` per pixel; the
    header and any alpha channel are ignored.
    """
    pixels: List[Tuple[int, int, int]] = []
    for line in (text or "").splitlines():
        match = _PIXEL_LINE.match(line)
        if match is None:
            continue
        pixels.append((int(match.group(3)), int(match.group(4)), int(match.group(5))))
    return tuple(pixels)


def locate_canvas(
    pixels: Sequence[Tuple[int, int, int]],
    width: int,
    height: int,
    screen_width: int,
    screen_height: int,
    *,
    min_ink_fraction: float = MIN_CANVAS_INK,
) -> Optional[CanvasDetection]:
    """Top-left of the screen-sized region with the most non-background pixels.

    The window's most common colour is its background. The device canvas is the
    one screen-sized region whose pixels differ from it (watch face, text,
    widgets), so the search maximises that count with a summed-area table.
    Returns ``None`` when no region reaches ``min_ink_fraction``: the capture
    then contains no canvas, and a pixel verdict would be meaningless.
    """
    if (
        width <= 0
        or height <= 0
        or screen_width <= 0
        or screen_height <= 0
        or screen_width > width
        or screen_height > height
        or len(pixels) != width * height
    ):
        return None
    background = Counter(pixels).most_common(1)[0][0]
    integral = [[0] * (width + 1) for _ in range(height + 1)]
    for y in range(height):
        row_total = 0
        offset = y * width
        for x in range(width):
            if pixels[offset + x] != background:
                row_total += 1
            integral[y + 1][x + 1] = integral[y][x + 1] + row_total
    best: Optional[Tuple[int, int]] = None
    best_score = -1
    for oy in range(height - screen_height + 1):
        bottom = integral[oy + screen_height]
        top = integral[oy]
        for ox in range(width - screen_width + 1):
            right = ox + screen_width
            score = bottom[right] - top[right] - bottom[ox] + top[ox]
            if score > best_score:
                best_score = score
                best = (ox, oy)
    area = screen_width * screen_height
    if best is None or best_score < max(1, int(area * min_ink_fraction)):
        return None
    return CanvasDetection(
        x=best[0],
        y=best[1],
        width=screen_width,
        height=screen_height,
        ink=best_score,
        area=area,
    )

#: Tools the driver runs. ``import``, ``convert`` and ``identify`` are
#: ImageMagick; ``xwininfo`` is how the driver sees that a menu popup opened,
#: which under Wine it cannot.
NATIVE_TOOLS = ("xdotool", "xwininfo", "xdpyinfo", "import", "convert", "identify")

#: The libraries the native binary needs. Ubuntu 24.04 is the image base because
#: it ships ``libwebkit2gtk-4.1``, ``libsoup-3.0`` and Wine 9.0, which the SDK
#: 9.3.1 simulator and the ``wine`` driver both need. This list feeds the
#: ``ldd`` message, so a *custom* ``RUNNER_BASE_IMAGE`` without that stack fails
#: with the missing library and these package names instead of an opaque start
#: failure; the default base is already correct.
NATIVE_PACKAGES = (
    "libgtk-3-0t64",
    "libwebkit2gtk-4.1-0",
    "libsoup-3.0-0",
    "libsm6",
    "libsecret-1-0",
    "libnotify4",
    "libusb-1.0-0",
    "librsvg2-common",
    "xvfb",
    "x11-utils",
    "x11-xkb-utils",
    "xauth",
    "xdotool",
    "imagemagick",
)


_WM_NAME = re.compile(r"^Name:\s*(.+?)\s*$", re.MULTILINE)
_ACTIVE_WINDOW = re.compile(r"window id #\s*(0x[0-9a-fA-F]+)")


def parse_wname(output: str) -> str:
    """The window manager's name from ``wmctrl -m``, or ``""``.

    ``wmctrl -m`` prints ``Name: openbox`` and ``Class: N/A``; an empty name means
    ``No window manager could be found``, which is the state a bare ``Xvfb``
    reports.
    """
    match = _WM_NAME.search(output or "")
    return match.group(1) if match else ""


def parse_active_window(output: str) -> str:
    """The window id from ``xprop -root _NET_ACTIVE_WINDOW``, or ``"?"``.

    The property reads ``_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003``;
    ``0x0`` means no window is active, which is what a display without a window
    manager reports.
    """
    match = _ACTIVE_WINDOW.search(output or "")
    return match.group(1) if match else "?"


_WINDOW_STATS = re.compile(
    r"Absolute upper-left X:\s*(-?\d+).*?"
    r"Absolute upper-left Y:\s*(-?\d+).*?"
    r"Width:\s*(\d+).*?"
    r"Height:\s*(\d+)",
    re.DOTALL,
)


def parse_window_stats(text: str) -> Optional[dict]:
    """Geometry from ``xwininfo -id <id> -stats``, or ``None``.

    ``-stats`` prints the absolute position and the size in one block; the driver
    needs them to tell a popup that covers the canvas from a chrome window beside it.
    """
    match = _WINDOW_STATS.search(text or "")
    if match is None:
        return None
    return {
        "x": int(match.group(1)),
        "y": int(match.group(2)),
        "width": int(match.group(3)),
        "height": int(match.group(4)),
    }


def parse_point(text: str) -> Optional[Tuple[int, int]]:
    """``x,y`` as a point, or ``None``.

    A menu-bar point is two numbers, not the four of a screen rectangle, so it
    cannot go through :func:`e2e.sim.wine.parse_screen_rect`.
    """
    parts = [part.strip() for part in (text or "").split(",")]
    if len(parts) != 2 or not all(part.lstrip("-").isdigit() for part in parts):
        return None
    return (int(parts[0]), int(parts[1]))


def strip_changed(
    before: Sequence[Tuple[int, int, int]],
    after: Sequence[Tuple[int, int, int]],
    *,
    threshold: float = MENU_STRIP_CHANGE_THRESHOLD,
) -> bool:
    """True when two sampled menu-bar strips differ materially.

    A relative test, deliberately: the measured clean bar is one continuous run of
    ink (`1 run covering 446/446`), so *any* absolute property of the strip - run
    count, coverage, ink fraction - reads the same for a closed bar and for a popup
    over it. What distinguishes them is that the pixels **change** when a menu opens.
    Sampling every few pixels keeps the comparison cheap and the threshold tolerant
    of a cursor or an antialiasing edge.
    """
    if not before or len(before) != len(after):
        return False
    changed = sum(1 for a, b in zip(before, after) if a != b)
    return changed / len(before) >= threshold


def parse_missing_libraries(ldd_output: str) -> Tuple[str, ...]:
    """Library names ``ldd`` reported as ``not found``, in order, deduplicated.

    ``ldd`` prints ``libwebkit2gtk-4.1.so.0 => not found``; the name before the
    arrow is what a package search needs. A line without an arrow but containing
    ``not found`` is kept whole, so an unusual output is still reported.
    """
    missing: List[str] = []
    for line in (ldd_output or "").splitlines():
        if "not found" not in line:
            continue
        name = line.split("=>")[0].strip() or line.strip()
        if name and name not in missing:
            missing.append(name)
    return tuple(missing)


def home_dir() -> Path:
    """``$HOME`` as the simulator sees it, falling back to ``Path.home()``.

    ``$HOME`` is used rather than ``Path.home()`` because the simulator resolves
    its lock, devices and fonts from the environment it is started with, and the
    driver must sweep the same file it will create.
    """
    return Path(os.environ.get("HOME") or Path.home())


class NativeSimulatorDriver(WineSimulatorDriver):
    """Drive ``linux/bin/simulator`` (GTK) directly on an X display.

    The X11, monkeydo and file-system machinery is shared with the Wine driver:
    both push the app with ``monkeydo`` and take input through ``xdotool``. Only
    the process that is launched, the paths below ``$HOME`` and the menu
    capability differ, so the Wine driver's implementation is reused rather than
    forked. ``tests/docs/simulator-driver.md`` explains the migration: ``native``
    becomes the default once it passes the same corpus on the VM, and ``wine``
    is the fallback until then. The subclass is a migration device, not a
    permanent shape: after the switch the shared X11/monkeydo core should move
    into a driver-neutral base and the Wine-specific parts should stay with the
    fallback.
    """

    name: str = "native"
    supports_events: bool = True
    supports_screenshots: bool = True
    supports_restart_in_mode: bool = True
    supports_menu_probe: bool = True
    supports_connection_switch: bool = True
    #: The native GTK top-level has no input child, so ``getmouselocation`` can
    #: report window 0 under a pointer that is inside it; the pointer guard falls
    #: back to the window rectangle for that case.
    pointer_top_level_fallback: bool = True
    #: Measured on the native build: a plain XTEST tap does nothing and only the
    #: keydown/keyup hold reaches the app, so every key press is held.
    keyboard_hold: bool = True
    #: The measured launch sequence from the glance is **one** page-down then
    #: select. Two page-downs land on a different carousel item, and the old
    #: value only worked because the focused window dropped the first key, which
    #: silently turned two into one. The primer now consumes that drop, so the
    #: count is the measured one (see ``tests/docs/simulator-input.md``).
    launch_downs: int = 1
    #: The primer makes input deterministic, and the glance accepts keys within
    #: ~15 s of the app start, so the guest's 50 s wait is unnecessary here.
    #: Measured at #446: five runs with a 20 s dwell, and every launch opened on
    #: retry 1 (the 50 s version took ~50 s longer per run for the same result).
    launch_dwell_s: float = 20.0

    def _proven_keysym(self, button: Button) -> Optional[str]:
        """Keys the native build has proven, which is more than Wine's two.

        Measured at `70ca006`: the launch reached the app on every run through
        ``keydown/keyup`` on `Down` and `Return`, while the same head's scenario
        press of `ENTER` failed with "the app reported no input derived from the
        press: mechanism=mouse, pointer verified" - the pointer was at the right
        point, `(735,387)` for a window at `+379+242` and a declared `(356,145)`,
        and the app simply ignored the synthetic click. So on this build keys
        are delivered and synthetic device clicks are not; navigation uses the
        keyboard and the click stays as the fallback for a control with no
        keysym.

        `MENU` and `START` deliberately stay on the declared hit area: their
        bindings (`ctrl+m`, `ctrl+s`) are the *simulator's* accelerators, not the
        device button, so sending them would open the simulator's own menu
        instead of pressing the watch's button.
        """
        return NATIVE_PROVEN_KEYSYMS.get(button)

    def _prime_key_delivery(self, window: str) -> None:
        """Consume the first key event this build drops after a focus change.

        Measured at #446: a silenced simulator window that has just gained focus
        drops the **first** key event it receives, whatever the mechanism. In a
        16-run lab (two repeats of eight forms, ``tests/docs/simulator-input.md``)
        ``activate; Down; Return`` left the app on the glance while
        ``activate; F13; Down; Return`` opened it, and ``F13`` alone opened
        nothing. The drop is not a timing race: it survives a 3 s wait and a
        second ``windowactivate`` does not re-arm it.

        Consuming it with a primer tap makes the *next* key deterministic, which
        is what every press needs. It also makes the launch sequence honest: from
        the glance the measured sequence is **one** page-down then select, and the
        old two only worked because the drop silently removed the first.

        The primer runs before **every** key, not once per press: a focus change
        between two keys of the same press re-arms the drop, which is how a
        `DOWN x4` moved the focus only three times in the 2026-12-20 baseline.
        It remains a no-op unless the focus actually changed.

        A no-op switch disables this for A/B measurement only; without the drop
        the following key is the one that disappears, so it is not a fix. Failure
        to send the primer is recorded rather than fatal: the press still runs and
        a lost first key is visible in its measurement.
        """
        if os.environ.get(ENV_NATIVE_NO_PRIME, "").strip() not in ("", "0"):
            if not self._prime_logged:
                self._prime_logged = True
                self._record(
                    f"{ENV_NATIVE_NO_PRIME} is set: the primer is disabled, so the "
                    "first key after a focus change will be the one dropped"
                )
            return
        focus = self._window_focus()
        if focus is not None and focus == self._primed_focus:
            # The focus target has not changed since the last primer, so the drop
            # is not armed and a second primer would only be noise.
            return
        primer = (
            os.environ.get(ENV_NATIVE_PRIME_KEYSYM, "").strip() or NATIVE_PRIME_KEYSYM
        )
        completed = self._run(
            ["xdotool", "key", "--clearmodifiers", primer],
            check=False,
            action="prime the key path",
        )
        if completed.returncode != 0:
            self._record(
                f"warning: priming key {primer} failed (exit "
                f"{completed.returncode}); the next key may be the dropped one"
            )
            return
        self._primed_focus = focus
        if not self._prime_logged:
            self._prime_logged = True
            self._record(
                f"primed the key path with a {primer} tap "
                "before the first key: this window drops the first key event it "
                "receives after a focus change (Shift_L by default, so the tap "
                "needs no temporary keymap remap)"
            )
    provisions_language: bool = True

    def __init__(
        self,
        layout,  # type: ignore[no-untyped-def]
        *,
        display: Optional[str] = None,
        artifact_dir: Optional[Path] = None,
        log=None,  # type: ignore[no-untyped-def]
    ) -> None:
        super().__init__(
            layout,
            display=display,
            artifact_dir=Path(artifact_dir) if artifact_dir else DEFAULT_ARTIFACT_DIR,
            log=log,
        )
        self._simulator_binary: Optional[Path] = None
        #: The device canvas inside the window, measured after the app is up.
        #: ``display.location`` is art space and lands on window background on
        #: this build, so clicks must not use it.
        self._detected_screen_rect: Optional[ScreenRect] = None
        #: The same canvas in **window** coordinates, so a window manager can move
        #: the window without invalidating every click (see
        #: ``_prepare_press_frame``).
        self._canvas_offset: Optional[Tuple[int, int]] = None
        #: The window manager, asked once per session: it decides whether the
        #: driver can activate a window or only focus it.
        self._wm_checked = False
        self._wm_name = ""
        #: The simulator's own viewable children, snapshotted at readiness. They
        #: are not popups and `Escape` cannot close them, so they must never be
        #: treated as a leak (measured at `17d4fec`: three of them, present before
        #: the app was pushed).
        self._permanent_windows: Optional[List[int]] = None
        #: The window origin the current press is computed against, read fresh in
        #: ``_prepare_press_frame``.
        self._press_origin: Optional[Tuple[int, int]] = None
        self._hit_area_space_logged = False
        #: The primer is logged once per session, not once per key.
        self._prime_logged = False
        #: The X focus window the primer has already been consumed for. A focus
        #: change clears it, so the next key primes again.
        self._primed_focus: Optional[str] = None
        #: The paint-gate capture counter, so every comparison keeps its image.
        self._paint_gate_index = 0

    # -- capability probe --------------------------------------------------
    @classmethod
    def is_available(cls, layout) -> bool:  # type: ignore[no-untyped-def]
        """True when the native simulator and every X tool are present."""
        if not sys.platform.startswith("linux"):
            return False
        try:
            require_native_simulator(layout)
        except Exception:  # noqa: BLE001 - a probe must not raise
            return False
        if layout.monkeydo is None:
            return False
        return all(shutil.which(tool) for tool in NATIVE_TOOLS)

    # -- paths -------------------------------------------------------------
    @property
    def connectiq_root(self) -> Path:
        return home_dir() / ".Garmin" / "ConnectIQ"

    @property
    def persistence_root(self) -> Path:
        """Where the native simulator keeps its per-run tree (measured: /tmp)."""
        return (
            Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
            / NATIVE_PERSISTENCE_DIR
        )

    @property
    def lock_path(self) -> Path:
        return home_dir() / NATIVE_LOCK_NAME

    def _ini_candidates(self) -> List[Path]:
        """The native simulator's ini, at the ConnectIQ root (flat key=value)."""
        return [self.connectiq_root / NATIVE_INI_HINT]

    def _app_data_dirs(self) -> List[Path]:
        """The sitemap cache directories, under the measured root and the home one.

        Only ``GARMIN/APPS/DATA`` and ``GARMIN/APPS/TEMP`` are returned.
        ``GARMIN/Settings`` and the log are not in the list, and the persisted
        property table is deleted separately, before the simulator starts.
        """
        found: List[Path] = []
        for root in (self.persistence_root, self.connectiq_root):
            for hint in NATIVE_APP_DATA_HINTS:
                path = root / hint
                if path.is_dir() and path not in found:
                    found.append(path)
        return found

    def _persisted_store_dirs(self) -> List[Path]:
        """Existing ``GARMIN/APPS/SETTINGS`` directories under the native roots."""
        found: List[Path] = []
        for root in (self.persistence_root, self.connectiq_root):
            for hint in NATIVE_PERSISTED_STORE_HINTS:
                path = root / hint
                if path.is_dir() and path not in found:
                    found.append(path)
        return found

    def _ciq_log_source(self) -> Optional[Path]:
        for root in (self.persistence_root, self.connectiq_root):
            for hint in NATIVE_CIQ_LOG_HINTS:
                candidate = root / hint
                if candidate.is_file():
                    return candidate
        return None

    # -- contract ----------------------------------------------------------
    def prepare(self, prg: Path) -> None:
        """Validate the tools, make the simulator executable and stage the PRG."""
        source = Path(prg)
        if not source.is_file():
            raise DriverError(f"cannot stage {source}: it is not a file")
        binary = require_native_simulator(self.layout)
        if self.layout.monkeydo is None:
            raise DriverError(
                f"{self.layout.root} has no Linux monkeydo: expected "
                "linux/bin/monkeydo or bin/monkeydo. The Windows simulator's "
                "shell.exe is not a replacement."
            )
        for tool in NATIVE_TOOLS:
            self._require_tool(tool)

        self._simulator_binary = self._ensure_executable(binary)
        self._verify_runtime_libraries(self._simulator_binary)
        self._sweep_existing_simulator()

        target = self.stage_dir / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)
        self._prg = target
        self._record(f"staged PRG {source} -> {target}")

    def _ensure_executable(self, binary: Path) -> Path:
        """Make the staged simulator executable **in place**.

        The binary must never be copied out of its SDK tree: the simulator
        resolves its resources relative to its own path, and a lone copy fails
        its first image load with ``assert "image.IsOk()" failed in
        InitFromImage()`` (measured on the VM). The entrypoint stages the whole
        SDK into a writable directory (``CIQ_SDK_WORKDIR``), which is where this
        runs from, so setting the exec bit is all that is needed. If even that
        fails, say why instead of copying and producing the assert later.
        """
        if os.access(binary, os.X_OK):
            self._record(f"native simulator {binary} is executable; running it in place")
            return binary
        try:
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError as error:
            raise DriverError(
                f"{binary} is not executable and could not be made executable "
                f"({error}).\n"
                "The native simulator must run in place: it resolves its resources "
                "relative to its own path, and copying just the binary out of the "
                "SDK fails with `assert \"image.IsOk()\" failed in InitFromImage`. "
                "Run it from the entrypoint's writable staged copy "
                "(CIQ_SDK_WORKDIR, normally /tmp/ciq-sdk), or chmod that file once."
            ) from error
        self._record(
            f"native simulator {binary} was not executable; set the exec bit in "
            "place (the binary must stay in its SDK tree)"
        )
        return binary

    def _verify_runtime_libraries(self, binary: Path) -> None:
        """Fail before a start when the image lacks the native build's libraries.

        The runner base is pinned to ``ubuntu:24.04`` because the SDK 9.3.1
        binary links ``webkit2gtk-4.1`` and ``libsoup-3.0``. A custom
        ``RUNNER_BASE_IMAGE`` can still be wrong, so ``ldd`` names exactly what
        is missing — the difference between an actionable image change and a
        mystery.
        """
        ldd = shutil.which("ldd")
        if ldd is None:
            self._record(
                "warning: ldd is not available, so the native simulator's shared "
                "libraries were not checked before launch"
            )
            return
        try:
            completed = subprocess.run(
                [ldd, str(binary)],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            self._record(f"warning: ldd could not inspect {binary}: {error}")
            return
        missing = parse_missing_libraries(
            (completed.stdout or "") + (completed.stderr or "")
        )
        if missing:
            raise DriverError(
                "the native simulator cannot start: these shared libraries are "
                "missing:\n  " + "\n  ".join(missing) + "\n"
                "The native build requires an ubuntu:24.04 base with: "
                + ", ".join(NATIVE_PACKAGES) + ".\n"
                "The runner image is pinned to 24.04 for this reason; check "
                "RUNNER_BASE_IMAGE in tests/compose/.env if this base was "
                "overridden. See tests/docs/simulator-driver.md."
            )
        self._record(f"native simulator {binary}: no missing shared libraries")

    def _start_simulator(self) -> None:
        binary = self._simulator_binary or self._ensure_executable(
            require_native_simulator(self.layout)
        )
        self._simulator_binary = binary
        self.simulator_log.parent.mkdir(parents=True, exist_ok=True)
        self._simulator_handle = self.simulator_log.open("w", encoding="utf-8")
        self._simulator_process = subprocess.Popen(
            [str(binary)],
            # The simulator resolves resources relative to its own directory; the
            # VM's working invocation was `cd <sdk>/linux/bin; ./simulator`.
            cwd=str(binary.parent),
            stdout=self._simulator_handle,
            stderr=subprocess.STDOUT,
            env=self._env(),
        )
        session.record_simulator_start()
        self._record(
            f"simulator PID {self._simulator_process.pid}: {binary} "
            "(native GTK build, no Wine, run in place)"
        )
        self._await_simulator_window()
        self._await_simulator_transport()

    def _start_with(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        # A restart measures the canvas again; never reuse a previous geometry.
        self._detected_screen_rect = None
        # A new simulator process needs the primer again.
        self._prime_logged = False
        self._primed_focus = None
        super()._start_with(*args, **kwargs)

    def stop(self) -> None:
        """Stop the app and simulator by PID, then release the single-instance lock."""
        super().stop()
        self._detected_screen_rect = None
        self._release_lock()

    def wait_ready(self, timeout_s: float = DEFAULT_READY_TIMEOUT) -> None:
        """Wait for the app, then measure the device canvas in the window.

        The canvas is measured rather than assumed: the device definition's
        ``display.location`` is art space, and on this build the canvas is at a
        different offset (the declared rectangle lands on window background).
        Taps, declared hit areas and the golden crop all use the measured rect,
        so a wrong one would make every pixel verdict meaningless.

        Before that, the **paint gate** runs: the simulator sometimes reports
        ``E2E:CONNECTION`` and a sitemap view while its display never leaves the
        glance (measured at #446: the post-launch screen matches the pre-launch
        glance at 749 px, against 4244-5890 px when the app paints). In that
        state no key reaches the app and neither damage, a window move nor a
        re-map restores it; only a new simulator process does. A run that stalls
        is therefore restarted, and the gate re-checks the screen.

        Only the not-painted state is retried. A readiness error is a real
        result: for example a scenario with an empty URL legitimately shows the
        configuration error view and never connects, which is ready (handled by
        ``WineSimulatorDriver.wait_ready``) rather than something to restart.
        """
        attempts = (
            NATIVE_PAINT_GATE_ATTEMPTS
            if _paint_gate_enabled()
            else 1
        )
        for attempt in range(1, attempts + 1):
            super().wait_ready(timeout_s)
            if not _paint_gate_enabled():
                break
            if (
                self._last_view_category() == "error"
                and self._newest_error_view_id() == CONFIG_ERROR_ID
            ):
                # The configuration error is shown directly, not through the
                # glance-to-app transition the gate exists for. On edge540 it
                # differs from the glance by only ~1132 px (the screen is dark
                # and small), so the pixel check would restart a correct run.
                # Other error views are gated: S:JSON follows a LoadingView,
                # and S:OFFLINE is an initial view whose painted screen is far
                # from the glance on fenix7.
                self._record(
                    "paint gate: the error view is the configuration error "
                    f"({CONFIG_ERROR_ID}), so there is no glance-to-app "
                    "transition to gate"
                )
                break
            if not self._app_painted():
                if attempt >= attempts:
                    raise DriverError(
                        "the app is open (its trace reports a view) but that "
                        f"view was not painted after {attempts} fresh "
                        "simulator starts: the screen still matches the glance.\n"
                        "This is the simulator's glance-to-app transition "
                        "stalling, not an input problem: no key reaches the app "
                        "and damage, a window move and a re-map do not repaint it "
                        "(#446). Check logs/paint-gate*.png against "
                        "launch-settle-a.png, and the simulator's own log."
                    )
                self._record(
                    f"paint gate attempt {attempt}: the app is open but not "
                    "painted (the screen still matches the glance); restarting a "
                    "fresh simulator"
                )
                self._restart_for_paint_gate()
                continue
            break
        self._detect_screen_rect()
        # The simulator's own children are snapshotted before this driver opens a
        # menu, then the state is verified: a popup left over from an earlier run in
        # the same display makes the first menu action of this scenario look like an
        # app failure, so it is cleaned rather than assumed.
        self._record_permanent_windows()
        self._ensure_clean_menu_state(self._require_window(), where="simulator start")

    def _last_view_category(self) -> Optional[str]:
        """Category of the newest ``E2E:VIEW``, or ``None`` when there is none."""
        view = self._newest_view()
        return view.get("category") if view is not None else None

    def _newest_view(self):  # type: ignore[no-untyped-def]
        """The newest ``E2E:VIEW`` event, or ``None`` when there is none."""
        for event in reversed(parse_lines(list(self.events()))):
            if event.event == "VIEW":
                return event
        return None

    def _newest_error_view_id(self) -> Optional[str]:
        """Id of the newest ``E2E:ERRORVIEW``, or ``None`` when there is none.

        The paint gate exempts only the configuration error. It is the state
        whose painted screen can be as little as ~1132 px from the glance on a
        small device (#446), so the pixel check would restart a correct run.
        Every other error view is gated: ``S:JSON`` follows a ``LoadingView``
        and the stall was measured at 749 px against 8,609 px when painted
        (#462); ``S:OFFLINE`` is an initial view whose painted screen is far
        from the glance on fenix7.
        """
        for event in reversed(parse_lines(list(self.events()))):
            if event.event == "ERRORVIEW":
                return event.get("id")
        return None

    def _app_painted(self) -> bool:
        """True when the post-launch screen is not the pre-launch glance.

        The two states are far apart on the VM: a painted app differs by
        thousands of pixels and a stalled glance by a few hundred (the clock).
        A screen that cannot be captured is treated as painted, because a
        measurement error must not trigger a restart on a guess.
        """
        prelaunch = getattr(self, "_prelaunch_screenshot", None)
        if prelaunch is None or not Path(prelaunch).is_file():
            return True
        current = self.artifact_dir / "logs" / f"paint-gate-{self._paint_gate_index}.png"
        self._paint_gate_index += 1
        try:
            self.screenshot(current)
        except (DriverError, OSError) as error:
            self._record(f"paint gate: could not capture the screen ({error})")
            return True
        colours = self._colour_count(current)
        if colours is not None and colours <= NATIVE_BLANK_SCREEN_COLOURS:
            self._record(
                f"paint gate: the post-launch screen has only {colours} colour(s), "
                "so the window is blank rather than painted"
            )
            return False
        try:
            difference = self.pixel_difference(prelaunch, current)
        except (DriverError, OSError) as error:
            self._record(f"paint gate: could not compare screens ({error})")
            return True
        if difference is None:
            self._record("paint gate: the screen comparison failed; not restarting")
            return True
        delta = int(difference)
        self._record(
            f"paint gate: the post-launch screen differs from the pre-launch "
            f"glance by {delta}px (painted apps are thousands, a stalled glance "
            "is hundreds)"
        )
        return delta >= self.paint_gate_threshold

    def _restart_for_paint_gate(self) -> None:
        """Restart the simulator and the app, then let the caller wait again."""
        device = self._device
        settings = self._settings
        if device is None or settings is None:
            raise DriverError("paint gate: cannot restart without a device/settings")
        self._start_with(
            device,
            settings,
            mode=self._mode,
            language=self._language,
            language_value=self._language_value,
        )
        callback = self.on_restart
        if callback is not None:
            # A one-shot scenario fault (``times: N``) was consumed by the
            # discarded app; the engine re-applies the startup rules here.
            callback()

    def _launch_plans(self, device):  # type: ignore[no-untyped-def]
        """Launch with the **keyboard only**; no mouse variant.

        Measured A/B on the same VM, minutes apart: `regression/critical-error-recovery`
        passed at `635fb99` (49 requests) and failed at `731e29c` (0 requests) — the head
        that fixed the click arithmetic so the mouse variants *actually press* instead of
        raising `xdotool` exit 1 and being skipped. Every scenario then stayed on
        `GlanceSitemapView`.

        The mechanism: the rotation included `declared hit areas (hold)`, which presses
        `onMenu` at `1,244`, and a **held MENU on the glance** opens a menu — after which
        the following DOWN/DOWN/RETURN selects inside that menu instead of opening the
        app. Before the arithmetic fix these variants never landed, so the launch was
        silently carried by the keyboard path; the mouse path has been unusable since it
        was written, and every "mouse press produced no connection" observation before
        `731e29c` was drawn from clicks that never happened.

        Scenario presses still use the mouse — the pointer path is correct now — but the
        launch does not, and a touch-only device still launches with a tap.
        """
        plans = super()._launch_plans(device)
        if not device.supports_buttons:
            return plans
        keyboard = [
            plan for plan in plans if plan[1] in ("keyboard", "keyboard-hold")
        ]
        order = {"keyboard keydown/keyup": 0, "keyboard taps": 1}
        return sorted(keyboard, key=lambda plan: order.get(plan[0], 99))

    # -- capture and geometry ---------------------------------------------
    def _root_capture(self, path: Path) -> Path:
        """Capture the whole X root; ``import -window <id>`` is black here."""
        path.parent.mkdir(parents=True, exist_ok=True)
        completed = self._run(
            import_command(self.display, "root", path),
            check=False,
            action="root capture",
        )
        if completed.returncode != 0 or not path.is_file():
            raise DriverError(
                f"ImageMagick could not capture the root window on {self.display}: "
                f"exit {completed.returncode}\n"
                f"{tail((completed.stderr or '').splitlines())}"
            )
        return path

    def _colour_count(self, path: Path) -> Optional[int]:
        try:
            completed = self._run(
                ["identify", "-format", "%k", str(path)],
                check=False,
                action="identify",
            )
        except DriverError:
            return None
        try:
            return int((completed.stdout or "").strip())
        except ValueError:
            return None

    def screenshot(self, path: Path) -> Path:
        """Capture the window via the root, then crop it out.

        ``import -window <id>`` returns a single black colour for the native GTK
        window (measured: 1 colour, where a root capture has 203). The root holds
        the content, so the window rectangle is cropped from it. A capture with a
        single colour is refused: it cannot support any pixel verdict, and
        passing it was how a black screen looked like a screenshot.
        """
        window = self._require_window()
        self._park_pointer(window)
        geometry = self._geometry(window)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        root = self._root_capture(
            target.with_name(f"{target.stem}-root{target.suffix}")
        )
        rect = ScreenRect(
            x=geometry.get("x", 0),
            y=geometry.get("y", 0),
            width=geometry.get("width", 0),
            height=geometry.get("height", 0),
        )
        if rect.width <= 0 or rect.height <= 0:
            raise DriverError(f"the simulator window {window} has no usable size")
        completed = self._run(
            crop_command(root, rect, target),
            check=False,
            action="crop the simulator window out of the root capture",
        )
        try:
            root.unlink()
        except OSError:
            pass
        if completed.returncode != 0 or not target.is_file():
            raise DriverError(
                f"could not crop {rect.width}x{rect.height}+{rect.x}+{rect.y} out "
                f"of the root capture: exit {completed.returncode}\n"
                f"{tail((completed.stderr or '').splitlines())}"
            )
        reason = png_problem(target)
        if reason:
            raise DriverError(f"{target}: {reason}")
        colours = self._colour_count(target)
        if colours is not None and colours <= 1:
            raise DriverError(
                f"{target} has a single colour, so no pixel verdict is possible.\n"
                "The capture is the root window cropped to the simulator window "
                f"({rect.width}x{rect.height} at +{rect.x}+{rect.y}). A uniform "
                "crop means the window rectangle is wrong or the app has not "
                "painted; check logs/simulator.log and the window geometry."
            )
        self._record(
            f"screenshot -> {target} (root capture cropped to the "
            f"{rect.width}x{rect.height} window at +{rect.x}+{rect.y}; "
            f"{colours if colours is not None else '?'} colour(s))"
        )
        return target

    def _detect_screen_rect(self) -> None:
        """Find the device canvas in the window and refuse a wrong one.

        The canvas is **derived from repeated captures, not discovered once**.
        Measured at `a2d0523`: across runs in one session the "most ink" rule
        returned `+78+139`, `+78+136`, `+78+91` and `+77+237` for the same screen,
        because a 260x260 region of a mostly-dark watch face matches in several
        places and ink density cannot tell them apart (a blank screen is nearly
        all ink). A wrong canvas maps declared hit areas outside the window, and
        the press refuses with a point like `(757,513)`: a true diagnosis of a
        false premise.

        So the locator runs until two **consecutive** captures agree on the same
        rectangle, which is the stable offset the screen actually occupies. A
        build that never agrees is refused with every position it saw, and
        `E2E_NATIVE_SCREEN_RECT` is named as the pin.
        """
        device = self._require_started()
        window = self._require_window()
        declared = (device.screen_width, device.screen_height)
        override = parse_screen_rect(os.environ.get(ENV_NATIVE_SCREEN_RECT, ""))
        if override is not None:
            if (override.width, override.height) != declared:
                raise DriverError(
                    f"{ENV_NATIVE_SCREEN_RECT} is {override.width}x"
                    f"{override.height}, but {device.id} declares a "
                    f"{declared[0]}x{declared[1]} screen. The canvas must be the "
                    "device's declared size; fix the pin."
                )
            self._detected_screen_rect = override
            geometry = self._geometry(window)
            self._canvas_offset = (
                override.x - geometry.get("x", 0),
                override.y - geometry.get("y", 0),
            )
            self._record(
                f"device canvas pinned by {ENV_NATIVE_SCREEN_RECT} at "
                f"+{override.x}+{override.y} {override.width}x{override.height} "
                f"(+{self._canvas_offset[0]}+{self._canvas_offset[1]} in the window "
                f"at +{geometry.get('x', 0)}+{geometry.get('y', 0)})"
            )
            return

        geometry = self._geometry(window)
        seen: List[CanvasDetection] = []
        for round_number in range(1, CANVAS_DETECT_ROUNDS + 1):
            found = self._locate_screen_rect(window, declared, round_number)
            if found is not None:
                seen.append(found)
                if (
                    len(seen) >= 2
                    and (seen[-1].x, seen[-1].y)
                    == (seen[-2].x, seen[-2].y)
                ):
                    self._detected_screen_rect = ScreenRect(
                        x=geometry.get("x", 0) + found.x,
                        y=geometry.get("y", 0) + found.y,
                        width=found.width,
                        height=found.height,
                    )
                    self._canvas_offset = (found.x, found.y)
                    self._record(
                        f"device canvas agreed on round {round_number} of "
                        f"{CANVAS_DETECT_ROUNDS} at +{found.x}+{found.y} in the "
                        f"{geometry.get('width', 0)}x{geometry.get('height', 0)} "
                        f"window (window origin +{geometry.get('x', 0)}"
                        f"+{geometry.get('y', 0)}), "
                        f"{found.width}x{found.height}, ink {found.fraction:.1%}; "
                        f"declared display.location {self._definition.display} is "
                        "art space and is not used for clicks"
                    )
                    return

        positions = ", ".join(f"+{item.x}+{item.y}" for item in seen) or "none found"
        raise DriverError(
            f"could not agree on a {declared[0]}x{declared[1]} device canvas in the "
            f"{geometry.get('width', 0)}x{geometry.get('height', 0)} simulator "
            f"window: {CANVAS_DETECT_ROUNDS} capture(s) located "
            f"{len(seen)} region(s) at {positions}, and no two consecutive "
            "captures matched.\n"
            "Ink density cannot separate a watch face from window background - a "
            "blank screen is nearly all ink - so a canvas that moves between "
            "captures is not usable: clicks computed from it land outside the "
            "window.\n"
            "Measure the canvas on a screenshot and pin "
            f"{ENV_NATIVE_SCREEN_RECT}=x,y,width,height. Taps, the golden crop and "
            "every pixel verdict need it."
        )

    def _locate_screen_rect(
        self, window: str, declared: Tuple[int, int], round_number: int
    ) -> Optional[CanvasDetection]:
        """One capture and one locator run; ``None`` when nothing is screen-sized.

        Separate so the agreement loop can be unit-tested without ImageMagick.
        """
        geometry = self._geometry(window)
        width, height = geometry.get("width", 0), geometry.get("height", 0)
        root = self._root_capture(
            self.artifact_dir
            / "logs"
            / f"screen-detect-root-{round_number}.png"
        )
        crop = root.with_name(f"screen-detect-window-{round_number}.png")
        rect = ScreenRect(
            x=geometry.get("x", 0),
            y=geometry.get("y", 0),
            width=width,
            height=height,
        )
        completed = self._run(
            crop_command(root, rect, crop),
            check=False,
            action="crop for canvas detection",
        )
        if completed.returncode != 0 or not crop.is_file():
            raise DriverError(
                f"could not crop the simulator window for detection: exit "
                f"{completed.returncode}\n{tail((completed.stderr or '').splitlines())}"
            )
        dump = self._run(
            ["convert", str(crop), "-depth", "8", "txt:-"],
            check=False,
            action="pixel dump",
        )
        pixels = parse_pixel_dump(dump.stdout or "")
        found = locate_canvas(pixels, width, height, declared[0], declared[1])
        if found is None:
            background = (
                Counter(pixels).most_common(1)[0][0] if pixels else "<no pixels>"
            )
            self._record(
                f"canvas detection round {round_number}: no "
                f"{declared[0]}x{declared[1]} region has more than "
                f"{MIN_CANVAS_INK:.1%} pixels differing from the window "
                f"background {background} (capture kept at {crop})"
            )
        else:
            self._record(
                f"canvas detection round {round_number}: +{found.x}+{found.y} "
                f"{found.width}x{found.height}, ink {found.fraction:.1%}"
            )
        return found

    def _screen_rect_for(self, window: str, device):  # type: ignore[no-untyped-def]
        if self._detected_screen_rect is not None:
            return self._detected_screen_rect
        return super()._screen_rect_for(window, device)

    def _mapper(self):  # type: ignore[no-untyped-def]
        if (
            self._detected_screen_rect is not None
            and self._definition.display is not None
        ):
            # Re-anchor the declared art space onto the measured canvas; the
            # declared size is asserted against the canvas size, so scale is 1.
            return coordinate_mapper(
                self._definition.display, self._detected_screen_rect
            )
        return super()._mapper()

    def _env(self) -> dict:
        """The environment the native simulator needs to map a window.

        ``XDG_DATA_DIRS`` is not cosmetic: without it GTK cannot load Adwaita's
        settings and never maps a window. The other two make the theme and
        backend explicit instead of inherited. See the module docstring.
        """
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        if not env.get("XDG_DATA_DIRS"):
            env["XDG_DATA_DIRS"] = "/usr/local/share:/usr/share"
        env.setdefault("GTK_THEME", "Adwaita")
        env.setdefault("GDK_BACKEND", "x11")
        return env

    def _require_tool(self, name: str) -> None:
        if shutil.which(name) is not None:
            return
        raise DriverError(
            f"{name} is not installed; the native driver needs xdotool, xwininfo, "
            "xdpyinfo and ImageMagick (`import`) on the runner image. See "
            "tests/docs/simulator-driver.md (the native Linux simulator)."
        )

    def stage_hint(self, stage: str) -> str:
        """Native advice; the Wine text names a prefix this driver does not have."""
        if stage == "simulator-window":
            return (
                "The native simulator did not map a window. Read "
                "logs/simulator.log first: an `assert \"image.IsOk()\" failed in "
                "InitFromImage` means the binary was run outside its SDK tree, "
                "because its resources are resolved relative to it. Check that it "
                "runs in place from the staged SDK and that the file is "
                "executable, then DISPLAY, XDG_DATA_DIRS, GTK_THEME and "
                "GDK_BACKEND; see the module docstring."
            )
        if stage == "app-launch":
            return (
                "`monkeydo` must stay running and stream E2E: lines. There is no "
                "Wine prefix here: check that the staged SDK has linux/bin/monkeydo "
                "and that the device definitions are under "
                "$HOME/.Garmin/ConnectIQ/Devices, then run "
                "`monkeydo <prg> <device>` by hand. logs/console.log has its output."
            )
        return super().stage_hint(stage)

    # -- the single-instance lock -----------------------------------------
    def _lock_pid(self) -> Optional[int]:
        try:
            text = self.lock_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        try:
            return int(text.splitlines()[0])
        except (IndexError, ValueError):
            return None

    @staticmethod
    def _process_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _sweep_existing_simulator(self) -> None:
        """Stop a simulator left behind and always remove the lock file.

        The lock is authoritative only while a simulator is *running*: a file
        naming a process that is gone, a zombie, or an unrelated process that has
        since taken the PID all make every later start exit with code 255
        immediately (measured on the VM: `/root/Sim-root` held PID 1130 with no
        simulator alive, and the launch failed before its window). ``kill(pid,
        0)`` succeeds for a zombie, so "alive" cannot decide this. The file is
        therefore removed unconditionally after trying to stop whatever it names,
        and the pid and liveness are logged so the state that was cleared is
        visible.
        """
        stale_windows: List[str] = []
        try:
            stale_windows = self._find_windows() + self._error_windows()
        except DriverError:
            stale_windows = []

        pid = self._lock_pid()
        if pid is None:
            if self.lock_path.exists():
                self._record(
                    f"{self.lock_path} exists but holds no PID; removing it "
                    "(it makes the simulator exit with code 255)"
                )
            else:
                self._record(f"no {self.lock_path} to sweep")
            self._unlink_lock()
            return

        alive = self._process_alive(pid)
        self._record(
            f"{self.lock_path} names PID {pid}: "
            + ("alive" if alive else "not running")
        )
        if alive:
            for sig, wait_s in (
                (signal.SIGTERM, LOCK_SWEEP_TERM_WAIT_S),
                (_SIGKILL, LOCK_SWEEP_KILL_WAIT_S),
            ):
                try:
                    os.kill(pid, sig)
                except OSError as error:
                    self._record(
                        f"warning: could not signal PID {pid} ({error}); the lock "
                        "is removed anyway because it cannot be honoured"
                    )
                    break
                deadline = time.monotonic() + wait_s
                while time.monotonic() < deadline:
                    if not self._process_alive(pid):
                        break
                    time.sleep(0.25)
        if self._process_alive(pid):
            self._record(
                f"warning: PID {pid} still answers after the sweep; the lock is "
                "removed and the start proceeds, because a stale lock makes the "
                "simulator exit before its window"
            )
        self._unlink_lock()
        if stale_windows:
            self._record(
                "window(s) still present after the lock sweep: "
                + ", ".join(stale_windows)
            )

    def _release_lock(self) -> None:
        pid = self._lock_pid()
        if pid is None:
            return
        own_pid = getattr(self._simulator_process, "pid", None)
        if self._process_alive(pid) and pid != own_pid:
            self._record(
                f"leaving {self.lock_path} alone: it names PID {pid}, which is "
                "still alive and is not this run's simulator"
            )
            return
        self._unlink_lock()

    def _unlink_lock(self) -> None:
        try:
            self.lock_path.unlink()
            self._record(f"removed {self.lock_path}")
        except FileNotFoundError:
            pass
        except OSError as error:
            self._record(f"warning: could not remove {self.lock_path}: {error}")

    # -- the window manager --------------------------------------------------
    def _window_manager(self) -> str:
        """The window manager that owns this display, or ``""``.

        Measured at ``4dad35c``: with no window manager no window is ever
        *active*, and ``alt+s`` opened nothing in either transition scenario. A
        WM makes one window active and gives GTK something to route the
        accelerator to, so the driver asks before it decides how to focus and
        logs the answer either way - the accelerator's reliability is a property
        of this environment, not a preference.

        ``E2E_NATIVE_NO_WM=1`` reports none even when one is running, so the same
        head can be measured with and without activation.
        """
        if self._wm_checked:
            return self._wm_name
        self._wm_checked = True
        if os.environ.get(ENV_NATIVE_NO_WM, "").strip() not in ("", "0"):
            self._wm_name = ""
            self._record(
                f"{ENV_NATIVE_NO_WM} is set: behaving as if there were no window "
                "manager (windowfocus only, no windowactivate)"
            )
            return ""
        completed = self._run(
            ["wmctrl", "-m"], check=False, action="read the window manager"
        )
        name = parse_wname(completed.stdout or "")
        if completed.returncode == 127:
            self._record(
                "note: wmctrl is not installed, so the driver cannot name the "
                "window manager; it uses windowfocus, which works without one"
            )
        self._wm_name = name
        self._record(
            f"window manager on {self.display}: {name or 'none'} "
            f"(wmctrl exit {completed.returncode})"
        )
        return name

    def _active_window(self) -> str:
        """``_NET_ACTIVE_WINDOW`` as reported by ``xprop``, or ``"?"``."""
        completed = self._run(
            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
            check=False,
            action="read the active window",
        )
        return parse_active_window(completed.stdout or "")

    def _active_input_window(self) -> str:
        """``xdotool getactivewindow``: the window X delivers input to, or ``"?"``.

        Distinct from ``_NET_ACTIVE_WINDOW`` and from ``getwindowfocus``. Measured at
        `4c20d37`, a run either opens the menu on attempt 1 or never opens it in three
        attempts with two input mechanisms, which points at a **per-run** condition
        rather than per-attempt flakiness. Activation is the cheapest candidate, so it
        is measured rather than assumed.
        """
        completed = self._run(
            ["xdotool", "getactivewindow"],
            check=False,
            action="xdotool getactivewindow",
        )
        return (completed.stdout or "").strip() or "?"

    def _log_activation(self, window: str, where: str) -> None:
        """Log what X says is active and focused beside the simulator's own id."""
        self._record(
            f"activation ({where}): getactivewindow {self._active_input_window()}, "
            f"getwindowfocus {self._window_focus()!r}, simulator {window}, "
            f"_NET_ACTIVE_WINDOW {self._active_window()}"
        )

    def _input_child(self, window: str) -> str:
        """The viewable child that covers the canvas, or ``window`` if none.

        Measured at `825c33b`: the content child was `448x609 at +378+241`
        around the `446x607` top level, and it is the window the pointer
        resolves to. Measured at `bee02ff`: the same build exposes only ~55 1x1
        helper children plus the simulator toplevel inside the openbox frame, so
        "a child that contains the canvas centre" is not the content window - a
        1x1 helper at the pointer satisfies it too. Only a child at least as
        large as the canvas is a candidate; when none is, the toplevel is the
        content window. Used by the activation and click-target switches, never
        assumed.
        """
        rect = self._detected_screen_rect
        if rect is None:
            return window
        centre_x = rect.x + rect.width // 2
        centre_y = rect.y + rect.height // 2
        best: Optional[Tuple[int, str]] = None
        for candidate in self._viewable_children():
            if str(candidate) == str(window):
                continue
            stats = self._map_state(candidate)
            geometry = parse_window_stats(stats) if stats else None
            if geometry is None:
                continue
            width = geometry.get("width", 0)
            height = geometry.get("height", 0)
            inside = (
                geometry.get("x", 0)
                <= centre_x
                < geometry.get("x", 0) + width
                and geometry.get("y", 0)
                <= centre_y
                < geometry.get("y", 0) + height
            )
            if not inside:
                continue
            # A 1x1 helper also contains the centre. It cannot be the content
            # window, and choosing one makes the pointer guard true for the
            # wrong reason.
            if width < rect.width or height < rect.height:
                continue
            area = width * height
            if best is None or area > best[0]:
                best = (area, str(candidate))
        return best[1] if best is not None else window

    def _click_at(self, window: str, x: int, y: int, *, action: str) -> None:
        """Click a point, on the target the switch chooses.

        ``x`` and ``y`` are **window coordinates of the top level** - that is what
        ``_press_point`` returns and what its docstring states - so they are used
        unchanged for ``top``. For ``child`` the only correction is the offset between
        the two windows (``top.x - child.x``), because ``--window <id>`` interprets its
        coordinates relative to *that* window.

        Measured at `635fb99`: subtracting the window origin here **again** produced
        `mousemove --window 4194316 -24 -98 click 1` (exit 1) for a declared `(356,145)`
        with the window at `+379+242`. It failed every scenario that needed the mouse
        fallback while the keyboard variants still worked, which is the bimodal, 1-in-4
        behaviour that had been attributed to the menu and to activation.

        The origin belongs to the *screen* conversion in ``_move_verified``, never here.
        """
        choice = (
            os.environ.get(ENV_NATIVE_CLICK_WINDOW, "").strip().lower()
            or DEFAULT_CLICK_WINDOW
        )
        if choice not in ("top", "child", "absolute"):
            raise DriverError(
                f"{ENV_NATIVE_CLICK_WINDOW}={choice!r} is not one of top, child or "
                "absolute"
            )
        if choice == "absolute":
            return super()._click_at(window, x, y, action=action)
        geometry = self._geometry(window)
        if choice == "top":
            target = str(window)
            window_x, window_y = int(x), int(y)
        else:
            target = self._input_child(window)
            stats = self._map_state(int(target))
            child_geometry = parse_window_stats(stats) if stats else None
            if child_geometry is None:
                raise DriverError(
                    f"could not read the geometry of click target {target}:\n{stats}"
                )
            window_x = int(x) + geometry.get("x", 0) - child_geometry.get("x", 0)
            window_y = int(y) + geometry.get("y", 0) - child_geometry.get("y", 0)
        command = [
            "xdotool",
            "mousemove",
            "--window",
            target,
            str(window_x),
            str(window_y),
            "click",
            "1",
        ]
        self._run(command, check=True, action=f"{action} (click window {target})")
        location = self._mouse_location()
        kind = "content child" if target != str(window) else "top level"
        # The screen point is the window origin plus the window point; the raw
        # ``x``/``y`` are window-relative, so logging them as "screen" would name
        # two different frames with one pair of numbers.
        screen_x = geometry.get("x", 0) + int(x)
        screen_y = geometry.get("y", 0) + int(y)
        detail = (
            f"click target: window {target} ({kind}) at window "
            f"({window_x},{window_y}); screen ({screen_x},{screen_y})"
        )
        if location is not None:
            detail += (
                f"; getmouselocation reports window {location['window']} at "
                f"({location['x']},{location['y']})"
            )
        self._record(detail)

    def _activation_target(self, window: str) -> str:
        """Which window to activate: the top level, or its content child."""
        if os.environ.get(ENV_NATIVE_ACTIVATE_CHILD, "").strip() in ("", "0"):
            return window
        child = self._input_child(window)
        if child == str(window):
            self._record(
                f"{ENV_NATIVE_ACTIVATE_CHILD} is set but no viewable child covers the "
                f"canvas; activating the top level {window} instead"
            )
            return window
        self._record(
            f"{ENV_NATIVE_ACTIVATE_CHILD} is set: activating content child "
            f"{child} instead of the top level {window}"
        )
        return child

    def _focus_window(self, window: str) -> None:
        """Focus ``window``, activating it when a window manager can do that.

        ``windowfocus`` only calls ``XSetInputFocus``; with a WM present the
        window is also *activated*, which is what an accelerator needs. Without
        one, ``windowactivate`` fails and ``windowfocus`` is the only option; the
        driver records which path it took.

        A real focus change re-arms the dropped-first-key state, so the primer
        is armed again here (:attr:`_primed_focus`). Activation of the window
        that is already focused is a no-op and must not re-arm it: otherwise
        every key of a sequence would consume its own primer and be lost.
        """
        before = self._window_focus()
        if self._window_manager():
            target = self._activation_target(window)
            self._log_activation(window, "before windowactivate")
            activated = self._run(
                ["xdotool", "windowactivate", "--sync", target],
                check=False,
                action="xdotool windowactivate",
            )
            if activated.returncode == 0:
                self._record(
                    f"activation target: window {target} "
                    f"({'content child' if target != str(window) else 'top level'})"
                )
                self._log_activation(window, "after windowactivate")
                if self._window_focus() != before:
                    self._primed_focus = None
                return
            self._record(
                "note: xdotool windowactivate failed with a window manager "
                f"present (exit {activated.returncode}), falling back to "
                "windowfocus"
            )
        super()._focus_window(window)
        self._log_activation(window, "after windowfocus")
        if self._window_focus() != before:
            self._primed_focus = None

    def _grant_focus_before_retry(self, button: Button, attempt: int) -> str:
        """Click the canvas centre once before a retry (opt-in experiment).

        A key is routed to the X focus window, but GTK routes it to its own
        focused *widget*, which X cannot show; a toplevel can be active with the
        draw area not focused. A button-1 click at the canvas centre is how a
        user hands it focus. The click itself is measured: any ``INPUT``/
        ``SELECT``/``COMMAND``/``FOCUS`` it produces is recorded, because a
        click that selects would send a command and must not be used. The proof
        that it is focus-only on this build is the contract's
        ``canvas-click-focus-only`` case; ``E2E_NATIVE_FOCUS_CLICK`` is an
        experiment until that has been measured.
        """
        if os.environ.get(ENV_NATIVE_FOCUS_CLICK, "").strip().lower() not in (
            "1",
            "true",
            "yes",
            "on",
        ):
            return "plain re-send"
        window = self._require_window()
        rect = self._detected_screen_rect
        if rect is None:
            return "plain re-send (no canvas yet)"
        geometry = self._geometry(window)
        x = rect.x - geometry.get("x", 0) + rect.width // 2
        y = rect.y - geometry.get("y", 0) + rect.height // 2
        started = time.monotonic()
        self._click_at(window, x, y, action="focus click at the canvas centre")
        delivered = self._press_evidence_since(started)
        shown = ", ".join(f"{name} x{count}" for name, count in delivered.items())
        self._record(
            f"focus click at the canvas centre before attempt {attempt}: "
            + (f"app events {shown}" if delivered else "no app event")
        )
        return f"focus click ({shown})" if delivered else "focus click (no app event)"

    # -- the capability ----------------------------------------------------
    def set_connection_mode(self, mode: str, *, timeout_s: float = 0.0) -> str:
        """Change the simulator's connection state through its own menu.

        Each mode needs two selections (Wi-Fi first, then BLE) so the app never
        observes a half-applied target; see ``menus.CONNECTION_END_STATES``.

        Every selection is **driven and proven separately**: the menu must be
        observed to open (a new *viewable* X window) before any arrow is sent,
        and it must be observed to close before the next selection starts. A
        run that reported `popup window(s) none` and then sent arrows blind used
        to wait 120 s for a mode change that was never requested, and the failure
        blamed the app; without a window manager, `alt+s` only reaches the
        menubar when the simulator happens to hold the X focus.

        The effect is still *not* claimed here. The engine requires a new
        ``E2E:CONNECTION;mode=<target>`` line from the app and fails the step
        without it (the lesson from #421: a click that returns 0 is not proof).
        For a preparation state (``wifi-unavailable``) there is no such line to
        require; the engine instead requires that the app's mode does not change.
        """
        try:
            selections = connection_menu_selections(mode)
        except ValueError as error:
            raise DriverError(
                f"unknown mode {mode!r}; expected one of ble, wifi, offline, "
                "wifi-unavailable"
            ) from error
        window = self._require_window()
        self._window_manager()
        self._focus_window(window)
        # Clean at entry: a popup left by an earlier scenario makes the first
        # action of this one look like an app failure (measured at `2e1e52e`).
        start_line, baseline = self._ensure_clean_menu_state(
            window, where="connection start"
        )
        evidence = [start_line]
        evidence.extend(self._drive_menu(window, selection) for selection in selections)
        evidence.append(self._restore_input_after_menu(window, baseline))
        summary = "; ".join(evidence)
        trace_mode = CONNECTION_TRACE_MODES.get(mode)
        claim = (
            f"the app must print E2E:CONNECTION;mode={trace_mode} or the step fails."
            if trace_mode is not None
            else "the app must stay in its current mode; a new E2E:CONNECTION line "
            "means a poll tick left it before the command."
        )
        self._record(
            f"connection mode -> {mode}: {summary}. The simulator state is not "
            f"the claim; {claim}"
        )
        return summary

    def _drive_menu(self, window: str, selection) -> str:
        """Open the menu, activate one item, and close the menu again.

        Each action takes **its own** baseline immediately before it sends a key,
        and that baseline is what the exit check compares against. One predicate
        for both ends means the simulator's own children - one of which is
        recreated with a new id every run - cannot be mistaken for a menu either
        way: measured at `7078b94`, the exit guard named the permanent windows
        because the baseline it used had already been filtered.

        The action also measures what the app received while it was driven. The
        simulator maps X keys to device buttons as well as to GTK, so a key that
        is spent on the menu bar can still arrive as a real press; that is
        measured at #458 and refused below rather than left to look like a lost
        key in a later step.
        """
        started = time.monotonic()
        # Count the action for the session proxy *before* it can fail: the keys
        # are about to be sent either way, and a menu action that leaves a popup
        # behind is exactly the kind this count must not under-report (#461).
        session.record_menu_action()
        keys = menu_key_plan(selection)
        mnemonic, arrows = keys[0], keys[1:]
        entry, baseline = self._ensure_clean_menu_state(
            window, where=f"before {selection.describe()}"
        )
        opened_by, attempts = self._open_menu(window, baseline, mnemonic)
        popups = self._viewable_menu_windows(baseline)
        for keysym in arrows:
            self._send_menu_key(window, keysym)
        closed = self._close_menu_windows(window, baseline)
        leaked = self._menu_app_input(started)
        if leaked:
            shown = ", ".join(f"{name} x{count}" for name, count in leaked.items())
            raise DriverError(
                f"the menu action {selection.describe()} reached the app as "
                f"device input: {shown}.\n"
                "The simulator maps keys to device buttons as well as to GTK, so "
                "an activation or dismissal key the device maps is delivered to "
                "the app while the menu is driven; the app then acts on a press "
                "the scenario never sent, and a later press failure looks like a "
                "lost key when it is really the app sitting on another screen "
                "(#458: `Return` is SELECT and drove the app onto its system "
                "sync screen).\n"
                f"The plan is {' '.join(keys)}; its activation key must be one "
                "the device does not map - `KP_Enter`, per sim/menus.py."
            )
        detail = (
            f"{selection.describe()} <- {' '.join(keys)}; {entry}; opened by "
            f"{opened_by} after {attempts} attempt(s), popup window(s) "
            f"{popups or 'none'}; {closed}; no app input during the action"
        )
        self._record(f"connection menu: {detail}")
        return detail

    def _menu_app_input(self, started: float) -> Dict[str, int]:
        """``INPUT``/``SELECT`` the app emitted at or after ``started``.

        The simulator maps X keys onto device buttons as well as onto GTK, so a
        key spent on the menu bar is not automatically spent: at #458 the
        activation key `Return` (which is this build's SELECT) was delivered to
        the app during every menu action, the app ran the focused control, and
        the resulting failed Wi-Fi command left it on the system sync screen. The
        scenario's next press then landed on a screen that reports no
        ``E2E:INPUT``, and the failure read as "the key never arrived".

        `INPUT` and `SELECT` are emitted only by the input delegate and the
        command path, never by polling or a repaint, so counting them attributes
        the leak to the action that caused it. Attribution is by receipt time
        from the same buffer the press measurement uses.
        """
        delivered: dict = {}
        for received_at, line in self.timed_events():
            if received_at < started:
                continue
            event = parse_line(line, received_at=received_at)
            if event is None or event.event not in MENU_LEAK_EVENTS:
                continue
            delivered[event.event] = delivered.get(event.event, 0) + 1
        return delivered

    def _open_menu(
        self, window: str, baseline: Sequence[int], mnemonic: str
    ) -> Tuple[str, int]:
        """Open the menu, proving it opened before anything else is sent.

        Returns the variant that worked and the attempt count. Variants cover the
        ways this window accepts the action: one ``key`` tap, ``Alt`` held around
        the letter, and a **mouse click on the ``Settings`` label** computed from
        the window capture. All three are ordinary GTK paths; the log records
        which one worked, so an unreliable one is visible rather than assumed.

        Measured at ``4dad35c``: neither accelerator variant opened anything in
        either transition scenario (three attempts, no new window), which is why
        the click is part of the rotation rather than a last resort behind an
        environment variable.
        """
        last_state = "no attempt was made"
        # The clean strip, captured once for the whole action: "a menu is over the
        # bar" means the strip *changed* from this, never that it has some absolute
        # shape.
        strip_before: Sequence[Tuple[int, int, int]] = ()
        try:
            strip_before = self._menu_bar_signature(window)
        except DriverError as error:
            self._record(f"note: could not capture the clean menu bar ({error})")
        for attempt in range(1, MENU_OPEN_ATTEMPTS + 1):
            # Before sending another key: is the menu already open? A tap that
            # opened it may have become viewable only after that attempt's own
            # check - measured at `e03b878`, where attempt 2 found `3 viewable`
            # and the label read proved the popup was there. Checking first makes
            # the late appearance success instead of a retry, and keeps the
            # single action baseline intact.
            already = self._viewable_menu_windows(baseline, quiet=True)
            if already:
                if attempt == 1:
                    raise DriverError(
                        "a popup was already viewable before the first key, which "
                        f"the entry cleanup should have prevented: {already}.\n"
                        f"{self._menu_state(baseline)}"
                    )
                self._record(
                    f"menu was already open before attempt {attempt}: viewable "
                    f"window(s) {already}; the previous attempt did open it after "
                    "its own check"
                )
                return MENU_OPEN_VARIANTS[(attempt - 2) % len(MENU_OPEN_VARIANTS)], attempt - 1
            variant = MENU_OPEN_VARIANTS[(attempt - 1) % len(MENU_OPEN_VARIANTS)]
            self._focus_window(window)
            # Activation is the per-run candidate: a run either opens the menu on
            # attempt 1 or never opens it in three attempts with two mechanisms
            # (measured at `4c20d37`), which is a condition of the whole run rather
            # than of one attempt. Logged before the key so a passing and a failing
            # run can be compared line for line.
            self._log_activation(window, f"before attempt {attempt} ({variant})")
            try:
                if variant == "tap":
                    self._run(
                        xdotool_key_command(mnemonic, 1),
                        action=f"open the menu ({variant})",
                    )
                elif variant == "hold":
                    self._send_chord(window, mnemonic)
                else:
                    self._click_menu_bar(window)
            except DriverError as error:
                last_state = f"attempt {attempt} ({variant}): {error}"
                self._record(f"the menu could not be opened, {last_state}; retrying")
                continue
            opened = self._wait_for_viewable_new(window, baseline, MENU_OPEN_TIMEOUT_S)
            if not opened:
                # One last look before deciding: the poll may have ended a
                # rasterisation step short of the window being mapped.
                opened = self._viewable_menu_windows(baseline)
            if not opened and strip_before and self._menu_bar_changed(strip_before, window):
                # No new viewable id, but the bar changed since the clean capture:
                # measured at `a094cc9`, the GTK popup can be drawn into an
                # already-mapped window, where the only evidence is the strip.
                opened = self._all_viewable_popups()
                self._record(
                    "the menu bar changed although no new window id appeared; "
                    "treating the menu as open"
                )
            if opened:
                self._record(
                    f"menu opened by {variant} on attempt {attempt}: "
                    f"viewable window(s) {opened}"
                )
                return variant, attempt
            last_state = (
                f"attempt {attempt} ({variant}): {self._menu_state(baseline)}"
            )
            self._record(f"the menu did not open, {last_state}; retrying")
            # Reset only after the check has failed twice (poll and final look):
            # an Escape here is what destroyed the evidence of a late popup in the
            # `e03b878` run. It is still needed for a half-open menu.
            self._run(
                xdotool_key_command("Escape", 1), action="reset the menu state"
            )
        raise DriverError(
            "the simulator's menu did not open after "
            f"{MENU_OPEN_ATTEMPTS} attempt(s), so no arrow was sent.\n"
            f"  {last_state}\n"
            f"  focus reports {self._window_focus()!r} (simulator {window}), "
            f"active window {self._active_window()}, window manager "
            f"{self._window_manager() or 'none'}\n"
            "Each attempt focused the window and opened Settings as one of "
            f"{', '.join(MENU_OPEN_VARIANTS)}. The click variant reads the label "
            "from the window capture, so a run that fails all three has either no "
            "working activation path or no recognisable menu bar - the strip it "
            "read is in logs/driver.log."
        )

    def _click_menu_bar(self, window: str) -> None:
        """Click the ``Settings`` label, located in the window capture."""
        point = self._menu_bar_point(window)
        geometry = self._geometry(window)
        x, y = point
        width = geometry.get("width", 0)
        height = geometry.get("height", 0)
        if not (0 <= x < width and 0 <= y < height):
            raise DriverError(
                f"the Settings label was computed at {x},{y}, which is outside the "
                f"{width}x{height} simulator window"
            )
        self._run(
            [
                "xdotool",
                "mousemove",
                "--window",
                str(window),
                str(x),
                str(y),
                "click",
                "1",
            ],
            action=f"click the Settings label at {x},{y}",
        )

    def _menu_bar_signature(
        self, window: str
    ) -> Tuple[Tuple[int, int, int], ...]:
        """Sampled strip pixels, for comparing the bar before and after a key."""
        pixels, width, height = self._menu_bar_pixels(window)
        if width <= 0 or height <= 0:
            return ()
        return tuple(
            pixels[y * width + x]
            for y in range(0, height, MENU_STRIP_SAMPLE_STEP)
            for x in range(0, width, MENU_STRIP_SAMPLE_STEP)
        )

    def _menu_bar_changed(
        self,
        before: Sequence[Tuple[int, int, int]],
        window: str,
    ) -> bool:
        """True when the strip changed materially since ``before`` was captured.

        Measured at `a094cc9`: a clean bar is *one continuous run* of ink, so the
        absolute "one long run means covered" test reported the menu open before any
        key was sent and the arrows went into the app. Only a change relative to the
        clean strip distinguishes a menu from a menu bar.
        """
        after = self._menu_bar_signature(window)
        changed = strip_changed(before, after)
        self._record(
            f"menu bar strip: {'changed' if changed else 'unchanged'} since the "
            f"clean capture ({len(before)} sample(s)) -> "
            f"{'a menu is over the bar' if changed else 'no menu over the bar'}"
        )
        return changed

    def _menu_bar_pixels(
        self, window: str
    ) -> Tuple[Tuple[Tuple[int, int, int], ...], int, int]:
        """The strip's pixels, its width and its height."""
        height = MENU_BAR_HEIGHT
        override = os.environ.get(ENV_NATIVE_MENU_BAR_HEIGHT, "").strip()
        if override:
            try:
                height = int(override)
            except ValueError as error:
                raise DriverError(
                    f"{ENV_NATIVE_MENU_BAR_HEIGHT}={override!r} is not an integer"
                ) from error
            if height <= 0:
                raise DriverError(
                    f"{ENV_NATIVE_MENU_BAR_HEIGHT} must be positive, got {height}"
                )

        capture = self.artifact_dir / "logs" / "menu-bar-window.png"
        root = self._root_capture(capture.with_name("menu-bar-root.png"))
        geometry = self._geometry(window)
        rect = ScreenRect(
            x=geometry.get("x", 0),
            y=geometry.get("y", 0),
            width=geometry.get("width", 0),
            height=geometry.get("height", 0),
        )
        completed = self._run(
            crop_command(root, rect, capture),
            check=False,
            action="crop the window for the menu bar",
        )
        if completed.returncode != 0 or not capture.is_file():
            raise DriverError(
                "could not crop the simulator window to read its menu bar: exit "
                f"{completed.returncode}\n{tail((completed.stderr or '').splitlines())}"
            )
        strip = capture.with_name("menu-bar-strip.png")
        strip_geometry = ScreenRect(x=0, y=0, width=rect.width, height=height)
        cropped = self._run(
            crop_command(capture, strip_geometry, strip),
            check=False,
            action="crop the menu-bar strip",
        )
        if cropped.returncode != 0 or not strip.is_file():
            raise DriverError(
                f"could not crop the top {height} row(s) of the window: exit "
                f"{cropped.returncode}\n{tail((cropped.stderr or '').splitlines())}"
            )
        dump = self._run(
            ["convert", str(strip), "-depth", "8", "txt:-"],
            check=False,
            action="pixel dump of the menu bar",
        )
        return parse_pixel_dump(dump.stdout or ""), rect.width, height

    def _menu_bar_runs(self, window: str) -> Tuple[List[Tuple[int, int]], int, int]:
        """The menu bar's ink runs, the strip width and its height."""
        pixels, width, height = self._menu_bar_pixels(window)
        return ink_runs(pixels, width, height), width, height

    def _menu_bar_point(self, window: str) -> Tuple[int, int]:
        """The ``Settings`` label centre in window coordinates.

        The menu bar is the window's top strip and its labels are the only ink
        there, so the strip is split into column runs and the measured label
        order (``File``, ``Settings``, ...) picks the second. The point is
        therefore a function of the capture, not of a hard-coded offset, and the
        runs are logged so a wrong strip is diagnosable.

        A viewable popup is refused outright: the strip would be the popup, not
        the menu bar, and that reads as `1 label run [0-446]` - a fully inked
        strip that looks like a reader bug rather than an open menu (measured at
        `2e1e52e`).
        """
        open_popups = self._all_viewable_popups()
        if open_popups:
            raise DriverError(
                f"cannot read the menu bar: a popup is already open "
                f"({open_popups} are viewable), so the top strip is the popup and "
                "not the menu bar.\n"
                "This is not a reader failure: close the popup first. The menu "
                "actions do that at entry with bounded Escape presses, so reaching "
                "here means the popup survived them."
            )
        pinned = os.environ.get(ENV_NATIVE_SETTINGS_POINT, "").strip()
        if pinned:
            parsed = parse_point(pinned)
            if parsed is None:
                raise DriverError(
                    f"{ENV_NATIVE_SETTINGS_POINT}={pinned!r} is not 'x,y'"
                )
            self._record(
                f"Settings label pinned by {ENV_NATIVE_SETTINGS_POINT} at "
                f"{parsed[0]},{parsed[1]}"
            )
            return parsed

        runs, width, height = self._menu_bar_runs(window)
        point = settings_point(runs, height)
        self._record(
            f"menu bar (top {height} row(s) of the {width}-wide window): "
            f"{len(runs)} label run(s) [{describe_runs(runs)}] -> "
            f"Settings at {point if point else 'not found'}"
        )
        if point is None:
            raise DriverError(
                f"could not find the Settings label in the top {height} row(s) of "
                f"the simulator window: {len(runs)} label run(s) "
                f"[{describe_runs(runs)}], and the measured menu bar has "
                "File, Settings, Simulation, Data Fields, adb Connection, Help. "
                "A strip that is one wide run is a popup covering the bar, not a "
                "reader failure.\n"
                f"Pin the label with {ENV_NATIVE_SETTINGS_POINT}=x,y or the strip "
                f"height with {ENV_NATIVE_MENU_BAR_HEIGHT}=<rows>."
            )
        return point


    def _send_chord(self, window: str, mnemonic: str) -> None:
        """Send ``alt+<letter>`` as held keys, with the window focused.

        A plain XTEST tap is not delivered to this window (measured: only the
        held keydown/keyup reaches the app), and ``alt+s`` as a single ``key``
        command depends on GTK's own activation. Holding Alt around the letter is
        the form the menu bar answers even when it is only briefly focused.
        """
        for command, action in (
            (xdotool_keydown_command("alt"), "hold Alt"),
            (xdotool_key_command(mnemonic.split("+")[-1], 1), "press the mnemonic"),
            (xdotool_keyup_command("alt"), "release Alt"),
        ):
            self._focus_window(window)
            self._run(command, check=False, action=f"open the menu ({action})")
            time.sleep(DEFAULT_KEY_DELAY_MS / 1000.0)

    def _send_menu_key(self, window: str, keysym: str) -> None:
        """Send one menu navigation key as a held key, with the window focused."""
        self._focus_window(window)
        self._run(
            xdotool_keydown_command(keysym),
            check=False,
            action=f"menu key {keysym} down",
        )
        time.sleep(KEY_HOLD_S)
        self._run(
            xdotool_keyup_command(keysym),
            check=False,
            action=f"menu key {keysym} up",
        )
        time.sleep(DEFAULT_KEY_DELAY_MS / 1000.0)

    def _menu_state(self, baseline: Sequence[int]) -> str:
        """A one-line description of the menu-relevant windows, for a log."""
        viewable = self._viewable_menu_windows(baseline, quiet=True)
        return (
            f"{len(self._children_ids())} child window(s), "
            f"{len(baseline)} viewable at action baseline {list(baseline) or ''}, "
            f"{len(self._all_viewable_popups())} viewable now, "
            f"{len(viewable)} newly viewable ({viewable or 'none'}), "
            f"active window {self._active_window()}, window manager "
            f"{self._window_manager() or 'none'}"
        )

    def _wait_for_viewable_new(
        self, window: str, baseline: Sequence[int], timeout_s: float
    ) -> List[int]:
        """The viewable windows that appear within ``timeout_s``, else []."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            opened = self._viewable_menu_windows(baseline, quiet=True)
            if opened:
                return opened
            time.sleep(0.1)
        return []

    def _close_menu_windows(self, window: str, baseline: Sequence[int]) -> str:
        """Close the menu windows **this action** opened, and say how it went.

        "Opened by this action" means *viewable now and not in the baseline this
        action took immediately before it sent a key*. That is the one predicate
        both ends of an action use, so the simulator's own (recreated) children and
        any pre-existing popup are excluded by construction: measured at `7078b94`,
        the exit guard reported the permanent windows because the baseline it was
        compared against was already filtered - the same bug as the entry guard,
        one function further along, and an id list could not have fixed it because
        one permanent window is recreated with a new id each run.
        """
        closed = 0
        opened = self._viewable_menu_windows(baseline, quiet=True)
        while opened and closed < MENU_CLOSE_ATTEMPTS:
            closed += 1
            self._focus_window(window)
            self._run(xdotool_key_command("Escape", 1), action="close the menu")
            deadline = time.monotonic() + MENU_CLOSE_TIMEOUT_S
            while time.monotonic() < deadline:
                opened = self._viewable_menu_windows(baseline, quiet=True)
                if not opened:
                    break
                time.sleep(0.1)
        line = (
            f"menu exit: {len(self._children_ids())} child window(s), "
            f"{len(baseline)} in baseline, {len(opened)} opened by this action "
            f"{opened or ''}, closed after {closed} Escape(s)"
        ).replace(" ,", ",")
        if opened:
            self._record(line)
            raise DriverError(
                "the menu this action opened is still viewable: window(s) "
                f"{opened} after {closed} Escape(s).\n{line}\n"
                "A viewable popup sits over the device canvas and takes the "
                "keyboard, so the next selection could not be made and the next "
                "scenario would inherit it. Windows that are listed but not "
                "viewable are unmapped and awaiting destruction, which is normal."
            )
        self._record(line)
        return f"menu closed after {closed} Escape(s)"

    # -- input after the simulator's own menu ------------------------------
    def _press_point(self, key) -> Tuple[int, int]:  # noqa: ANN001
        """A declared hit area is in **window** pixels; return it unchanged.

        Measured at `e03b878`: `onSelect` for `fenix7` is declared at `x=356` beside
        a 260x260 canvas at `+77+146`, so it cannot be a screen point - it is a bezel
        button, and the definitions put every button in the window's own space
        (`nextPage` at `x=21`, `onBack` at `x=356`). Wine sits at the origin, which
        is why this never mattered there.

        The window origin is added exactly once, by the pointer path
        (``_move_verified`` -> ``_absolute``) with geometry read fresh, so returning
        screen coordinates here would add it twice: measured at `a094cc9` as a
        pointer that landed on the root window while the *parking* move at `(2,2)`
        worked.
        """
        point = (key.location.x, key.location.y)
        self._record_hit_area_space(point, key)
        return point

    def _press_point_source(self) -> str:
        """How the press point was derived, for the log."""
        return "window pixels (declared), window origin added by the pointer move"

    def _record_hit_area_space(self, point: Tuple[int, int], key) -> None:  # noqa: ANN001
        if self._hit_area_space_logged:
            return
        self._hit_area_space_logged = True
        display = getattr(self._definition, "display", None)
        rect = self._detected_screen_rect
        origin = self._press_origin or (0, 0)
        self._record(
            "hit-area space: window pixels; the window origin "
            f"{origin} is added by the pointer move. {key.describe()} -> window "
            f"{point}, screen {origin[0] + point[0]},{origin[1] + point[1]}. Canvas "
            + (
                f"{rect.width}x{rect.height} at +{rect.x}+{rect.y}"
                if rect is not None
                else "not measured yet"
            )
            + (
                f", declared display.location +{display.x}+{display.y} "
                f"{display.width}x{display.height}"
                if display is not None
                else ""
            )
            + "; a bezel button legitimately sits outside the canvas."
        )

    def _screen_rect_hint(self) -> str:
        """Name the measured canvas when a press maps outside the window.

        Measured at `a2d0523`: a canvas detected at `+77+237` mapped the declared
        ENTER to `(757,513)` in a 446x607 window. The refusal is correct, but the
        point is a symptom - the canvas is the premise - so the canvas is named
        here and the pin is offered.
        """
        rect = self._detected_screen_rect
        if rect is None:
            return ""
        return (
            f"The device canvas was measured at +{rect.x}+{rect.y} "
            f"{rect.width}x{rect.height} on screen, and the click is computed from "
            "it, so the canvas is the first thing to check: `canvas detection "
            "round` and `device canvas agreed on round` in logs/driver.log report "
            "every offset the detector saw.\n"
            f"Pin {ENV_NATIVE_SCREEN_RECT}=x,y,width,height if the rounds did not "
            "agree.\n"
        )

    def _prepare_press_frame(self, window: str, geometry: dict) -> None:
        """Put the press path in one frame: **screen coordinates**.

        The mapper produces screen coordinates once a canvas is known, and the
        click moves the absolute pointer, so screen is the frame both use. Two
        things are needed at the boundary, before every press:

        * with no canvas yet - the launch sequence presses declared hit areas
          before ``_detect_screen_rect`` has run - the mapper would otherwise fall
          back to the device definition's own space, which is *window*
          coordinates. Under a window manager at `+380+243` that click lands
          outside the device: measured at `17d4fec` as
          `DOWN ... maps to screen (43,370), outside the window at +380+243`.
          A provisional canvas is derived from ``display.location`` plus the
          fresh origin, so the frame is screen either way.
        * with a canvas, it is re-anchored to the fresh origin, so a window that
          the WM placed or moved cannot leave a stale offset behind.
        """
        origin = (geometry.get("x", 0), geometry.get("y", 0))
        self._press_origin = origin
        rect = self._detected_screen_rect
        display = getattr(self._definition, "display", None)
        if rect is None and display is not None:
            rect = ScreenRect(
                x=origin[0] + display.x,
                y=origin[1] + display.y,
                width=display.width,
                height=display.height,
            )
            self._detected_screen_rect = rect
            self._canvas_offset = (display.x, display.y)
            self._record(
                "no canvas measured yet; pressing against the declared "
                f"display.location +{display.x}+{display.y} in the window "
                f"(window origin +{origin[0]}+{origin[1]}) so the press frame is "
                f"screen coordinates: {rect.width}x{rect.height} at +{rect.x}+{rect.y}"
            )
            return
        offset = self._canvas_offset
        if rect is None or offset is None:
            return
        anchor = ScreenRect(
            x=origin[0] + offset[0],
            y=origin[1] + offset[1],
            width=rect.width,
            height=rect.height,
        )
        if (anchor.x, anchor.y) != (rect.x, rect.y):
            self._record(
                f"window origin {origin[0]:+d}{origin[1]:+d}; canvas re-anchored "
                f"from +{rect.x}+{rect.y} to +{anchor.x}+{anchor.y} "
                f"(+{offset[0]}+{offset[1]} in the window)"
            )
            self._detected_screen_rect = anchor

    def _validate_press_point(
        self, window: str, geometry: dict, x: int, y: int, key  # noqa: ANN001
    ) -> None:
        """Check a declared hit area in **window** coordinates.

        One frame end to end: the declaration is in window pixels, validation bounds
        it to the window, and the pointer path adds the window origin once with fresh
        geometry. The canvas is **not** a requirement - `simulator.json` puts physical
        buttons in window pixels (`fenix7`: `onSelect` at `x=356`, `nextPage` at
        `x=21`, `onBack` at `x=356`, beside a 260x260 screen), so a bezel button
        legitimately sits outside the watch face.

        Returning screen coordinates here and letting the pointer path add the origin
        again is what produced a root-window pointer at `a094cc9`.
        """
        origin = (geometry.get("x", 0), geometry.get("y", 0))
        width, height = geometry.get("width", 0), geometry.get("height", 0)
        device = key.location
        frames = (
            f"press point: declared ({device.x},{device.y}) in window pixels -> "
            f"window ({x},{y}) -> screen ({origin[0] + x},{origin[1] + y}); window "
            f"{width}x{height} at +{origin[0]}+{origin[1]}"
        )
        rect = self._detected_screen_rect
        if rect is not None:
            frames += (
                f", canvas {rect.width}x{rect.height} at +{rect.x}+{rect.y} "
                f"(+{rect.x - origin[0]}+{rect.y - origin[1]} in the window)"
            )
        if not (0 <= x < width and 0 <= y < height):
            raise DriverError(
                f"the declared {key.describe()} maps to window ({x},{y}), outside "
                f"the {width}x{height} window.\n"
                f"{frames}\n"
                + self._screen_rect_hint()
                + "Declared hit areas are in window pixels, so this means the "
                "definition and the window size disagree rather than that the "
                "canvas is wrong.\n"
                f"Pin {ENV_NATIVE_SCREEN_RECT}=x,y,width,height from a screenshot, "
                f"or {ENV_KEY_PREFIX}{key.button.value} with a keysym."
            )

    def _menu_baseline(self) -> List[int]:
        """Viewable **popups** right now: everywhere the simulator's children are not.

        This is the set an action is measured against, and it is what the log calls
        "the action baseline". The simulator's own children are excluded here rather
        than by an id list at each call site, because one of them is recreated with a
        new id every run (measured at `7078b94`) and, measured at `5ddfe24`, the GTK
        menu can be *drawn into an already-mapped window* - so a viewable-id
        difference is not always what changes when the menu opens.
        """
        return self._all_viewable_popups()

    def _viewable_children(self) -> List[int]:
        """Every viewable child window, excluding the simulator's own window."""
        simulator = str(getattr(self, "_window", "") or "")
        found: List[int] = []
        for candidate in self._children_ids():
            if str(candidate) == simulator:
                continue
            if is_viewable(self._map_state(candidate)):
                found.append(candidate)
        return found

    def _record_permanent_windows(self) -> str:
        """Snapshot the simulator's own viewable children, once per session.

        Measured at `17d4fec`: the GTK build keeps viewable auxiliary children of its
        own (sequential ids, present before the app is pushed), so a guard that treats
        every viewable non-simulator window as a popup fails the launch of every
        scenario - `a menu was already open at simulator start: window(s) [...] are
        viewable after 3 Escape(s)`, for windows `Escape` cannot close.

        Measured at `825c33b`, with the descriptions below: the three are the
        simulator's **content child** (`448x609 at +378+241`, two pixels larger than
        the `446x607` top level on each side - the window that *should* receive the
        pointer), a `397x107` panel, and a `1x1` offscreen helper. All three are chrome
        or content, so the rule is simply "exists before the first menu". The
        descriptions stay because they are what made this diagnosable in one run, and
        an attempt to use "covers the canvas" as a discriminator cleared the content
        window and broke every press - coverage cannot distinguish chrome from a popup
        when the chrome *is* the contents.
        """
        if self._permanent_windows is not None:
            return ""
        viewable = self._viewable_children()
        descriptions = []
        for candidate in viewable:
            description, covers = self._describe_window(candidate)
            descriptions.append(description)
            if covers:
                self._record(
                    f"note: window {candidate} covers the device canvas "
                    f"({description}); informational only - the content child does "
                    "this by design, so it is still chrome"
                )
        self._permanent_windows = viewable
        line = (
            f"simulator windows: {len(viewable)} permanent viewable child(ren) "
            f"{viewable or 'none'} ({'; '.join(descriptions) or 'none'}) (excluded "
            "from the menu leak check)"
        )
        self._record(line)
        return line

    def _describe_window(self, window: int) -> Tuple[str, bool]:
        """A one-line description of one window, and whether it covers the canvas."""
        stats = self._map_state(window)
        geometry = parse_window_stats(stats) if stats else None
        class_name, name = self._window_identity(window)
        if geometry is None:
            return (f"window {window}: geometry unreadable", False)
        covers = self._window_covers_canvas(geometry)
        return (
            f"window {window}: {geometry['width']}x{geometry['height']} at "
            f"+{geometry['x']}+{geometry['y']}, class {class_name or '?'}, name "
            f"{name or '?'}"
            f"{', covers the canvas' if covers else ''}",
            covers,
        )

    def _window_identity(self, window: int) -> Tuple[str, str]:
        """``WM_CLASS`` and ``_NET_WM_NAME`` for one window, best effort."""
        completed = self._run(
            ["xprop", "-id", str(window), "WM_CLASS", "_NET_WM_NAME", "WM_NAME"],
            check=False,
            action=f"xprop -id {window}",
        )
        text = completed.stdout or ""
        class_name = ""
        name = ""
        match = re.search(r'WM_CLASS\(STRING\) = "(.*?)"', text)
        if match:
            class_name = match.group(1)
        for key in ("_NET_WM_NAME", "WM_NAME"):
            match = re.search(rf'{key}\(STRING\) = "(.*?)"', text)
            if match:
                name = match.group(1)
                break
        return class_name, name

    def _window_covers_canvas(self, geometry: dict) -> bool:
        """True when the window's rectangle contains the canvas centre.

        **Informational only.** Measured at `825c33b`: the simulator's content child
        covers the canvas by design (`448x609 at +378+241` around a `446x607` top
        level), so using coverage to decide what is chrome cleared the window that
        receives the presses. It is reported, never acted on.
        """
        rect = self._detected_screen_rect
        if rect is None:
            return False
        centre_x = rect.x + rect.width // 2
        centre_y = rect.y + rect.height // 2
        return (
            geometry.get("x", 0) <= centre_x < geometry.get("x", 0) + geometry.get("width", 0)
            and geometry.get("y", 0) <= centre_y < geometry.get("y", 0) + geometry.get("height", 0)
        )

    def _all_viewable_popups(self) -> List[int]:
        """Viewable non-simulator windows that are **not** the simulator's own."""
        permanent = set(self._permanent_windows or [])
        return [w for w in self._viewable_children() if w not in permanent]

    def _escape_until_no_viewable(self, window: str) -> Tuple[int, List[int]]:
        """Send ``Escape`` until no **popup** is viewable; return tries and rest.

        Only popups: the simulator's own children cannot be closed and must not be
        pressed at.
        """
        closed = 0
        leftovers = self._all_viewable_popups()
        while leftovers and closed < MENU_CLOSE_ATTEMPTS:
            closed += 1
            self._focus_window(window)
            self._run(xdotool_key_command("Escape", 1), action="close the menu")
            deadline = time.monotonic() + MENU_CLOSE_TIMEOUT_S
            while time.monotonic() < deadline:
                leftovers = self._all_viewable_popups()
                if not leftovers:
                    break
                time.sleep(0.1)
        return closed, leftovers

    def _ensure_clean_menu_state(
        self, window: str, *, where: str
    ) -> Tuple[str, List[int]]:
        """Close real popups before a menu action, and return its baseline.

        Measured on the VM at `2e1e52e`: `connection-ble-offline` started with
        **three** viewable popups left by the scenario before it, in the same
        simulator process. `alt+s` then did nothing (the popup holds the keyboard
        grab) and the label read captured the popup instead of the menu bar, so the
        failure reported `0 newly viewable` and `Settings at not found` for a
        simulator that simply already had a menu open.

        Each action therefore enters clean and carries **its own** baseline - the
        raw viewable set taken immediately before it sends a key. Both ends of the
        action then use one predicate, so the simulator's own children (one of
        which is recreated with a new id every run) and any leftover popup are
        excluded by construction rather than by an id list.

        Returns the log line and that baseline. The baseline is exactly the set
        the log names, and it is frozen: nothing is added to it for the rest of the
        action, so a popup that arrives after the cleanup is seen as opened rather
        than absorbed (measured at `5ddfe24`: the clean line said `0 viewable` while
        the baseline handed to the retry loop held three windows, and the menu the
        tap had opened was invisible for the rest of the action).
        """
        children = len(self._children_ids())
        popups = self._menu_baseline()
        if not popups:
            line = (
                f"menu baseline ({where}): {children} child window(s), "
                "0 viewable at action baseline"
            )
            self._record(line)
            return line, []
        closed, leftovers = self._escape_until_no_viewable(window)
        if leftovers:
            raise DriverError(
                f"a menu was already open {where}: window(s) {leftovers} are "
                f"viewable after {closed} Escape(s).\n"
                "A viewable popup covers the menu bar and takes the keyboard grab, "
                "so `alt+s` goes to the popup and the label read would capture the "
                "popup instead of the bar. The driver closes every viewable "
                "non-simulator window at the start of each menu action and after "
                "each one; these survived, so something else is holding input."
            )
        remaining = self._menu_baseline()
        line = (
            f"menu baseline ({where}): {children} child window(s), "
            f"{len(popups)} popup(s) closed after {closed} Escape(s); "
            f"{len(remaining)} viewable at action baseline {remaining or ''}"
        ).replace(" ;", ";")
        self._record(line)
        return line, remaining

    def _map_state(self, window: int) -> str:
        """``xwininfo -id <id> -stats`` for one window, or ``""``."""
        completed = self._run(
            xwininfo_id_command(window),
            check=False,
            action=f"xwininfo -id {window}",
        )
        return (completed.stdout or "") + (completed.stderr or "")

    def _viewable_menu_windows(
        self, baseline: Sequence[int], *, quiet: bool = False
    ) -> List[int]:
        """Windows that are **viewable now and were not in ``baseline``**.

        A root-child listing only proves a window exists: a closed GTK popup stays
        a child until it is destroyed, which is why the first version of this
        check reported seven "still mapped" popups on a run whose menu had
        closed. ``xwininfo -id <id> -stats`` reports the map state, and only
        ``IsViewable`` can receive a click.

        The comparison is against the **popup** baseline, and the simulator's own
        children are excluded by :meth:`_all_viewable_popups`, so a recreated
        permanent window can never be blamed for a leak and a leftover popup is
        closed at entry rather than absorbed into the baseline.
        """
        baseline_ids = set(baseline)
        candidates = [
            window
            for window in self._all_viewable_popups()
            if window not in baseline_ids
        ]
        open_windows: List[int] = []
        for window in candidates:
            text = self._map_state(window)
            if is_viewable(text):
                open_windows.append(window)
            elif not quiet:
                self._record(
                    f"menu window {window} is present but not viewable "
                    f"({parse_map_state(text) or 'no map state reported'}); it "
                    "cannot receive a click and is not treated as open"
                )
        return open_windows

    def _restore_input_after_menu(self, window: str, baseline: Sequence[int]) -> str:
        """Close a viewable leftover menu and re-establish focus.

        The menubar windows themselves are part of ``baseline``, so only windows
        that appeared during the action are considered. Dismissal is bounded and
        re-checked by map state; focus is re-established because a press
        re-focuses the window anyway, so a transient mismatch is recorded rather
        than failed.
        """
        leftovers = self._viewable_menu_windows(baseline)
        attempts = 0
        while leftovers and attempts < MENU_CLOSE_ATTEMPTS:
            attempts += 1
            self._record(
                f"the menu left {len(leftovers)} window(s) viewable: {leftovers}; "
                f"sending Escape ({attempts}/{MENU_CLOSE_ATTEMPTS})"
            )
            self._run(xdotool_key_command("Escape", 1), action="close the menu")
            deadline = time.monotonic() + MENU_CLOSE_TIMEOUT_S
            while time.monotonic() < deadline:
                leftovers = self._viewable_menu_windows(baseline)
                if not leftovers:
                    break
                time.sleep(0.1)
        if leftovers:
            raise DriverError(
                "the simulator's menu is still open: window(s) "
                f"{leftovers} are viewable after {attempts} Escape(s).\n"
                "A viewable popup sits over the device canvas, so a click aimed "
                "there lands on the menu and the app reports nothing. Every other "
                f"popup listed for this action is unmapped but not yet destroyed, "
                "which is normal. logs/driver.log records each Escape and the map "
                "state that followed."
            )

        self._focus_window(window)
        focus = self._window_focus()
        if focus != str(window):
            self._record(
                f"note: after the menu the X input focus is {focus!r}, not window "
                f"{window}; it is re-established before every press, so this is "
                "recorded for diagnosis rather than treated as a failure"
            )
            detail = f"menu closed after {attempts} Escape(s); focus {focus!r} re-established on press"
        else:
            detail = f"menu closed after {attempts} Escape(s); focus on window {window}"
        return detail

    def _capture_press_x_state(self, button: Button, attempt: int) -> None:
        """Record the X state of a failed attempt, for the message and a file.

        The press is lost with the toplevel focused, so the question the next
        reader has to answer is which window X *actually* routes keys to and
        whether the driver's belief about the content child and canvas matches
        it. The whole tree is included because a content child that is not the
        focus id is invisible in a summary; ``xwininfo -root -tree`` shows it
        with its geometry. Both attempts are kept, so they can be compared.
        """
        if attempt == 1:
            self._press_x_states = []
        window = self._window or "?"
        lines = [f"=== {button.value} attempt {attempt} ==="]
        focus = self._window_focus()
        lines.append(f"  xdotool getwindowfocus: {focus!r}")
        if focus and focus.isdigit():
            try:
                geometry = self._geometry(focus)
                lines.append(f"  xdotool getwindowgeometry {focus}: {geometry}")
            except DriverError as error:
                lines.append(f"  xdotool getwindowgeometry {focus}: {error}")
        else:
            lines.append("  xdotool getwindowgeometry: no focused window id")
        lines.append(f"  xprop -root _NET_ACTIVE_WINDOW: {self._active_window()}")
        try:
            child = self._input_child(window) if window != "?" else "?"
        except DriverError as error:
            child = f"unavailable ({error})"
        rect = self._detected_screen_rect
        canvas = (
            f"x={rect.x},y={rect.y},width={rect.width},height={rect.height}"
            if rect is not None
            else "not detected yet"
        )
        lines.append(
            f"  driver believes: simulator {window}, content child {child}, "
            f"canvas {canvas}"
        )
        location = self._mouse_location()
        if location is None:
            lines.append("  pointer: location unavailable")
        else:
            try:
                geometry = self._geometry(window) if window != "?" else {}
            except DriverError:
                geometry = {}
            inside = str(location.get("window")) == str(window) or point_inside(
                geometry, location.get("x", 0), location.get("y", 0)
            )
            lines.append(
                f"  pointer: x={location.get('x')} y={location.get('y')} "
                f"window={location.get('window')} inside simulator={inside}"
            )
        try:
            tree = self._run(
                ["xwininfo", "-root", "-tree"],
                check=False,
                action="xwininfo -root -tree",
            )
            lines.append("  xwininfo -root -tree:")
            lines.extend(f"    {line}" for line in (tree.stdout or "").splitlines())
        except DriverError as error:
            lines.append(f"  xwininfo -root -tree: unavailable ({error})")
        text = "\n".join(lines)
        self._press_x_states.append(text)
        artifact = self.artifact_dir / "logs" / "press-x-state.txt"
        try:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(
                "\n\n".join(self._press_x_states) + "\n", encoding="utf-8"
            )
        except OSError as error:
            self._record(f"warning: could not write {artifact}: {error}")
        self._record(text)

    def input_diagnostics(self) -> str:
        """What the X server says about input at the moment a press failed.

        Appended to a failed measured press, so the two causes that produce the
        same symptom — a popup above the click point, or an app that is not
        taking input — are told apart from the run's own log instead of a
        guess. ``_do_press`` calls this through ``getattr``; a driver without it
        contributes nothing.
        """
        try:
            children = self._children_ids()
        except DriverError as error:
            return f"  input: window list unavailable ({error})"
        window = self._window
        viewable = [item for item in children if str(item) != str(window)]
        open_windows: List[int] = []
        for candidate in viewable:
            completed = self._run(
                xwininfo_id_command(candidate),
                check=False,
                action=f"xwininfo -id {candidate}",
            )
            text = (completed.stdout or "") + (completed.stderr or "")
            if is_viewable(text):
                open_windows.append(candidate)
        summary = (
            f"  input: viewable window(s) besides the simulator: "
            f"{open_windows or 'none'}; all child windows: {len(children)}; "
            f"focus reports {self._window_focus()!r} (simulator {window})"
        )
        states = getattr(self, "_press_x_states", [])
        if not states:
            return summary
        artifact = self.artifact_dir / "logs" / "press-x-state.txt"
        return (
            "\n"
            + "\n".join(states)
            + f"\n  x state artifact: {artifact}\n"
            + summary
        )

    # -- simulator runtime log --------------------------------------------
    def _collect_ciq_log(self) -> None:
        """Copy and classify ``CIQ_LOG.YML`` from the native simulator's tree."""
        source = self._ciq_log_source()
        if source is None:
            self._record(
                "no CIQ_LOG.YML below "
                f"{self.persistence_root} or {self.connectiq_root}; nothing to classify"
            )
            return
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            self._record(f"warning: cannot read {source}: {error}")
            return
        target = self.artifact_dir / "logs" / "CIQ_LOG.YML"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            self._ciq_log = target
        except OSError as error:
            self._record(f"warning: cannot copy {source} to {target}: {error}")
        header, errors = parse_ciq_log(text)
        self._ciq_header = header
        self._ciq_errors = list(errors)
        if header:
            self._record(
                "CIQ log header: "
                + ", ".join(f"{key}={value}" for key, value in sorted(header.items()))
            )
        if errors:
            self._record(
                f"CIQ log: {len(errors)} error(s), first: {errors[0].message}"
            )


__all__ = [
    "NATIVE_APP_DATA_HINTS",
    "NATIVE_LOCK_NAME",
    "NATIVE_PACKAGES",
    "NATIVE_PERSISTENCE_DIR",
    "NativeSimulatorDriver",
    "home_dir",
    "parse_missing_libraries",
]
