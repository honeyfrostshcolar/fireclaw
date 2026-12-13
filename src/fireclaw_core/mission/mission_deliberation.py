from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import time
from typing import Any, Callable, Protocol
from uuid import uuid4

from fireclaw_core.agent.bounded_loop import (
    AgentLoopLimits,
    AgentLoopResult,
    AgentLoopTransition,
    AgentLoopTurn,
    BoundedAgentLoop,
)
from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.approval.execution_authorization import (
    execution_action_hash,
)
from fireclaw_core.agent.loop_checkpoint import (
    AgentLoopCheckpoint,
    AgentLoopCheckpointStore,
    AgentLoopPendingOperation,
)
from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.mission.active_observation import (
    MissionObservationRequest,
    UNRESOLVED_BELIEF_STATUSES,
)
from fireclaw_core.mission.graph_proposal import (
    MissionGraphCompilationError,
    MissionGraphCompiler,
)
from fireclaw_core.mission.mission_plan_validator import MissionPlanValidator
from fireclaw_core.mission.plan_artifact import (
    command_has_relative_pose_reference,
)
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlannerContext,
    MissionPlanningResult,
)
from fireclaw_core.mission.planning_context import (
    MissionPlanningContextAssembler,
    MissionPlanningContextAssemblyError,
    MissionPlanningContextEnvelope,
    MissionPlanningContextManifest,
)
from fireclaw_core.mission.mission_state import (
    MissionStateSnapshot,
    MissionStateSnapshotValidator,
)
from fireclaw_core.mission.history_evidence import history_answer_fallback, world_entity_page, world_query_key
from fireclaw_core.mission.task_graph import (
    MissionTaskGraph,
    task_graph_from_mission_plan,
)


logger = logging.getLogger(__name__)

VALID_READ_KINDS = frozenset({
    "snapshot_metadata",
    "fleet_state",
    "robot_state",
    "task_state",
    "environment_facts",
    "environment_beliefs",
    "resource_reservations",
})
VALID_DELIBERATION_OPERATIONS = frozenset({
    "answer_operator",
    "inspect_history",
    "query_mission_memory",
    "query_world_entities",
    "read_world_evidence",
    "read_context_source",
    "inspect_state",
    "execute_agent_tool",
    "propose_plan",
    "request_observation",
    "request_clarification",
    "escalate",
})

# Only protocol/output failures get one isolated answer continuation. Network,
# authentication and context failures must not be retried through this path.
HISTORY_FINALIZATION_ERRORS = frozenset({
    "provider_response_truncated", "malformed_tool_arguments", "invalid_llm_decision",
})
HISTORY_PROVIDER_ERRORS = HISTORY_FINALIZATION_ERRORS | frozenset({
    "provider_response_invalid", "provider_api_error", "provider_error",
    "provider_timeout", "provider_fallback_exhausted", "context_budget_exceeded",
})
MEMORY_READ_OPERATIONS = frozenset({"inspect_history", "query_mission_memory", "query_world_entities", "read_world_evidence", "read_context_source"})
MEMORY_OBSERVATION_KINDS = frozenset({"task_history", "mission_memory_query", "shared_world_entities", "world_memory_evidence", "context_source"})


@dataclass(frozen=True)
class MissionDeliberationLimits:
    max_iterations: int = 4
    timeout_seconds: float = 5.0
    max_observations: int = 3
    max_agent_tool_executions: int = 3
    max_history_queries: int = 8  # Compatibility name: shared by history AND entity reads.
    max_memory_continuations: int = 64

    def __post_init__(self) -> None:
        if self.max_history_queries <= 0:
            raise ValueError("max_history_queries must be positive")
        if isinstance(self.max_memory_continuations, bool) or not isinstance(self.max_memory_continuations, int) or self.max_memory_continuations < 0:
            raise ValueError("max_memory_continuations must be a non-negative integer")
        if self.max_iterations <= 0:
            raise ValueError("max_iterations must be positive")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_observations < 0:
            raise ValueError("max_observations must be non-negative")
        if self.max_agent_tool_executions < 0:
            raise ValueError(
                "max_agent_tool_executions must be non-negative"
            )


@dataclass(frozen=True)
class MissionStateReadRequest:
    kind: str
    subject_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"kind": self.kind}
        if self.subject_id is not None:
            result["subject_id"] = self.subject_id
        return result


@dataclass(frozen=True)
class MissionStateObservation:
    kind: str
    data: dict[str, Any]
    iteration: int
    subject_id: str | None = None
    authoritative: bool = True

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "kind": self.kind,
            "iteration": self.iteration,
            "data": dict(self.data),
            "authoritative": self.authoritative,
        }
        if self.subject_id is not None:
            result["subject_id"] = self.subject_id
        if not self.authoritative and self.data.get("snapshot_id"):
            reference = {key: self.data.get(key) for key in ("snapshot_id", "record_id", "field", "offset")}
            result["record_id"] = "memory:" + hashlib.sha256(json.dumps(
                {"kind": self.kind, **reference}, sort_keys=True,
            ).encode()).hexdigest()[:24]
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> MissionStateObservation:
        data = value.get("data")
        if not isinstance(data, dict):
            raise ValueError("Mission observation data must be an object")
        return cls(
            kind=str(value.get("kind") or ""),
            data=dict(data),
            iteration=int(value.get("iteration") or 0),
            subject_id=(
                value["subject_id"]
                if isinstance(value.get("subject_id"), str)
                else None
            ),
            authoritative=bool(value.get("authoritative", True)),
        )


@dataclass(frozen=True)
class MissionDeliberationRequest:
    mission_id: str
    command: str
    state_snapshot: MissionStateSnapshot
    planner_context: MissionPlannerContext
    iteration: int
    observations: tuple[MissionStateObservation, ...] = ()
    validation_errors: tuple[str, ...] = ()
    last_planning_result: MissionPlanningResult | None = None
    plan_revision: int = 1
    supersedes_plan_id: str | None = None
    invalidation_evidence_ids: tuple[str, ...] = ()
    context_envelope: MissionPlanningContextEnvelope | None = None
    # Non-authoritative live progress hook.  It is intentionally excluded from
    # checkpoint serialization; the callback belongs to the current Gateway
    # request and must never become planner state.
    progress_sink: Callable[[str, dict[str, Any]], None] | None = None
    history_queries_remaining: int | None = None
    answer_only: bool = False
    memory_continuations_remaining: int = 0
    agent_tool_executions_remaining: int | None = None
    final_decision_only: bool = False


@dataclass(frozen=True)
class MissionDeliberationDecision:
    operation: str
    message: str
    planning_result: MissionPlanningResult | None = None
    read_request: MissionStateReadRequest | None = None
    observation_request: MissionObservationRequest | None = None
    tool_name: str | None = None
    tool_arguments: dict[str, Any] | None = None
    tool_effect: str | None = None
    reason_code: str | None = None
    context_manifest: MissionPlanningContextManifest | None = None
    history_mission_id: str | None = None
    history_offset: int = 0
    history_view: str = "all"
    world_query: dict[str, Any] | None = None
    source_query: dict[str, Any] | None = None
    memory_tool_name: str | None = None
    memory_query: dict[str, Any] | None = None

    @classmethod
    def query_memory(cls, tool_name: str, arguments: dict[str, Any]) -> MissionDeliberationDecision:
        return cls(
            operation="query_mission_memory",
            message=f"Read mission-scoped embodied memory via {tool_name}.",
            memory_tool_name=str(tool_name),
            memory_query=dict(arguments),
        )

    @classmethod
    def query_world(cls, arguments: dict[str, Any]) -> MissionDeliberationDecision:
        return cls(
            operation="query_world_entities",
            message="Read shared entity evidence in the host-bound world.",
            world_query=dict(arguments),
        )

    @classmethod
    def read_world(cls, arguments: dict[str, Any]) -> MissionDeliberationDecision:
        return cls(operation="read_world_evidence", message="Read exact historical world evidence.",
                   world_query=dict(arguments))

    @classmethod
    def read_source(cls, arguments: dict[str, Any]) -> MissionDeliberationDecision:
        return cls(operation="read_context_source", message="Read an authorized original context source.",
                   source_query=dict(arguments))

    @classmethod
    def answer(cls, message: str) -> MissionDeliberationDecision:
        return cls(
            operation="answer_operator",
            message=message,
            reason_code="operator_answer",
        )

    @classmethod
    def history(
        cls, mission_id: str | None = None, offset: int = 0, *, view: str = "all",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="inspect_history",
            message="Read linked historical task evidence.",
            history_mission_id=mission_id,
            history_offset=offset,
            history_view=view,
        )

    @classmethod
    def inspect(
        cls,
        kind: str,
        *,
        subject_id: str | None = None,
        message: str = "Inspect current mission state.",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="inspect_state",
            message=message,
            read_request=MissionStateReadRequest(kind=kind, subject_id=subject_id),
        )

    @classmethod
    def propose(
        cls,
        planning_result: MissionPlanningResult,
    ) -> MissionDeliberationDecision:
        return cls(
            operation="propose_plan",
            message=planning_result.message,
            planning_result=planning_result,
        )

    @classmethod
    def execute_tool(
        cls,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        tool_effect: str,
        message: str = "Execute an admitted Agent Tool.",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="execute_agent_tool",
            message=message,
            tool_name=tool_name,
            tool_arguments=dict(arguments),
            tool_effect=tool_effect,
        )

    @classmethod
    def observe(
        cls,
        observation_request: MissionObservationRequest,
        *,
        message: str = "Request an active robot observation.",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="request_observation",
            message=message,
            observation_request=observation_request,
        )

    @classmethod
    def clarify(
        cls,
        message: str,
        *,
        planning_result: MissionPlanningResult | None = None,
        reason_code: str = "operator_input_required",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="request_clarification",
            message=message,
            planning_result=planning_result,
            reason_code=reason_code,
        )

    @classmethod
    def escalate(
        cls,
        message: str,
        *,
        planning_result: MissionPlanningResult | None = None,
        reason_code: str = "operator_escalation_required",
    ) -> MissionDeliberationDecision:
        return cls(
            operation="escalate",
            message=message,
            planning_result=planning_result,
            reason_code=reason_code,
        )


class MissionDeliberationPolicy(Protocol):
    def decide(
        self,
        request: MissionDeliberationRequest,
    ) -> MissionDeliberationDecision:
        ...


class PlannerDeliberationPolicy:
    """Compatibility adapter for existing one-shot mission planners."""

    def __init__(self, planner: Any) -> None:
        self.planner = planner

    def decide(
        self,
        request: MissionDeliberationRequest,
    ) -> MissionDeliberationDecision:
        if request.validation_errors:
            prior_result = request.last_planning_result
            return MissionDeliberationDecision.escalate(
                "Mission planner proposal failed deterministic validation.",
                planning_result=(
                    replace(
                        prior_result,
                        status="blocked",
                        message="Mission planner proposal failed deterministic validation.",
                    )
                    if prior_result is not None
                    else MissionPlanningResult(
                        status="blocked",
                        message="Mission planner proposal failed deterministic validation.",
                    )
                ),
                reason_code="invalid_plan_proposal",
            )
        result = self.planner.plan(request.command, context=request.planner_context)
        if result.status == "planned" and (
            result.plan is not None or result.graph_proposal is not None
        ):
            return MissionDeliberationDecision.propose(result)
        if result.status == "clarify":
            return MissionDeliberationDecision.clarify(
                result.message,
                planning_result=result,
                reason_code="planner_clarification",
            )
        return MissionDeliberationDecision.escalate(
            result.message,
            planning_result=result,
            reason_code=f"planner_status:{result.status}",
        )


class MissionSnapshotReader:
    """Read-only query surface over one immutable mission snapshot."""

    def read(
        self,
        snapshot: MissionStateSnapshot,
        request: MissionStateReadRequest,
        *,
        iteration: int,
    ) -> MissionStateObservation:
        if request.kind not in VALID_READ_KINDS:
            raise ValueError(f"Unsupported mission state read kind: {request.kind}")
        if request.kind == "snapshot_metadata":
            data = {
                "snapshot_id": snapshot.snapshot_id,
                "mission_id": snapshot.mission_id,
                "version": snapshot.version,
                "captured_at": snapshot.captured_at,
                "previous_snapshot_id": snapshot.previous_snapshot_id,
                "evidence_ids": list(snapshot.evidence_ids),
                "belief_projection_version": snapshot.belief_projection_version,
                "environment_belief_summary": {
                    status: sum(
                        belief.status == status
                        for belief in snapshot.environment_beliefs
                    )
                    for status in (
                        "confirmed",
                        "uncertain",
                        "conflicted",
                        "stale",
                    )
                },
            }
        elif request.kind == "fleet_state":
            data = {"robots": [robot.to_dict() for robot in snapshot.robots]}
        elif request.kind == "robot_state":
            if not request.subject_id:
                raise ValueError("robot_state read requires subject_id")
            robot = next(
                (
                    item
                    for item in snapshot.robots
                    if item.robot_id == request.subject_id
                ),
                None,
            )
            data = {
                "found": robot is not None,
                "robot": robot.to_dict() if robot is not None else None,
            }
        elif request.kind == "task_state":
            tasks = snapshot.tasks
            if request.subject_id is not None:
                tasks = tuple(
                    task for task in tasks if task.task_id == request.subject_id
                )
            data = {"tasks": [task.to_dict() for task in tasks]}
        elif request.kind == "environment_facts":
            facts = snapshot.environment_facts
            if request.subject_id is not None:
                facts = tuple(
                    fact
                    for fact in facts
                    if fact.fact_id == request.subject_id
                    or fact.kind == request.subject_id
                )
            data = {"environment_facts": [fact.to_dict() for fact in facts]}
        elif request.kind == "environment_beliefs":
            beliefs = snapshot.environment_beliefs
            if request.subject_id is not None:
                beliefs = tuple(
                    belief
                    for belief in beliefs
                    if belief.belief_id == request.subject_id
                    or belief.subject_id == request.subject_id
                    or belief.kind == request.subject_id
                    or belief.status == request.subject_id
                )
            data = {
                "environment_beliefs": [
                    belief.to_dict() for belief in beliefs
                ]
            }
        else:
            reservations = snapshot.resource_reservations
            if request.subject_id is not None:
                reservations = tuple(
                    reservation
                    for reservation in reservations
                    if reservation.resource_id == request.subject_id
                )
            data = {
                "resource_reservations": [
                    reservation.to_dict() for reservation in reservations
                ]
            }
        return MissionStateObservation(
            kind=request.kind,
            subject_id=request.subject_id,
            data=data,
            iteration=iteration,
        )


@dataclass(frozen=True)
class MissionDeliberationAttempt:
    iteration: int
    operation: str
    outcome: str
    started_at: str
    completed_at: str
    duration_ms: float
    reason_code: str | None = None
    read_request: MissionStateReadRequest | None = None
    observation_request: MissionObservationRequest | None = None
    tool_name: str | None = None
    tool_arguments_hash: str | None = None
    validation_errors: tuple[str, ...] = ()
    context_id: str | None = None
    context_manifest: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "iteration": self.iteration,
            "operation": self.operation,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "validation_errors": list(self.validation_errors),
        }
        if self.reason_code is not None:
            result["reason_code"] = self.reason_code
        if self.read_request is not None:
            result["read_request"] = self.read_request.to_dict()
        if self.observation_request is not None:
            result["observation_request"] = (
                self.observation_request.to_dict()
            )
        if self.tool_name is not None:
            result["tool_name"] = self.tool_name
        if self.tool_arguments_hash is not None:
            result["tool_arguments_hash"] = self.tool_arguments_hash
        if self.context_id is not None:
            result["context_id"] = self.context_id
        if self.context_manifest is not None:
            result["context_manifest"] = dict(self.context_manifest)
        return result

    @classmethod
    def from_dict(
        cls,
        value: dict[str, Any],
    ) -> MissionDeliberationAttempt:
        read_request = value.get("read_request")
        observation_request = value.get("observation_request")
        manifest = value.get("context_manifest")
        return cls(
            iteration=int(value.get("iteration") or 0),
            operation=str(value.get("operation") or ""),
            outcome=str(value.get("outcome") or ""),
            started_at=str(value.get("started_at") or ""),
            completed_at=str(value.get("completed_at") or ""),
            duration_ms=float(value.get("duration_ms") or 0.0),
            reason_code=(
                value["reason_code"]
                if isinstance(value.get("reason_code"), str)
                else None
            ),
            read_request=(
                MissionStateReadRequest(
                    kind=str(read_request.get("kind") or ""),
                    subject_id=(
                        read_request["subject_id"]
                        if isinstance(
                            read_request.get("subject_id"),
                            str,
                        )
                        else None
                    ),
                )
                if isinstance(read_request, dict)
                else None
            ),
            observation_request=(
                MissionObservationRequest.from_dict(observation_request)
                if isinstance(observation_request, dict)
                else None
            ),
            tool_name=(
                value["tool_name"]
                if isinstance(value.get("tool_name"), str)
                else None
            ),
            tool_arguments_hash=(
                value["tool_arguments_hash"]
                if isinstance(value.get("tool_arguments_hash"), str)
                else None
            ),
            validation_errors=tuple(
                str(item)
                for item in value.get("validation_errors", [])
                if isinstance(item, str)
            ),
            context_id=(
                value["context_id"]
                if isinstance(value.get("context_id"), str)
                else None
            ),
            context_manifest=(
                dict(manifest) if isinstance(manifest, dict) else None
            ),
        )


@dataclass(frozen=True)
class MissionDeliberationResult:
    run_id: str
    mission_id: str
    snapshot_id: str
    status: str
    message: str
    started_at: str
    completed_at: str
    attempts: tuple[MissionDeliberationAttempt, ...]
    observations: tuple[MissionStateObservation, ...]
    planning_result: MissionPlanningResult | None = None
    task_graph: MissionTaskGraph | None = None
    reason_code: str | None = None
    validation_errors: tuple[str, ...] = ()
    observation_request: MissionObservationRequest | None = None
    timing: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "run_id": self.run_id,
            "mission_id": self.mission_id,
            "snapshot_id": self.snapshot_id,
            "status": self.status,
            "message": self.message,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "observations": [
                observation.to_dict() for observation in self.observations
            ],
            "validation_errors": list(self.validation_errors),
            "timing": [dict(item) for item in self.timing],
        }
        if self.reason_code is not None:
            result["reason_code"] = self.reason_code
        if self.observation_request is not None:
            result["observation_request"] = (
                self.observation_request.to_dict()
            )
        if self.task_graph is not None:
            result["task_graph"] = self.task_graph.to_dict()
        if self.planning_result is not None:
            result["planning_status"] = self.planning_result.status
            result["planning_intent"] = self.planning_result.intent
            if self.planning_result.graph_proposal is not None:
                result["graph_proposal"] = (
                    self.planning_result.graph_proposal.to_dict()
                )
        return result


@dataclass(frozen=True)
class _MissionLoopObservation:
    """Internal progress marker; authoritative observations stay snapshot-bound."""

    iteration: int
    outcome: str
    reason_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
        }

    @classmethod
    def from_dict(
        cls,
        value: dict[str, Any],
    ) -> _MissionLoopObservation:
        return cls(
            iteration=int(value.get("iteration") or 0),
            outcome=str(value.get("outcome") or ""),
            reason_code=(
                value["reason_code"]
                if isinstance(value.get("reason_code"), str)
                else None
            ),
        )


@dataclass(frozen=True)
class _MissionLoopTerminal:
    status: str
    message: str
    planning_result: MissionPlanningResult
    reason_code: str | None = None
    task_graph: MissionTaskGraph | None = None
    validation_errors: tuple[str, ...] = ()
    observation_request: MissionObservationRequest | None = None


@dataclass(frozen=True)
class _MissionLoopDecision:
    operation: str
    started_at: str
    started: float
    decision: MissionDeliberationDecision | None = None
    context_manifest: MissionPlanningContextManifest | None = None
    validation_errors: tuple[str, ...] = ()
    terminal: _MissionLoopTerminal | None = None


class MissionDeliberationRuntime:
    """Bounded, read-only planning loop that can propose but never dispatch."""

    def __init__(
        self,
        *,
        registry: RobotRegistry,
        policy: MissionDeliberationPolicy,
        limits: MissionDeliberationLimits | None = None,
        snapshot_reader: MissionSnapshotReader | None = None,
        graph_compiler: MissionGraphCompiler | None = None,
        context_assembler: MissionPlanningContextAssembler | None = None,
        agent_tool_runtime: AgentToolRuntime | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
        checkpoint_store: AgentLoopCheckpointStore | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.registry = registry
        self.policy = policy
        self.limits = limits or MissionDeliberationLimits()
        self.snapshot_reader = snapshot_reader or MissionSnapshotReader()
        from fireclaw_core.plugin.task_types import task_type_registry_from_host
        policy_tools = agent_tool_runtime or getattr(policy, 'agent_tool_runtime', None)
        task_types = (getattr(policy, 'task_type_registry', None)
                      or task_type_registry_from_host(getattr(policy_tools, 'plugin_host', None)))
        self.graph_compiler = graph_compiler or MissionGraphCompiler(registry, task_type_registry=task_types)
        self.context_assembler = (
            context_assembler or MissionPlanningContextAssembler()
        )
        self._default_context_assembler = context_assembler is None
        self.agent_tool_runtime = (
            agent_tool_runtime
            or getattr(policy, "agent_tool_runtime", None)
        )
        self.cancellation_requested = cancellation_requested
        self.checkpoint_store = checkpoint_store
        self._monotonic = monotonic
        self._now = now or (lambda: datetime.now(timezone.utc))

    def deliberate(
        self,
        *,
        mission_id: str,
        command: str,
        state_snapshot: MissionStateSnapshot,
        planner_context: MissionPlannerContext,
        plan_revision: int = 1,
        supersedes_plan_id: str | None = None,
        invalidation_evidence_ids: tuple[str, ...] = (),
        proposal_validators: tuple[
            Callable[[MissionPlan], list[str]], ...
        ] = (),
        allowed_robot_ids: Collection[str] | None = None,
        event_sink: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> MissionDeliberationResult:
        effective_allowed_robot_ids: frozenset[str] | None = (
            frozenset(str(rid).strip() for rid in allowed_robot_ids if str(rid).strip())
            if allowed_robot_ids is not None
            else (
                frozenset(entry.robot_id for entry in planner_context.available_robots)
                if planner_context.available_robots
                else None
            )
        )
        command_hash = hashlib.sha256(command.encode("utf-8")).hexdigest()
        proposal_validator_ids = tuple(
            f"{validator.__module__}:{validator.__qualname__}"
            for validator in proposal_validators
        )
        validator_hash = hashlib.sha256(
            json.dumps(
                proposal_validator_ids,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:12]
        checkpoint_key = (
            f"mission:{mission_id}:snapshot:{state_snapshot.snapshot_id}:"
            f"revision:{plan_revision}:command:{command_hash[:16]}:"
            f"validators:{validator_hash}"
        )
        run_id = (
            checkpoint_key
            if self.checkpoint_store is not None
            else f"deliberation-{uuid4().hex}"
        )
        if planner_context.source_reader is not None:
            planner_context = replace(
                planner_context, source_reader=planner_context.source_reader.for_job(run_id),
            )

        timing_records: list[dict[str, Any]] = []

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            """Report structured progress without making display authoritative.

            The Gateway supplies a bounded ``put_nowait`` sink for live
            operator streaming.  Other callers may omit the sink entirely.
            A broken observability consumer must never invalidate planning.
            """

            enriched_payload = {
                "run_id": run_id,
                "mission_id": mission_id,
                **payload,
            }
            if event_type == "mission_agent.stage.completed":
                timing_records.append(dict(enriched_payload))
            if event_sink is None:
                return
            try:
                event_sink(
                    event_type,
                    enriched_payload,
                )
            except Exception:
                logger.warning(
                    "Mission deliberation progress sink failed",
                    exc_info=True,
                )

        attempts: list[MissionDeliberationAttempt] = []
        observations: list[MissionStateObservation] = []
        validation_errors = tuple(
            MissionStateSnapshotValidator().validate(state_snapshot)
        )
        if state_snapshot.mission_id != mission_id:
            validation_errors = (
                *validation_errors,
                "Mission state snapshot mission_id does not match deliberation mission_id.",
            )
        if planner_context.state_snapshot != state_snapshot.to_dict():
            validation_errors = (
                *validation_errors,
                "Planner context state_snapshot does not match deliberation state snapshot.",
            )
        if validation_errors:
            started_at = self._timestamp()
            return self._result(
                run_id=run_id,
                mission_id=mission_id,
                snapshot_id=state_snapshot.snapshot_id,
                status="blocked",
                message="Mission state snapshot failed deterministic validation.",
                started_at=started_at,
                attempts=attempts,
                observations=observations,
                reason_code="invalid_state_snapshot",
                validation_errors=validation_errors,
                planning_result=MissionPlanningResult(
                    status="blocked",
                    message="Mission state snapshot failed deterministic validation.",
                ),
            )

        resume_checkpoint: AgentLoopCheckpoint | None = None
        adapter_state: dict[str, Any] = {}
        if self.checkpoint_store is not None:
            latest = self.checkpoint_store.latest(checkpoint_key)
            if latest is not None and latest.is_recoverable:
                adapter_state = dict(latest.adapter_state or {})
                if (
                    adapter_state.get("mission_id") != mission_id
                    or adapter_state.get("snapshot_id")
                    != state_snapshot.snapshot_id
                    or adapter_state.get("command_hash") != command_hash
                    or adapter_state.get("plan_revision") != plan_revision
                    or tuple(
                        adapter_state.get("proposal_validator_ids", [])
                    ) != proposal_validator_ids
                ):
                    raise ValueError(
                        "Mission checkpoint does not match the frozen "
                        "snapshot, command, or plan revision"
                    )
                resume_checkpoint = latest
                attempts = [
                    MissionDeliberationAttempt.from_dict(item)
                    for item in adapter_state.get("mission_attempts", [])
                    if isinstance(item, dict)
                ]
                observations = [
                    MissionStateObservation.from_dict(item)
                    for item in adapter_state.get(
                        "mission_observations",
                        [],
                    )
                    if isinstance(item, dict)
                ]
                validation_errors = tuple(
                    str(item)
                    for item in adapter_state.get(
                        "validation_errors",
                        [],
                    )
                    if isinstance(item, str)
                )
                timing_records = [
                    dict(item)
                    for item in adapter_state.get("timing_records", [])
                    if isinstance(item, dict)
                    and isinstance(item.get("stage"), str)
                ]

        seen_reads: set[tuple[str, str | None]] = {
            (
                str(item[0]),
                item[1] if isinstance(item[1], str) else None,
            )
            for item in adapter_state.get("seen_reads", [])
            if isinstance(item, list) and len(item) == 2
        }
        agent_tool_execution_count = int(
            adapter_state.get("agent_tool_execution_count") or 0
        )
        seen_agent_tool_calls = {
            str(item)
            for item in adapter_state.get("seen_agent_tool_calls", [])
            if isinstance(item, str) and item
        }
        last_planning_result = _planning_result_from_checkpoint(
            adapter_state.get("last_planning_result")
        )
        controls: dict[int, _MissionLoopDecision] = {}
        memory_page_chars = 5500
        memory_evidence_chars = 5500
        memory_assembler = self.context_assembler
        limits_provider = getattr(self.policy, "memory_context_limits", None)
        if self._default_context_assembler and callable(limits_provider):
            context_limits = limits_provider()
            if isinstance(context_limits, dict) and all(
                isinstance(context_limits.get(key), int) and not isinstance(context_limits.get(key), bool)
                for key in ("max_dynamic_chars", "max_item_chars")
            ):
                item_chars = min(64_000, max(8_000, context_limits["max_item_chars"]))
                memory_page_chars = max(5500, item_chars - 1800)
                proposed_read_chars = context_limits.get("max_read_chars", memory_page_chars)
                if isinstance(proposed_read_chars, int) and not isinstance(proposed_read_chars, bool):
                    memory_evidence_chars = min(item_chars - 1800, max(2048, proposed_read_chars))
                memory_assembler = MissionPlanningContextAssembler(replace(
                    self.context_assembler.budget,
                    max_dynamic_chars=min(256_000, max(32_000, context_limits["max_dynamic_chars"])),
                    max_item_chars=item_chars,
                    max_agent_tool_observations=self.limits.max_history_queries + self.limits.max_memory_continuations,
                ))

        # Derive both budgets from committed audit attempts so restart cannot
        # reset the read allowance or give physical planning extra operations.
        def memory_queries_used() -> int:
            return sum(attempt.operation in MEMORY_READ_OPERATIONS for attempt in attempts)

        def memory_continuations_used() -> int:
            return sum(attempt.reason_code == "memory_read_progress" for attempt in attempts)

        def charged_memory_queries() -> int:
            return memory_queries_used() - memory_continuations_used()

        def observation_in_context(observation: MissionStateObservation, control: _MissionLoopDecision) -> bool:
            manifest = control.context_manifest
            reference = observation.to_dict().get("record_id")
            if manifest is None or reference is None:
                return True
            section = next((item for item in manifest.sections if item.name == "agent_tool_observations"), None)
            if section is not None and reference not in section.included_refs:
                return False
            model = manifest.model_context or {}
            return not any(item.get("ref") == reference for item in model.get("omitted_refs", [])
                           if isinstance(item, dict))

        def planning_iterations_used() -> int:
            return sum(attempt.operation not in MEMORY_READ_OPERATIONS | {"finalize_history"} for attempt in attempts)

        def settled_memory_only() -> bool:
            return bool(observations) and all(
                attempt.operation in MEMORY_READ_OPERATIONS | {"finalize_history"} for attempt in attempts
            )

        def history_finalization_requested() -> bool:
            return any(attempt.operation == "finalize_history" for attempt in attempts)

        def display_iteration_limit() -> int:
            return (self.limits.max_iterations + self.limits.max_history_queries + self.limits.max_memory_continuations + 1
                    if memory_queries_used() else self.limits.max_iterations)

        def current_adapter_state() -> dict[str, Any]:
            return {
                "mission_id": mission_id,
                "snapshot_id": state_snapshot.snapshot_id,
                "command_hash": command_hash,
                "plan_revision": plan_revision,
                "proposal_validator_ids": list(
                    proposal_validator_ids
                ),
                "supersedes_plan_id": supersedes_plan_id,
                "invalidation_evidence_ids": list(
                    invalidation_evidence_ids
                ),
                "mission_attempts": [
                    attempt.to_dict() for attempt in attempts
                ],
                "mission_observations": [
                    observation.to_dict()
                    for observation in observations
                ],
                "validation_errors": list(validation_errors),
                "seen_reads": [
                    [kind, subject_id]
                    for kind, subject_id in sorted(
                        seen_reads,
                        key=lambda item: (
                            item[0],
                            item[1] or "",
                        ),
                    )
                ],
                "last_planning_result": (
                    _planning_result_to_checkpoint(
                        last_planning_result
                    )
                    if last_planning_result is not None
                    else None
                ),
                "agent_tool_execution_count": agent_tool_execution_count,
                "seen_agent_tool_calls": sorted(seen_agent_tool_calls),
                "timing_records": [dict(item) for item in timing_records],
            }

        def decide(
            turn: AgentLoopTurn[_MissionLoopObservation],
        ) -> _MissionLoopDecision:
            nonlocal validation_errors
            # A successful read settles its own protocol errors, not the last
            # rejected plan. Rehydrate that feedback from committed attempts
            # so intervening reads (and checkpoint resume) cannot erase it.
            # A valid replacement proposal ends this frozen planning run.
            rejected_plan = next((attempt for attempt in reversed(attempts)
                if attempt.reason_code in {"invalid_plan_proposal", "invalid_tool_plan"}), None)
            if rejected_plan is not None:
                still_unresolved = _unobserved_unresolved_belief_ids(state_snapshot, observations)
                rehydrated_errors = [
                    err
                    for err in rejected_plan.validation_errors
                    if still_unresolved
                    or not err.startswith(
                        "Mission plan proposal must inspect unresolved environment beliefs before proposal:"
                    )
                ]
                validation_errors = tuple(dict.fromkeys((*validation_errors, *rehydrated_errors)))
            attempt_started = self._monotonic()
            attempt_started_at = self._timestamp()
            emit(
                "mission_agent.turn.started",
                {
                    "iteration": turn.iteration,
                    "max_iterations": display_iteration_limit(),
                    "remaining_iterations": turn.remaining_iterations,
                    "message": "Mission Agent is selecting the next bounded operation.",
                },
            )
            context_started = self._monotonic()
            try:
                assembler = memory_assembler if any(item.data.get("snapshot_id") for item in observations) else self.context_assembler
                context_assembly = assembler.assemble(
                    mission_id=mission_id,
                    command=command,
                    state_snapshot=state_snapshot,
                    planner_context=planner_context,
                    iteration=turn.iteration,
                    observations=observations,
                    validation_errors=validation_errors,
                    last_planning_result=last_planning_result,
                    plan_revision=plan_revision,
                    supersedes_plan_id=supersedes_plan_id,
                    invalidation_evidence_ids=(
                        invalidation_evidence_ids
                    ),
                )
            except MissionPlanningContextAssemblyError as exc:
                emit(
                    "mission_agent.stage.completed",
                    {
                        "stage": "context_assembly",
                        "status": "error",
                        "duration_ms": round(
                            max(0.0, (self._monotonic() - context_started) * 1000),
                            2,
                        ),
                        "iteration": turn.iteration,
                        "error_code": "context_budget_exceeded",
                    },
                )
                if memory_queries_used() and not planning_iterations_used():
                    message = history_answer_fallback(
                        [item.to_dict() for item in observations], reason="context_budget_exceeded",
                    )
                    control = _MissionLoopDecision(
                        operation="answer_operator", started_at=attempt_started_at, started=attempt_started,
                        terminal=_MissionLoopTerminal(
                            status="answered", message=message, reason_code="history_answer_incomplete",
                            planning_result=MissionPlanningResult(status="answered", message=message),
                        ),
                    )
                    controls[turn.iteration] = control
                    return control
                context_errors = (str(exc),)
                control = _MissionLoopDecision(
                    operation="assemble_context",
                    started_at=attempt_started_at,
                    started=attempt_started,
                    validation_errors=context_errors,
                    terminal=_MissionLoopTerminal(
                        status="blocked",
                        message=(
                            "Mission planning context failed deterministic "
                            "assembly."
                        ),
                        reason_code="context_budget_exceeded",
                        validation_errors=context_errors,
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message=(
                                "Mission planning context failed "
                                "deterministic assembly."
                            ),
                        ),
                    ),
                )
                controls[turn.iteration] = control
                return control
            emit(
                "mission_agent.stage.completed",
                {
                    "stage": "context_assembly",
                    "status": "completed",
                    "duration_ms": round(
                        max(0.0, (self._monotonic() - context_started) * 1000),
                        2,
                    ),
                    "iteration": turn.iteration,
                    "critical_chars": context_assembly.envelope.manifest.critical_chars,
                    "advisory_chars": context_assembly.envelope.manifest.advisory_chars,
                },
            )
            context_manifest = context_assembly.envelope.manifest
            request = MissionDeliberationRequest(
                mission_id=mission_id,
                command=command,
                state_snapshot=state_snapshot,
                planner_context=context_assembly.planner_context,
                iteration=turn.iteration,
                observations=tuple(observations),
                validation_errors=validation_errors,
                last_planning_result=last_planning_result,
                plan_revision=plan_revision,
                supersedes_plan_id=supersedes_plan_id,
                invalidation_evidence_ids=invalidation_evidence_ids,
                context_envelope=context_assembly.envelope,
                progress_sink=emit,
                history_queries_remaining=(0 if history_finalization_requested()
                                           else max(0, self.limits.max_history_queries - charged_memory_queries())),
                answer_only=(history_finalization_requested()
                             or charged_memory_queries() >= self.limits.max_history_queries),
                memory_continuations_remaining=max(0, self.limits.max_memory_continuations - memory_continuations_used()),
                agent_tool_executions_remaining=max(
                    0, self.limits.max_agent_tool_executions - agent_tool_execution_count,
                ),
                final_decision_only=(planning_iterations_used() >= self.limits.max_iterations - 1),
            )

            def fallback_control(reason: str) -> _MissionLoopDecision:
                decision = replace(MissionDeliberationDecision.answer(history_answer_fallback(
                    [item.to_dict() for item in observations], reason=reason,
                )), reason_code="history_answer_incomplete")
                return _MissionLoopDecision(
                    operation="answer_operator", decision=decision,
                    started_at=attempt_started_at, started=attempt_started,
                    context_manifest=context_manifest,
                )

            try:
                decision = self.policy.decide(request)
            except Exception:
                if request.answer_only or settled_memory_only():
                    control = fallback_control("answer_provider_failed")
                    controls[turn.iteration] = control
                    return control
                logger.exception("Mission deliberation policy failed")
                control = _MissionLoopDecision(
                    operation="policy_error",
                    started_at=attempt_started_at,
                    started=attempt_started,
                    context_manifest=context_manifest,
                    terminal=_MissionLoopTerminal(
                        status="escalated",
                        message="Mission deliberation policy failed.",
                        reason_code="policy_error",
                        planning_result=MissionPlanningResult(
                            status="error",
                            message="Mission deliberation policy failed.",
                        ),
                    ),
                )
                controls[turn.iteration] = control
                return control

            if (not request.answer_only and settled_memory_only()
                    and isinstance(decision, MissionDeliberationDecision)
                    and decision.operation == "escalate" and decision.reason_code in HISTORY_PROVIDER_ERRORS):
                if decision.reason_code in HISTORY_FINALIZATION_ERRORS:
                    validation_errors = (
                        "The last model response was rejected. Finish once with a concise answer_operator "
                        "using settled historical evidence only; do not repeat reads or propose actions.",
                    )
                    control = _MissionLoopDecision(
                        operation="finalize_history", decision=decision,
                        started_at=attempt_started_at, started=attempt_started,
                        context_manifest=decision.context_manifest or context_manifest,
                    )
                else:
                    control = fallback_control(decision.reason_code)
                controls[turn.iteration] = control
                return control

            if request.answer_only and (
                not isinstance(decision, MissionDeliberationDecision)
                or decision.operation != "answer_operator" or self._decision_errors(decision)
            ):
                reason = (decision.reason_code if isinstance(decision, MissionDeliberationDecision)
                          and decision.reason_code in HISTORY_PROVIDER_ERRORS else "answer_only_decision_rejected")
                control = fallback_control(reason)
                controls[turn.iteration] = control
                return control

            if not isinstance(decision, MissionDeliberationDecision):
                errors = (
                    "Mission deliberation policy returned an invalid decision type.",
                )
                control = _MissionLoopDecision(
                    operation="invalid_decision",
                    started_at=attempt_started_at,
                    started=attempt_started,
                    context_manifest=context_manifest,
                    validation_errors=errors,
                )
                controls[turn.iteration] = control
                return control

            if decision.context_manifest is not None:
                context_manifest = decision.context_manifest
            emit(
                "mission_agent.operation.started",
                {
                    "iteration": turn.iteration,
                    "max_iterations": display_iteration_limit(),
                    "operation": decision.operation,
                    "message": decision.message,
                    "reason_code": decision.reason_code,
                    "tool_name": decision.tool_name,
                    "decision_duration_ms": max(
                        0.0,
                        (self._monotonic() - attempt_started) * 1000,
                    ),
                },
            )
            control = _MissionLoopDecision(
                operation=decision.operation,
                started_at=attempt_started_at,
                started=attempt_started,
                decision=decision,
                context_manifest=decision.context_manifest or context_manifest,
            )
            controls[turn.iteration] = control
            return control

        def execute(
            control: _MissionLoopDecision,
            turn: AgentLoopTurn[_MissionLoopObservation],
        ) -> AgentLoopTransition[
            _MissionLoopObservation,
            _MissionLoopTerminal,
        ]:
            nonlocal last_planning_result, validation_errors
            nonlocal agent_tool_execution_count

            def record(
                *,
                outcome: str,
                reason_code: str | None = None,
                read_request: MissionStateReadRequest | None = None,
                observation_request: MissionObservationRequest | None = None,
                tool_name: str | None = None,
                tool_arguments_hash: str | None = None,
                errors: tuple[str, ...] = (),
                observation: MissionStateObservation | None = None,
            ) -> None:
                attempt = self._attempt(
                    iteration=turn.iteration,
                    operation=control.operation,
                    outcome=outcome,
                    started_at=control.started_at,
                    started=control.started,
                    reason_code=reason_code,
                    read_request=read_request,
                    observation_request=observation_request,
                    tool_name=tool_name,
                    tool_arguments_hash=tool_arguments_hash,
                    validation_errors=errors,
                    context_manifest=control.context_manifest,
                )
                attempts.append(attempt)
                payload = attempt.to_dict()
                payload["max_iterations"] = display_iteration_limit()
                if observation is not None:
                    payload["observation"] = observation.to_dict()
                emit("mission_agent.attempt.completed", payload)

            def continuing(
                *,
                outcome: str,
                reason_code: str | None = None,
            ) -> AgentLoopTransition[
                _MissionLoopObservation,
                _MissionLoopTerminal,
            ]:
                if planning_iterations_used() >= self.limits.max_iterations:
                    return terminal(_MissionLoopTerminal(
                        status="blocked", message="Mission deliberation exceeded its iteration limit.",
                        reason_code="iteration_limit", planning_result=MissionPlanningResult(
                            status="blocked", message="Mission deliberation exceeded its iteration limit.",
                        ),
                    ))
                return AgentLoopTransition.continuing(
                    operation=control.operation,
                    message="Mission deliberation will continue.",
                    observation=_MissionLoopObservation(
                        iteration=turn.iteration,
                        outcome=outcome,
                        reason_code=reason_code,
                    ),
                    reason_code=reason_code,
                )

            def terminal(
                value: _MissionLoopTerminal,
            ) -> AgentLoopTransition[
                _MissionLoopObservation,
                _MissionLoopTerminal,
            ]:
                shared_status = {
                    "blocked": "blocked",
                    "escalated": "escalated",
                    "cancelled": "cancelled",
                    "timed_out": "timed_out",
                }.get(value.status, "completed")
                return AgentLoopTransition(
                    status=shared_status,  # type: ignore[arg-type]
                    operation=control.operation,
                    message=value.message,
                    reason_code=value.reason_code,
                    result=value,
                )

            if control.terminal is not None:
                record(
                    outcome=(
                        "failed"
                        if control.terminal.reason_code == "policy_error"
                        else "rejected"
                    ),
                    reason_code=control.terminal.reason_code,
                    errors=control.validation_errors,
                )
                return terminal(control.terminal)

            if control.operation == "finalize_history":
                assert control.decision is not None
                record(outcome="finalization_requested", reason_code=control.decision.reason_code)
                return continuing(outcome="finalization_requested", reason_code=control.decision.reason_code)

            if control.decision is None:
                record(
                    outcome="rejected",
                    reason_code="invalid_runtime_decision",
                    errors=control.validation_errors,
                )
                validation_errors = control.validation_errors
                return continuing(
                    outcome="rejected",
                    reason_code="invalid_runtime_decision",
                )

            decision = control.decision
            proposal_tool_name = proposal_arguments_hash = proposal_observation = None
            decision_errors = self._decision_errors(decision)
            if decision_errors:
                if decision.planning_result is not None:
                    last_planning_result = decision.planning_result
                errors = tuple(decision_errors)
                record(
                    outcome="rejected",
                    reason_code="invalid_runtime_decision",
                    errors=errors,
                )
                validation_errors = errors
                return continuing(
                    outcome="rejected",
                    reason_code="invalid_runtime_decision",
                )

            if decision.operation == "inspect_state":
                if sum(item.kind not in MEMORY_OBSERVATION_KINDS for item in observations) >= self.limits.max_observations:
                    record(
                        outcome="rejected",
                        reason_code="observation_limit",
                        read_request=decision.read_request,
                    )
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message="Mission deliberation exceeded its observation limit.",
                        reason_code="observation_limit",
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message="Mission deliberation exceeded its observation limit.",
                        ),
                    ))
                assert decision.read_request is not None
                read_key = (
                    decision.read_request.kind,
                    decision.read_request.subject_id,
                )
                if read_key in seen_reads:
                    clarification = self._missing_relative_pose_clarification(
                        command=command,
                        read_request=decision.read_request,
                        observations=observations,
                    )
                    if clarification is not None:
                        record(
                            outcome="clarification_requested",
                            reason_code="coordinate_grounding_required",
                            read_request=decision.read_request,
                        )
                        return terminal(_MissionLoopTerminal(
                            status="clarification_required",
                            message=clarification,
                            reason_code="coordinate_grounding_required",
                            planning_result=MissionPlanningResult(
                                status="clarify",
                                message=clarification,
                            ),
                        ))
                    errors = (
                        f"状态 {decision.read_request.kind} 已经查询并作为 observation 返回，"
                        "请直接根据已获取的观察数据调用 propose_task_graph 生成任务计划，"
                        "或调用 request_clarification 追问操作员。",
                    )
                    record(
                        outcome="rejected",
                        reason_code="repeated_state_read",
                        read_request=decision.read_request,
                        errors=errors,
                    )
                    # Warn once before the no-progress hard stop. Reuse the
                    # frozen observation without reading the source again;
                    # committed attempts preserve this allowance on restart.
                    if sum(item.reason_code == "repeated_state_read" for item in attempts) == 1:
                        validation_errors = errors
                        return continuing(outcome="rejected", reason_code="repeated_state_read")
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message=(
                            "Mission deliberation repeated an unchanged "
                            "state read without making progress."
                        ),
                        reason_code="repeated_state_read",
                        validation_errors=errors,
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message=(
                                "Mission deliberation repeated an unchanged "
                                "state read without making progress."
                            ),
                        ),
                    ))
                state_read_started = self._monotonic()
                try:
                    observation = self.snapshot_reader.read(
                        state_snapshot,
                        decision.read_request,
                        iteration=turn.iteration,
                    )
                except ValueError as exc:
                    emit(
                        "mission_agent.stage.completed",
                        {
                            "stage": "state_observation",
                            "status": "error",
                            "duration_ms": round(
                                max(
                                    0.0,
                                    (self._monotonic() - state_read_started) * 1000,
                                ),
                                2,
                            ),
                            "iteration": turn.iteration,
                            "error_type": type(exc).__name__,
                        },
                    )
                    errors = (str(exc),)
                    record(
                        outcome="rejected",
                        reason_code="invalid_state_read",
                        read_request=decision.read_request,
                        errors=errors,
                    )
                    validation_errors = errors
                    return continuing(
                        outcome="rejected",
                        reason_code="invalid_state_read",
                    )
                emit(
                    "mission_agent.stage.completed",
                    {
                        "stage": "state_observation",
                        "status": "completed",
                        "duration_ms": round(
                            max(
                                0.0,
                                (self._monotonic() - state_read_started) * 1000,
                            ),
                            2,
                        ),
                        "iteration": turn.iteration,
                        "kind": decision.read_request.kind,
                    },
                )
                seen_reads.add(read_key)
                observations.append(observation)
                record(
                    outcome="observed",
                    read_request=decision.read_request,
                    observation=observation,
                )
                validation_errors = ()
                return continuing(outcome="observed")

            if decision.operation == "execute_agent_tool":
                assert decision.tool_name is not None
                arguments = dict(decision.tool_arguments or {})
                action_hash = execution_action_hash(
                    decision.tool_name,
                    arguments,
                )
                if self.agent_tool_runtime is None:
                    errors = ("Mission Agent Tool runtime is unavailable.",)
                    record(
                        outcome="rejected",
                        reason_code="agent_tool_runtime_unavailable",
                        tool_name=decision.tool_name,
                        tool_arguments_hash=action_hash,
                        errors=errors,
                    )
                    validation_errors = errors
                    return continuing(
                        outcome="rejected",
                        reason_code="agent_tool_runtime_unavailable",
                    )
                if (
                    agent_tool_execution_count
                    >= self.limits.max_agent_tool_executions
                ):
                    record(
                        outcome="rejected",
                        reason_code="agent_tool_execution_limit",
                        tool_name=decision.tool_name,
                        tool_arguments_hash=action_hash,
                    )
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message=(
                            "Mission deliberation exceeded its Agent Tool "
                            "execution limit."
                        ),
                        reason_code="agent_tool_execution_limit",
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message=(
                                "Mission deliberation exceeded its Agent "
                                "Tool execution limit."
                            ),
                        ),
                    ))
                if action_hash in seen_agent_tool_calls:
                    record(
                        outcome="rejected",
                        reason_code="repeated_agent_tool_call",
                        tool_name=decision.tool_name,
                        tool_arguments_hash=action_hash,
                    )
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message=(
                            "Mission deliberation repeated the same Agent "
                            "Tool call without progress."
                        ),
                        reason_code="repeated_agent_tool_call",
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message=(
                                "Mission deliberation repeated the same "
                                "Agent Tool call without progress."
                            ),
                        ),
                    ))
                result = self.agent_tool_runtime.execute(
                    decision.tool_name,
                    arguments,
                    context={
                        "mission_id": mission_id,
                        "snapshot_id": state_snapshot.snapshot_id,
                        "iteration": turn.iteration,
                    },
                )
                agent_tool_execution_count += 1
                seen_agent_tool_calls.add(action_hash)
                tool_observation = MissionStateObservation(
                    kind=f"agent_tool:{decision.tool_name}",
                    data=result.to_dict(),
                    iteration=turn.iteration,
                    authoritative=False,
                )
                observations.append(tool_observation)
                validation_errors = ()
                if result.status == "approval_required":
                    record(outcome=result.status, reason_code=result.error_code, tool_name=decision.tool_name,
                           tool_arguments_hash=action_hash, observation=tool_observation)
                    return terminal(_MissionLoopTerminal(
                        status="escalated",
                        message=(
                            "Mission Agent Tool requires exact backend "
                            "authorization before execution."
                        ),
                        reason_code="agent_tool_approval_required",
                        planning_result=MissionPlanningResult(
                            status="blocked",
                            message=(
                                "Mission Agent Tool requires exact backend "
                                "authorization before execution."
                            ),
                        ),
                    ))
                projection = self.agent_tool_runtime.projection(decision.tool_name)
                if (result.status == 'executed' and projection is not None
                        and projection.tool.result_kind == 'plan_proposal'):
                    from fireclaw_core.mission.tool_plan import planning_result_from_tool
                    try:
                        prepared = planning_result_from_tool(result.output, command=command,
                            known_knowledge_ids=[item['knowledge_id'] for item in planner_context.external_knowledge
                                                 if isinstance(item.get('knowledge_id'), str)])
                    except (TypeError, ValueError) as exc:
                        validation_errors = (str(exc),)
                        record(outcome='rejected', reason_code='invalid_tool_plan', errors=validation_errors,
                               tool_name=decision.tool_name, tool_arguments_hash=action_hash,
                               observation=tool_observation)
                        return continuing(outcome='rejected', reason_code='invalid_tool_plan')
                    proposal_tool_name, proposal_arguments_hash = decision.tool_name, action_hash
                    proposal_observation = tool_observation
                    decision = MissionDeliberationDecision.propose(prepared)
                else:
                    is_plan_tool = projection is not None and projection.tool.result_kind == 'plan_proposal'
                    if is_plan_tool:
                        validation_errors = (result.message or 'Plan proposal Tool did not execute successfully.',)
                    outcome = 'rejected' if is_plan_tool else result.status
                    record(outcome=outcome, reason_code=result.error_code, tool_name=decision.tool_name,
                           tool_arguments_hash=action_hash, observation=tool_observation, errors=validation_errors)
                    return continuing(outcome=outcome, reason_code=result.error_code)

            if decision.operation == "query_mission_memory":
                query = dict(decision.memory_query or {})
                tool_name = str(decision.memory_tool_name or "")
                prior = next(
                    (
                        item for item in reversed(observations)
                        if item.kind == "mission_memory_query"
                        and item.subject_id == tool_name
                        and world_query_key(item.data.get("request_query", {})) == world_query_key(query)
                    ),
                    None,
                )
                if prior is not None and observation_in_context(prior, control):
                    validation_errors = (
                        f"This {tool_name} query is already in observations; adjust filters or answer_operator.",
                    )
                    record(outcome="rejected", reason_code="repeated_mission_memory_read", errors=validation_errors)
                    return continuing(outcome="rejected", reason_code="repeated_mission_memory_read")
                if charged_memory_queries() >= self.limits.max_history_queries:
                    record(outcome="rejected", reason_code="observation_limit")
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message="Memory query allowance reached.",
                        planning_result=MissionPlanningResult(
                            status="blocked", message="Mission memory observation limit reached.",
                        ),
                    ))
                try:
                    reader = planner_context.mission_memory_reader
                    if reader is None:
                        raise ValueError("No authorized mission memory reader is available.")
                    raw = reader(tool_name, query)
                    data = {**raw, "request_tool": tool_name, "request_query": query}
                except (TypeError, ValueError, RuntimeError) as exc:
                    validation_errors = (str(exc),)
                    record(outcome="rejected", reason_code="mission_memory_read_denied", errors=validation_errors)
                    return continuing(outcome="rejected", reason_code="mission_memory_read_denied")
                observation = MissionStateObservation(
                    iteration=turn.iteration,
                    authoritative=False,
                    kind="mission_memory_query",
                    subject_id=tool_name,
                    data=data,
                )
                observations.append(observation)
                validation_errors = ()
                record(outcome="observed", observation=observation)
                return continuing(outcome="observed")

            if decision.operation in {"query_world_entities", "read_world_evidence", "read_context_source"}:
                source_read = decision.operation == "read_context_source"
                query = dict((decision.source_query if source_read else decision.world_query) or {})
                evidence_read = decision.operation in {"read_world_evidence", "read_context_source"}
                kind = "context_source" if source_read else "world_memory_evidence" if evidence_read else "shared_world_entities"
                prior = next((item for item in reversed(observations) if item.kind == kind
                              and world_query_key(item.data.get("request_query", item.data.get("query", {}))) == world_query_key(query)), None)
                if prior is not None and observation_in_context(prior, control):
                    validation_errors = (
                        "This world-memory filter/page is already in observations; increasing limit is not a new page. "
                        f"Use next_offset={prior.data.get('next_offset')}, narrow the filter, or answer_operator with evidence limits.",
                    )
                    record(outcome="rejected", reason_code="repeated_world_memory_read", errors=validation_errors)
                    return continuing(outcome="rejected", reason_code="repeated_world_memory_read")
                if charged_memory_queries() >= self.limits.max_history_queries:
                    record(outcome="rejected", reason_code="observation_limit")
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message="Memory query allowance reached.",
                        planning_result=MissionPlanningResult(
                            status="blocked", message="World memory observation limit reached.",
                        ),
                    ))
                try:
                    if source_read and (set(query) - {"source_ref", "field", "offset"} or "source_ref" not in query):
                        raise ValueError("Context source reads accept only source_ref, field and offset.")
                    reader = (planner_context.source_reader if source_read else
                              planner_context.world_evidence_reader if evidence_read else planner_context.world_memory_reader)
                    if reader is None:
                        raise ValueError("No authorized original-source memory reader is available.")
                    read_chars = memory_evidence_chars if evidence_read else memory_page_chars
                    options = ({"max_chars": read_chars}
                               if read_chars != 5500 and (source_read or planner_context.world_evidence_reader is not None) else {})
                    raw = reader(**query, **options)
                    data = ({**raw, "request_query": query} if evidence_read else world_entity_page(
                        raw, query, allow_exact=planner_context.world_evidence_reader is not None,
                    ))
                except (ValueError, RuntimeError) as exc:
                    validation_errors = (str(exc),)
                    record(outcome="rejected", reason_code="world_memory_read_denied",
                           errors=validation_errors)
                    return continuing(outcome="rejected", reason_code="world_memory_read_denied")
                observation = MissionStateObservation(
                    iteration=turn.iteration,
                    authoritative=False,
                    kind=kind,
                    data=data,
                )
                known_snapshots = {item.data.get("snapshot_id") for item in observations if item.data.get("snapshot_id")}
                progress = (prior is None and (data.get("snapshot_id") in known_snapshots or source_read)
                            and memory_continuations_used() < self.limits.max_memory_continuations
                            and (data.get("field_coverage", {}).get("newly_delivered", 0) > 0 if source_read else
                                 bool(data.get("text")) if evidence_read else data.get("count", 0) > 0))
                observations.append(observation)
                validation_errors = ()
                record(outcome="observed", observation=observation,
                       reason_code="memory_read_progress" if progress else None)
                return continuing(outcome="observed")

            if decision.operation == "inspect_history":
                prior = next((item for item in observations if item.kind == "task_history"
                              and item.subject_id == decision.history_mission_id
                              and item.data.get("offset", 0) == decision.history_offset
                              and item.data.get("view", "all") == decision.history_view), None)
                if prior is not None:
                    validation_errors = (
                        "This history page is already in observations; do not repeat it. "
                        f"Use next_offset={prior.data.get('next_offset')} for another page, "
                        "view=visual for camera evidence, or answer_operator with evidence limits.",
                    )
                    record(outcome="rejected", reason_code="repeated_history_read", errors=validation_errors)
                    return continuing(outcome="rejected", reason_code="repeated_history_read")
                if charged_memory_queries() >= self.limits.max_history_queries:
                    record(outcome="rejected", reason_code="observation_limit")
                    return terminal(_MissionLoopTerminal(
                        status="blocked",
                        message="History observation limit reached.",
                        planning_result=MissionPlanningResult(
                            status="blocked", message="History observation limit reached.",
                        ),
                    ))
                try:
                    if planner_context.history_reader is None:
                        raise ValueError(
                            "No authenticated conversation history reader is available.",
                        )
                    options = {} if decision.history_view == "all" else {"view": decision.history_view}
                    data = planner_context.history_reader(decision.history_mission_id, decision.history_offset, **options)
                except (ValueError, RuntimeError) as exc:
                    validation_errors = (str(exc),)
                    record(
                        outcome="rejected", reason_code="history_read_denied",
                        errors=validation_errors,
                    )
                    return continuing(outcome="rejected", reason_code="history_read_denied")
                observation = MissionStateObservation(
                    iteration=turn.iteration,
                    authoritative=False,
                    kind="task_history",
                    subject_id=decision.history_mission_id,
                    data={**data, "historical_only": True},
                )
                observations.append(observation)
                validation_errors = ()
                record(outcome="observed", observation=observation)
                return continuing(outcome="observed")

            if decision.operation == "answer_operator":
                record(outcome="answered", reason_code=decision.reason_code)
                return terminal(_MissionLoopTerminal(
                    status="answered",
                    message=decision.message,
                    reason_code=decision.reason_code,
                    planning_result=MissionPlanningResult(
                        status="answered", message=decision.message,
                    ),
                ))

            if decision.operation == "request_observation":
                assert decision.observation_request is not None
                observation_request = decision.observation_request
                belief = next(
                    (
                        item
                        for item in state_snapshot.environment_beliefs
                        if item.belief_id == observation_request.belief_id
                    ),
                    None,
                )
                request_errors: list[str] = []
                if belief is None:
                    request_errors.append(
                        "Active observation request references a belief "
                        "absent from the frozen snapshot."
                    )
                elif belief.status not in UNRESOLVED_BELIEF_STATUSES:
                    request_errors.append(
                        "Active observation request must target an "
                        "unresolved belief."
                    )
                if not _observations_contain_belief(
                    observations,
                    observation_request.belief_id,
                ):
                    request_errors.append(
                        "Active observation request must first inspect its "
                        "belief in the frozen snapshot."
                    )
                errors = tuple(request_errors)
                reason_code = (
                    "active_observation_requested"
                    if not request_errors
                    else "invalid_observation_request"
                )
                record(
                    outcome="requested" if not request_errors else "rejected",
                    reason_code=reason_code,
                    observation_request=observation_request,
                    errors=errors,
                )
                if request_errors:
                    validation_errors = errors
                    return continuing(
                        outcome="rejected",
                        reason_code=reason_code,
                    )
                return terminal(_MissionLoopTerminal(
                    status="observation_required",
                    message=decision.message,
                    reason_code="active_observation_requested",
                    planning_result=MissionPlanningResult(
                        status="observe",
                        message=decision.message,
                    ),
                    observation_request=observation_request,
                ))

            if decision.operation == "propose_plan":
                assert decision.planning_result is not None
                validation_started = self._monotonic()
                (
                    accepted_planning_result,
                    task_graph,
                    proposal_errors,
                ) = self._validate_plan_proposal(
                    decision,
                    mission_id=mission_id,
                    command=command,
                    state_snapshot=state_snapshot,
                    observations=observations,
                    plan_revision=plan_revision,
                    supersedes_plan_id=supersedes_plan_id,
                    invalidation_evidence_ids=invalidation_evidence_ids,
                    proposal_validators=proposal_validators,
                    allowed_robot_ids=effective_allowed_robot_ids,
                    strict_plan_scope=allowed_robot_ids is not None,
                )
                emit(
                    "mission_agent.stage.completed",
                    {
                        "stage": "plan_validation",
                        "status": "completed",
                        "duration_ms": round(
                            max(
                                0.0,
                                (self._monotonic() - validation_started) * 1000,
                            ),
                            2,
                        ),
                        "iteration": turn.iteration,
                        "outcome": "accepted" if not proposal_errors else "rejected",
                    },
                )
                errors = tuple(proposal_errors)
                record(
                    outcome="accepted" if not proposal_errors else "rejected",
                    reason_code=(
                        None if not proposal_errors else "invalid_plan_proposal"
                    ),
                    errors=errors,
                    tool_name=proposal_tool_name,
                    tool_arguments_hash=proposal_arguments_hash,
                    observation=proposal_observation,
                )
                if proposal_errors:
                    validation_errors = errors
                    last_planning_result = decision.planning_result
                    return continuing(
                        outcome="rejected",
                        reason_code="invalid_plan_proposal",
                    )
                assert task_graph is not None
                return terminal(_MissionLoopTerminal(
                    status="proposed",
                    message=decision.message,
                    reason_code="validated_plan_proposal",
                    planning_result=accepted_planning_result,
                    task_graph=task_graph,
                ))

            record(
                outcome="terminal",
                reason_code=decision.reason_code,
            )
            if decision.operation == "request_clarification":
                planning_result = decision.planning_result or MissionPlanningResult(
                    status="clarify",
                    message=decision.message,
                )
                return terminal(_MissionLoopTerminal(
                    status="clarification_required",
                    message=decision.message,
                    reason_code=decision.reason_code,
                    planning_result=planning_result,
                    validation_errors=validation_errors,
                ))
            planning_result = decision.planning_result or MissionPlanningResult(
                status="escalated",
                message=decision.message,
            )
            return terminal(_MissionLoopTerminal(
                status=(
                    "blocked"
                    if planning_result.status == "blocked"
                    else "escalated"
                ),
                message=decision.message,
                reason_code=decision.reason_code,
                planning_result=planning_result,
                validation_errors=validation_errors,
            ))

        def reconcile_pending(
            pending: AgentLoopPendingOperation,
            turn: AgentLoopTurn[_MissionLoopObservation],
        ) -> AgentLoopTransition[
            _MissionLoopObservation,
            _MissionLoopTerminal,
        ]:
            message = (
                "A side-effecting Mission Agent Tool may have run before "
                "restart; automatic replay is prohibited."
            )
            return AgentLoopTransition(
                status="escalated",
                operation=pending.operation,
                message=message,
                reason_code="agent_tool_effect_outcome_unknown",
                result=_MissionLoopTerminal(
                    status="escalated",
                    message=message,
                    reason_code="agent_tool_effect_outcome_unknown",
                    planning_result=MissionPlanningResult(
                        status="blocked",
                        message=message,
                    ),
                ),
            )

        loop_result = BoundedAgentLoop[
            _MissionLoopDecision,
            _MissionLoopObservation,
            _MissionLoopTerminal,
        ](
            limits=AgentLoopLimits(
                # This is only the outer bound. continuing() independently
                # enforces the original non-history planning allowance.
                max_iterations=self.limits.max_iterations + self.limits.max_history_queries + self.limits.max_memory_continuations + 1,
                timeout_seconds=self.limits.timeout_seconds,
            ),
            cancellation_requested=self.cancellation_requested,
            checkpoint_store=self.checkpoint_store,
            checkpoint_role="mission_coordinator",
            monotonic=self._monotonic,
            now=self._now,
        ).run(
            run_id=run_id,
            decide=decide,
            execute=execute,
            checkpoint_key=checkpoint_key,
            resume_checkpoint=resume_checkpoint,
            observation_from_checkpoint=(
                lambda value: _MissionLoopObservation.from_dict(value)
            ),
            adapter_state_provider=current_adapter_state,
            requires_reconciliation=(
                lambda control: (
                    control.decision is not None
                    and control.decision.operation == "execute_agent_tool"
                    and control.decision.tool_effect != "read"
                )
            ),
            reconcile_pending=reconcile_pending,
        )
        self._append_unexecuted_loop_attempts(
            loop_result=loop_result,
            controls=controls,
            attempts=attempts,
        )
        final = self._mission_terminal_from_loop(
            loop_result,
            validation_errors=validation_errors,
            attempts=attempts,
        )
        if final.reason_code in {"deliberation_timeout", "iteration_limit"} and memory_queries_used() and all(
            attempt.operation in MEMORY_READ_OPERATIONS | {"finalize_history", "answer_operator"} for attempt in attempts
        ):
            message = history_answer_fallback([item.to_dict() for item in observations], reason=final.reason_code)
            final = _MissionLoopTerminal(
                status="answered", message=message, reason_code="history_answer_incomplete",
                planning_result=MissionPlanningResult(status="answered", message=message),
            )
        return self._result(
            run_id=run_id,
            mission_id=mission_id,
            snapshot_id=state_snapshot.snapshot_id,
            status=final.status,
            message=final.message,
            started_at=loop_result.started_at,
            completed_at=loop_result.completed_at,
            attempts=attempts,
            observations=observations,
            reason_code=final.reason_code,
            validation_errors=final.validation_errors,
            planning_result=final.planning_result,
            task_graph=final.task_graph,
            observation_request=final.observation_request,
            timing=tuple(dict(item) for item in timing_records),
        )


    @staticmethod
    def _missing_relative_pose_clarification(
        *,
        command: str,
        read_request: MissionStateReadRequest,
        observations: list[MissionStateObservation],
    ) -> str | None:
        """Fail safely when a model repeats a pose read that returned no pose."""

        if (
            read_request.kind != "robot_state"
            or not command_has_relative_pose_reference(command)
        ):
            return None
        matching = next(
            (
                observation
                for observation in reversed(observations)
                if observation.kind == read_request.kind
                and observation.subject_id == read_request.subject_id
            ),
            None,
        )
        if matching is None:
            return None
        robot = matching.data.get("robot")
        if isinstance(robot, dict) and isinstance(robot.get("pose"), dict):
            return None
        robot_label = read_request.subject_id or "目标机器人"
        return (
            f"已识别任务中的相对返回目标，但当前冻结状态没有 {robot_label} "
            "可验证的 map 位姿，无法安全解析‘返回现在的位置’。"
            "请提供任务开始位置的具体地图坐标 (x, y)，或先恢复机器人 TF 位姿读取后重试。"
        )

    def _validate_plan_proposal(
        self,
        decision: MissionDeliberationDecision,
        *,
        mission_id: str,
        command: str,
        state_snapshot: MissionStateSnapshot,
        observations: list[MissionStateObservation],
        plan_revision: int,
        supersedes_plan_id: str | None,
        invalidation_evidence_ids: tuple[str, ...],
        proposal_validators: tuple[
            Callable[[MissionPlan], list[str]], ...
        ],
        allowed_robot_ids: Collection[str] | None = None,
        strict_plan_scope: bool = False,
    ) -> tuple[
        MissionPlanningResult,
        MissionTaskGraph | None,
        list[str],
    ]:
        assert decision.planning_result is not None
        accepted_planning_result = decision.planning_result
        task_graph: MissionTaskGraph | None = None
        allowed_scope: frozenset[str] | None = (
            frozenset(str(rid).strip() for rid in allowed_robot_ids if str(rid).strip())
            if allowed_robot_ids is not None
            else None
        )
        try:
            if decision.planning_result.graph_proposal is not None:
                compiled = self.graph_compiler.compile(
                    decision.planning_result.graph_proposal,
                    state_snapshot=state_snapshot,
                    mission_id=mission_id,
                    plan_id=f"{mission_id}:plan:{plan_revision}",
                    revision=plan_revision,
                    supersedes_plan_id=supersedes_plan_id,
                    invalidation_evidence_ids=invalidation_evidence_ids,
                    robot_assignments=decision.planning_result.robot_assignments,
                    allowed_robot_ids=allowed_scope,
                )
                task_graph = compiled.task_graph
                accepted_planning_result = replace(
                    decision.planning_result,
                    plan=compiled.plan,
                )
            else:
                assert decision.planning_result.plan is not None
                task_graph = task_graph_from_mission_plan(
                    decision.planning_result.plan,
                    mission_id=mission_id,
                    plan_id=f"{mission_id}:plan:{plan_revision}",
                    state_snapshot_id=state_snapshot.snapshot_id,
                    revision=plan_revision,
                    supersedes_plan_id=supersedes_plan_id,
                    invalidation_evidence_ids=invalidation_evidence_ids,
                )
            assert accepted_planning_result.plan is not None
            accepted_plan = accepted_planning_result.plan
            proposal_errors = []
            if allowed_scope is not None and (
                decision.planning_result.graph_proposal is not None or strict_plan_scope
            ):
                disallowed_robots = sorted({
                    subtask.robot_id
                    for subtask in accepted_plan.subtasks
                    if subtask.robot_id not in allowed_scope
                })
                if disallowed_robots:
                    proposal_errors.append(
                        "Mission plan targets robot(s) outside the allowed "
                        f"robot scope: {disallowed_robots}."
                    )
            if accepted_plan.command != command:
                proposal_errors.append(
                    "Mission plan command does not match the authenticated "
                    "operator dialogue."
                )
            proposal_errors.extend(MissionPlanValidator().validate(
                accepted_plan,
                self.registry,
                task_graph=task_graph,
            ))
            for validator in proposal_validators:
                proposal_errors.extend(
                    str(error)
                    for error in validator(accepted_plan)
                )
            proposal_errors = list(dict.fromkeys(proposal_errors))
            unresolved_belief_ids = _unobserved_unresolved_belief_ids(
                state_snapshot,
                observations,
            )
            if unresolved_belief_ids:
                proposal_errors.append(
                    "Mission plan proposal must inspect unresolved "
                    "environment beliefs before proposal: "
                    f"{unresolved_belief_ids}."
                )
            if decision.planning_result.graph_proposal is not None:
                assumed_belief_ids = sorted({
                    assumption.belief_id
                    for node in decision.planning_result.graph_proposal.nodes
                    for assumption in node.belief_assumptions
                })
                unobserved_assumption_ids = [
                    belief_id
                    for belief_id in assumed_belief_ids
                    if not _observations_contain_belief(
                        observations,
                        belief_id,
                    )
                ]
                if unobserved_assumption_ids:
                    proposal_errors.append(
                        "Mission graph belief assumptions must be "
                        "inspected before proposal: "
                        f"{unobserved_assumption_ids}."
                    )
            if plan_revision > 1:
                unknown_evidence_ids = sorted(
                    set(invalidation_evidence_ids)
                    - set(state_snapshot.evidence_ids)
                )
                if unknown_evidence_ids:
                    proposal_errors.append(
                        "Mission plan revision cites evidence absent from its "
                        f"state snapshot: {unknown_evidence_ids}."
                    )
                unobserved_evidence_ids = sorted(
                    evidence_id
                    for evidence_id in invalidation_evidence_ids
                    if not _observations_contain_evidence(
                        observations,
                        evidence_id,
                        required_kind=(
                            "environment_beliefs"
                            if state_snapshot.belief_projection_version == 1
                            else "environment_facts"
                        ),
                    )
                )
                if unobserved_evidence_ids:
                    evidence_surface = (
                        "beliefs"
                        if state_snapshot.belief_projection_version == 1
                        else "facts"
                    )
                    proposal_errors.append(
                        "Mission plan revision must inspect environment "
                        f"{evidence_surface} containing its invalidation evidence "
                        f"before proposal: {unobserved_evidence_ids}."
                    )
        except MissionGraphCompilationError as exc:
            proposal_errors = list(exc.errors)
        except Exception:
            logger.exception(
                "Mission deliberation could not project a plan proposal"
            )
            proposal_errors = [
                "Mission plan proposal could not be projected for validation."
            ]
        return accepted_planning_result, task_graph, proposal_errors

    def _append_unexecuted_loop_attempts(
        self,
        *,
        loop_result: AgentLoopResult[
            _MissionLoopObservation,
            _MissionLoopTerminal,
        ],
        controls: dict[int, _MissionLoopDecision],
        attempts: list[MissionDeliberationAttempt],
    ) -> None:
        recorded_iterations = {attempt.iteration for attempt in attempts}
        for loop_attempt in loop_result.attempts:
            if loop_attempt.iteration in recorded_iterations:
                continue
            control = controls.get(loop_attempt.iteration)
            decision = control.decision if control is not None else None
            context_manifest = (
                control.context_manifest if control is not None else None
            )
            reason_code = (
                "deliberation_timeout"
                if loop_attempt.reason_code == "loop_timeout"
                else loop_attempt.reason_code
            )
            attempts.append(MissionDeliberationAttempt(
                iteration=loop_attempt.iteration,
                operation=(
                    control.operation
                    if control is not None
                    else loop_attempt.operation
                ),
                outcome=loop_attempt.outcome,
                started_at=loop_attempt.started_at,
                completed_at=loop_result.completed_at,
                duration_ms=loop_attempt.duration_ms,
                reason_code=reason_code,
                read_request=(
                    decision.read_request if decision is not None else None
                ),
                observation_request=(
                    decision.observation_request
                    if decision is not None
                    else None
                ),
                validation_errors=(
                    control.validation_errors
                    if control is not None
                    else ()
                ),
                context_id=(
                    context_manifest.context_id
                    if context_manifest is not None
                    else None
                ),
                context_manifest=(
                    context_manifest.to_dict()
                    if context_manifest is not None
                    else None
                ),
            ))

    @staticmethod
    def _mission_terminal_from_loop(
        loop_result: AgentLoopResult[
            _MissionLoopObservation,
            _MissionLoopTerminal,
        ],
        *,
        validation_errors: tuple[str, ...],
        attempts: list[MissionDeliberationAttempt] = (),
    ) -> _MissionLoopTerminal:
        if loop_result.result is not None and loop_result.reason_code != "iteration_limit":
            return loop_result.result
        if loop_result.status == "cancelled":
            message = "Mission deliberation was cancelled."
            return _MissionLoopTerminal(
                status="cancelled",
                message=message,
                reason_code="cancelled",
                planning_result=MissionPlanningResult(
                    status="cancelled",
                    message=message,
                ),
            )
        if loop_result.status == "timed_out":
            message = "Mission deliberation exceeded its time limit."
            return _MissionLoopTerminal(
                status="timed_out",
                message=message,
                reason_code="deliberation_timeout",
                planning_result=MissionPlanningResult(
                    status="timed_out",
                    message=message,
                ),
            )
        if loop_result.reason_code == "iteration_limit":
            all_errors = list(validation_errors)
            for attempt in attempts:
                all_errors.extend(attempt.validation_errors)
            unbound_errors = [
                e for e in all_errors
                if "not bound" in str(e) or "explicit coordinate" in str(e) or "without an explicit" in str(e)
            ]
            if unbound_errors:
                clarification_question = (
                    "任务中包含未明确指定坐标的目标（例如‘返回现在的位置’或相对代词）。"
                    "请补充说明您希望前往的具体地图坐标 (x, y)，例如 (-2.0, -0.5)。"
                )
                return _MissionLoopTerminal(
                    status="clarification_required",
                    message=clarification_question,
                    reason_code="coordinate_grounding_required",
                    validation_errors=tuple(dict.fromkeys(all_errors)),
                    planning_result=MissionPlanningResult(
                        status="clarify",
                        message=clarification_question,
                    ),
                )
            message = "Mission deliberation exceeded its iteration limit."
            return _MissionLoopTerminal(
                status="blocked",
                message=message,
                reason_code="iteration_limit",
                validation_errors=validation_errors,
                planning_result=MissionPlanningResult(
                    status="blocked",
                    message=message,
                ),
            )
        message = "Mission deliberation runtime failed closed."
        return _MissionLoopTerminal(
            status="escalated",
            message=message,
            reason_code=loop_result.reason_code,
            validation_errors=validation_errors,
            planning_result=MissionPlanningResult(
                status="error",
                message=message,
            ),
        )

    def _decision_errors(
        self,
        decision: MissionDeliberationDecision,
    ) -> list[str]:
        errors: list[str] = []
        if (
            not isinstance(decision.operation, str)
            or decision.operation not in VALID_DELIBERATION_OPERATIONS
        ):
            errors.append(
                f"Unsupported mission deliberation operation: {decision.operation}"
            )
        if not isinstance(decision.message, str) or not decision.message.strip():
            errors.append("Mission deliberation decision message must not be empty.")
        if (
            not isinstance(decision.history_offset, int)
            or isinstance(decision.history_offset, bool)
            or decision.history_offset < 0
        ):
            errors.append("History offset must be a non-negative integer.")
        if decision.operation == "answer_operator" and decision.planning_result is not None:
            errors.append("answer_operator must not include a physical plan.")
        if decision.operation in {"query_world_entities", "read_world_evidence"}:
            if not isinstance(decision.world_query, dict):
                errors.append("World memory reads require object world_query.")
        elif decision.world_query is not None:
            errors.append("Only world memory reads accept world_query.")
        if decision.operation == "read_context_source":
            if not isinstance(decision.source_query, dict):
                errors.append("Original context reads require object source_query.")
        elif decision.source_query is not None:
            errors.append("Only original context reads accept source_query.")
        if decision.operation == "query_mission_memory":
            if not isinstance(decision.memory_tool_name, str) or not decision.memory_tool_name.strip():
                errors.append("Mission memory reads require non-empty memory_tool_name.")
            if not isinstance(decision.memory_query, dict):
                errors.append("Mission memory reads require object memory_query.")
        elif decision.memory_tool_name is not None or decision.memory_query is not None:
            errors.append("Only mission memory reads accept memory_tool_name and memory_query.")
        if decision.history_mission_id is not None and (
            decision.operation != "inspect_history" or not isinstance(decision.history_mission_id, str)
        ):
            errors.append("Only inspect_history accepts a string history_mission_id.")
        if not isinstance(decision.history_view, str) or decision.history_view not in {"all", "observations", "visual"}:
            errors.append("History view must be all, observations or visual.")
        if decision.operation == "inspect_state":
            if not isinstance(decision.read_request, MissionStateReadRequest):
                errors.append("inspect_state requires a read_request.")
            elif (
                not isinstance(decision.read_request.kind, str)
                or decision.read_request.kind not in VALID_READ_KINDS
            ):
                errors.append(
                    f"Unsupported mission state read kind: {decision.read_request.kind}"
                )
            elif (
                decision.read_request.subject_id is not None
                and not isinstance(decision.read_request.subject_id, str)
            ):
                errors.append("Mission state read subject_id must be a string.")
        elif decision.read_request is not None:
            errors.append(
                f"{decision.operation} must not include a read_request."
            )
        if decision.operation == "request_observation":
            if not isinstance(
                decision.observation_request,
                MissionObservationRequest,
            ):
                errors.append(
                    "request_observation requires an observation_request."
                )
        elif decision.observation_request is not None:
            errors.append(
                f"{decision.operation} must not include an "
                "observation_request."
            )
        if decision.operation == "execute_agent_tool":
            if (
                not isinstance(decision.tool_name, str)
                or not decision.tool_name.strip()
            ):
                errors.append(
                    "execute_agent_tool requires a non-empty tool_name."
                )
            if not isinstance(decision.tool_arguments, dict):
                errors.append(
                    "execute_agent_tool requires object tool_arguments."
                )
            if (
                not isinstance(decision.tool_effect, str)
                or not decision.tool_effect.strip()
            ):
                errors.append(
                    "execute_agent_tool requires a host-projected tool_effect."
                )
        elif (
            decision.tool_name is not None
            or decision.tool_arguments is not None
            or decision.tool_effect is not None
        ):
            errors.append(
                f"{decision.operation} must not include Agent Tool fields."
            )
        if decision.operation == "propose_plan":
            if (
                decision.planning_result is None
                or decision.planning_result.status != "planned"
                or (
                    decision.planning_result.plan is None
                    and decision.planning_result.graph_proposal is None
                )
            ):
                message = (
                    decision.planning_result.message
                    if decision.planning_result is not None
                    else ""
                )
                errors.append(
                    "propose_plan requires a planned MissionPlanningResult."
                    + (f" Planner error: {message}" if message else "")
                )
                # Keep the deterministic parser's actionable field errors in
                # the next model turn and persisted attempt. A generic wrapper
                # alone makes semantic repair impossible.
                audit = (
                    decision.planning_result.audit_record
                    if decision.planning_result is not None else None
                )
                if audit is not None:
                    for guard in audit.decisions:
                        for field in ('validation_errors', 'errors', 'error'):
                            details = guard.details.get(field, [])
                            if isinstance(details, str):
                                details = [details]
                            if isinstance(details, list):
                                errors.extend(
                                    detail[:2048] for detail in details[:16]
                                    if isinstance(detail, str) and detail.strip()
                                )
        return list(dict.fromkeys(errors))

    def _attempt(
        self,
        *,
        iteration: int,
        operation: str,
        outcome: str,
        started_at: str,
        started: float,
        reason_code: str | None = None,
        read_request: MissionStateReadRequest | None = None,
        observation_request: MissionObservationRequest | None = None,
        tool_name: str | None = None,
        tool_arguments_hash: str | None = None,
        validation_errors: tuple[str, ...] = (),
        context_manifest: MissionPlanningContextManifest | None = None,
    ) -> MissionDeliberationAttempt:
        return MissionDeliberationAttempt(
            iteration=iteration,
            operation=operation,
            outcome=outcome,
            started_at=started_at,
            completed_at=self._timestamp(),
            duration_ms=max(0.0, (self._monotonic() - started) * 1000),
            reason_code=reason_code,
            read_request=read_request,
            observation_request=observation_request,
            tool_name=tool_name,
            tool_arguments_hash=tool_arguments_hash,
            validation_errors=validation_errors,
            context_id=(
                context_manifest.context_id
                if context_manifest is not None
                else None
            ),
            context_manifest=(
                context_manifest.to_dict()
                if context_manifest is not None
                else None
            ),
        )

    def _result(
        self,
        *,
        run_id: str,
        mission_id: str,
        snapshot_id: str,
        status: str,
        message: str,
        started_at: str,
        attempts: list[MissionDeliberationAttempt],
        observations: list[MissionStateObservation],
        planning_result: MissionPlanningResult,
        reason_code: str | None = None,
        task_graph: MissionTaskGraph | None = None,
        validation_errors: tuple[str, ...] = (),
        observation_request: MissionObservationRequest | None = None,
        completed_at: str | None = None,
        timing: tuple[dict[str, Any], ...] = (),
    ) -> MissionDeliberationResult:
        return MissionDeliberationResult(
            run_id=run_id,
            mission_id=mission_id,
            snapshot_id=snapshot_id,
            status=status,
            message=message,
            started_at=started_at,
            completed_at=completed_at or self._timestamp(),
            attempts=tuple(attempts),
            observations=tuple(observations),
            planning_result=planning_result,
            task_graph=task_graph,
            reason_code=reason_code,
            validation_errors=validation_errors,
            observation_request=observation_request,
            timing=tuple(dict(item) for item in timing),
        )

    def _timestamp(self) -> str:
        return self._now().isoformat()


def _observations_contain_evidence(
    observations: list[MissionStateObservation],
    evidence_id: str,
    *,
    required_kind: str,
) -> bool:
    return any(
        observation.kind == required_kind
        and _contains_value(observation.data, evidence_id)
        for observation in observations
    )


def _observations_contain_belief(
    observations: list[MissionStateObservation],
    belief_id: str,
) -> bool:
    return any(
        observation.kind == "environment_beliefs"
        and _contains_value(observation.data, belief_id)
        for observation in observations
    )


def _unobserved_unresolved_belief_ids(
    state_snapshot: MissionStateSnapshot,
    observations: list[MissionStateObservation],
) -> list[str]:
    """Return sorted unresolved belief IDs not yet returned via environment_beliefs."""
    return sorted(
        belief.belief_id
        for belief in state_snapshot.environment_beliefs
        if belief.status != "confirmed"
        and not _observations_contain_belief(
            observations,
            belief.belief_id,
        )
    )


def _contains_value(value: Any, expected: str) -> bool:
    if isinstance(value, dict):
        return any(_contains_value(item, expected) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_value(item, expected) for item in value)
    return value == expected


def _planning_result_to_checkpoint(
    result: MissionPlanningResult,
) -> dict[str, Any]:
    return {
        "status": result.status,
        "message": result.message,
        "intent": result.intent,
    }


def _planning_result_from_checkpoint(
    value: Any,
) -> MissionPlanningResult | None:
    if not isinstance(value, dict):
        return None
    status = value.get("status")
    message = value.get("message")
    if not isinstance(status, str) or not isinstance(message, str):
        raise ValueError(
            "Mission checkpoint last_planning_result is invalid"
        )
    return MissionPlanningResult(
        status=status,
        message=message,
        intent=(
            value["intent"]
            if isinstance(value.get("intent"), str)
            else None
        ),
    )
