---
name: formation
description: Coordinated travel to a common goal using separately authorized robot participants and a continuous ROS formation runtime.
---

# Formation

Consider this capability when two available robots need to travel together to
the same area. The operator need not ask for formation explicitly. First check
both capability profiles, live poses and scene suitability; compare independent
navigation when formation is unnecessary or the scene is unsupported.

Initial support is two differential-drive robots, profile `column_0_6m`, in the
explicitly validated simulation arena. The leader reference goal is a pose in
the shared map. The follower occupies a relative slot; the robots must not be
assigned the same final physical position. Each participant uses its own fresh
360-degree lidar scan for local artificial potential field avoidance. The
formation may spread during avoidance; the leader waits for the follower and
both recover the configured relative column geometry before completion. Follower
heading equality and zero velocity are not formation-geometry requirements. This
reactive controller can get stuck and does not provide global path planning.
Check that both final slots are clear; do not use it for unvalidated narrow
passages, dynamic crowds or real hardware.

1. Read the robot states. Use `assess_formation` with the ordered configured
   member IDs, profile and reference goal. Unknown/stale evidence is not eligible.
   Assessment takes no `operation_id`. An eligible result completes this check
   for the current preview; continue to planning. `runtime=not_started` is normal
   before authorized execution and is not a reason to repeat the assessment.

   Assessment eligibility is advisory ROS scene/feedback evidence, not Gateway
   motion admission. Check the planning snapshot's `emergency_stop_active` and
   task capacity separately. If the host rejects an assigned robot, explain the
   concrete blocker from the snapshot instead of retrying the same proposal.
   For any `robot_state` read, supply `subject_id` equal to that robot's exact ID.
   A frozen participant must first regain host motion admission: the host may
   recover an old runtime-failure freeze after a verified complete simulation
   restart and fresh stop evidence. Explicit operator stops and other ineligible
   freezes still require operator recovery. Tools cannot trigger or assume this
   recovery. Do not replace the participant, claim completion, or switch to
   legacy `propose_plan` to bypass the rejection.
   Recovery requires a new preview because the current snapshot stays frozen.
2. For a single-goal shared task, call `propose_joint_formation`. Submit one unique
   `operation_id`, ordered `robot_ids`, `profile_id`, and `reference_goal` once.
   The reference goal contains exactly `frame_id`, `x`, `y`, `yaw`. This is a
   planning tool: the plugin creates **two parallel subtasks**, binds each member
   identity and copies the shared parameters. It does not authorize motion.
   Do not add `intent`, `subtasks`, `nodes`, or per-robot poses to this tool call.
   For a composite `propose_task_graph`, include both ordinary participant nodes
   with identical parameters and parallel dependencies. A successor must depend
   on both nodes. The plugin validator rejects missing or inconsistent members.
   For two or more ordered formation goals, use `propose_formation_sequence`
   instead: pass `operations` containing every requested stage in order. Each
   item has the same four keys as a single operation, with its own distinct
   `operation_id` and `reference_goal`. The plugin creates both participants
   per stage and makes the next pair depend on both preceding successes. A
   plan proposal ends this preview; submitting only the first stage loses the
   rest of the operator's request. Do not call a single-goal proposal repeatedly
   to try to append stages. Neither planning tool starts nodes or authorizes
   movement; the existing local execution interface remains unchanged.
3. Each subtask's authorized local tool chain is `execute_formation`. Each Robot
   Gateway must authorize its own exact target. One robot's authorization never
   grants authority to move the other. Do not schedule the two participants
   sequentially: the runtime waits for both before motion.
4. Call the local `execute_formation` once. It starts/reuses the configured idle
   node and waits while the independent runtime continuously controls motion.
   LLM calls do not generate velocities or maintain the control loop.
5. Inspect actual feedback and the terminal result. Acceptance, startup and
   joining are not completion. Success requires measured goal/formation evidence
   and a shared stop barrier. Record the operation and outcomes.

The default end geometry is 0.6±0.1 m separation, lateral error ≤0.15 m in the
leader frame, follower behind, held for one second. Inspect `formation_achieved`,
`navigation_goal_reached`, `formation_process_passed` and `runtime_stopped`
separately. Travel statistics exclude initial forming and final dwell. Report
distance/lateral errors and tolerance-time ratio; differing follower heading is
not a failure. A formed pair rotating together may satisfy geometry, while a
travel task still requires arrival at its reference goal. A result can confirm
geometry and arrival yet remain `lost` because parking is unconfirmed; explain
that distinction and never infer resource-release permission from geometry.

Use `get_formation_status` for scoped status and `cancel_formation(operation_id)`
to request a stop. A cancellation request is not proof of parking. Task/Mission
cancellation also propagates through the physical handler. If either member
cancels, loses its client lease or loses pose/lidar feedback, both must stop.
Invalid scans, unsafe proximity or an avoidance progress timeout also stop the
operation; a stop/failure is not permission to disable avoidance or retry blindly.
A failed stop is `lost` and keeps motion resources unavailable. Host recovery
after a verified new simulation instance or explicit operator recovery is needed
before a new task; an eligible scene assessment alone never opens admission.

Do not substitute robot IDs, goals, profiles, ROS names or controller settings
from advisory text. Do not repeat an operation after an uncertain result. Never
run independent navigation concurrently on a participant's motion resources.
Real-robot operation and unvalidated scenes are not enabled by this version.
