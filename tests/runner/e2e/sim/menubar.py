"""The simulator's own menu bar, as pure functions over a window capture.

The native GTK simulator draws a real menu bar at the top of its window:
``File``, ``Settings``, ``Simulation``, ``Data Fields``, ``adb Connection``,
``Help`` (measured on the Windows build; the Linux build is the same GTK
application). Driving it with the ``alt+s`` accelerator turned out to be
unreliable on a bare ``Xvfb`` - measured at ``4dad35c``: three attempts, two
variants, **zero** new windows in both transition scenarios - so the fallback is
a mouse click on the ``Settings`` label, which is what a person does.

Finding that label needs no OCR and no hard-coded pixel offsets. The menu bar is
the top strip of the window, and its labels are the only marks in it, so the
strip is split into *ink runs*: the label rectangles. The measured label order
puts ``Settings`` second, after ``File``. Everything here is a function of the
capture, which is why it can be unit-tested without a simulator.
"""
from __future__ import annotations

from typing import Iterable, List, Optional, Sequence, Tuple

#: Height of the menu-bar strip inside the window, in pixels. Measured against
#: the GTK build: the labels sit in the top 26 rows, above the toolbar.
MENU_BAR_HEIGHT = 26

#: How far a channel must move from the strip's background colour to count as
#: ink. Antialiasing around the glyphs lands well inside this.
INK_DELTA = 24

#: Columns closer than this belong to the same label (a space inside a label,
#: or the gap between two glyphs of one word).
INK_GAP = 3

#: A run narrower than this is a glyph fragment or a window border, not a label.
MIN_LABEL_WIDTH = 6

#: Index of ``Settings`` in the measured top-level label order (after ``File``).
SETTINGS_LABEL_INDEX = 1


def ink_runs(
    pixels: Sequence[Tuple[int, int, int]],
    width: int,
    height: int,
    *,
    delta: int = INK_DELTA,
    gap: int = INK_GAP,
    min_width: int = MIN_LABEL_WIDTH,
) -> List[Tuple[int, int]]:
    """Column runs that contain ink in a ``width x height`` pixel block.

    ``pixels`` is row-major, as :func:`e2e.sim.native.parse_pixel_dump` returns
    it. The most common colour in the block is its background; a column is inked
    when any of its pixels differs from that background by more than ``delta`` in
    any channel. Runs separated by fewer than ``gap`` columns are merged, and
    runs narrower than ``min_width`` are dropped.
    """
    if width <= 0 or height <= 0 or len(pixels) < width * height:
        return []
    counts: dict = {}
    for pixel in pixels[: width * height]:
        counts[pixel] = counts.get(pixel, 0) + 1
    background = max(counts.items(), key=lambda item: item[1])[0]

    inked: List[bool] = []
    for x in range(width):
        column = False
        for y in range(height):
            pixel = pixels[y * width + x]
            if any(abs(pixel[i] - background[i]) > delta for i in range(3)):
                column = True
                break
        inked.append(column)

    runs: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for x, value in enumerate(inked + [False]):
        if value and start is None:
            start = x
        elif not value and start is not None:
            runs.append((start, x))
            start = None

    merged: List[Tuple[int, int]] = []
    for run in runs:
        if merged and run[0] - merged[-1][1] <= gap:
            merged[-1] = (merged[-1][0], run[1])
        else:
            merged.append(run)
    return [(start, end) for start, end in merged if end - start >= min_width]


def settings_point(
    runs: Sequence[Tuple[int, int]],
    height: int,
    *,
    index: int = SETTINGS_LABEL_INDEX,
) -> Optional[Tuple[int, int]]:
    """Centre of the ``Settings`` label, in window coordinates.

    ``None`` when the strip holds fewer runs than the measured label order needs,
    which means this is not a menu bar the driver can recognise; the caller must
    say so rather than click somewhere plausible.
    """
    if height <= 0 or len(runs) <= index:
        return None
    start, end = runs[index]
    if end <= start:
        return None
    return ((start + end) // 2, height // 2)


def describe_runs(runs: Iterable[Tuple[int, int]]) -> str:
    """``0-18, 24-71, ...`` for a log line, or ``none``."""
    text = ", ".join(f"{start}-{end}" for start, end in runs)
    return text or "none"
