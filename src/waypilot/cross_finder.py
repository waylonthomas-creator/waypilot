"""Finds a drawn cross (×) in a picture. Text recognition and icon detection both tend to miss it."""
from __future__ import annotations

from typing import Any

import numpy as np
from PIL import Image

SMALLEST, LARGEST = 8, 64  # pixels
_N = 15


def _patterns() -> tuple[np.ndarray, np.ndarray]:
    row, column = np.indices((_N, _N))
    off = np.minimum(np.abs(row - column), np.abs(row + column - (_N - 1)))
    return off <= 0, off >= 4  # where a cross must have ink, and where it must have none


_INK, _EMPTY = _patterns()


def is_cross(mask: np.ndarray) -> bool:
    """Whether the ink in this tight box forms a cross."""
    height, width = mask.shape
    if not (SMALLEST <= height <= LARGEST and SMALLEST <= width <= LARGEST and 0.8 <= width / height <= 1.25):
        return False
    small = np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).resize((_N, _N), Image.Resampling.BOX), dtype=np.float32) / 255
    return bool((small[_INK] > 0.3).mean() > 0.8 and small[_EMPTY].mean() < 0.12)


def find_crosses(image: Image.Image, region: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """The boxes of all crosses in the region, in pixels of the whole picture."""
    import cv2  # comes with the OCR package

    x1, y1 = max(0, region[0]), max(0, region[1])
    x2, y2 = min(image.width, region[2]), min(image.height, region[3])
    if x2 - x1 < SMALLEST or y2 - y1 < SMALLEST:
        return []
    gray = np.asarray(image.crop((x1, y1, x2, y2)).convert("L"))
    found: list[tuple[int, int, int, int]] = []
    # The colour around the cross is not known, so look for dark on light and for light on dark.
    around: Any = cv2.medianBlur(gray, 61)
    difference = gray.astype(np.int16) - around.astype(np.int16)
    for ink in (difference < -35, difference > 35):
        count, labels, stats, _middles = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
        for n in range(1, count):
            x, y, w, h = (int(v) for v in stats[n][:4])
            beside = ink[y:y + h, max(0, x - w // 2 - 2):x + w + w // 2 + 2]
            alone = beside.sum() == ink[y:y + h, x:x + w].sum()  # not a letter within a word
            if not alone or w > LARGEST + 4 or h > LARGEST + 4:
                continue
            strength = np.abs(difference[y:y + h, x:x + w]) * (labels[y:y + h, x:x + w] == n)
            core = strength > strength.max() / 2  # without the soft edge, which makes a small cross look thick
            rows, columns = np.flatnonzero(core.any(axis=1)), np.flatnonzero(core.any(axis=0))
            if is_cross(core[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]):
                found.append((x1 + x, y1 + y, x1 + x + w, y1 + y + h))
    return found
