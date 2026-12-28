"""Turns OCR lines into separate items.

The OCR model reads "Donate   Create account   Log in" as one line, and the middle of that line is
none of the three. A line is therefore split wherever the picture shows a wide gap, and every item
keeps the position of its letters so that a click can aim at some of its words.
"""
from __future__ import annotations

from typing import Any, NamedTuple

import numpy as np

WIDE_GAP = 0.36  # of the line height; the space between two words is at most about 0.3
WIDE_LETTER_GAP = 0.7  # the same between the OCR model's letters, which are less exact, for gaps with a border in them
MIN_SCORE = 0.55


class TextItem(NamedTuple):
    text: str
    bbox: tuple[int, int, int, int]
    score: float
    letters: tuple[int, ...]  # the x position of the middle of each character


def run_ocr(ocr: Any, image: np.ndarray) -> list[Any]:
    try:
        lines, _ = ocr(image, return_word_box=True)
    except (TypeError, IndexError, ValueError):  # an older version, or no text at all
        lines, _ = ocr(image)
    return lines or []


def _ink_runs(strip: np.ndarray) -> list[tuple[int, int]]:
    """The parts of a line that hold ink, as (start, end) columns, joined across ordinary gaps."""
    height = strip.shape[0]
    strip = strip[height // 5:height - height // 5]  # without the upper and lower border of a button
    pixels = strip.astype(np.int16)
    background = np.median(pixels.reshape(-1, pixels.shape[-1]), axis=0)
    ink = np.flatnonzero((np.abs(pixels - background).max(axis=2) > 40).any(axis=0))
    if not len(ink):
        return []
    breaks = np.flatnonzero(np.diff(ink) - 1 > WIDE_GAP * height)
    starts = ink[np.concatenate(([0], breaks + 1))]
    ends = ink[np.concatenate((breaks, [len(ink) - 1]))]
    return [(int(a), int(b)) for a, b in zip(starts, ends, strict=True)]


def split_line(image: np.ndarray, line: Any) -> list[TextItem]:
    """The items of one OCR result (box, text, score[, character boxes, characters, ...])."""
    box, text, score = line[0], str(line[1]), float(line[2])
    height, width = image.shape[:2]
    x1, x2 = max(0, int(min(p[0] for p in box))), min(width, int(max(p[0] for p in box)))
    y1, y2 = max(0, int(min(p[1] for p in box))), min(height, int(max(p[1] for p in box)))
    if not text.strip() or x2 <= x1 or y2 - y1 < 5:
        return []
    chars = [str(c) for c in line[4]] if len(line) > 4 else []
    if "".join(chars) != text or len(line[3]) != len(chars):
        # No usable character positions: assume letters of equal width, and do not split.
        step = (x2 - x1) / len(text)
        whole = _item(text, [x1 + (i + 0.5) * step for i in range(len(text))], (x1, y1, x2, y2), score)
        return [whole]
    lefts = [min(p[0] for p in b) for b in line[3]]
    rights = [max(p[0] for p in b) for b in line[3]]
    middles = [(a + b) / 2 for a, b in zip(lefts, rights, strict=True)]
    runs = _ink_runs(image[y1:y2, x1:x2]) or [(0, x2 - x1 - 1)]
    parts: list[list[int]] = []
    in_run = before = None
    for i, x in enumerate(middles):
        if chars[i] in "|•":  # separators between links
            in_run = None
            continue
        if chars[i].isspace():
            if parts:
                parts[-1].append(i)
            continue
        distance = [max(a - (x - x1), (x - x1) - b, 0) for a, b in runs]
        run = distance.index(min(distance))
        if run != in_run or (before is not None and lefts[i] - rights[before] > WIDE_LETTER_GAP * (y2 - y1)):
            parts.append([])
        parts[-1].append(i)
        in_run, before = run, i
    if not parts:
        return []
    if len(parts) < 2 and not set(text) & set("|•"):
        return [_item(text, middles, (x1, y1, x2, y2), score)]
    out = []
    for part in parts:
        letters = [i for i in part if not chars[i].isspace()]
        bbox = (max(x1, int(lefts[letters[0]])), y1, min(x2, int(rights[letters[-1]]) + 1), y2)
        out.append(_item("".join(chars[i] for i in part), [middles[i] for i in part], bbox, score))
    return out


def _item(text: str, middles: list[float], bbox: tuple[int, int, int, int], score: float) -> TextItem:
    left = len(text) - len(text.lstrip())
    text = text.strip()
    return TextItem(text, bbox, score, tuple(round(x) for x in middles[left:left + len(text)]))


def read_items(ocr: Any, image: np.ndarray, scale: float = 1.0, offset: tuple[int, int] = (0, 0)) -> list[TextItem]:
    """Every text item in the image. Positions are multiplied by scale, then moved by offset."""
    dx, dy = offset
    out = []
    for line in run_ocr(ocr, image):
        if float(line[2]) < MIN_SCORE:
            continue
        for item in split_line(image, line):
            x1, y1, x2, y2 = item.bbox
            out.append(TextItem(
                item.text, (dx + int(x1 * scale), dy + int(y1 * scale), dx + int(x2 * scale), dy + int(y2 * scale)),
                item.score, tuple(dx + int(x * scale) for x in item.letters),
            ))
    return out
