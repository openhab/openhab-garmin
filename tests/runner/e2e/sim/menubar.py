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

#: A row whose ink covers at least this fraction of the width is a **border**, not
#: text: it spans the strip edge to edge. Measured on the guest's 446x26 strip
#: (`9edcbc2`): rows 0-4 are a two-colour border with a darker line across all 446
#: columns, row 7 is glyphs (31 colours), rows 22-24 are the lower border. Counting the
#: border as ink made every column inked, merged the whole width into `1 label run
#: [0-446]`, and reported `Settings at not found` for a perfectly good menu bar.
ROW_BORDER_FRACTION = 0.95


def ink_runs(
    pixels: Sequence[Tuple[int, int, int]],
    width: int,
    height: int,
    *,
    delta: int = INK_DELTA,
    gap: int = INK_GAP,
    min_width: int = MIN_LABEL_WIDTH,
    border_fraction: float = ROW_BORDER_FRACTION,
) -> List[Tuple[int, int]]:
    """Column runs of **text** in a ``width x height`` pixel block.

    ``pixels`` is row-major, as :func:`e2e.sim.native.parse_pixel_dump` returns it. The
    most common colour in the block is its background; a pixel is ink when it differs
    from that background by more than ``delta`` in any channel.

    Rows that are (almost) fully inked are dropped first: a border line spans the strip
    edge to edge and would otherwise mark every column, which is exactly how a real menu
    bar read as one run at `9edcbc2`. Runs are then taken over the remaining rows,
    merged across ``gap`` columns and filtered to ``min_width``.

    A strip with no text rows - a popup covering the bar is uniformly inked - returns
    ``[]``, which is the right answer: there are no labels to click.
    """
    if width <= 0 or height <= 0 or len(pixels) < width * height:
        return []
    counts: dict = {}
    for pixel in pixels[: width * height]:
        counts[pixel] = counts.get(pixel, 0) + 1
    background = max(counts.items(), key=lambda item: item[1])[0]

    def is_ink(pixel: Tuple[int, int, int]) -> bool:
        return any(abs(pixel[i] - background[i]) > delta for i in range(3))

    text_rows: List[int] = []
    for y in range(height):
        offset = y * width
        inked_columns = sum(
            1 for x in range(width) if is_ink(pixels[offset + x])
        )
        if 0 < inked_columns < border_fraction * width:
            text_rows.append(y)
    if not text_rows:
        return []

    inked: List[bool] = []
    for x in range(width):
        inked.append(any(is_ink(pixels[y * width + x]) for y in text_rows))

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
