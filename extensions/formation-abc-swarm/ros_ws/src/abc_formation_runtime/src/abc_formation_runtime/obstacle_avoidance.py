"""Local artificial potential field and a conservative circular-footprint guard.

No ROS or Agent dependency. The nominal controller supplies the attractive
velocity. A finite-range inverse-distance repulsion and a latched tangential
term steer around nearby returns. This is reactive avoidance, not a global
planner, and does not guarantee escape from nonconvex obstacles/local minima.
"""
from dataclasses import dataclass
import math


APF = dict(influence_distance=.50, robot_radius=.16, clearance=.04,
           repulsion_gain=.006, tangential_gain=.12, heading_gain=1.5,
           max_angular=.60, braking_acceleration=.30, reaction_time=.30,
           scan_timeout=.50, blocked_timeout=20.0)


def scan_points(ranges, angle_min, angle_increment, range_min, range_max,
                transform=(0.0, 0.0, 0.0)):
    """Validate a complete planar scan and transform finite hits into SE(2).

    Positive infinity is a no-return ray; NaN, negative infinity, blind sectors,
    and out-of-range readings are unknown, never evidence of free space.
    Weighting downstream uses the beam angle, avoiding resolution-dependent gain.
    """
    values = (angle_min, angle_increment, range_min, range_max, *transform)
    count = len(ranges)
    if (not all(math.isfinite(v) for v in values) or len(transform) != 3
            or not 120 <= count <= 4096 or not 0 < abs(angle_increment) <= .055
            or abs(abs(angle_increment) * (count - 1) - 2 * math.pi) > .10
            or not 0 < range_min < range_max or range_max < 1.0):
        raise ValueError('Invalid/full-circle laser geometry required')
    x, y, yaw = transform
    points = []
    for i, distance in enumerate(ranges):
        if distance == math.inf:
            continue
        if not math.isfinite(distance) or not range_min <= distance <= range_max:
            raise ValueError('Unknown or invalid laser range')
        if distance >= range_max:
            continue
        bearing = angle_min + i * angle_increment + yaw
        points.append((x + distance * math.cos(bearing),
                       y + distance * math.sin(bearing), abs(angle_increment)))
    return tuple(points)


class LaserFeedback:
    """New-stamp-only laser history; points are stored in the shared map."""
    def __init__(self):
        self.stamp = self.received = None
        self.points = ()
        self.fault = 'laser_scan_unavailable'

    def accept(self, stamp, received, points, fault=''):
        if not math.isfinite(stamp) or stamp <= 0:
            self.fault = 'laser_scan_invalid'
            return
        if self.stamp is not None and stamp <= self.stamp:
            return  # Replayed/older packets never renew the wall-clock lease.
        self.stamp, self.received, self.points, self.fault = stamp, received, points, fault

    def observe(self, now, now_ros, pose):
        if self.stamp is None:
            return dict(ok=False, fault=self.fault, points=(), age=0.0)
        age = now_ros - self.stamp
        if (not math.isfinite(now_ros) or not -.1 <= age <= APF['scan_timeout']
                or not 0 <= now - self.received <= APF['scan_timeout']):
            return dict(ok=False, fault='laser_scan_stale', points=(), age=max(0., age))
        if self.fault or pose is None:
            return dict(ok=False, fault=self.fault or 'laser_transform_unavailable', points=(), age=max(0., age))
        # Compensate ego translation/rotation since the scan timestamp.
        x, y, yaw = pose
        c, s = math.cos(yaw), math.sin(yaw)
        points = tuple((c * (px - x) + s * (py - y),
                        -s * (px - x) + c * (py - y), weight)
                       for px, py, weight in self.points)
        return dict(ok=True, fault='', points=points, age=max(0., age))


@dataclass(frozen=True)
class AvoidanceResult:
    command: tuple
    active: bool
    limited: bool
    emergency: bool
    min_distance: float


def trajectory_clear(command, points, age):
    """Check the swept disc through reaction delay and a braking-distance bound.

    This conservative local check assumes static returns and the configured
    deceleration. It is not a certified dynamic-obstacle safety guarantee.
    """
    v, w = command
    horizon = APF['reaction_time'] + age + abs(v) / APF['braking_acceleration']
    radius = APF['robot_radius'] + APF['clearance']
    for step in range(17):
        t = horizon * step / 16
        if abs(w) < 1e-8:
            x, y = v * t, 0.0
        else:
            x, y = v * math.sin(w * t) / w, v * (1 - math.cos(w * t)) / w
        if any(math.hypot(px - x, py - y) <= radius for px, py, _ in points):
            return False
    return True


class PotentialField:
    def __init__(self):
        self.side = 0

    def apply(self, nominal, scan, max_linear, attractive=None, forward_only=False):
        points = scan['points']
        minimum = min((math.hypot(x, y) for x, y, _ in points), default=math.inf)
        radius = APF['robot_radius'] + APF['clearance']
        if minimum <= radius:
            return AvoidanceResult((0., 0.), True, True, True, minimum)
        nearby = [(x, y, weight, math.hypot(x, y)) for x, y, weight in points
                  if math.hypot(x, y) < APF['influence_distance']]
        if not nearby:
            self.side = 0
            return AvoidanceResult(nominal, False, False, False, minimum)
        fx, fy = attractive if attractive is not None else (nominal[0], .1 * nominal[1])
        demand = math.hypot(fx, fy)
        # Never invent translation during final orientation or a commanded hold.
        if demand < 1e-6 or (attractive is None and abs(nominal[0]) < 1e-5):
            return AvoidanceResult(nominal, False, False, False, minimum)
        gx, gy = fx / demand, fy / demand
        rep_x = rep_y = 0.0
        for x, y, weight, distance in nearby:
            strength = APF['repulsion_gain'] * (1 / distance - 1 / APF['influence_distance']) / distance**2
            strength = min(.4, strength) * weight / .4
            rep_x -= strength * x / distance
            rep_y -= strength * y / distance
        threats = [(x, y, distance) for x, y, _, distance in nearby
                   if (gx * x + gy * y) / distance > .25]
        if threats:
            x, y, distance = min(threats, key=lambda item: item[2])
            if not self.side:
                cross = (gx * y - gy * x) / distance
                self.side = -1 if cross > .1 else 1
            strength = APF['tangential_gain'] * (APF['influence_distance'] - distance) / (APF['influence_distance'] - radius)
            rep_x -= self.side * strength * y / distance
            rep_y += self.side * strength * x / distance
        else:
            self.side = 0
        fx, fy = fx + rep_x, fy + rep_y
        sign = 1 if forward_only or nominal[0] >= 0 else -1
        heading = math.atan2(sign * fy, sign * fx)
        v = sign * min(max_linear, math.hypot(fx, fy)) * max(0., math.cos(heading))
        w = max(-APF['max_angular'], min(APF['max_angular'], APF['heading_gain'] * heading))
        command, limited = (v, w), False
        if not trajectory_clear(command, points, scan['age']):
            limited = True
            # Reducing speed preserves the chosen turn; zero translation is safe
            # for the circular footprint unless the current pose is already close.
            for scale in (.75, .5, .25, 0.):
                command = (v * scale, w)
                if trajectory_clear(command, points, scan['age']):
                    break
        return AvoidanceResult(command, True, limited, False, minimum)
