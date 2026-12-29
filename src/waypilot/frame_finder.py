"""Reads simple shapes in the picture: a box around words, and the middle of an icon."""
from __future__ import annotations

import numpy as np
from PIL import Image


def is_framed(image: Image.Image, words: tuple[int, int, int, int]) -> bool:
    """True if a box not much taller than the words surrounds them."""
    import cv2  # comes with the OCR package

    height = max(8, words[3] - words[1])
    x1, y1 = max(0, words[0] - 45 * height), max(0, words[1] - 3 * height)
    x2, y2 = min(image.width, words[2] + 45 * height), min(image.height, words[3] + 3 * height)
    gray = np.asarray(image.crop((x1, y1, x2, y2)).convert("L"))
    edges = cv2.dilate(cv2.Canny(gray, 15, 45), np.ones((3, 3), np.uint8))
    contours, _tree = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        left, top = x1 + x, y1 + y
        around = left <= words[0] + 2 and top <= words[1] + height // 4 and left + w >= words[2] - 2 and top + h >= words[3] - height // 4
        # The outline of the letters themselves is no box: it fills little of its own rectangle.
        # The words' own box is often read too tall, up to the height of the box around them.
        if around and 0.8 * height <= h <= 4 * height and cv2.contourArea(contour) >= 0.8 * w * h:
            return True
    return False


def boxes_beside(image: Image.Image, words: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """The drawn boxes that a label may belong to: to its right on the same line, nearest first, then right below it."""
    import cv2

    height = max(8, words[3] - words[1])
    x1, y1 = max(0, words[0] - height), max(0, words[1] - 2 * height)
    x2, y2 = min(image.width, words[2] + 45 * height), min(image.height, words[3] + 5 * height)
    gray = np.asarray(image.crop((x1, y1, x2, y2)).convert("L"))
    edges = cv2.dilate(cv2.Canny(gray, 15, 45), np.ones((3, 3), np.uint8))
    contours, _tree = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    right, below = [], []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        box = (x1 + x, y1 + y, x1 + x + w, y1 + y + h)
        # The words' own box is often read too tall, so the box beside them can be lower than that.
        if not 0.6 * height <= h <= 4 * height or w < 1.3 * h or cv2.contourArea(contour) < 0.8 * w * h:
            continue
        if abs((box[1] + box[3]) - (words[1] + words[3])) <= height and -0.5 * height <= box[0] - words[2] <= 12 * height:
            right.append(box)
        elif abs(box[0] - words[0]) <= height and -0.4 * height <= box[1] - words[3] <= 1.5 * height:
            below.append(box)
    return sorted(right) + sorted(below, key=lambda b: b[1])


def icon_middle(image: Image.Image, spot: tuple[int, int], reach: int = 40) -> tuple[int, int]:
    """The middle of the icon drawn at or next to this spot, or the spot itself if there is none."""
    import cv2

    x1, y1 = max(0, spot[0] - 2 * reach), max(0, spot[1] - 2 * reach)
    x2, y2 = min(image.width, spot[0] + 2 * reach), min(image.height, spot[1] + 2 * reach)
    if x2 - x1 < reach or y2 - y1 < reach:
        return spot
    gray = np.asarray(image.crop((x1, y1, x2, y2)).convert("L"))
    ink = np.abs(gray.astype(np.int16) - int(np.median(gray[(y2 - y1) // 4:-(y2 - y1) // 4, (x2 - x1) // 4:-(x2 - x1) // 4]))) > 35
    # Join the strokes of one icon.
    joined = cv2.dilate(ink.astype(np.uint8), np.ones((5, 5), np.uint8))
    _count, _labels, stats, _middles = cv2.connectedComponentsWithStats(joined, connectivity=8)
    best, nearest = spot, float(reach)
    for x, y, w, h, _area in stats[1:].tolist():
        if min(x, y) <= 0 or x + w >= x2 - x1 or y + h >= y2 - y1 or max(w, h) < 12 or max(w, h) > 2 * reach:
            continue  # cut off, so it is a border or something larger
        px, py = spot[0] - x1, spot[1] - y1
        distance = float(np.hypot(max(x - px, px - x - w, 0), max(y - py, py - y - h, 0)))
        if distance < nearest:
            best, nearest = (x1 + x + w // 2, y1 + y + h // 2), distance
    return best
