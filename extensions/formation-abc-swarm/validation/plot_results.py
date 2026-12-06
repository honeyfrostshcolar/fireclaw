#!/usr/bin/env python3
"""Plot measured trajectories, formation errors and loss-of-feedback stops."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    summary = json.loads((args.run_dir / "summary.json").read_text())
    rows = [json.loads(line) for line in (args.run_dir / "samples.jsonl").read_text().splitlines()]
    if summary["status"] != "passed" or summary.get("time_source") != "simulation_clock":
        parser.error("Use a passed run with the verified simulation clock")
    start = rows[0]["ros"]
    seconds = [row["ros"] - start for row in rows]
    fig, axes = plt.subplots(2, 2, figsize=(12, 8), constrained_layout=True)
    trajectory, error, velocity, stops = axes.flat
    for role, color in (("leader", "#1677b8"), ("follower", "#da7426")):
        trajectory.plot([row[role]["pose"][0] for row in rows],
                        [row[role]["pose"][1] for row in rows], color=color, label=role.title())
        trajectory.scatter(rows[0][role]["pose"][0], rows[0][role]["pose"][1], color=color, marker="o")
    trajectory.set(xlabel="World x (m)", ylabel="World y (m)", title="Measured Gazebo trajectories")
    trajectory.axis("equal")
    trajectory.legend()
    for key, label, color in (("axle_error_m", "Axle offset error", "#da7426"),
                               ("front_error_m", "Front-point error", "#1677b8")):
        error.plot(seconds, [row[key] for row in rows], label=label, color=color, linewidth=1)
    error.set(xlabel="Simulation time (s)", ylabel="Position error (m)", title="Formation acquisition and tracking")
    error.legend()
    velocity.plot(seconds, [row["follower"]["linear"] for row in rows],
                  label="Measured follower speed", color="#1677b8", linewidth=1)
    velocity.plot(seconds, [abs(row["command"]["v"]) if row["command"] else 0 for row in rows],
                  label="Command magnitude", color="#da7426", linewidth=0.8, alpha=0.8)
    velocity.set(xlabel="Simulation time (s)", ylabel="Linear speed (m/s)", title="Measured motion and stop response")
    velocity.legend()
    fault_names = {"disable_while_moving", "leader_odometry_loss", "relative_tf_loss", "graceful_tracker_shutdown"}
    for name in fault_names:
        phase = [row for row in rows if row["phase"] == name]
        if phase:
            for ax in (error, velocity):
                ax.axvspan(phase[0]["ros"] - start, phase[-1]["ros"] - start, color="#cf4545", alpha=0.12)
    checks = [check for check in summary["checks"] if "zero_command_latency_ros_s" in check]
    labels = {"disable_while_moving": "Disable", "leader_odometry_loss": "Odom loss",
              "relative_tf_loss": "TF loss", "graceful_tracker_shutdown": "SIGINT"}
    bars = stops.bar([labels[check["name"]] for check in checks],
                    [check["zero_command_latency_ros_s"] for check in checks], color="#1677b8")
    for bar, check in zip(bars, checks):
        stops.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.02,
                   "{:.3f}".format(check["zero_command_latency_ros_s"]), ha="center")
    stops.axhline(0.9, color="#cf4545", linestyle="--", label="Acceptance deadline")
    stops.set(ylabel="Simulation seconds", ylim=(0, 1.05), title="First observed zero command after trigger")
    stops.legend(loc="upper right")
    for ax in axes.flat:
        ax.grid(alpha=0.2)
    fig.suptitle("ABC Swarm {} | two TurtleBot3 Burger robots | seed {}".format(
        summary["upstream_commit"][:7], summary["seed"]))
    for suffix in ("png", "svg"):
        path = args.run_dir / ("validation." + suffix)
        fig.savefig(str(path), dpi=160)
        print(path)
    plt.close(fig)


if __name__ == "__main__":
    main()
