"""A menu-bar strip modelled on the guest's capture, as a fixture-adjacent helper.

The real `menu-bar-strip.png` (446x26, 205 colours) lives on the VM and cannot be
fetched from this host, so the measured *structure* is reproduced here exactly as it was
recorded at `9edcbc2`:

* rows 0-4: a border, two colours, a darker line across all 446 columns;
* row 7: glyphs, 31 colours;
* rows 22-24: the lower border, (222,221,220)/(165,165,163).

A reader that counts the border as ink merges the whole width into one run and reports
`Settings at not found`, which is what the guest showed. When the operator can copy the
real PNG into the tree, this module should be replaced by it - the structure, not the
artefact, is what these tests encode.
"""
from __future__ import annotations

from typing import List, Tuple

BACKGROUND = (246, 245, 244)
BORDER = (222, 221, 220)
BORDER_LINE = (165, 165, 163)
GLYPH = (60, 60, 60)

#: The measured top-level labels, as plausible glyph spans for a 446-wide strip. Their
#: exact positions are not asserted anywhere; the reader picks the second run.
LABELS = ((8, 30), (44, 96), (110, 184), (198, 276), (290, 372), (386, 420))


def strip(
    width: int = 446,
    height: int = 26,
    *,
    labels=LABELS,
    covered: bool = False,
) -> Tuple[Tuple[Tuple[int, int, int], ...], int, int]:
    """A menu-bar strip: borders, glyph rows, and optionally a popup over it."""
    rows: List[Tuple[int, int, int]] = []
    for y in range(height):
        for x in range(width):
            if covered:
                rows.append(GLYPH)
                continue
            if y <= 4:
                # Border with a darker line across the full width - the row that the
                # reader used to count as ink.
                rows.append(BORDER_LINE if y == 3 else BORDER)
            elif y >= height - 4:
                rows.append(BORDER_LINE if y == height - 3 else BORDER)
            elif 6 <= y <= 9 and any(start <= x < end for start, end in labels):
                rows.append(GLYPH)
            else:
                rows.append(BACKGROUND)
    return tuple(rows), width, height
