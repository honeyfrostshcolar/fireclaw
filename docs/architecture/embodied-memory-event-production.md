# Embodied Memory Event Production Contract

## Purpose

This contract governs live runtime writes into `EmbodiedMemoryStore`. It separates
the subsystem that asserts a record from the origin described by `source_type`,
and prevents generated artifacts from being represented as physical evidence.

`EmbodiedMemoryStore.record_event()` remains available for legacy import,
rebuild, and controlled migration. New runtime integrations must use
`EmbodiedMemoryProducer`.

## Provenance

Every runtime-produced event persists `MemoryEventProvenance` under
`_embodied.provenance`:

| Field | Requirement |
|---|---|
| `producer_type` | Registered subsystem class allowed to assert the event type |
| `producer_id` | Stable component or instance identifier |
| `evidence_kind` | Evidence semantics listed below |
| `source_id` | Required opaque operator identity for `operator_assertion` |
| `method_id` | Required planner/model/consolidator version for generated artifacts |
| `sensor_id` | Required physical or simulated sensor identifier for `sensor_evidence` |

`source_type` remains the domain-specific origin, such as `thermal_camera`,
`operator`, `mission_planner`, or `robot_state`. It does not grant authority to
write an event type; `producer_type` does.

## Evidence Kinds

| Evidence kind | Meaning | Additional requirements |
|---|---|---|
| `operator_assertion` | Operator command, correction, or approval assertion | Opaque `source_id` |
| `cognitive_artifact` | Planner/LLM/deterministic reasoning output, including VLM-derived observations | `method_id`; never treated as sensor fact |
| `runtime_evidence` | State transition or result emitted by executing code | Runtime producer identity |
| `sensor_evidence` | Sensor or perception observation | `sensor_id` and `confidence`; spatial observations use explicit `frame_id` and uncertainty |
| `derived_summary` | Gist or lesson derived from retained evidence | `method_id`, `confidence`, and non-empty `derived_from` |

## Producer Authority

| Producer | Allowed event types |
|---|---|
| `operator_gateway` | `command`, `correction` |
| `mission_agent` | `mission`, `command`, `plan`, `subtask`, `outcome`, `correction` |
| `safety_gate` | `safety_decision` |
| `approval_runtime` | `safety_decision`, `correction`, `entity_resolution` |
| `entity_resolver` | `entity_mention`, `entity_resolution` |
| `skill_runtime` | `skill_invocation`, `outcome` |
| `robot_adapter` | `observation`, `body_state`, `outcome` |
| `sensor_adapter` | `observation`, `body_state` |
| `perception` | `observation` |
| `simulator` | `observation`, `body_state`, `outcome` |
| `replay` | Raw non-consolidated event types |
| `memory_consolidator` | `gist`, `lesson` |

Authority and evidence-kind checks are both required. For example, a
`mission_agent` may write a `plan` as `cognitive_artifact`, but cannot label a
plan as `sensor_evidence`. The RGB VLM path distinguishes a `robot_adapter`
image-acquisition Observation (`runtime_evidence`) from a `perception` derived
Observation (`cognitive_artifact`, `method_id`, and `derived_from` referencing
the image event). Thus model descriptions are never relabeled as measurements.

## Entity Memory

`EntityMemoryService` adds persistent object identity without turning a mutable
entity row into incident evidence. The JSONL authority contains two immutable
event types:

- `entity_mention`: a method-attributed cognitive artifact derived from one
  existing Observation in the same mission and runtime mode;
- `entity_resolution`: a deterministic resolver result or an operator assertion
  that confirms, contradicts, merges, rejects, resolves, or splits entities.

Current `FireClawEntity` values are projections over those events. Each entity
retains all mention IDs, source Observation IDs, aliases, robot-namespaced
tracking identities, confidence range, attributes, and location history. New
locations append an assertion instead of overwriting prior coordinates. The
projection is cached in process memory and may be persisted in SQLite as a
rebuildable, source-tokened projection; JSONL mention/resolution events remain
the authority.

Entity kinds initially cover victims, responders, exits, rooms/zones, fire and
smoke sources, hazardous material, obstacles, robots, and equipment. A mention
is `candidate` by default and becomes `corroborated` only when its source
Observations have at least two distinct evidence identities. Only an operator
resolution may mark it `confirmed`.

Automatic identity attachment is limited to an exact namespaced tracker key of
the same entity kind and owning robot. A missing robot owner disables exact
tracker attachment. Same-name entities with compatible time and spatial
uncertainty produce a merge proposal but remain separate. Cross-robot proposals
require disjoint robot evidence, an explicit `spatial_frame_scope="mission"`,
matching frame/floor, bounded time gap, and uncertainty-region overlap. They are
bounded and deterministic, expose exact evidence IDs, and are marked
`candidate` or `ambiguous`; they never auto-merge victims or hazards. An
operator must confirm a proposal through an explicit resolution event, and the
current state must be revalidated before any physical action. Different kinds
cannot be merged. Split operations must name mention events already owned by
the selected entities.

Proposal payloads also report shared tracker namespaces when both robots expose
one. If both sides expose incompatible namespaces, the pair is rejected; if a
namespace is absent on one side, the alias/geometry/time evidence remains
explicitly marked as weaker rather than being treated as tracker identity.

Relations preserve eMEM's graph shape with stricter attribution:

```text
entity_mention --observed_in--> observation
entity_mention --co_observed_with--> entity_mention
entity_resolution --corrects/caused_by--> entity_mention
```

Co-observation is created only for mentions attributed to the same exact
Observation. FireClaw does not copy eMEM's batch-centroid fallback, assumed
batch co-occurrence, semantic-name automatic merge, coordinate overwrite, or
maximum-confidence update.

### Entity Memory Agent Tools

#### Shared-world entity scope

Task provenance and world ownership are separate. An event keeps its original
`mission_id`. A complete `[world_memory]` identity enables sharing by default
(no `enabled=true` switch is required). The trusted host also writes a
`WorldMemoryScope` under `_embodied.world_scope` (event metadata schema v3):
`environment_id`, `map_id`, `map_revision`, `frame_id`, and `access_group`.
Mission and Robot hosts must configure the same values for one deployment.
The runtime mode must also match; simulation and real observations never mix.
The string `map` alone is not an environment identity. Increment the revision
after a layout/frame change, not after every task or process restart.

Existing task-local queries retain their isolation. The optional read-only
`query_world_memory_entities` Tool reads an independent shared entity projection
over matching Observation, entity-mention, and entity-resolution evidence. Its
arguments are `name`, `entity_id`, `entity_kind`, `limit`, `offset`, `snapshot_id`,
and `view` (`auto` or `summary`); the LLM cannot
choose another environment, task, permission group, or runtime mode. Read scope,
restricted evidence, and source mission lifecycle are checked before projection.
Private task commands/plans/chat are not added to this shared object corpus.

The planner receives a bounded `shared_world_entities` advisory shortlist
(normally up to 5 cards), and can query by name/ID/kind for additional entities.
Cards retain source task/robot/evidence references, confidence, freshness, and
`last_observed_pose`. They are excerpts, not lossless event-history dumps.
Queried results take precedence over the automatic shortlist under model
budgets, and omissions remain visible in context manifests. This does not
truncate the stored evidence. Robot-side context queries expose the same Tool.

Explicit world queries prefer complete values when they fit the read budget.
Repeated fields can use reversible `entity_encoding="table-v1"`: combine
`entity_table.shared`, the corresponding `columns`/`rows`, and each row's
`extras`. Missing values remain missing; null, false, zero and empty strings
remain distinct. The accompanying `entities` are convenient headers. When full
details do not fit, headers carry `detail_ref` and `available_fields` instead of
silently making the omitted attributes inaccessible. `details_complete=false`
marks that directory projection; original events are unchanged.

`read_world_memory_evidence` follows a `detail_ref`. It requires `snapshot_id`
and exactly one `entity_id` or `event_id`. Optional `field` is an exact JSON
pointer (for example `/attributes/0/description`); an empty pointer selects the
complete record. The result's `text` is either the original string or canonical
JSON, with `encoding`, source/field SHA256, character offsets and `next_read`.
Concatenating consecutive text chunks recovers the selected value without a
model summary. `record_complete` applies only to complete root-record delivery;
a complete selected field is not a complete record. Returned evidence still
passes normal secret redaction. Event reads admit supporting Observation,
entity-mention and resolution lineage, never private task commands/plans/chat
or arbitrary filesystem paths. Every read rechecks principal, runtime, world,
restricted access and source mission lifecycle.

`snapshot_id` binds the authorized filters to an immutable, hash-verified prefix
of matching world/runtime Observation, mention and resolution events. Unrelated
task logs are filtered before event hydration and do not enter this snapshot.
Follow `next_query` to enumerate that snapshot; new arrivals
do not shift offsets. `next_offset` advances by the number of returned records,
not the requested `limit`. `resume_query` and `resume_read` identify the first
unread range if earlier ranges were skipped or a job stopped. Snapshot
descriptors and delivered ranges are a rebuildable cache in the evidence
file's sibling `*.reads.sqlite3`; source payloads are not copied into that
cache. It retains up to 128 snapshots; one snapshot admits at most 200,000
matching source events. Exceeding that scan bound is an explicit error, never a
false complete result. A pruned descriptor, changed source prefix, changed
projection/freshness policy, or changed visibility produces an explicit requery
error. Restarting a
Gateway alone preserves valid continuation. Snapshot cursors grant no access
outside the current permission checks.

Completeness has separate meanings:

- `structured_scan` deterministically checks every authorized matching entity
  in the snapshot for the named structured properties (record count and
  presence/absence of a historical pose). It is not a semantic scene audit or
  a count of distinct physical objects.
- `catalog_coverage` and `field_coverage` track actual host-returned ranges,
  including gaps. They do not assert that the model received, understood or
  retained every value.
- Context manifests record model admission/omission separately.
  `memory_read_index` preserves snapshot/recovery entry points when older pages
  leave the working context; evicted evidence may be read again. Repeating a
  page still present in context is rejected without I/O.

The default facade response budget is 5,500 JSON characters. Mission planning
coordinates page/detail sizes with the existing model token manager: larger
models can use up to 64,000 characters per item and 256,000 dynamic characters;
small models retain conservative bounds and smaller exact-read chunks. Exact
token admission still uses the configured counter and its reported precision,
with unchanged output/safety reserves. Explicit custom assembler bounds remain
authoritative. These are resource caps with recoverable original references,
not a guarantee that arbitrary data fits one prompt or that model inference is
perfect. Empty poses cannot be replaced with robot poses. Memory IDs identify
records, not verified cross-frame physical identities.

All shared poses are historical, even if their freshness label is `fresh`.
They cannot authorize motion or bypass current sensing, target binding, sealed
plan confirmation, or SafetyGate. Name matches and reused robot-local tracker
IDs do not automatically merge identities across tasks; conservative duplicate
cards are preferable to silently conflating two people or hazards.

Configure the mode-specific example TOML's `[world_memory]` identity once, and
keep it active during normal use. Both hosts must be reloaded for future writes
and reads to use it. A nonempty but incomplete/invalid table fails validation.
For legacy compatibility an absent/empty identity remains task-local, but
Mission and Robot startup explicitly warn that world sharing is unavailable and
new events will be unscoped. Explicit `enabled=false` is reserved for diagnostics
or control experiments and has the same warning; enabling it later does not
retroactively attribute those events. Generated simulation setup profiles bind
the known bundle identity and use its immutable digest for the map revision;
different scenes still need distinct environment IDs. Real site identifiers
must be supplied by the deployment owner, never activated as placeholders.
Imported events retain their source scope; an unscoped legacy event is **not** relabeled merely
because the receiving host has a configured world. Any migration of old site
records requires explicit world attribution and a separate reviewed operation.
No migration is performed by this change. The projection currently uses the
local evidence store with snapshot-token caching; it is not a new global vector
index or a learned cross-task identity resolver.

#### Unified original-source access across context sections

The three trust layers are unchanged: current authoritative facts and execution
continuity remain mandatory, while conversations, historical task evidence,
retrieved records, corrections and knowledge are advisory. Their **read
mechanism**, not their permissions or physical authority, is now shared.

Production Mission and Robot context bindings expose the atomic read-only
`read_context_source` Tool. Parameters are an opaque `source_ref`, optional JSON
pointer `field` (empty means the entire record), and character `offset`.
The caller, conversation/task, runtime/world identity, grants and response
budget are host-bound, never model arguments. Existing world Tools remain
compatible and use the same `bounded_evidence_read` implementation; this does
not expose private records through the world reader.

Sources are retained before prompt projections. Short content stays intact
when it fits; long content becomes a marked navigation view with an exact
original reference. A small `context_source_index` points to the complete
**current candidate set**, including candidates removed by later character,
count or token limits. It is not a claim to list all records in a corpus.
Original strings/JSON fields can be recovered with `next_read`/`resume_read`,
source/field hashes and the same field/range coverage used for world evidence.
Field-name lists are bounded metadata; omitted names remain in the root JSON.

Specific adapters retain their own boundaries:

- Conversation originals remain operator+conversation scoped. The recent tail
  and chronological message replay remain bounded; a long message's excerpt
  no longer has to be its only accessible representation. Answered question
  previews stay out of the physical-task catalog but do not revoke already
  authorized source references in that conversation.
- Task-history pages retain links to full locally available command, plan,
  observation and execution records before visual cards or excerpts are made.
  Existing participant-only authenticated Robot memory synchronization is
  unchanged. Restricted, unlinked, wrong-runtime or non-operational task
  sources remain unavailable; old evidence never becomes current state.
- Shared-world projections retain world-snapshot authorization rather than
  requiring private source-task history grants. Cached world projections and
  embedded world Tool receipts revalidate that snapshot on every expansion;
  source removal, lifecycle/visibility changes or policy changes fail closed.
- Retrieved memory IDs resolve back to canonical original records, including
  provenance. Approved reusable knowledge is checked again by ID on every
  read; revocation also invalidates derived excerpts and catalogs.
- Source-aware external RAG retains the complete **admitted chunk record** and
  its metadata, not just the former 1,800-character excerpt. This neither
  grants arbitrary file/URL reads nor promises the complete parent document,
  unreturned chunks, or current physical facts.
- Robot query/history evidence uses the same original-reader mechanism, bound
  to its robot/task/contract/runtime-world scope. Current execution receipts
  and task constraints are never replaced by advisory source references.
- Final reports keep terminal task/status facts mandatory and make bulky trace
  details exactly readable. Reports remain downstream of execution and cannot
  change outcomes or dispatch physical Tools.

Source-aware fitting no longer invokes whitelist summaries merely because a
section contains more than four records. It first tries intact content, then
source-linked views when necessary. Beneficial reversible world table packing
remains available. Whole-request model-token fitting includes messages and
Tool schemas, reserves final manifest overhead, and never silently truncates
critical layers. Low-level callers that deliberately omit the new source
binding retain legacy compaction compatibility; `StructuredSemanticCompactor`
is still an explicit derived-summary utility, not a substitute for originals.

Some RAG/Tool backends have no durable get-by-ID API. Their admitted sanitized
originals are therefore retained once by content-derived reference in a
rebuildable `*.sources.sqlite3` cache (not merged into shared-world memory).
Files are owner-only and symlink cache targets are refused. Each reference is
principal-bound and hash-verified; access checks follow dependency references
so a cached excerpt cannot bypass a revoked parent. Defaults retain up to
2,048 source snapshots, at most 16 MiB each, with bounded dependency validation.
Pruning, unavailable authority or resource limits produce explicit errors
requiring a new source query; retained canonical source stores are not deleted.
Ephemeral callers without a configured store have process-local references.
Secret/action-grant/private-reasoning redaction is intentional and remains
part of the source-read contract.

Mission source reads share its existing eight charged memory reads and up to
64 audited progress credits. Robot source progress has a separate default
64-read allowance; ordinary iterations, physical executions, other Tool/query
limits, cancellation and task deadlines are not increased. Source counters
survive checkpoint restart; new checkpoints also bind runtime/world source
scope. Legacy standalone plan/report expansion is bounded by 64 progress reads,
eight charged repeats/errors, a 60-second read phase and one no-read finishing
attempt. Output reserves remain Mission 3,072 and Robot 2,048 tokens.

Coverage means host delivery, not guaranteed model admission or understanding.
Source references can remain stable across questions within the same authorized
scope, but delivery ranges and progress credits are keyed by a host-bound read
job. A new question receives fresh coverage; resuming the same checkpoint keeps
its existing ranges and counters. Re-reading an old source in a new question
therefore does not consume ordinary retries simply because another question
already delivered those bytes.
These changes improve engineering recoverability and auditability; they do not
prove exhaustive semantic recall, physical identity/localization, online model
quality, or a publication-level new memory method. The reused OpenClaw shapes
are exact `memory_get`, scoped `sessions_history`, and full-output references
when reducing a Tool result's prompt view.

#### Task-local compatibility APIs

`EntityMemoryTools` exposes four read-only functions: entity query, entity
detail, supporting Observation lookup, and exact co-observation lookup. The
mission-level `MissionMemoryTools` additionally exposes a bounded identity-
proposal report. The caller binds `mission_id`; the LLM cannot select another
mission in tool arguments. Results are bounded and carry `advisory_only=true`
because stale or contradictory memory must not replace current sensing or
SafetyGate decisions.

The robot-local LLM may perform at most one entity-memory tool round before it
must return an action plan. A round cannot mix memory queries with action skill
calls. The second provider call receives action tools only, and the resulting
plan still passes `RobotAgentPolicy`, normal skill validation, and SafetyGate.

The Robot Gateway exposes the same facade through `GET /entity-memory/tools`
and `POST /entity-memory/tools/call`; both require `state.read` scope. This is a
query boundary only and does not expose entity resolution or robot actuation.

### Structured Entity Extraction

`EntityExtractionPipeline` automatically processes each Observation persisted
by `RobotMemoryRecorder`. The default extractor accepts only an explicit
`payload.entities` array. The normative producer contract, field semantics,
invalid examples, and adapter guidance are documented in
[`payload-entities-schema.md`](payload-entities-schema.md).

Example:

```json
{
  "entities": [
    {
      "name": "victim-track-7",
      "entity_kind": "victim",
      "confidence": 0.87,
      "source_track_namespace": "thermal-camera-1",
      "source_track_id": "7",
      "pose": {
        "frame_id": "building-map",
        "x": 12.4,
        "y": 6.8,
        "floor": "2",
        "uncertainty_radius_m": 1.5
      },
      "attributes": {"detector_class": "person"}
    }
  ]
}
```

Every item requires an explicit name, FireClaw entity kind, and confidence.
Entity pose is optional but must be independently supplied in the entity item;
the extractor never treats the observing robot's pose as the object's pose.
Tracking requires both a namespace and ID. Invalid items are isolated and
reported while the original Observation remains persisted.

Each valid item receives a deterministic extraction key and mention event ID,
so replaying the same extractor over the same immutable Observation cannot add
another entity mention. The extractor protocol is replaceable, but natural
language/LLM extraction is not enabled by default. Any future model extractor
must preserve per-Observation attribution and pass through the same mention
validation and conservative resolver.

## Robot-To-Mission Evidence Reconciliation

FireClaw uses the existing hierarchical Gateway transport rather than an A2A
protocol. Each Robot Gateway remains local-first and exports immutable embodied
records through `GET /memory/replication`. The Mission Gateway pulls and
reconciles them through `POST /missions/{id}/memory/sync`, or on demand behind
the authenticated conversation's `read_task_history` Tool.

Every envelope contains stable source Store/robot identity, absolute source
sequence, source record ID, mission and runtime identity, event/relation kind,
the original immutable record, and a canonical SHA-256 checksum.

The destination keeps original event IDs so entity mention payload references,
`derived_from`, and graph relation endpoints remain valid. Replication identity
is `(source_store_id, source_record_id)` and is stored in a separate append-only
reconciliation log. Identical retransmission is a duplicate. A changed checksum
for the same origin or a destination ID collision with different content is
quarantined and never overwrites evidence.

Relations are imported only after both endpoint events exist. Out-of-order
relations remain pending and are retried after later event imports; no
placeholder event or fabricated graph edge is created.

Cursors are scoped by `(source_store_id, mission_id, runtime_mode)`. One robot
Store can interleave multiple missions, so a global robot cursor would skip old
records for a mission synchronized later. Batch limits are bounded, backward or
non-progressing cursors are rejected, and runtime modes cannot cross streams.

This is a bounded pull operation, not a fleet-wide background scheduler.
Production deployment still requires TLS/mTLS, provisioned device credentials,
and appropriate peer policies. Cross-robot entity merge remains conservative.

### On-demand historical evidence

`read_task_history` validates the authenticated operator, conversation link,
`mission.read`, runtime and operational lifecycle before any Robot fetch.
It discovers participants from host-recorded plans, task lineage and evidence;
the model cannot supply robot endpoints, permissions or replication cursors.
Each deliberation synchronizes a selected task once (up to four participants,
four 200-record batches per participant, a 12-second admission window and at
most five seconds of network I/O budget per participant). Existing incremental
checkpoints are reused. A new question can fetch later-completed observations.
Automatic recent-context assembly and the task-candidate catalog stay local:
they never poll robots. All signature and reconciliation checks remain active.
Transport timeouts are I/O limits, not a strict end-to-end CPU/wall-clock bound.

Tool views are `all` (ordinary chronological task evidence), `observations`
(sensor/perception records), and `visual` (only records containing image
references, with analyses/failures before raw frame receipts). Pages retain the
existing eight-record/approximately 5,500-character bound and `next_offset`.
In `visual`, a capture receipt is folded into its analysis only when an explicit
source reference or matching image hash, capture time and robot proves the link.
Unanalysed captures and failed analyses remain visible. `visual_counts` reports
successful/failed analyses, captured frames and folded/unanalysed receipts
separately; `observation_counts` still counts the original visible records.
Observation cards preserve capture time, source Mission/robot, record ID,
provenance, world scope, analysis/failure status and image hash/reference before
projecting entity details. Original events are not rewritten. Explicit query
results have context priority over automatic chat/entity history, but remain
budgeted advisory evidence, never current physical authority. Repeated identical
page reads receive no-progress feedback rather than causing more Robot I/O.

History, shared-world entity queries and exact evidence reads share one
independent default allowance of eight ordinary queries, including rejected or
repeated requests. The compatibility field name is `max_history_queries`.
Successful new pages/fields in a known snapshot can additionally use up to 64
read continuations (`max_memory_continuations`); repeats and rehydration do not
earn continuation credit. These memory reads do not consume the
four-operation physical-planning allowance or current-state observation quota.
After the memory allowance is spent, one final turn exposes only
`answer_operator`; the host also refuses any other decision in that turn.
The shared deadline and cancellation checks still apply, and checkpoint resume
restores ordinary/continuation/planning budgets from audited attempts. Exhaustion
preserves snapshot/recovery references in the bounded evidence receipt. This
follows OpenClaw's bounded
settled-tool finalization pattern with a robotics-specific no-action boundary.
The same isolated answer turn is available before query exhaustion when a
memory-only run already has settled history/entity evidence but the next model response is
truncated or has invalid Tool arguments. This continuation is recorded as the
host-only `finalize_history` operation and survives checkpoint resume. It cannot
repeat reads or submit physical actions. A second output failure returns the
host evidence receipt without another continuation. Authentication, network,
rate-limit or context failures use the receipt directly, without provider retry;
explicit safety escalation and non-memory planning failures remain failures.
If finalization fails, or a memory-only run reaches its deadline/context limit,
the host returns a bounded, explicitly incomplete evidence receipt with task,
time and image references where available. It does not invent unread scenes,
claim a complete summary, or call the model again beyond the deadline.
The receipt also handles entity-only and mixed reads, preserving unknown
positions and warning about unread pages instead of inferring absent evidence
or confirmed object identity.

Provider HTTP success does not imply complete generation: `length` in either
the standard or native finish reason is rejected as
`provider_response_truncated`. Invalid outer JSON, response structure and Tool
arguments are distinguished without echoing the raw body, private reasoning or
unfinished arguments. Only safe status/model/finish/usage metadata is audited;
partial Tool calls are never repaired into executable calls.

Responses expose synchronization status (`synced`, `partial`, `unavailable`,
`not_configured` or `not_applicable`) separately from local paging/completeness.
Unavailable, unauthorized or untransferred evidence is not proof that no action
or observation occurred. Retrieval does not move, recapture, re-run a VLM,
refresh a live task trace, or transfer image bytes; image references remain
Robot-owned evidence, not an assertion that the files exist on Mission's host.

## Integration Rules

1. Instantiate one `EmbodiedMemoryProducer` per runtime boundary with a stable
   `producer_type` and `producer_id`.
2. Preserve actual occurrence time in `observed_at`; `created_at` is persistence
   time and may differ.
3. Use `derived_from` for summaries and for runtime reports that aggregate
   lower-level evidence. Add graph relations separately for traversal semantics.
4. Do not put credentials, raw operator PII, or private deployment addresses in
   provenance identifiers.
5. A rejected production-policy check must happen before JSONL append.
6. Simulation, replay, and real events remain isolated by `runtime_mode`.

## Runtime Graph Semantics

FireClaw follows eMEM's explicit directed-edge shape, but extends the graph for
robot safety evidence. Runtime code must carry event IDs through the active
call/task context; it must never discover a parent by querying the globally
latest record because concurrent robot tasks can interleave.

The implemented edge directions are:

| Source | Relation | Target |
|---|---|---|
| plan | `caused_by` | operator command |
| subtask | `subtask_of` | mission plan |
| dispatch/mission outcome | `caused_by` | subtask or plan |
| body/environment/sensor observation | `supports` | safety decision |
| later skill lifecycle event | `follows` | prior safety/skill event |

Mission control and robot gateways may use separate append-only stores. A
`MemoryLineage` field therefore carries command/plan/subtask IDs with the
structured task for later reconciliation. Those external IDs are not inserted
as local relation endpoints: local edges still require both endpoint events to
exist in the same store, mission, and runtime mode. This preserves audit
integrity instead of creating dangling or cross-mode edges.

## Working Memory

`EmbodiedWorkingMemory` adapts eMEM's bounded recent-observation queue to a
safety-critical write-through model:

1. The producer validates and appends the event to JSONL first.
2. Only the successfully persisted event is projected into the in-process
   deque.
3. Projection failure never rolls back or hides authoritative evidence.

Snapshots require an explicit `runtime_mode` and `mission_id`, can be narrowed
to a robot/subtask, and default to excluding `restricted` events. Event-type
freshness limits are stricter for body state and observations than for task
context. Future timestamps beyond a small clock-skew allowance are stale rather
than trusted. Replay callers must pass the replay reference timestamp when
historical freshness semantics are required.

Mission planning may consume fresh, non-restricted working-memory records as
short-horizon context. SafetyGate does not authorize physical action from this
cache: it continues to evaluate directly acquired robot/environment state and
sensor policy. The queue is bounded by event count and serialized event size,
is safe to discard, and is never a second evidence store.

## Consolidation

`FireClawConsolidationEngine` retains eMEM's Episode/Gist graph shape while
preserving FireClaw's append-only incident evidence:

- raw events are grouped by `(robot_id, subtask_id)` and bounded temporal gaps;
- every source event points `belongs_to` its derived Episode;
- every Gist points `summarizes` to every exact source event;
- each ordered Episode source set, Gist supporting-evidence set, and
  consolidation profile has a deterministic consolidation job identity;
- job transitions (`pending`, `running`, `failed`, `completed`) and per-artifact
  checkpoints are persisted in a separate append-only
  `<evidence>.consolidation-jobs.jsonl` journal;
- Episode, Gist, and newly repaired relation IDs are deterministic, so a retry
  verifies or fills the same artifacts instead of creating replacements;
- recovery checks actual evidence and graph relations rather than trusting a
  checkpoint alone, covering a crash after an append but before its checkpoint;
- legacy partial Episode/Gist output is adopted when its exact ordered source
  IDs are unambiguous; multiple existing artifacts for the same source set are
  reported as a conflict rather than selected silently;
- restricted source data makes the derived Episode/Gist restricted;
- all safety decisions and operator-correction IDs remain explicit in the Gist,
  and conflicting decision statuses are flagged;
- positioned evidence is partitioned by exact `(frame_id, floor)` and then
  clustered using source uncertainty radii plus a configured margin; each Gist
  retains conservative envelope geometry instead of eMEM's unqualified mean
  position;
- observations are grouped into explicit evidence layers using `layer_name`,
  `observation_kind`, sensor identity, or source type without parsing free text;
- cross-robot agreement/contradiction analysis compares only structured
  SafetyGate decisions, `safety_assertions`, positive hazards, and per-floor
  victim counts inside a bounded time/spatial scope;
- coordinates are compared across robots only when both source payloads declare
  `spatial_frame_scope="mission"`; same-named robot-local `base_link` or `odom`
  frames are not assumed to be aligned;
- structured cross-robot assessments retain exact robot/event IDs, are
  `advisory_only`, and require current-state revalidation;
- Gist summarization uses a replaceable summarizer with an explicit `method_id`;
  summary provenance states `derived_summary` and `not_sensor_fact`, and
  different summarizer versions may coexist over the same source evidence;
- an Episode remains scoped to one robot execution, while a Gist may list
  additional cross-robot `supporting_event_ids`; every supporting event is part
  of the Gist's `derived_from` provenance and receives a `summarizes` edge;
- newly synchronized supporting evidence creates a new immutable Gist revision
  under the same Episode instead of mutating an earlier assessment;
- no source event is deleted, demoted, text-stripped, or replaced by a summary.

Sensor/perception producers may provide explicit assertions in this optional
shape:

```json
{
  "spatial_frame_scope": "mission",
  "safety_assertions": [
    {
      "subject": "zone-2-east",
      "predicate": "smoke_state",
      "value": "dense",
      "scope": {"floor": "2", "zone": "east"}
    }
  ]
}
```

Malformed assertions are ignored by consolidation and remain available as raw
evidence. Absence of a hazard is never inferred from an omitted assertion.

Lesson creation is a separate explicit operation requiring at least two Gists,
a method identity, and confidence. Lessons are persisted with
`advisory_only=true` and `requires_runtime_revalidation=true`; they cannot serve
as authority for physical action without current SafetyGate validation.

## Unified Mission Memory Facade And Agent Tools

`MissionMemoryFacade` is the single mission-level read boundary over the
append-only embodied Store, the recent Working Memory projection, Episode/Gist
artifacts, reconciled Entity Memory, and registered robot state. The Mission
Coordinator does not receive a SQLite connection or choose a Store path. Every call receives
a server-created `MemoryAccessContext` containing `mission_id`, `runtime_mode`,
requester identity, and granted scopes; none of these isolation fields appear in
the LLM tool arguments.

`MissionMemoryTools` exposes eleven read-only operations:

- current mission context;
- Episode summary with Gist revisions;
- structured and exact spatial Gist filtering;
- exact temporal query;
- frame-explicit spatial query;
- unified nearest Observation/Gist/Entity query;
- Entity query;
- bounded cross-robot Entity identity proposal report;
- exact entity location;
- robot registry/body-state status;
- operator-approved reusable firefighting knowledge using exact type/tag filters.

The Gist query is deliberately structured-only while semantic RAG remains
deferred. Entity location accepts an exact entity ID or normalized name and
never calculates a location from free text. Spatial reads require a `frame_id`,
bound the radius, include source uncertainty, and also inspect the conservative
`spatial_geometries` envelopes on multi-area Gists.

Exact spatial reads use the same geometry contract for area and nearest-neighbor
queries. A positioned event or Entity is a point plus
`uncertainty_radius_m`. A Gist may contain several conservative geometries, each
scoped to an exact `(frame_id, floor)`; the closest matching geometry is used
without fabricating a centroid across floors, frames, or disconnected areas.
When all source positions have `z`, Gist vertical bounds also include their
positional uncertainty. A three-dimensional query excludes records whose
vertical position is unknown.

Results retain `distance_m` as center distance and add
`distance_to_uncertainty_m`, the minimum possible distance to the conservative
uncertainty region. Intersection and nearest ranking use the latter. Both
values, the matched geometry, source evidence IDs, freshness, and revalidation
flags are returned so a planner cannot mistake the center of a large Gist area
for an observed target position. `query_mission_memory_nearest` can restrict the
scan to Observation, Gist, or Entity records and can filter Entity kinds and
statuses, allowing queries such as nearest exit, hazard, or victim candidate
without semantic retrieval.

The current implementation performs a deterministic exact scan over the active,
mission/runtime-isolated records and projected Entities. Query distance and
result count are bounded. This is intentionally the correctness baseline before
an R*Tree projection: any future spatial index must preserve uncertainty-region
intersection, multi-geometry Gists, sensitivity omission, and deterministic
ordering exactly. The implemented SQLite schema, lifecycle, fallback, candidate
hydration, and equivalence contract are specified in
[`spatial-rtree-projection-design.md`](spatial-rtree-projection-design.md).

All responses carry source evidence IDs and a common safety envelope. Memory is
always `advisory_only`; `can_authorize_action` is always false; stale, derived,
or explicitly flagged claims require current-state revalidation and must still
pass live sensors and SafetyGate. Query limits are bounded. Restricted records
are omitted unless the server grants `memory.restricted.read` or `admin`, and
the response reports how many records were omitted without exposing them.

Mission Gateway publishes the schemas at
`GET /missions/{id}/memory/tools` and executes a call at
`POST /missions/{id}/memory/tools/call`, both under `state.read`. The URL binds
the mission; request bodies contain only `{name, arguments}`. The Gateway also
binds requester/scopes from trusted headers before dispatch. The Mission Agent
uses the same facade for its planning context, so internal planning and external
tool calls follow one freshness, sensitivity, provenance, and safety policy.

This mirrors eMEM's high-level `SpatioTemporalMemory` plus `MemoryTools` split
and reviews its `Store.spatial_query`, `Store.spatial_nearest`, and
`Store.search_gists_by_area` shapes, but replaces unscoped coordinates, Gist
center-only area matching, free semantic location, formatted text-only returns,
and direct Store exposure with typed evidence and firefighting safety controls.
The local OpenClaw reference and configured CodeGraph service were unavailable
during this implementation, so its session/tool analogue still requires a
future upstream comparison.

## Mission-Scoped Memory Lifecycle

FireClaw separates three kinds of persistence instead of treating every past
incident as lifelong Agent context:

1. `Mission Memory` is operational evidence for exactly one `mission_id`. A new
   incident starts with an empty mission scope, even when older local archives
   exist.
2. `Audit Memory` is a sealed post-incident record. It is readable only through
   audit APIs and can never be returned by decision-facing Agent tools.
3. `Reusable Knowledge` contains only explicitly approved procedures, safety
   rules, skills, failure modes, capability constraints, or operator
   preferences. It may cross missions but remains advisory and must be checked
   against current sensors and SafetyGate.

`MissionMemoryLifecycleStore` persists `active -> audit_only -> deleted`
transitions in `memory-lifecycle.jsonl`. A mission may be archived only after a
terminal mission status. Archiving first creates a per-mission local audit
bundle with a canonical `SHA-256` content digest and sensitivity counts, then
removes that mission from the hot JSONL store and rebuildable SQLite projection.
All lifecycle artifacts remain under the configured local data directory, and
there is no automatic time-based expiry; audit evidence remains until an
authorized person explicitly deletes it after review.
If a crash occurs after the transition but before hot-store cleanup, retry
verifies the archive and completes cleanup. Once `audit_only`, new evidence,
robot synchronization writes, and all decision-facing memory tools fail closed.

Audit reads require `memory.audit.read`. Secret-shaped values are redacted on
output, and `restricted` records additionally require `memory.restricted.read`
or `admin`; omission counts are returned. Archiving requires
`memory.lifecycle.manage`. Deletion requires `memory.delete`, an explicit
reason, and a confirmation string exactly matching `mission_id`. Deletion
removes the audit bundle while preserving a content-free tombstone containing
who deleted it, when, why, the prior record count, and the former bundle digest.
The deleted evidence is not recoverable through FireClaw.

Reusable knowledge is never promoted automatically from an Episode, Gist, or
Lesson. `memory.knowledge.approve` is required to approve or revoke it, and all
source event IDs must exist in the active or audit evidence for one source
mission. Approved records are stored in `reusable-knowledge.jsonl`; revoked
records remain in that append-only approval history but are excluded from Agent
queries. Knowledge is runtime-scoped by default, so simulation-approved
knowledge cannot enter real-robot context unless its approval explicitly lists
`real` as an applicable runtime. This preserves evidence lineage without allowing site-specific
environment memory to silently contaminate a later fireground.

Lifecycle and knowledge endpoints are:

- `GET /missions/{id}/memory/lifecycle`;
- `GET /missions/{id}/memory/audit`;
- `POST /missions/{id}/memory/archive`;
- `POST /missions/{id}/memory/delete`;
- `GET /memory/knowledge`;
- `POST /memory/knowledge/approve`;
- `POST /memory/knowledge/{id}/revoke`.

## Evaluation And Index Scaling

`embodied_memory_eval.py` evaluates the current SQLite baseline before changing
index architecture:

- retrieval mean precision/recall and false-retrieval rate;
- runtime-mode contamination count, which must remain zero;
- mean and p95 query latency;
- required event-type coverage for incident reconstruction;
- provenance coverage and critical graph-transition coverage;
- evidence/index artifact sizes.

The index-scaling assessment refuses to recommend a backend when volume or p95
measurements are missing. Initial review thresholds require both meaningful
scale and measured latency pressure: at least 10,000 embedded records plus
100 ms p95 for HNSW consideration, or at least 50,000 spatial records plus
100 ms p95 for R*Tree consideration. Crossing a threshold starts an engineering
evaluation; it does not waive JSONL authority, runtime isolation, exact rebuild,
or result-equivalence requirements.

## Consolidation Boundaries And Watermarks

Consolidation produces Episode and Gist summaries from authoritative embodied
events. To prevent overlapping source sets across successive consolidations, the
system uses closed sequence-based boundaries with durable watermarks.

### Boundary Identity

A `ConsolidationBoundary` identifies a closed range of evidence:

| Field | Meaning |
|---|---|
| `mission_id` | Mission owning the evidence |
| `runtime_mode` | `real` or `simulation` |
| `robot_id` | Robot whose evidence is being consolidated |
| `subtask_id` | Subtask context (optional) |
| `terminal_event_id` | Event that triggered the boundary |
| `terminal_status` | Terminal status value |
| `after_sequence` | Exclusive lower bound (1-based absolute position) |
| `through_sequence` | Inclusive upper bound |

The boundary ID is a deterministic SHA-256 hash of these fields, ensuring
idempotency: the same terminal event always produces the same boundary.

### Watermarks

`ConsolidationWatermark` tracks the highest completed `through_sequence` for
each `(mission_id, runtime_mode, robot_id)` triple. Watermarks are:

- **monotonic**: completed watermarks never move backwards;
- **durable**: persisted in a JSONL state journal with fsync;
- **used for source selection**: only events with sequence > watermark are
  eligible for the next boundary.

### State Journal

`<evidence>.consolidation-state.jsonl` records boundary state transitions:

```
{"boundary_id": "...", "status": "queued", "timestamp": "..."}
{"boundary_id": "...", "status": "running", "timestamp": "..."}
{"boundary_id": "...", "status": "completed", "through_sequence": 15, "timestamp": "..."}
```

Boundaries without a state entry are treated as "queued" in `pending_boundaries()`.

## Coordinator Lifecycle And Crash Recovery

`MemoryConsolidationCoordinator` owns the consolidation worker thread and
cross-process lease.

### Lifecycle

1. `recover()`: replays the state journal, resets "running" boundaries to
   "queued" (crash recovery).
2. `start()`: spawns a daemon worker thread.
3. Worker loop: waits on stop event, calls `run_pending_once()` bounded by
   `max_boundaries`.
4. `stop()`: sets stop event, joins worker thread with timeout.

### Cross-Process Lease

`fcntl.flock(fd, LOCK_EX | LOCK_NB)` provides kernel-managed exclusive locking:

- lock is automatically released on process exit (including crashes);
- lock file contains content-free metadata (PID, start time) only;
- `_LeaseBusyError` signals contention; boundary stays queued for retry.

### Source Selection

Only terminal subtask/mission statuses create boundaries:
`succeeded`, `failed`, `cancelled`, `completed`, `block`, `denied`, `lost`.

Non-terminal statuses (`running`, `cancel_requested`) are ignored.

## Startup Hydration

`EmbodiedWorkingMemory.hydrate_recent()` restores a bounded projection of
recent events after restart without writing authority records.

### Selection Rules

- only missions currently `created` or `running`;
- exact configured runtime mode;
- only events fresh under per-type freshness rules;
- future timestamps beyond allowed skew are excluded;
- deterministic ordering by `(observed_at, event_id)`;
- fair per-mission quota before remaining capacity is filled by recency;
- total admitted bytes and events bounded by working-memory limits.

### Hydration Report

`WorkingMemoryHydrationReport` provides content-free diagnostics:

| Field | Meaning |
|---|---|
| `considered` | Events examined |
| `selected` | Events passing all filters |
| `added` | Events actually admitted |
| `stale` | Events excluded by freshness |
| `wrong_scope` | Events excluded by mission/runtime |
| `oversized` | Events excluded by capacity |

Hydration failure degrades to an empty projection and does not prevent the
Gateway from starting.

## Replication Policy And Authentication

### Policy Model

`ReplicationPeerPolicy` binds a peer identity to allowed evidence:

| Field | Meaning |
|---|---|
| `policy_id` | Stable policy identifier |
| `peer_id` | Verified peer identity (from credentials, not caller header) |
| `allowed_robot_ids` | Robots whose evidence may be exported |
| `allowed_runtime_modes` | Runtime modes allowed for export |
| `allowed_sensitivities` | Sensitivity levels allowed for export |

Export admission:
- mission and runtime match the request;
- source robot is allowed by policy;
- event sensitivity is explicitly allowed;
- relations exported only when both endpoint events are exportable;
- cursor advances over omitted records.

### HMAC Authentication

`ReplicationKeyProvider` supplies pairwise HMAC-SHA256 keys. Production
configuration injects keys; no default secrets exist.

Requests and batches carry `ReplicationAuthMetadata`:

| Field | Meaning |
|---|---|
| `protocol_version` | Must be 2 |
| `peer_id` | Verified peer identity |
| `key_id` | Key identifier |
| `issued_at` | ISO timestamp |
| `nonce` | Unique per request |
| `body_digest` | SHA-256 of canonical body/batch |
| `signature` | HMAC-SHA256 of canonical signing data |

Verification uses `hmac.compare_digest()`, bounded clock skew (default 300s),
and a bounded nonce replay cache.

### Protocol Version

- v2: carries policy/auth metadata and omission diagnostics.
- v1: parsing available only when `allow_legacy_unsigned=True` (simulation).
- Normal real-runtime assembly never enables legacy mode.

### HTTPS Requirement

For `runtime_mode="real"`:
- client refuses non-HTTPS robot endpoints before network I/O;
- missing key or peer policy fails closed;
- unsigned legacy batches are rejected.

Simulation tests may explicitly allow HTTP and unsigned fixtures. There is no
silent insecure fallback.

### Limitation

HMAC proves possession of a configured pairwise secret; it is not a substitute
for transport encryption or third-party-verifiable signatures. For stronger
authentication, integrate with a PKI or mTLS layer.

### Startup configuration

The shared `[memory_replication]` table now wires the existing signer, peer
policies and key provider into both Gateways and the Mission's Robot client.
Only `standard` evidence in the configured runtime is exported by this loader;
restricted memory is not implicitly granted by replication.

```toml
[memory_replication]
mission_peer_id = "mission-gateway"
auto_create_local_keys = false

[[memory_replication.peers]]
peer_id = "mission-gateway"
key_id = "mission-v1"
key_env = "FIRECLAW_MEMORY_MISSION_KEY"

[[memory_replication.peers]]
peer_id = "robot-1"
key_id = "robot-1-v1"
key_env = "FIRECLAW_MEMORY_ROBOT_1_KEY"
```

Each peer uses a distinct key ID and at least 32 bytes of provisioned secret.
`key_file` can replace `key_env`; files must be owner-only regular files owned by
the running user. Keys and signatures never enter model context. No fixed secret
is embedded in examples. Real/remote deployments must provision keys and HTTPS
explicitly; automatic provisioning is rejected there.

The same-host simulation template instead specifies owner-only files under
the ignored `.fireclaw/replication/` directory and
`auto_create_local_keys = true`. First startup atomically creates independent
random keys without overwriting existing ones. This option requires simulation
and loopback listeners/Robot endpoints. Reopening the operator CLI alone is not
enough after enabling it: restart Mission and Robot Gateways after current tasks
finish. ROS/Gazebo do not need to restart for this memory-path change.

The retrieval shape follows OpenClaw Memory Core's `tools.ts` and
`memory/manager.ts:search`: the host admits synchronization behind a bounded
memory read, retains citations, and reports unavailable evidence. FireClaw adds
signed robot/task/runtime policy boundaries; this is an engineering integration
repair, not a new learned memory or localization method.

## Content-Free Diagnostics

Status and log records never contain event payloads, secrets, signatures, or
raw exception messages. Exposed fields:

- pending/running/failed consolidation boundary counts;
- latest watermark per scope;
- last successful consolidation time;
- startup hydration selected/added/oversized/stale counts;
- replication authenticated peer and policy IDs;
- exported/imported/omitted/rejected/conflict counts;
- stable failure codes and exception class.

## OpenClaw Analogue Status

The local OpenClaw reference was inspected before the exact-read extension:
`extensions/memory-core/src/tools.ts:createMemoryGetTool` and
`tools.shared.ts:MemoryGetSchema` pair bounded exact source reads with explicit
continuation. The embedded runner's tool-result context guard/truncation code
also retains accessible original-output references when projecting prompt
content. FireClaw reuses that retrieval shape, adapted to trusted event/entity
IDs, world/runtime/access/lifecycle boundaries, hash-verified snapshots and
auditable delivery ranges. CodeGraph surfaced the Python boundaries; its
upstream TypeScript results were incomplete, so those known reference files
were inspected directly. This is an evidence-access engineering change, not a
new learned retrieval, localization or physical identity method.
