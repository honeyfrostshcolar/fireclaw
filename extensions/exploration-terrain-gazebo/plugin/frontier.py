"""Short-horizon exploration on measured 2.5D terrain, independent of the world file."""
from dataclasses import dataclass, field
import math
import numpy as np

CELL = 0.16
ANGLES = np.radians(np.arange(-70, 71, 10))


@dataclass
class FrontierMap:
    known: set = field(default_factory=set)
    visited: list = field(default_factory=list)
    initial_heading: float | None = None

    @property
    def area(self):
        return round(len(self.known) * CELL**2, 3)

    def rank(self, points, pose):
        """Ray march through supported ground to the first unexplored cell.

        The local CMU planner independently checks each short segment. Missing
        or elevated footprints never acquire ground support from the old map.
        """
        x, y, z, yaw = pose
        if self.initial_heading is None:
            self.initial_heading = yaw
        cost = points[:, 3]
        height = points[:, 2] - z + 0.60
        ground = (cost < 0.08) & (np.abs(height) < 0.21)
        xy = points[:, :2]
        free = set(map(tuple, np.floor(xy[ground] / CELL).astype(int)))
        danger = set(map(tuple, np.floor(xy[(cost >= 0.15) & (cost < 1.5)] / CELL).astype(int)))
        free -= danger
        self.known.update(free)
        self.visited.append((x, y))
        if not free:
            return []
        def cell(px, py):
            return math.floor(px / CELL), math.floor(py / CELL)

        choices = []
        for turn in ANGLES:
            c, s = math.cos(yaw + turn), math.sin(yaw + turn)
            reach = 0.0
            for i in range(3, 24):
                d = i * CELL
                cx, cy = x + c*d, y + s*d
                cross = [cell(cx - s*side, cy + c*side) for side in (-0.24, 0, 0.24)]
                if any(key in danger for key in cross) or sum(key in free for key in cross) < 2:
                    break
                reach = d
            if reach < 0.8:
                continue
            fx, fy = x + reach*c, y + reach*s
            u, v = cell(fx, fy)
            gain = sum((u + a, v + b) not in self.known and (u + a, v + b) not in danger
                       for a in range(-4, 5) for b in range(-4, 5))
            if gain == 0:
                continue
            distance = min(math.hypot(fx - vx, fy - vy) for vx, vy in self.visited)
            # Favour novel reachable ground and discourage oscillations on re-observation.
            sweep = math.acos(math.cos(yaw + turn - self.initial_heading))
            score = (0.015 * gain + 0.55 * distance + 0.35 * min(reach, 2.4)
                     - 0.65 * abs(turn) - 1.50 * sweep)
            choices.append({"frontier": [round(fx, 3), round(fy, 3)], "gain": gain,
                            "angle": float(turn), "score": score, "range_m": min(reach, 1.0)})
        return sorted(choices, key=lambda value: -value["score"])
