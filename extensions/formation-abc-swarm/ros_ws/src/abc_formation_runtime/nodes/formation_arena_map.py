#!/usr/bin/env python3
"""Publish only the known, axis-aligned static geometry of the fleet test world."""
import argparse
import xml.etree.ElementTree as ET

import rospy
from nav_msgs.msg import OccupancyGrid


def arena_grid(world):
    walls = []
    for model in ET.parse(world).findall('./world/model'):
        if model.get('name') == 'ground_plane':
            continue
        if model.findtext('static') != 'true':
            raise ValueError('Unexpected nonstatic arena model')
        x, y, _, roll, pitch, yaw = map(float, model.findtext('pose').split())
        if any((roll, pitch, yaw)) or len(model.findall('./link/collision')) != 1:
            raise ValueError('Expected one axis-aligned box per wall')
        dx, dy, _ = map(float, model.findtext('./link/collision/geometry/box/size').split())
        walls.append((x, y, dx/2, dy/2))
    if len(walls) != 4:
        raise ValueError('Expected the four open_arena walls')
    msg = OccupancyGrid()
    msg.header.frame_id = 'map'
    size = 42
    step = .2
    msg.info.width = msg.info.height = size
    msg.info.resolution = step
    msg.info.origin.position.x = msg.info.origin.position.y = -size*step/2
    msg.info.origin.orientation.w = 1.
    axis = [(i+.5-size/2)*step for i in range(size)]
    msg.data = [100 if any(abs(x-cx) <= dx+step/2 and abs(y-cy) <= dy+step/2
                           for cx, cy, dx, dy in walls) else 0 for y in axis for x in axis]
    return msg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--world', required=True)
    args = parser.parse_args(rospy.myargv()[1:])
    rospy.init_node('formation_arena_map')
    if (rospy.get_param('/use_sim_time', False) is not True
            or rospy.get_param('/fireclaw/scene_id', '') != 'formation_fleet_arena_v1'):
        raise ValueError('Only the open fleet simulation supports this reference map')
    pub = rospy.Publisher('/formation/fireclaw_fleet/arena_map', OccupancyGrid, queue_size=1, latch=True)
    msg = arena_grid(args.world)
    msg.header.stamp = msg.info.map_load_time = rospy.Time.now()
    pub.publish(msg)
    rospy.spin()


if __name__ == '__main__':
    main()
