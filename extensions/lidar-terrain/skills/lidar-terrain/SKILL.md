---
name: lidar-terrain
description: Inspect ROS1 replay terrain and save local LiDAR maps or preview a short path without moving.
---

Use only with the simulation LiDAR overlay and fresh data. If a requested operation is unavailable, report missing evidence. Never substitute a different robot, camera, or stale scan.

* Use `inspect_lidar_terrain` for the current terrain cost and projected scan summary. Missing returns are unknown, including possible drops.
* Use `save_lidar_map` to export a local OctoMap from the running mapper. Include the file path, frame, and timestamp. Its origin is the first accepted LiDAR frame. Do not mix it with the site's map, global poses or a 2-D map file.
* Use `preview_terrain_path` only for an explicitly requested advisory segment. Bind `forward_m` and `left_m` in the level vehicle frame, in metres. Request clarification for ambiguous coordinates. A preview does not certify passage, reach a destination, or authorize a movement Tool.
* Stop and report when the planner returns no supported segment. Never interpret unknown space as free.
