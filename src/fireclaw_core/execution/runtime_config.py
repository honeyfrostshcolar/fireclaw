from __future__ import annotations

from fireclaw_core.agent.robot import DryRunRobotAdapter
from fireclaw_core.agent.robot import MockRos1RobotAdapter
from fireclaw_core.agent.robot import Ros1RobotAdapter
from fireclaw_core.agent.robot import SimulatorRobotAdapter
from fireclaw_core.ros.ros1_config import load_ros1_adapter_config


ADAPTER_CHOICES = ("dry-run", "simulator", "mock-ros1", "mock-ros2", "ros1")


def create_robot_adapter(
    adapter: str,
    robot_id: str,
    *,
    config_path: str | None = None,
    ros1_transport=None,
):
    if adapter == "dry-run":
        return DryRunRobotAdapter(robot_id=robot_id)
    if adapter == "simulator":
        return SimulatorRobotAdapter(robot_id=robot_id)
    if adapter in {"mock-ros1", "mock-ros2"}:
        return MockRos1RobotAdapter(robot_id=robot_id)
    if adapter == "ros1":
        if config_path is None:
            raise ValueError("ros1 adapter requires config_path.")
        config = load_ros1_adapter_config(config_path)
        return Ros1RobotAdapter(
            config=config,
            transport=ros1_transport,
            pose_map_frame=config.pose_map_frame,
            pose_base_frame=config.pose_base_frame,
        )
    raise ValueError(f"Unknown adapter: {adapter}")
