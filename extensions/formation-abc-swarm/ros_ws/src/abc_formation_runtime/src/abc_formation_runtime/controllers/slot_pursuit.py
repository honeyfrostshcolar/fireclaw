"""Independent geometric slot pursuit baseline; not a research contribution.

No ABC Swarm imports. Pursue the desired axle slot using body-frame errors and
leader twist feed-forward. The runtime provides APF and the final pose capture.
"""
import math


def angle(value):
    return math.atan2(math.sin(value), math.cos(value))


class SlotPursuitController:
    def __init__(self):
        self.capture_phase = None

    def pose_velocity(self, pose, goal, *, max_linear, max_angular,
                      position_tolerance, yaw_tolerance, previous_phase=None):
        dx, dy = goal[0] - pose[0], goal[1] - pose[1]
        distance = math.hypot(dx, dy)
        gate = position_tolerance - (.01 if previous_phase in ('aligning', 'approaching') else 0.)
        if distance <= gate:
            error = angle(goal[2] - pose[2])
            if abs(error) <= yaw_tolerance:
                return 0., 0., 'arrived'
            return 0., max(-max_angular, min(max_angular, 1.8 * error)), 'orienting'
        bearing = angle(math.atan2(dy, dx) - pose[2])
        angular = max(-max_angular, min(max_angular, 1.8 * bearing))
        if abs(bearing) > math.pi / 4:
            return 0., angular, 'aligning'
        return min(max_linear, .8 * distance) * max(0., math.cos(bearing)), angular, 'approaching'

    def tracking_velocity(self, relative, leader_velocity, offset, front_distance, k_x, k_y):
        x, y, yaw = relative
        c, s = math.cos(yaw), math.sin(yaw)
        dx, dy = offset[0] - x, offset[1] - y
        forward, lateral = c * dx + s * dy, -s * dx + c * dy
        v_leader, w_leader = leader_velocity
        if abs(v_leader) < .008 and abs(w_leader) < .03:
            # A held leader is a stationary pose target. Capture the axle slot
            # before resuming tracking; heading correction alone can otherwise
            # balance lateral pursuit at the wrong pose beside an obstacle.
            v, w, self.capture_phase = self.pose_velocity(relative, (*offset, 0.),
                max_linear=.15, max_angular=.6, position_tolerance=.02,
                yaw_tolerance=.05, previous_phase=self.capture_phase)
            return v, w
        self.capture_phase = None
        tx, ty = v_leader - w_leader * offset[1], w_leader * offset[0]
        return (c * tx + s * ty + .8 * forward,
                w_leader + 1.8 * math.atan2(lateral, .25) + angle(-yaw))


def create(config):
    if config:
        raise ValueError('Slot pursuit baseline has no configurable settings')
    return SlotPursuitController()
