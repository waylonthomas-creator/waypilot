"""Tells whether words stand inside a drawn box, such as a field, a button or a closed list."""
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
        if around and 1.1 * height <= h <= 4 * height and cv2.contourArea(contour) >= 0.8 * w * h:
            return True
    return False
