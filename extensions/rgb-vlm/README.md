# RGB visual observations (simulation)

An opt-in perception Plugin bundles a visual-observation Skill, the
`capture_scene`, `observe_scene` and `get_scene_observation_status` Tools, and a Gateway-owned
background service. It uses the configured Robot Provider/model, not another
set of credentials. Install the optional `perception` dependencies (Pillow).

The Burger robot's FireClaw-owned xacro wrapper adds a 640x480, 5 Hz RGB camera
on `/camera/image_raw`. The upstream TurtleBot3 URDF is unchanged. The mounting
pattern follows [ROBOTIS Waffle](https://github.com/ROBOTIS-GIT/turtlebot3/blob/noetic/turtlebot3_description/urdf/turtlebot3_waffle.gazebo.xacro),
but uses [`libgazebo_ros_camera.so`](https://classic.gazebosim.org/tutorials?tut=ros_gzplugins)
instead of its depth/OpenNI plugin. No CameraInfo, depth or TF lookup is used
by the observer. Fixed camera mount links are only for rendering. The image
does not give objects a robot/map pose.

## Explicit move, observe and report tasks

Version 0.2.3 contributes the `visual_observation` task type through the existing
Plugin SDK. Load the enabled Plugin in both Mission and Robot processes. Only
Robot processes with a simulation ObservationHost start a camera service or
register the executable `capture_scene` Tool; real deployment mode registers
neither the task type nor the Tools.

Opt-in Robot profiles advertise `rgb_observation`, include `capture_scene` in
`enabled_skills`, `llm_exposed_skills` and `primitive_skills`, and map
`capability_skill_chains.rgb_observation` to `["capture_scene"]`. These field
names are compatibility executable-Tool APIs. A verified `rgb_camera` sensor
is required. Default navigation profiles are not changed by installation.

A move-then-observe plan contains a navigation node followed by a dependent
`visual_observation` node. The latter uses `capability_required=rgb_observation`
and `target.parameters={source: current_camera, observation_pose: {frame_id: map,
x: <grounded x>, y: <grounded y>, yaw: <requested yaw>}}`. The reference location
comes from the preceding operator-authorized destination; it is not an object
position. Existing coordinate grounding and task authorization still apply.

`capture_scene({"source":"current_camera"})` waits for a frame acquired after invocation and returns the
actual persisted image hash, event reference, observation time, summary and
entities. Its bounded wait shares all rate, backoff and storage limits with
the background observer. It fails on missing evidence; an attempted call or
an unrelated background image does not complete the task. Reports should cite
the returned evidence. The Tool owns only the `rgb_camera` resource and sends
no motion command. Its 130 s execution deadline contains an acquisition /
inference wait of twice the advertised host completion deadline plus 5 s
(at most 125 s), with cancellation checks. The task deadline is 180 s;
navigation timeouts are independent.

The legacy `allow_real_robot` executable-Tool flag must be true for any live ROS
adapter, including Gazebo. Simulation-only registration and the host mode check
enforce this Plugin's deployment boundary. The flag does not enable this Plugin
in real deployment mode. Unit checks cover both registration boundaries.

## Capture and inference policy

- Camera publishes 5 Hz; ROS adapter converts at most 2 Hz, resizes to <=640x480,
  encodes JPEG <=256 KiB and retains **one latest frame**.
- VLM requests occur only during a trusted task, on task start/action outcome,
  local RGB-thumbnail change (mean absolute difference >=0.12), a 30 s heartbeat,
  or an explicit `observe_scene` / `capture_scene` request. Boundary observations require a frame
  acquired after the boundary. A final observation has a 40 s grace window and
  never delays physical task completion. A new active task takes priority.
- All triggers share >=10 s between request starts, <=4 requests/rolling minute,
  <=60 requests/mission, <=1 inference in flight. No pending inference queue:
  new RGB frames overwrite the single latest-frame slot. Budget/latency/backoff
  take precedence over heartbeat; **there is no guaranteed maximum blind gap**.
- Frames older than 3 s are rejected. Idle robots make no automatic VLM calls.
  Ambiguous concurrent task scopes are not guessed. Failures back off 30..300 s;
  invalid/truncated JSON never becomes a successful or empty observation.
- A complete model response whose scene JSON has a syntax error is retained as
  failed. Once per task, a new frame may receive a corrective request at the
  next normal request interval, with the same shared minute/mission budgets
  and Provider deadline. No malformed text is repaired or accepted locally.
  A second syntax error, schema violations and Provider failures use the normal
  backoff. This does not extend the explicit capture deadline.
- Request counters are process-local and shared across all subtasks of a mission;
  a Gateway restart resets them. The durable evidence archive remains bounded
  across restarts (<=100 MiB / 2000 unique JPEGs). A full archive refuses new
  evidence rather than deleting files referenced by memory. Operator-managed
  archival/retention is required before resuming. No automatic evidence deletion.
- Each VLM request has a fixed 4096-token generation cap shared by reasoning and
  final JSON, not a conversation context-window limit. The host keeps the total
  Provider deadline at the configured Robot provider timeout, capped at 60 s,
  and response size at <=128 KiB. `ObservationHost` advertises the enforced
  deadline; legacy hosts default to 30 s. The read Tool allows that deadline
  plus 5 s, and owned shutdown shares a single deadline-plus-5 s grace budget.
  Executable `capture_scene` has the bounded wait described above. Truncated
  completions still fail validation; there is no Provider-timeout retry.
- Scheduling and storage budget values are configurable under `[plugins.config."fireclaw.perception.rgb-vlm"]`.
  These are engineering defaults, not experimentally optimized thresholds.
- The host disables optional reasoning for this bounded extraction request.
  The generic Provider adapter uses OpenRouter's `reasoning.enabled=false`
  for that provider family and retains the existing thinking dialect elsewhere.
  Provider identity survives configured loopback proxies. Output truncation
  remains a failure; no additional token or time allowance is granted.
  Image extraction also opts into native JSON object output. Plugin-owned
  semantic validation still rejects wrong fields, fabricated positions and
  malformed results; native JSON output does not grant sensor authority.

## Memory and authority

The service sends only the current bounded image and a fixed extraction prompt
to the Provider. Previous chats/raw images are not appended to that request.
Host validation accepts at most 12 visible-object candidates, bounded summary,
explicit uncertainty, and optional 2D bounding boxes. Extra fields including
pose/coordinates/tracking IDs are rejected. Model confidence is explicitly
uncalibrated and capped at 0.7 for memory candidates, not promoted to certainty.

Image evidence lives beside Robot embodied memory in `vision-evidence/<sha256>.jpg`.
Only image hash/reference, sensor/wall time, model/method, trigger, summary and
validated entities enter memory (`model` / `requested_model` identify the
configured model request, not an independently verified backend route).
A raw-image acquisition Observation
(`runtime_evidence`) precedes the VLM Observation (`cognitive_artifact`, with
`derived_from` pointing to the image event), then `entity_mention` and shared-world
memory. LLM interpretation is never relabeled as raw sensor evidence.
Source mission/task and existing world identity are preserved. Failed model
attempts keep their image reference and failure status, without claiming an empty
scene. Status Tool skips distinguish missing camera, staleness, budget, backoff
and storage failures. Image bytes/base64 never enter JSONL or ordinary chat.

Entities have **unknown positions**. No depth, calibration, object localization,
semantic map update, visual tracking/identity merging, or motion authorization
is implemented. Repeated views can create repeated candidates; mention counts
are not object counts. VLM output and visible image text are advisory/untrusted.

Real mode remains fail-closed by default. To enable RGB observation in `real` mode, explicitly set both `enabled = true` and `real_observation_enabled = true` (after camera privacy/TF review). Real-mode aligned-depth grounding additionally requires `depth_grounding_enabled = true` and `real_depth_grounding_enabled = true`, verified live `rgb_image`, `depth_image`, and `camera_info` topics, and stamped `tf2` transforms (unstamped `Time(0)` TF fallback is disabled in real mode). Cloud images require deliberate privacy approval; examples default off.

## Opt-in aligned-depth grounding (simulation only)

When both `[plugins.config."fireclaw.perception.rgb-vlm"]` sets
`depth_grounding_enabled = true` and the Gazebo Burger URDF/launch enables
`depth_camera:=true`, the Plugin switches to `Ros1RgbdSource` (`/camera/image_raw`,
`/camera/depth/image_raw`, `/camera/depth/camera_info`, and `tf2` `map <- optical_frame`)
and instructs the VLM to include optional normalized 2D `bbox` bounds (while still
forbidding invented world coordinates or distances).

A deterministic Python backprojection adapter computes the inner-ROI median valid
depth (`[depth_min_range_m, depth_max_range_m]`), unprojects via `CameraInfo`,
transforms into `map` with a conservative `uncertainty_radius_m`, and submits
validated `entity["pose"]` records (`authority = "advisory"`) through `Gateway`
to `FireClawEntity` and SQLite R*Tree indexes. Any missing `bbox`, desynchronized
or out-of-range depth, or stale/missing TF degrades cleanly to `position_status = "unknown"`.
The current private simulation profile enables RGB-only unless depth grounding is
explicitly configured; changes take effect only on a later operator-controlled
restart. This implementation does not start services or upload images itself.
`plugins.selected` selects ROS launch runtimes and remains navigation-only;
this Python Plugin is activated through its `plugins.config` table.
This change is verified in the source workspace. Previously published simulation
bundles do not acquire new Plugin files automatically; including the RGB Plugin
in a future release bundle is a separate packaging step, not performed here.

## Opt-in dynamic embodied memory (P1, simulation only)

- **Entity-linked keyframes (`keyframes`, `get_entity_keyframes`)**: Captures
  non-blocking `pre_frame` snapshots under lock on `skill.started`, preserves
  `interaction_post` triggers with `action_context`, projects compact keyframe
  metadata onto `FireClawEntity`, and exposes bounded reads via
  `get_entity_keyframes` and `MissionMemoryFacade.get_entity_keyframes`.
- **Interaction outcome & property updates (`interaction_analysis_enabled = true`)**:
  Pairs deterministic execution/category classification with budgeted off-thread
  pre/post frame VLM attribution (`"succeeded" | "execution_failure" | "environment_constraint"`)
  to write `advisory` `outcome` + `entity_resolution(action="update_properties")`
  events into `FireClawEntity.properties` and `FireClawEntity.task_history`.
- **Zero-extra-VLM-cost dynamic invalidation (`dynamic_invalidation_enabled = true`)**:
  Projects active 3D entity poses back into the camera frustum, enforces edge
  margins (`visibility_edge_margin_ratio`) and 3x3 valid-depth foreground occlusion
  guards (`d_obs < Z_c - visibility_occlusion_margin_m`), requires
  `revisit_miss_threshold` clear-view misses before non-destructive
  `entity_resolution(action="mark_stale")`, filters stale entities by default
  (with `include_stale=True` opt-in and `locate_entity` abstention), and
  recovers automatically via `"reobserve"` or newer `entity_mention` records.
- **Stage-2 keyframe re-inspection (`keyframe_reinspection_enabled = true`)**:
  Exposes the read-only `inspect_entity_keyframe` Tool to re-inspect up to
  `max_reinspection_frames` verified JPEGs from `vision-evidence/` under shared
  rate/mission budgets and records derived `cognitive_artifact` provenance.

## Offline verification

From the repository root:

```bash
python -m pytest -q tests/test_rgb_vlm_observation.py tests/test_plugin_services.py
```

Tests use fake frames/model calls/clock and unstarted Gateways. No ROS master,
Gazebo, navigation, server listener or external image inference is needed.
Live multimodal endpoint quality and actual Gazebo camera output need a later
explicitly authorized functional check; unit tests cannot establish them.
