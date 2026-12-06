from __future__ import annotations

import pytest

from fireclaw_core.agent.harness import TOOL_PROTOCOL_REPAIR_MARKER

from fireclaw_core.agent.robot_deliberation import (
    LLMRobotAgentDecisionPolicy,
    ROBOT_TASK_BLOCKED_TOOL,
    ROBOT_TASK_COMPLETE_TOOL,
    ROBOT_TASK_ESCALATE_TOOL,
    RobotAgentDecision,
    RobotAgentDeliberationLimits,
    RobotAgentDeliberationRuntime,
)
from fireclaw_core.agent.robot_agent import (
    RobotAgentPlannerError,
    RobotAgentTaskEnvelope,
)
from fireclaw_core.agent.loop_checkpoint import (
    JsonlAgentLoopCheckpointStore,
)
from fireclaw_core.provider.provider import (
    ChatCompletion,
    ProviderAPIError,
    ProviderTimeoutError,
    TokenUsage,
    ToolCall,
)
from fireclaw_core.task.task_contract import StructuredRobotTask


class SequencePolicy:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.requests = []

    def decide(self, request):
        self.requests.append(request)
        return self.decisions.pop(0)


class FakeProviderRuntime:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def chat_completion(
        self,
        *,
        messages,
        tools,
        temperature=0.0,
        max_tokens=4096,
        tool_choice=None,
    ):
        assert tool_choice == "required"
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        return self.response

    def status(self):
        return {"type": "fake", "model": "fake-model"}


def _point_completion(*names):
    inputs = {"x": 1.48, "y": -1.58, "yaw": 0.0, "frame_id": "map"}
    return ChatCompletion(
        content=None,
        tool_calls=[ToolCall(
            id=f"call-{index}", name=name,
            arguments=(inputs if name == "navigate_to_point" else {
                "message": "已到达检查点。", "message_locale": "zh-CN",
            } if name == "complete_robot_task" else {}),
        ) for index, name in enumerate(names)],
        usage=TokenUsage(10, 20, 30), model="fake-model", finish_reason="tool_calls",
    )


def _point_context():
    def schema(name):
        return {"type": "function", "function": {
            "name": name, "parameters": {"type": "object", "properties": {}},
        }}
    return {
        "robot_state": {"robot_id": "robot-1", "online": True},
        "environment_state": {},
        "skill_tools": [schema("navigate_to_point")],
        "agent_tools": [schema("navigation_get_pose"), schema("move_base_navigation_status")],
    }


class SequenceProviderRuntime(FakeProviderRuntime):
    def __init__(self, responses):
        super().__init__(None)
        self.responses = list(responses)

    def chat_completion(self, **kwargs):
        assert self.responses, "Unexpected extra model call"
        self.response = self.responses.pop(0)
        return super().chat_completion(**kwargs)


@pytest.mark.parametrize("batch", [
    ("navigation_get_pose", "move_base_navigation_status"),
    ("navigate_to_point", "complete_robot_task"),
    ("navigate_to_point", "navigate_to_point"),
    (),
])
def test_point_navigation_recovers_bad_count_without_executing_rejected_batch(tmp_path, batch):
    provider = SequenceProviderRuntime([
        _point_completion(*batch), _point_completion("navigate_to_point"),
        _point_completion("complete_robot_task"),
    ])
    task = StructuredRobotTask(
        task_id="checkpoint", robot_id="robot-1", task_type="navigation",
        command="前往检查点", required_skills=["navigate_to_point"],
        target={"frame_id": "map", "pose": {"x": 1.48, "y": -1.58, "yaw": 0.0}},
    )
    skill_calls, diagnostic_calls, events = [], [], []

    def execute(step):
        skill_calls.append(step)
        return _success(step)

    store = JsonlAgentLoopCheckpointStore(tmp_path / "loops.jsonl")
    result = RobotAgentDeliberationRuntime(
        policy=LLMRobotAgentDecisionPolicy(provider), checkpoint_store=store,
    ).run(
        task, fallback_robot_id="robot-1", context_provider=_point_context,
        execute_skill=execute,
        execute_agent_tool=lambda *args: diagnostic_calls.append(args),
        event_sink=lambda event_type, payload: events.append((event_type, payload)),
    )

    assert result.status == "completed"
    assert len(provider.calls) == 3
    assert len(skill_calls) == 1
    assert skill_calls[0].skill_name == "navigate_to_point"
    assert skill_calls[0].inputs == {"x": 1.48, "y": -1.58, "yaw": 0.0, "frame_id": "map"}
    assert diagnostic_calls == []
    assert TOOL_PROTOCOL_REPAIR_MARKER in provider.calls[1]["messages"][0]["content"]
    decision = next(payload for kind, payload in events if kind == "robot_agent.decision")
    repair = decision["context_manifest"]["tool_protocol_repair"]
    assert repair["received_tool_names"] == list(batch)
    assert repair["status"] == "succeeded"
    assert store.latest(result.run_id).adapter_state["skill_execution_count"] == 1


def test_point_navigation_rejects_repeated_batches_without_any_dispatch(tmp_path):
    provider = SequenceProviderRuntime([
        _point_completion("navigation_get_pose", "move_base_navigation_status"),
        _point_completion("navigate_to_point", "complete_robot_task"),
        _point_completion("navigate_to_point"),  # Must never be requested.
    ])
    task = StructuredRobotTask(
        task_id="checkpoint", task_type="navigation", required_skills=["navigate_to_point"],
        target={"frame_id": "map", "pose": {"x": 1.48, "y": -1.58, "yaw": 0.0}},
    )
    calls = []
    store = JsonlAgentLoopCheckpointStore(tmp_path / "loops.jsonl")
    result = RobotAgentDeliberationRuntime(
        policy=LLMRobotAgentDecisionPolicy(provider), checkpoint_store=store,
    ).run(
        task, fallback_robot_id="robot-1", context_provider=_point_context,
        execute_skill=lambda *args: calls.append(args),
        execute_agent_tool=lambda *args: calls.append(args),
    )
    assert result.status == "failed"
    assert len(provider.calls) == 2
    assert calls == []
    assert result.error["code"] == "invalid_tool_call_count"
    repair = result.error["tool_protocol_repair"]
    assert repair["status"] == "failed"
    assert repair["received_tool_names"] == ["navigation_get_pose", "move_base_navigation_status"]
    assert result.error["tool_names"] == ["navigate_to_point", "complete_robot_task"]
    assert store.latest(result.run_id).error == result.error
    assert store.latest(result.run_id).adapter_state["skill_execution_count"] == 0


@pytest.mark.parametrize("failure,code,http_status", [
    (ProviderAPIError(429, "Rate limit"), "provider_api_error", 429),
    (ProviderTimeoutError("timeout"), "provider_timeout", None),
    (None, "invalid_tool_call_count", None),
])
def test_robot_policy_failure_survives_checkpoint_and_never_executes(
    tmp_path, failure, code, http_status,
):
    provider = FakeProviderRuntime(ChatCompletion(
        content="advisory text, no operation", tool_calls=[],
        usage=TokenUsage(10, 2048, 2058), model="fake-model", finish_reason="length",
    ))
    if failure is not None:
        def fail(**kwargs):
            raise failure
        provider.chat_completion = fail
    store = JsonlAgentLoopCheckpointStore(tmp_path / "robot-loops.jsonl")
    calls = []
    result = RobotAgentDeliberationRuntime(
        policy=LLMRobotAgentDecisionPolicy(provider), checkpoint_store=store,
    ).run(
        _single_skill_task(), fallback_robot_id="robot-1",
        context_provider=lambda: _policy_request().context,
        execute_skill=lambda *args: calls.append(args),
    )
    assert result.status == "failed"
    assert result.reason_code == "policy_error"
    assert result.error["code"] == code
    assert result.error.get("http_status") == http_status
    assert result.error["model"] == "fake-model"
    assert calls == []
    assert result.observations == ()
    checkpoint = store.latest(result.run_id)
    assert checkpoint.error == result.error
    assert checkpoint.adapter_state["skill_execution_count"] == 0
    if failure is None:
        assert result.error["finish_reason"] == "length"
        assert result.error["tool_call_count"] == 0


def _task(*, risk_level="low"):
    return StructuredRobotTask(
        task_id="task-1",
        mission_id="mission-1",
        robot_id="robot-1",
        task_type="search",
        command="去二楼搜索",
        target={"floor": 2},
        required_skills=["navigate_to_waypoint", "victim_search"],
        risk_level=risk_level,
    )


def _success(step):
    return {
        "status": "completed",
        "safety": {"status": "allow"},
        "execution": {
            "status": "succeeded",
            "steps": [
                {
                    "skill_name": step.skill_name,
                    "status": "succeeded",
                    "output": {"floor": 2},
                }
            ],
        },
    }


def _single_skill_task():
    return StructuredRobotTask(
        task_id="task-resume",
        mission_id="mission-1",
        robot_id="robot-1",
        task_type="navigate",
        command="去二楼",
        target={"floor": 2},
        required_skills=["navigate_to_waypoint"],
        risk_level="low",
    )


def test_robot_deliberation_returns_skill_results_to_policy():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="navigate",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="execute_skill",
                message="search",
                tool_name="victim_search",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="complete",
                message="victim search completed",
            ),
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {"robot_state": {"current_floor": 2}},
        execute_skill=_success,
    )

    assert result.status == "completed"
    assert policy.requests[1].observations[0].tool_name == "navigate_to_waypoint"
    assert policy.requests[1].observations[0].status == "succeeded"
    assert result.result["succeeded_skills"] == [
        "navigate_to_waypoint",
        "victim_search",
    ]


def test_robot_deliberation_can_recover_after_failed_skill():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="try navigation",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="execute_skill",
                message="retry after refreshed state",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="execute_skill",
                message="search",
                tool_name="victim_search",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(operation="complete", message="done"),
        ]
    )
    calls = 0

    def execute(step):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "status": "failed",
                "safety": {"status": "allow"},
                "execution": {
                    "status": "failed",
                    "steps": [
                        {
                            "skill_name": step.skill_name,
                            "status": "failed",
                            "failure_category": "target_unreachable",
                        }
                    ],
                },
            }
        return _success(step)

    result = RobotAgentDeliberationRuntime(
        policy=policy,
        limits=RobotAgentDeliberationLimits(
            max_iterations=5,
            timeout_seconds=30,
            max_skill_executions=4,
        ),
    ).run(
        _task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=execute,
    )

    assert result.status == "completed"
    assert policy.requests[1].observations[0].status == "failed"
    assert policy.requests[1].observations[0].reason_code == "target_unreachable"


def test_robot_deliberation_escalation_preserves_evidence_references():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="escalate",
                message="Navigation remains stalled after bounded diagnostics.",
                reason_code="persistent_navigation_stall",
                evidence_ids=("ros1:diagnostic:123", "action:timed-out:456"),
            )
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _single_skill_task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=_success,
    )

    assert result.status == "escalated"
    assert result.reason_code == "persistent_navigation_stall"
    assert result.result == {
        "status": "escalated",
        "reason_code": "persistent_navigation_stall",
        "evidence_ids": [
            "ros1:diagnostic:123",
            "action:timed-out:456",
        ],
    }


def test_robot_deliberation_rejects_premature_completion():
    policy = SequencePolicy(
        [
            RobotAgentDecision(operation="complete", message="done"),
            RobotAgentDecision(
                operation="blocked",
                message="required work is incomplete",
                reason_code="incomplete",
            ),
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=_success,
    )

    assert result.status == "blocked"
    assert policy.requests[1].observations[0].reason_code == (
        "required_skills_incomplete"
    )


def test_robot_deliberation_blocks_skill_outside_task_envelope():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="unsafe expansion",
                tool_name="deploy_hose",
                inputs={},
            )
        ]
    )
    task = _task()
    task = StructuredRobotTask(
        **{
            **task.to_dict(),
            "allowed_skills": ["navigate_to_waypoint", "victim_search"],
        }
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        task,
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=_success,
    )

    assert result.status == "blocked"
    assert result.reason_code == "action_policy_rejected"


def test_robot_deliberation_escalates_high_risk_action():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="navigate",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            )
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _task(risk_level="high"),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=_success,
    )

    assert result.status == "escalated"
    assert result.reason_code == "action_policy_rejected"


def test_robot_deliberation_cannot_reason_past_safety_gate_block():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="navigate",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="execute_skill",
                message="try another action",
                tool_name="victim_search",
                inputs={"floor": 2},
            ),
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=lambda step: {
            "status": "block",
            "safety": {"status": "block"},
            "execution": None,
        },
    )

    assert result.status == "blocked"
    assert result.reason_code == "safety_gate_terminal"
    assert len(policy.requests) == 1


def test_robot_deliberation_preserves_physical_confirmation_boundary():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="navigate",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            )
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _single_skill_task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=lambda step: {
            "status": "awaiting_confirmation",
            "safety": {"status": "require_confirmation"},
            "execution": {"status": "failed", "steps": []},
        },
    )

    assert result.status == "escalated"
    assert result.reason_code == "safety_gate_terminal"
    assert result.observations[-1].status == "approval_required"
    assert result.observations[-1].output["status"] == (
        "awaiting_confirmation"
    )
    assert len(policy.requests) == 1


def test_robot_deliberation_reconciles_finished_skill_without_replay(
    tmp_path,
):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "robot-loop.jsonl")
    dispatched = {}

    def dispatch_then_lose_process(step):
        dispatched[step.operation_id] = _success(step)
        raise SystemExit("simulated robot process loss")

    with pytest.raises(SystemExit, match="simulated robot process loss"):
        RobotAgentDeliberationRuntime(
            policy=SequencePolicy([
                RobotAgentDecision(
                    operation="execute_skill",
                    message="navigate",
                    tool_name="navigate_to_waypoint",
                    inputs={"floor": 2},
                ),
            ]),
            checkpoint_store=store,
        ).run(
            _single_skill_task(),
            fallback_robot_id="robot-1",
            context_provider=lambda: {},
            execute_skill=dispatch_then_lose_process,
        )

    replayed = []
    result = RobotAgentDeliberationRuntime(
        policy=SequencePolicy([
            RobotAgentDecision(operation="complete", message="done"),
        ]),
        checkpoint_store=store,
    ).run(
        _single_skill_task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=lambda step: replayed.append(step),
        reconcile_skill=lambda operation_id, step: dispatched[operation_id],
    )

    assert result.status == "completed"
    assert replayed == []
    assert result.result["succeeded_skills"] == ["navigate_to_waypoint"]
    assert result.observations[0].status == "succeeded"
    assert store.latest("robot:robot-1:task:task-resume").status == (
        "completed"
    )


def test_robot_deliberation_escalates_unknown_physical_outcome(
    tmp_path,
):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "robot-loop.jsonl")

    with pytest.raises(SystemExit):
        RobotAgentDeliberationRuntime(
            policy=SequencePolicy([
                RobotAgentDecision(
                    operation="execute_skill",
                    message="navigate",
                    tool_name="navigate_to_waypoint",
                    inputs={"floor": 2},
                ),
            ]),
            checkpoint_store=store,
        ).run(
            _single_skill_task(),
            fallback_robot_id="robot-1",
            context_provider=lambda: {},
            execute_skill=lambda step: (_ for _ in ()).throw(
                SystemExit("lost")
            ),
        )

    replayed = []
    policy = SequencePolicy([
        RobotAgentDecision(operation="complete", message="must not decide"),
    ])
    result = RobotAgentDeliberationRuntime(
        policy=policy,
        checkpoint_store=store,
    ).run(
        _single_skill_task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=lambda step: replayed.append(step),
        reconcile_skill=lambda operation_id, step: {
            "reconciliation_status": "unknown",
        },
    )

    assert result.status == "escalated"
    assert result.reason_code == "physical_action_outcome_unknown"
    assert replayed == []
    assert policy.requests == []
    checkpoint = store.latest("robot:robot-1:task:task-resume")
    assert checkpoint.is_recoverable
    assert checkpoint.pending_operation is not None


def test_llm_robot_agent_policy_returns_one_skill_decision():
    runtime = FakeProviderRuntime(
        ChatCompletion(
            content=None,
            tool_calls=[
                ToolCall(
                    id="call-1",
                    name="navigate_to_waypoint",
                    arguments={"floor": 2},
                )
            ],
            usage=TokenUsage(1, 1, 2),
            model="fake-model",
            finish_reason="tool_calls",
        )
    )
    request = _policy_request()
    request.context["skill_tools"] = [
        {
            "type": "function",
            "function": {
                "name": "navigate_to_waypoint",
                "description": "Navigate.",
                "parameters": {
                    "type": "object",
                    "properties": {"floor": {"type": "integer"}},
                    "required": ["floor"],
                },
            },
        }
    ]

    decision = LLMRobotAgentDecisionPolicy(runtime).decide(request)

    assert decision.operation == "execute_skill"
    assert decision.tool_name == "navigate_to_waypoint"
    assert decision.inputs == {"floor": 2}
    tool_names = [
        item["function"]["name"] for item in runtime.calls[0]["tools"]
    ]
    assert "complete_robot_task" in tool_names
    assert "report_robot_task_blocked" in tool_names


def test_llm_robot_agent_policy_rejects_multiple_operations_in_one_turn():
    runtime = FakeProviderRuntime(
        ChatCompletion(
            content=None,
            tool_calls=[
                ToolCall(
                    id="call-1",
                    name="navigate_to_waypoint",
                    arguments={"floor": 2},
                ),
                ToolCall(
                    id="call-2",
                    name="complete_robot_task",
                    arguments={"message": "done"},
                ),
            ],
            usage=TokenUsage(1, 1, 2),
            model="fake-model",
            finish_reason="tool_calls",
        )
    )
    request = _policy_request()
    request.context["skill_tools"] = [
        {
            "type": "function",
            "function": {
                "name": "navigate_to_waypoint",
                "description": "Navigate.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    with pytest.raises(RobotAgentPlannerError, match="exactly one"):
        LLMRobotAgentDecisionPolicy(runtime).decide(request)


def test_terminal_tool_schemas_require_the_operator_message_locale():
    for schema, required_name in (
        (ROBOT_TASK_COMPLETE_TOOL, "message"),
        (ROBOT_TASK_BLOCKED_TOOL, "reason"),
        (ROBOT_TASK_ESCALATE_TOOL, "reason"),
    ):
        parameters = schema["function"]["parameters"]
        assert "message_locale" in parameters["properties"]
        assert parameters["properties"]["message_locale"]["enum"] == [
            "zh-CN"
        ]
        assert required_name in parameters["required"]
        assert "message_locale" in parameters["required"]


def test_llm_terminal_decision_is_host_rendered_in_simplified_chinese():
    runtime = FakeProviderRuntime(
        ChatCompletion(
            content=None,
            tool_calls=[
                ToolCall(
                    id="call-1",
                    name="complete_robot_task",
                    arguments={
                        "message": "Task completed successfully.",
                        "message_locale": "en-US",
                    },
                )
            ],
            usage=TokenUsage(1, 1, 2),
            model="fake-model",
            finish_reason="tool_calls",
        )
    )

    decision = LLMRobotAgentDecisionPolicy(runtime).decide(_policy_request())

    assert decision.operation == "complete"
    assert decision.message == "任务已完成。"
    assert decision.message_locale == "zh-CN"


def test_robot_deliberation_normalizes_legacy_terminal_policy_messages():
    policy = SequencePolicy(
        [
            RobotAgentDecision(
                operation="execute_skill",
                message="navigate",
                tool_name="navigate_to_waypoint",
                inputs={"floor": 2},
            ),
            RobotAgentDecision(
                operation="complete",
                message="Task completed in English.",
                message_locale="en-US",
            ),
        ]
    )

    result = RobotAgentDeliberationRuntime(policy=policy).run(
        _single_skill_task(),
        fallback_robot_id="robot-1",
        context_provider=lambda: {},
        execute_skill=_success,
    )

    assert result.status == "completed"
    assert result.message == "任务已完成。"
    assert result.result["status"] == "completed"


def _policy_request():
    from fireclaw_core.agent.robot_deliberation import (
        RobotAgentDeliberationRequest,
    )

    return RobotAgentDeliberationRequest(
        envelope=RobotAgentTaskEnvelope(
            task_id="task-1",
            mission_id="mission-1",
            robot_id="robot-1",
            command="去二楼搜索",
            task_type="search",
            target={"floor": 2},
            allowed_skills=[
                "navigate_to_waypoint",
                "victim_search",
            ],
            required_skills=[
                "navigate_to_waypoint",
                "victim_search",
            ],
            constraints={},
            risk_level="low",
            operator_id=None,
        ),
        iteration=1,
        remaining_iterations=5,
        context={
            "robot_state": {"current_floor": 1},
            "environment_state": {},
        },
        observations=(),
    )
