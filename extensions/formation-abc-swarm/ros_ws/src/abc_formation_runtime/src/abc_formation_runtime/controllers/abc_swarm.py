"""Adapter for the pinned, unmodified ABC Swarm control functions."""
from ..vendor.leader_follower_control import tracking_velocity
from ..vendor.point_control import point_velocity


class ABCSwarmController:
    pose_velocity = staticmethod(point_velocity)
    tracking_velocity = staticmethod(tracking_velocity)


def create(config):
    if config:
        raise ValueError('ABC Swarm controller has no configurable settings')
    return ABCSwarmController()
