#!/usr/bin/env python3
"""Plot measured Gazebo paths and conservative obstacle clearance, not commands."""
import argparse
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Circle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case_dir', type=Path)
    args = parser.parse_args()
    samples = [json.loads(line) for line in (args.case_dir / 'samples.jsonl').read_text().splitlines()]
    if not samples:
        raise ValueError('No measured samples')
    times = [item['wall_time'] - samples[0]['wall_time'] for item in samples]
    figure, (paths, clearances) = plt.subplots(1, 2, figsize=(11, 4.5), constrained_layout=True)
    colors = ('tab:blue', 'tab:orange')
    for index, label in enumerate(('Leader', 'Follower')):
        xs = [item['robots'][index]['x'] for item in samples]
        ys = [item['robots'][index]['y'] for item in samples]
        gap = [math.hypot(x + 1.2, y + .5) - .15 - .16 for x, y in zip(xs, ys)]
        paths.plot(xs, ys, color=colors[index], label=label)
        paths.scatter([xs[0]], [ys[0]], marker='o', color=colors[index], s=30)
        paths.scatter([xs[-1]], [ys[-1]], marker='x', color=colors[index], s=50)
        clearances.plot(times, gap, color=colors[index], label=label)
    paths.add_patch(Circle((-1.2, -.5), .15, color='tab:red', alpha=.8, label='Static obstacle'))
    paths.add_patch(Circle((-1.2, -.5), .35, fill=False, color='tab:red', linestyle=':', label='0.04 m clearance envelope'))
    paths.set(aspect='equal', xlabel='Map x (m)', ylabel='Map y (m)', title='Gazebo ground truth trajectories')
    paths.grid(alpha=.2)
    paths.legend(fontsize=8, loc='best')
    clearances.axhline(.04, color='tab:red', linestyle=':', label='Required clearance')
    clearances.set(xlabel='Elapsed wall time (s)', ylabel='Obstacle surface to robot disc (m)',
                   title='Conservative clearance (robot radius 0.16 m)')
    clearances.grid(alpha=.2)
    clearances.legend(fontsize=8)
    for extension in ('png', 'svg'):
        figure.savefig(args.case_dir / ('apf_trajectory.' + extension), dpi=180)
    plt.close(figure)
    print(json.dumps(dict(status='plotted', sample_count=len(samples), output_dir=str(args.case_dir))))


if __name__ == '__main__':
    main()
