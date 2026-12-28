"""How a click is shown: a light glides from the logo to the spot, a ring closes on it, and a ripple follows.

Only the geometry, without GTK, so it can be tested anywhere. Times are seconds since the overlay saw the click.
The click itself does not wait for any of this.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

Point = tuple[float, float]

GLIDE_S = (0.16, 0.26)  # for a near and a far target
TOTAL_S = 0.8  # the ring stays a moment, so that the spot can be seen
HOP_S = 3.0  # a click this soon after another one starts from there
NEAR = 40.0  # px. Nothing glides over a shorter distance
RING = 12.0  # px, radius of the closed ring
TRAIL = 0.4  # length of the trail, as a share of the way
TRAIL_PIECES = 22


@dataclass(frozen=True)
class Frame:
    light: Point | None = None
    trail: list[Point] = field(default_factory=list)  # from its faint end to the light
    trail_strength: float = 0.0
    ring: float = 0.0  # radius
    ring_alpha: float = 0.0
    ripple: float = 0.0  # radius
    ripple_alpha: float = 0.0


def _share(t: float, start: float, length: float) -> float:
    return min(1.0, max(0.0, (t - start) / length))


def _ease(x: float) -> float:
    return x * x * (3 - 2 * x)


class ClickEffect:
    def __init__(self, target: Point, origin: Point | None, leave: float = 0.0) -> None:
        """origin None: nothing glides. leave: px between the origin and the start, to begin at the edge of the logo."""
        self.target = target
        far = math.dist(origin, target) if origin else 0.0
        self.glides = far > NEAR + leave
        self.glide_s = GLIDE_S[0] + (GLIDE_S[1] - GLIDE_S[0]) * min(1.0, far / 1200) if self.glides else 0.0
        if self.glides:
            (x0, y0), (x1, y1) = origin, target
            # A gentle bend, always over the top, like a thrown paper plane.
            nx, ny = (y1 - y0) / far, -(x1 - x0) / far
            if ny > 0:
                nx, ny = -nx, -ny
            self._bend = ((x0 + x1) / 2 + nx * far * 0.16, (y0 + y1) / 2 + ny * far * 0.16)
            to_bend = math.dist(origin, self._bend)
            self._start = (x0 + (self._bend[0] - x0) * leave / to_bend, y0 + (self._bend[1] - y0) * leave / to_bend)

    def _at(self, s: float) -> Point:
        a, b, c = (1 - s) ** 2, 2 * s * (1 - s), s * s
        return tuple(a * p + b * q + c * r for p, q, r in zip(self._start, self._bend, self.target))

    def frame(self, t: float) -> Frame | None:
        """What to draw at this moment, or None when it is over."""
        if t >= TOTAL_S:
            return None
        light, trail, strength = None, [], 0.0
        if self.glides:
            head = _ease(_share(t, 0.0, self.glide_s))
            gone = _share(t, self.glide_s, 0.14)  # after the light has arrived, its trail runs into the spot
            tail = max(0.0, head - TRAIL * (1 - gone))
            strength = 1.0 - gone
            if strength > 0 and head > 0:
                trail = [self._at(tail + (head - tail) * i / TRAIL_PIECES) for i in range(TRAIL_PIECES + 1)]
            if t < self.glide_s:
                light = self._at(head)
        close = _ease(_share(t, self.glide_s - 0.08, 0.18))
        ripple = _share(t, self.glide_s + 0.08, 0.26)
        return Frame(
            light, trail, strength,
            ring=RING + 16 * (1 - close), ring_alpha=close * (1 - _share(t, TOTAL_S - 0.25, 0.25)),
            ripple=RING + 20 * (1 - (1 - ripple) ** 2), ripple_alpha=(1 - ripple) * 0.7 if ripple > 0 else 0.0,
        )
