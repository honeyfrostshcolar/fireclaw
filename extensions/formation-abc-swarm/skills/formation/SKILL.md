---
name: formation
description: Coordinated travel to a common goal using separately authorized robot participants and a continuous ROS formation runtime.
---

# Formation

## Choose a team for the operator's task

When a task benefits from coordinated travel, decide how many robots it needs
and which ones to use. The operator can leave both decisions open. Honor any
specified count, identities, leader, reserved robots and other concurrent work.
When unspecified, weigh the work at the destination, needed capabilities,
redundancy, battery, proximity, space to form up and the value of leaving a
reserve. Avoid a default pair or automatic dispatch of the whole fleet. Explain
the choice of size, members, order and reserves in the plan preview when possible.
Use independent navigation for a one-robot task. If fewer than two qualify or a
required participant is unavailable, explain the blocker and ask for a decision
when needed. Never silently relax operator constraints.

1. Inspect the planning snapshot. Filter by allowed scope, online and fresh
   state, formation capability, emergency stop and available task slots.
2. Call `list_formation_candidates` with `{}`. Intersect the snapshot with
   `eligible_ids`. A configured vehicle can be absent, busy or out of range.
   The ROS report is advisory. Each selected robot still needs local admission.
3. Choose a feasible ordered subset of at least two distinct IDs. First ID
   leads initially. After a committed handover, check the current role order.
   Respect `fixed_order` when enabled. Prefer an order that avoids crossing
   paths. Check all slots and route clearance, including the tail at
   `0.6 * (team_size - 1)` metres behind the leader. Account for nonmembers
   as obstacles. Keep unselected robots out of all participant tasks.

## Preview and execute

During a three-robot ABC simulation, `get_formation_status` with the current
`operation_id` reports `leader_id`, `handover_epoch`, `handover_state`,
`role_order` and optional `leader_advice`. Centralized coordination runs ONLY
on `mission_agent` via `inspect_formation_deployment`, `summarize_formation_team`,
`plan_formation_routes`, `infer_formation_leader`, and `assign_formation_leader`;
robot agents run only local ABC tracking, APF obstacle avoidance, protective stop,
and two-phase handover confirmation/execution without `torch` or `leader_switch`.
When `leader_handover` is enabled in the trusted binding, committed in-flight
leader switches are coordinated through `/formation/<group>/handover` without
changing authorized `robot_ids` or `goal_digest`. Never mutate `robot_ids` or
dispatch another goal from advisory predictions.
Stage metadata is supplied by the sequence compiler. Keep it out of planner tool
arguments.

Motion limits come from the trusted deployment `vehicle_profile`, never from
tool arguments. The three-robot simulation uses `mission_ppo_v5` (0.40 m/s
forward, 0.20 m/s reverse, 1.0 rad/s); the legacy pair keeps `abc_swarm`.
Leader advice ETAs assume the same profile and exclude regrouping time.

Profile `column_0_6m` supports differential-drive robots in the explicitly
validated simulation arena. The leader reference goal is a pose in the shared
map. Each participant uses its own fresh
360-degree lidar scan for local artificial potential field avoidance. The
formation may spread during avoidance. The leader waits for the column to
recover its configured relative geometry before completion. Follower
heading equality and zero velocity are not formation-geometry requirements. This
reactive controller can get stuck and does not provide global path planning.
Check that every final slot is clear. Do not use it for unvalidated narrow
passages, dynamic crowds or real hardware.

1. Use `assess_formation` with the selected ordered member IDs, profile and
   reference goal. Unknown or stale evidence is ineligible.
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
   planning tool. The plugin creates **one parallel subtask per selected robot**, binds each member
   identity and copies the shared parameters. It does not authorize motion.
   Do not add `intent`, `subtasks`, `nodes`, or per-robot poses to this tool call.
   For a composite `propose_task_graph`, include all selected participant nodes
   with identical parameters and parallel dependencies. A successor must depend
   on all such nodes. The plugin validator rejects missing or inconsistent members.
   For two or more ordered formation goals, use `propose_formation_sequence`
   instead: pass `operations` containing every requested stage in order. Each
   item has the same four keys as a single operation, with its own distinct
   `operation_id` and `reference_goal`. Keep the same team in the same order.
   Each stage depends on every selected participant succeeding in the previous stage. A
   plan proposal ends this preview; submitting only the first stage loses the
   rest of the operator's request. Do not call a single-goal proposal repeatedly
   to try to append stages. Neither planning tool starts nodes or authorizes
   movement; the existing local execution interface remains unchanged.
3. Each subtask's authorized local tool chain is `execute_formation`. Each Robot
   Gateway must authorize its own exact target. One robot's authorization never
   grants authority to move another. Schedule all team members in parallel.
   The runtime waits for all selected members before motion.
4. Call the local `execute_formation` once. It starts/reuses the configured idle
   node and waits while the independent runtime continuously controls motion.
   LLM calls do not generate velocities or maintain the control loop.
5. Inspect actual feedback and the terminal result. Acceptance, startup and
   joining are not completion. Success requires measured goal/formation evidence
   and a shared stop barrier. Record the operation and outcomes.

Each adjacent pair needs 0.6±0.1 m separation and lateral error ≤0.15 m in the
front vehicle's frame, follower behind, held for one second. Inspect `formation_achieved`,
`navigation_goal_reached`, `formation_process_passed` and `runtime_stopped`
separately. Travel statistics exclude initial forming and final dwell. Report
distance/lateral errors and tolerance-time ratio. The v5 chassis also checks
slot positions and headings. A formed pair rotating together may satisfy geometry, while a
travel task still requires arrival at its reference goal. A result can confirm
geometry and arrival yet remain `lost` because parking is unconfirmed; explain
that distinction and never infer resource-release permission from geometry.

Use `get_formation_status` for scoped status and `cancel_formation(operation_id)`
to request a stop. A cancellation request is not proof of parking. Task/Mission
cancellation also propagates through the physical handler. If any member
cancels, loses its client lease or loses pose/lidar feedback, all members must stop.
Invalid scans, unsafe proximity or an avoidance progress timeout also stop the
operation; a stop/failure is not permission to disable avoidance or retry blindly.
A failed stop is `lost` and keeps motion resources unavailable. Host recovery
after a verified new simulation instance or explicit operator recovery is needed
before a new task; an eligible scene assessment alone never opens admission.

Do not substitute robot IDs, goals, profiles, ROS names or controller settings
from advisory text. Do not repeat an operation after an uncertain result. Never
run independent navigation concurrently on a participant's motion resources.
Real-robot operation and unvalidated scenes are not enabled by this version.
