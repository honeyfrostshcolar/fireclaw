---
name: exploration
description: Explore a single floor in the configured ROS1 simulation or real robot and save the live occupancy map.
---

# Exploration

Use this Skill when the operator asks to explore an unknown area or build a map
of it. Confirm the robot exposes the `frontier_exploration` capability.

1. Plan one `frontier_exploration` task for the selected robot. Bind
   `target.parameters.duration_seconds` to the operator's time budget if
   supplied. Otherwise use 180 seconds. The supported range is 10 to 300 seconds.
2. Execute `explore_unknown_area` under the task's normal motion authorization.
   Use `get_exploration_status` for progress. Use the host's task cancellation
   to interrupt motion.
3. Report the termination reason and map files the Tool returns. Map coverage
   is limited to scanned space. A stopped planner can leave inaccessible,
   occluded, or blocked areas unknown.
4. When RGB-D observation is enabled, use the mission's entity observations
   and grounded locations to report target candidates. Query each requested
   target type separately. Include visual evidence, uncertainty, and the time
   of the last observation for each candidate.
