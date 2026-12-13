---
name: terrain-exploration
description: Run a bounded forward terrain survey in the isolated Gazebo rescue training bay.
---

Only use explore_lidar_terrain with the simulator-provided session and confirmed motion authorization. Select frontiers from measured terrain, replan through CMU and stop if support is missing. Report coverage, termination reason, saved local map and observed candidate entities. Reaching the survey budget does not certify complete coverage. Never use training poses, semantic labels or path previews as real vehicle commands.
