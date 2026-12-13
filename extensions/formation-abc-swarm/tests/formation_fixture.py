import json
from pathlib import Path
from abc_formation_runtime.protocol import Binding, PROFILE_ID

ROOT = Path(__file__).resolve().parents[1]


def binding(identity='gazebo_turtlebot3'):
    return Binding(json.loads((ROOT / 'config/gazebo_two_robot.json').read_text()), identity)


def goal(operation='unit-shared', x=-.8, y=.3, yaw=.3):
    return dict(operation_id=operation, robot_ids=list(binding().robot_ids), profile_id=PROFILE_ID,
                reference_goal=dict(frame_id='map', x=x, y=y, yaw=yaw))
