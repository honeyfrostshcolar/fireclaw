"""Trusted chassis capabilities shared by the ROS participants and v5 observer."""
from dataclasses import dataclass
import math
import re


@dataclass(frozen=True)
class Limits:
    forward: float
    reverse: float
    yaw_rate: float

    def clamp(self, command):
        v, w = command
        return max(-self.reverse, min(self.forward, v)), max(-self.yaw_rate, min(self.yaw_rate, w))


@dataclass(frozen=True)
class Vehicle:
    name: str
    leader: Limits
    follower: Limits
    length_m: float
    width_m: float
    waypoint_tolerance_m: float
    formation_tolerance_m: float
    formation_yaw_tolerance_rad: float
    # The older ABC profile uses an enclosing square in the planner and a
    # circular robot in APF. The v5 chassis is a physical rectangle.
    legacy_abc: bool = False

    @property
    def radius_m(self):
        if self.legacy_abc:
            return self.width_m / 2
        return math.hypot(self.length_m, self.width_m) / 2


# mission-ppo-final-v5/readme.md, selected round 1380. Forward and reverse
# are positive magnitudes in m/s. Angular limits are in rad/s.
V5_LIMITS = Limits(.40, .20, 1.)
PPO_V5 = Vehicle('mission_ppo_v5', V5_LIMITS, V5_LIMITS, .30, .20, .08, .18, math.radians(15.))
ABC = Vehicle('abc_swarm', Limits(.08, 0., .12), Limits(.15, .15, .60),
              .32, .32, .04, .10, .08, legacy_abc=True)
VEHICLES = {vehicle.name: vehicle for vehicle in (ABC, PPO_V5)}


def vehicle_for(name):
    if not isinstance(name, str) or name not in VEHICLES:
        raise ValueError('Unknown formation vehicle_profile')
    return VEHICLES[name]


# Plausibility envelope for operator-measured chassis data. These bounds only
# reject unit/typing mistakes (e.g. deg/s for rad/s); they do not certify that
# a value is safe for a particular robot or site.
_LIMIT_BOUNDS = dict(forward=(.01, 2.), reverse=(0., 2.), yaw_rate=(.05, 4.))
_SIZE_BOUNDS = (.05, 2.)
_PROFILE_KEYS = {'name', 'leader', 'follower', 'length_m', 'width_m', 'waypoint_tolerance_m',
                 'formation_tolerance_m', 'formation_yaw_tolerance_deg'}


def _number(value, field, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('vehicle_profile.' + field + ' must be a finite number')
    if not low <= value <= high:
        raise ValueError('vehicle_profile.%s must be within [%g, %g]' % (field, low, high))
    return float(value)


def _limits(raw, field):
    if not isinstance(raw, dict) or set(raw) != set(_LIMIT_BOUNDS):
        raise ValueError('vehicle_profile.' + field + ' needs exactly forward, reverse, yaw_rate')
    return Limits(**{key: _number(raw[key], field + '.' + key, *_LIMIT_BOUNDS[key]) for key in _LIMIT_BOUNDS})


def measured_vehicle(raw):
    """Build a chassis profile from measured kinematics in the trusted binding.

    Shape (speeds are positive magnitudes, m/s and rad/s)::

        {"name": "my_car_v1",
         "leader": {"forward": .4, "reverse": .2, "yaw_rate": 1.0},
         "follower": {...},              # optional, defaults to leader
         "length_m": .30, "width_m": .20,
         "waypoint_tolerance_m": .08, "formation_tolerance_m": .18,
         "formation_yaw_tolerance_deg": 15}

    The resulting values enter the binding digest, so every participant and
    the PPO observer must load the identical profile.
    """
    if not isinstance(raw, dict) or not {'name', 'leader', 'length_m', 'width_m'} <= set(raw) <= _PROFILE_KEYS:
        raise ValueError('Invalid vehicle_profile keys')
    name = raw['name']
    if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_]{1,47}', name) or name in VEHICLES:
        raise ValueError('vehicle_profile.name must be a new lowercase identifier')
    leader = _limits(raw['leader'], 'leader')
    follower = _limits(raw['follower'], 'follower') if 'follower' in raw else leader
    length = _number(raw['length_m'], 'length_m', *_SIZE_BOUNDS)
    width = _number(raw['width_m'], 'width_m', *_SIZE_BOUNDS)
    return Vehicle(
        name, leader, follower, length, width,
        _number(raw.get('waypoint_tolerance_m', PPO_V5.waypoint_tolerance_m), 'waypoint_tolerance_m', .01, .5),
        _number(raw.get('formation_tolerance_m', PPO_V5.formation_tolerance_m), 'formation_tolerance_m', .02, .5),
        math.radians(_number(raw.get('formation_yaw_tolerance_deg',
                                     math.degrees(PPO_V5.formation_yaw_tolerance_rad)),
                             'formation_yaw_tolerance_deg', 1., 45.)))


def vehicle_from_config(value):
    """Resolve binding ``vehicle_profile``: a built-in name or a measured profile object."""
    return measured_vehicle(value) if isinstance(value, dict) else vehicle_for(value)


def prefers_reverse(pose, goal, limits):
    if not limits.reverse:
        return False
    dx, dy = goal[0]-pose[0], goal[1]-pose[1]
    distance = math.hypot(dx, dy)
    bearing = math.atan2(dy, dx)

    def travel_time(heading, speed):
        turns = sum(abs(math.atan2(math.sin(a-heading), math.cos(a-heading)))
                    for a in (pose[2], goal[2]))
        return turns / limits.yaw_rate + distance / speed

    return travel_time(bearing+math.pi, limits.reverse) < travel_time(bearing, limits.forward)


def approach_velocity(controller, pose, goal, limits, position_tolerance, yaw_tolerance, phase,
                      *, backwards=None):
    """Use the faster straight pose maneuver, retaining the ABC point stabilizer.

    Rotating both heading references by pi changes only the driving direction.
    This preserves the physical yaw rate and the requested final orientation.
    """
    if backwards is None:
        backwards = prefers_reverse(pose, goal, limits)
    if backwards:
        pose = (pose[0], pose[1], pose[2]+math.pi)
        goal = (goal[0], goal[1], goal[2]+math.pi)
    v, w, phase = controller.pose_velocity(pose, goal,
        max_linear=limits.reverse if backwards else limits.forward, max_angular=limits.yaw_rate,
        position_tolerance=position_tolerance, yaw_tolerance=yaw_tolerance, previous_phase=phase)
    return (-v if backwards else v), w, phase


def reverse_slot_velocity(pose, leader_pose, leader_twist, offset):
    """Track the moving rear slot in the leader frame during a backing leg.

    Cascading the predecessor's angular velocity through a front-point law
    amplifies yaw error when backing up. All ranks use the same reference.
    """
    x, y, yaw = leader_pose
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = x-pose[0], y-pose[1]
    longitudinal = c*dx + s*dy - offset
    lateral = -s*dx + c*dy
    error = math.atan2(math.sin(yaw-pose[2]), math.cos(yaw-pose[2]))
    v = leader_twist[0]*math.cos(error) + longitudinal
    w = leader_twist[1] + 2.*error - 2.*math.atan2(lateral, .6)
    return v, w
