"""Choose a terrain stack using measured returns from an isolated Gazebo sensor."""
import numpy as np


def detect(cloud, terrain, age):
    if (not -0.05 <= age <= 0.75 or cloud.header.frame_id != "terrain_lidar"
            or (cloud._connection_header or {}).get("callerid") != "/gazebo"
            or cloud.is_bigendian or cloud.point_step != 16
            or not 1 <= cloud.height <= 256 or cloud.width <= 0
            or cloud.width * cloud.height > 200000 or cloud.row_step != cloud.width * 16
            or len(cloud.data) != cloud.row_step * cloud.height
            or [(f.name, f.offset, f.datatype, f.count) for f in cloud.fields] != [
                ("x", 0, 7, 1), ("y", 4, 7, 1), ("z", 8, 7, 1), ("ring", 12, 6, 1)]):
        raise ValueError("invalid_simulated_lidar")
    points = np.frombuffer(cloud.data, dtype=[("xyz", "<f4", 3), ("ring", "<u4")])
    # This plugin owns the organized row-by-ring layout of the simulator.
    rows = points["ring"].reshape(cloud.height, cloud.width)
    if not np.all(rows == np.arange(cloud.height)[:, None]):
        raise ValueError("invalid_simulated_rings")
    ranges = np.linalg.norm(points["xyz"], axis=1)
    valid = points[(ranges > .18) & (ranges < 4.8)]
    rings, counts = np.unique(valid["ring"], return_counts=True)
    rings = rings[counts >= 20]
    elevations = []
    for ring in rings:
        x, y, z = valid["xyz"][valid["ring"] == ring].T
        elevations.append(float(np.median(np.arctan2(z, np.hypot(x, y)))))
    if terrain != "uneven" or len(set(round(v, 2) for v in elevations)) < 8:
        raise ValueError("terrain_stack_not_eligible")
    return {"source": "/terrain_sim/points", "frame": cloud.header.frame_id,
            "rings": cloud.height, "rings_with_returns": len(rings), "valid_returns": len(valid),
            "vertical_span_deg": round(float(np.degrees(np.ptp(elevations))), 2),
            "terrain": terrain, "mapping": "small_gicp + OctoMap", "planner": "CMU",
            "tool": "explore_lidar_terrain", "motion_authorized": False}
