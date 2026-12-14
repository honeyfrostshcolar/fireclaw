#!/usr/bin/env python3
"""Advisory PPO subscriber. This process never owns motion or participant leases."""
import argparse
import json
from pathlib import Path
import sys
import threading
import time

import rospy
from geometry_msgs.msg import Pose2D
from nav_msgs.msg import OccupancyGrid
from std_msgs.msg import String

from abc_formation_runtime.msg import FormationObservation, LeaderHandover
from abc_formation_runtime.controllers import DEFAULT_FACTORY
from abc_formation_runtime.protocol import Binding, PROFILE


class ObserverNode:
    def __init__(self, binding, policy, map_topic, static_map, *, dispatch_handover=False):
        self.binding = binding
        self.policy = policy
        self.static_map = static_map
        self.dispatch_handover = dispatch_handover
        self.lock = threading.Lock()
        self.grid = None
        self.latest = {}
        self.latest_team = {}
        self.pending = {}
        self.observers = {}
        self.advice = rospy.Publisher(binding.root + '/leader_advice', String, queue_size=2)
        self.handover_pub = (rospy.Publisher(binding.root + '/handover', LeaderHandover, queue_size=2)
                             if dispatch_handover else None)
        self.subscribers = [rospy.Subscriber(map_topic, OccupancyGrid, self.on_map, queue_size=1,
                                            buff_size=8*1024*1024)]
        for robot_id in binding.robot_ids:
            self.subscribers.append(rospy.Subscriber(binding.endpoint(robot_id) + '/observation',
                FormationObservation, self.on_frame, robot_id, queue_size=1))

    def on_map(self, msg):
        from abc_formation_runtime.ppo_inputs import read_grid
        try:
            received = read_grid(msg, self.binding, static=self.static_map)
            received.check(rospy.get_time(), time.monotonic())
            with self.lock:
                if self.grid is not None and received.stamp < self.grid.stamp:
                    raise ValueError('map_timestamp_regressed')
                self.grid = received
        except Exception as exc:
            with self.lock:
                self.grid = None
            rospy.logwarn_throttle(2., 'PPO map rejected: %s' % str(exc))

    def on_frame(self, msg, sender):
        with self.lock:
            now = time.monotonic()
            self.latest[sender] = self.pending[sender] = (msg, now)
            op = getattr(msg, 'operation_id', '')
            digest_id = getattr(msg, 'goal_digest', '')
            if op and digest_id:
                self.latest_team[(op, digest_id)] = (sender, msg, now)

    def observe(self, sender, item):
        from abc_formation_runtime.ppo_inputs import Observer, read_frame, COMPUTE_BUDGET
        msg, received = item
        with self.lock:
            before = self.grid
        if before is None:
            raise ValueError('waiting_for_occupancy_grid')
        if time.monotonic()-received > PROFILE['feedback_timeout']:
            raise ValueError('observation_delivery_timeout')
        before.check(rospy.get_time(), time.monotonic())
        frame = read_frame(msg, self.binding, sender, rospy.get_time())
        observer_key = (frame.sequence, frame.robot_ids)
        if observer_key not in self.observers:
            self.observers[observer_key] = Observer(self.policy)
        result = self.observers[observer_key].sample(frame, before)
        if not result:
            return
        # The policy may have run while the operation stopped, a handover committed, or the map changed.
        with self.lock:
            current = self.grid
            newest, at = self.latest[sender]
            team_latest = self.latest_team.get((frame.operation, frame.goal_digest))
        if current is None or current.revision != before.revision:
            raise ValueError('map_changed_during_planning')
        current.check(rospy.get_time(), time.monotonic())
        if team_latest is not None and team_latest[0] != sender:
            raise ValueError('observation_superseded')
        latest = read_frame(newest, self.binding, sender, rospy.get_time())
        if (time.monotonic()-received > COMPUTE_BUDGET or time.monotonic()-at > PROFILE['feedback_timeout']
                or latest.key != frame.key or latest.leader != frame.leader
                or latest.epoch != frame.epoch or latest.handover_locked != frame.handover_locked
                or not 0 <= latest.stamp-frame.stamp <= COMPUTE_BUDGET):
            raise ValueError('observation_superseded')
        result.update(binding_digest=self.binding.common_digest, instance_id=frame.instance,
                      map_stamp=before.stamp, frame_id=self.binding.raw['map_frame'])
        self.advice.publish(String(data=json.dumps(result, allow_nan=False, separators=(',', ':'))))
        if (self.dispatch_handover and self.handover_pub is not None
                and self.binding.leader_handover and result.get('handover_proposal')):
            prop = result['handover_proposal']
            handover_msg = LeaderHandover(
                binding_digest=self.binding.common_digest,
                operation_id=prop['operation_id'],
                goal_digest=prop['goal_digest'],
                instance_id='coordinator:' + self.binding.coordinator.get('placement', 'designated_node'),
                proposal_digest=prop['proposal_digest'],
                from_epoch=prop['from_epoch'],
                handover_epoch=prop['handover_epoch'],
                from_leader_id=prop['from_leader_id'],
                to_leader_id=prop['to_leader_id'],
                role_order=list(prop['role_order']),
                route_poses=[Pose2D(x, y, yaw) for x, y, yaw in prop['route_poses']],
                map_revision=str(prop.get('map_revision', '')),
                advice_stamp=float(prop.get('advice_stamp', 0.)),
                mission_elapsed_s=float(frame.observation.time_s),
                stage_elapsed_s=float(frame.stage_elapsed),
            )
            handover_msg.header.frame_id = self.binding.raw['map_frame']
            handover_msg.header.stamp = rospy.Time.now()
            self.handover_pub.publish(handover_msg)

    def run(self):
        while not rospy.is_shutdown():
            with self.lock:
                pending, self.pending = self.pending, {}
            for sender, item in pending.items():
                msg = item[0]
                if not msg.valid or msg.phase != 'moving':
                    continue
                try:
                    self.observe(sender, item)
                except Exception as exc:
                    reason = str(exc)[:160] or type(exc).__name__
                    rospy.logwarn_throttle(2., 'PPO skipped: ' + reason)
                    self.advice.publish(String(data=json.dumps(dict(status='unavailable',
                        operation_id=msg.operation_id, leader_id=sender, reason_code=reason,
                        binding_digest=self.binding.common_digest))))
            time.sleep(.03)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binding', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True, help='Trusted leader_switch checkout')
    parser.add_argument('--map-topic', default='/map')
    parser.add_argument('--static-map', action='store_true', help='Accept a latched known map for this scene')
    parser.add_argument('--checkpoint', type=Path,
                        help='Retrained checkpoint; default <source>/checkpoints/mission-ppo-final-v5/best.pt')
    parser.add_argument('--checkpoint-sha256', default='',
                        help='Required SHA-256 pin when --checkpoint is not the frozen v5 file')
    parser.add_argument('--torch-threads', type=int, default=0,
                        help='CPU threads for coordinator inference (0 uses binding.coordinator.torch_threads)')
    parser.add_argument('--dispatch-handover', action='store_true',
                        help='Publish LeaderHandover on /handover when functioning as designated coordinator node')
    args = parser.parse_args(rospy.myargv()[1:])
    if not 0 <= args.torch_threads <= 32:
        parser.error('Expected 0 for binding default or 1 to 32 CPU threads')
    if sys.version_info < (3, 10):
        parser.error('PPO requires Python 3.10 or newer')
    raw = json.loads(args.binding.read_text())
    binding = Binding(raw, raw['members'][0]['robot_id'])
    if len(binding.robot_ids) < 3:
        parser.error('PPO v5 requires at least three configured candidates')
    if binding.algorithm['factory'] != DEFAULT_FACTORY:
        parser.error('PPO v5 requires the ABC Swarm controller profile')
    source = args.source.resolve(strict=True)
    if not (source / 'simulation/mission_policy_inputs.py').is_file():
        parser.error('Missing leader_switch mission observation builder')
    rospy.init_node('formation_ppo_observer', anonymous=True)
    if (rospy.get_param('/use_sim_time', False) is not True
            or rospy.get_param('/fireclaw/scene_id', '') != binding.raw['scene_id']):
        raise ValueError('PPO observer requires the bound simulation scene')
    # Keep the optional Python environment and source tree out of the gateways.
    sys.path.insert(0, str(source))
    from abc_formation_runtime.ppo_inputs import Policy, V5_SHA256
    import torch
    threads = args.torch_threads if args.torch_threads > 0 else binding.coordinator.get('torch_threads', 1)
    torch.set_num_threads(threads)
    checkpoint = args.checkpoint or source / 'checkpoints/mission-ppo-final-v5/best.pt'
    if args.checkpoint and not args.checkpoint_sha256:
        parser.error('--checkpoint requires --checkpoint-sha256')
    policy = Policy(checkpoint.resolve(strict=True), args.checkpoint_sha256 or V5_SHA256)
    rospy.loginfo('PPO checkpoint %s sha256=%s params=%d vehicle_profile=%s threads=%d',
                  checkpoint, policy.sha256, policy.parameter_count, binding.vehicle.name, threads)
    dispatch = args.dispatch_handover or binding.coordinator.get('leader_switch_authority') == 'coordinator_only'
    node = ObserverNode(binding, policy, args.map_topic, args.static_map, dispatch_handover=dispatch)
    rospy.loginfo('PPO observer ready on %s', binding.root)
    node.run()


if __name__ == '__main__':
    main()
