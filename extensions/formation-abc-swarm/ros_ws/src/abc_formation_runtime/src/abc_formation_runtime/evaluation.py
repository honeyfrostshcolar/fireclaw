"""Relative column geometry and time-weighted tracking quality, without ROS."""
import math


POLICY = dict(distance_m=.6, distance_tolerance_m=.10, lateral_tolerance_m=.15,
              hold_seconds=1., goal_position_tolerance_m=.10, goal_yaw_tolerance_rad=.15,
              process_distance_tolerance_m=.15, process_lateral_tolerance_m=.20,
              process_minimum_ratio=.80, process_grace_seconds=5.)
RUNTIME_CONTRACT = 'relative-column-evaluation-v1'
RESULT_FIELDS = ('formation_achieved', 'navigation_goal_reached', 'formation_geometry_ok',
    'follower_behind', 'evaluation_status', 'formation_distance_m', 'formation_distance_error_m',
    'formation_lateral_error_m', 'formation_process_passed', 'formation_process_samples',
    'formation_process_seconds', 'formation_distance_rmse_m', 'formation_lateral_rmse_m',
    'formation_in_tolerance_ratio', 'formation_max_excursion_seconds')
FEEDBACK_FIELDS = ('formation_achieved', 'navigation_goal_reached', 'formation_geometry_ok',
    'formation_distance_m', 'formation_distance_error_m', 'formation_lateral_error_m')


def column_metrics(relative, distance):
    x, y, _yaw = relative
    error = abs(distance - POLICY['distance_m'])
    lateral = abs(y)
    behind = x < 0
    finite = all(math.isfinite(value) for value in (x, y, distance))
    return dict(formation_distance_m=distance, formation_distance_error_m=error,
        formation_lateral_error_m=lateral, follower_behind=behind,
        formation_geometry_ok=bool(finite and behind
            and error <= POLICY['distance_tolerance_m'] + 1e-9
            and lateral <= POLICY['lateral_tolerance_m'] + 1e-9),
        process_ok=bool(finite and behind
            and error <= POLICY['process_distance_tolerance_m'] + 1e-9
            and lateral <= POLICY['process_lateral_tolerance_m'] + 1e-9))


class TrackingQuality:
    """Integrate the moving stage; goal dwell cannot dilute tracking errors."""
    def __init__(self):
        self.samples = 0
        self.seconds = self.in_tolerance_seconds = 0.
        self.distance_squared = self.lateral_squared = 0.
        self.excursion_seconds = self.max_excursion_seconds = 0.
        self.previous = None

    def observe(self, now, metrics):
        if metrics is None or not all(math.isfinite(metrics[key]) for key in
                ('formation_distance_error_m', 'formation_lateral_error_m')):
            self.previous = None
            self.excursion_seconds = 0.
            return
        self.samples += 1
        if self.previous is not None:
            previous_time, previous = self.previous
            dt = now - previous_time
            if 0 < dt <= .5:
                self.seconds += dt
                self.distance_squared += dt * (previous['formation_distance_error_m']**2
                    + metrics['formation_distance_error_m']**2) / 2
                self.lateral_squared += dt * (previous['formation_lateral_error_m']**2
                    + metrics['formation_lateral_error_m']**2) / 2
                if previous['process_ok'] and metrics['process_ok']:
                    self.in_tolerance_seconds += dt
                self.excursion_seconds = self.excursion_seconds + dt if not metrics['process_ok'] else 0.
                self.max_excursion_seconds = max(self.max_excursion_seconds, self.excursion_seconds)
            else:
                self.excursion_seconds = 0.
        self.previous = (now, dict(metrics))

    @property
    def passed(self):
        return (self.seconds == 0. or
            (self.in_tolerance_seconds / self.seconds >= POLICY['process_minimum_ratio']
             and self.max_excursion_seconds <= POLICY['process_grace_seconds']))

    def result(self):
        return dict(formation_process_passed=self.passed,
            formation_process_samples=self.samples, formation_process_seconds=self.seconds,
            formation_distance_rmse_m=math.sqrt(self.distance_squared/self.seconds) if self.seconds else None,
            formation_lateral_rmse_m=math.sqrt(self.lateral_squared/self.seconds) if self.seconds else None,
            formation_in_tolerance_ratio=self.in_tolerance_seconds/self.seconds if self.seconds else None,
            formation_max_excursion_seconds=self.max_excursion_seconds)


def evaluation_status(formation, target, process, stopped):
    if not formation:
        return 'formation_not_achieved'
    if not target:
        return 'formation_achieved_goal_pending'
    if not process:
        return 'formation_process_out_of_tolerance'
    return 'formation_and_goal_achieved_stopped' if stopped else 'formation_and_goal_achieved_stop_unconfirmed'
