"""Integration tests for planner/executor model overrides on real services."""

from __future__ import annotations

import json

import pytest

from planweaver.db.repositories import EXECUTOR_OVERRIDE_KEY, PLANNER_OVERRIDE_KEY
from planweaver.models.plan import (
    CandidatePlan,
    CandidatePlanStatus,
    ExecutionStep,
    Plan,
    PlanSourceType,
    PlanStatus,
)
from planweaver.orchestrator import Orchestrator

ANALYSIS_JSON = json.dumps(
    {
        "identified_constraints": [],
        "missing_information": [],
        "suggested_approach": "Deliver incrementally",
        "estimated_complexity": "medium",
    }
)
STEPS_JSON = json.dumps(
    {
        "steps": [
            {
                "step_id": 1,
                "task": "Initial task",
                "prompt_template_id": "default",
                "assigned_model": "test-model",
                "dependencies": [],
            }
        ]
    }
)
PROPOSALS_JSON = json.dumps(
    {
        "proposals": [
            {
                "title": "Approach 1",
                "description": "Do it directly",
                "pros": ["fast"],
                "cons": ["risky"],
            }
        ]
    }
)
LIGHTWEIGHT_ANALYSIS_JSON = json.dumps(
    {
        "proposals": {
            "1": {
                "estimated_step_count": 2,
                "complexity_score": "Medium",
                "estimated_time_minutes": 4,
                "estimated_cost_usd": 0.002,
                "risk_factors": ["risk"],
            }
        }
    }
)


def _prompt_text(call: dict) -> str:
    if call.get("messages"):
        return "\n".join(str(message.get("content", "")) for message in call["messages"])
    chunks = []
    for message in call.get("contents") or []:
        for part in message.get("parts", []):
            chunks.append(part.get("text", ""))
    return "\n".join(chunks)


def _planner_responder(call: dict) -> str:
    prompt = _prompt_text(call)
    if "task decomposition expert" in prompt:
        return ANALYSIS_JSON
    if "expert task decomposer" in prompt:
        return STEPS_JSON
    if "strategic advisor" in prompt:
        return PROPOSALS_JSON
    if "analyzing planning proposals" in prompt:
        return LIGHTWEIGHT_ANALYSIS_JSON
    raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("planner_model", "executor_model"),
    [
        pytest.param("planner-override", "executor-override", id="explicit-overrides"),
        pytest.param(None, None, id="no-overrides"),
    ],
)
def test_start_session_applies_explicit_or_default_planner_model(
    orchestrator: Orchestrator,
    fake_llm,
    planner_model: str | None,
    executor_model: str | None,
):
    fake_llm.responder = _planner_responder

    plan = orchestrator.start_session(
        "Test intent",
        planner_model=planner_model,
        executor_model=executor_model,
    )

    assert plan.planner_model == planner_model
    assert plan.executor_model == executor_model
    expected_model = planner_model or orchestrator.planner_model
    assert fake_llm.calls
    assert set(fake_llm.models_called) == {expected_model}


@pytest.mark.integration
def test_model_overrides_persist_without_leaking_sentinels(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _planner_responder

    plan = orchestrator.start_session(
        "Test intent",
        planner_model="planner-override",
        executor_model="executor-override",
    )
    retrieved = orchestrator.get_session(plan.session_id)

    assert retrieved is not None
    assert retrieved.planner_model == "planner-override"
    assert retrieved.executor_model == "executor-override"
    assert PLANNER_OVERRIDE_KEY not in retrieved.locked_constraints
    assert EXECUTOR_OVERRIDE_KEY not in retrieved.locked_constraints


@pytest.mark.integration
def test_follow_up_proposal_call_uses_plan_override(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _planner_responder
    plan = orchestrator.start_session("Test intent", planner_model="planner-override")

    start = len(fake_llm.calls)
    proposals = orchestrator.get_strawman_proposals(plan)

    new_calls = fake_llm.calls[start:]
    assert proposals
    assert new_calls
    assert new_calls[0]["model"] == "planner-override"


@pytest.mark.integration
def test_all_follow_up_proposal_calls_use_plan_override(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _planner_responder
    plan = orchestrator.start_session("Test intent", planner_model="planner-override")

    start = len(fake_llm.calls)
    orchestrator.get_strawman_proposals(plan)

    new_calls = fake_llm.calls[start:]
    assert new_calls
    assert {call["model"] for call in new_calls} == {"planner-override"}


@pytest.mark.integration
def test_answer_questions_uses_plan_override(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _planner_responder
    plan = orchestrator.start_session("Test intent", planner_model="planner-override")

    start = len(fake_llm.calls)
    orchestrator.answer_questions(plan, {})

    new_calls = fake_llm.calls[start:]
    assert new_calls
    assert {call["model"] for call in new_calls} == {"planner-override"}


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("executor_model", "expected_model"),
    [
        pytest.param("executor-override", "executor-override", id="plan-executor-override"),
        pytest.param(None, "step-model", id="step-assigned-model"),
    ],
)
async def test_execute_honours_executor_override_or_step_model(
    orchestrator: Orchestrator,
    fake_llm,
    executor_model: str | None,
    expected_model: str,
):
    plan = Plan(
        user_intent="Execute the approved plan",
        status=PlanStatus.APPROVED,
        executor_model=executor_model,
        execution_graph=[
            ExecutionStep(
                step_id=1,
                task="Run work",
                prompt_template_id="default",
                assigned_model="step-model",
            )
        ],
    )
    fake_llm.queue("done")
    run_plan = orchestrator.execute

    result = await run_plan(plan)

    assert result.status == PlanStatus.COMPLETED
    assert fake_llm.calls[-1]["model"] == expected_model


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    "status",
    [status for status in PlanStatus if status is not PlanStatus.APPROVED],
    ids=lambda status: status.value,
)
async def test_execute_refuses_non_approved_plan(orchestrator: Orchestrator, fake_llm, status: PlanStatus):
    plan = Plan(
        user_intent="Not approved yet",
        status=status,
        execution_graph=[
            ExecutionStep(
                step_id=1,
                task="Run work",
                prompt_template_id="default",
                assigned_model="step-model",
            )
        ],
    )

    run_plan = orchestrator.execute
    with pytest.raises(ValueError, match="APPROVED"):
        await run_plan(plan)

    assert fake_llm.calls == []


@pytest.mark.integration
def test_approve_plan_refuses_empty_graph(orchestrator: Orchestrator, fake_llm):
    plan = Plan(user_intent="Empty plan", execution_graph=[])

    with pytest.raises(ValueError, match="No candidate execution graph"):
        orchestrator.approve_plan(plan)

    assert plan.status == PlanStatus.BRAINSTORMING
    assert fake_llm.calls == []


def _replan_responder(call: dict) -> str:
    prompt = _prompt_text(call)
    if "refining only part of an execution plan" in prompt:
        return json.dumps(
            {
                "steps": [
                    {
                        "step_id": 1,
                        "task": "Generate output (refined)",
                        "prompt_template_id": "default",
                        "assigned_model": "executor-model",
                        "dependencies": [],
                    },
                    {
                        "step_id": 2,
                        "task": "Use refined output",
                        "prompt_template_id": "default",
                        "assigned_model": "executor-model",
                        "dependencies": [1],
                    },
                ]
            }
        )
    if prompt.startswith("Task:"):
        task = prompt.removeprefix("Task:").split("\n", 1)[0].strip()
        if task == "Generate output":
            return "error: generated output failed validation"
        return f"completed: {task}"
    raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")


def _drift_responder(call: dict) -> str:
    prompt = _prompt_text(call)
    if prompt.startswith("Task:"):
        return "error: repeated drift"
    raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")


def _candidate_plan(steps: list[ExecutionStep]) -> CandidatePlan:
    return CandidatePlan(
        session_id="test-session",
        title="Approved candidate",
        summary="Baseline",
        source_type=PlanSourceType.LLM_GENERATED,
        source_model="planner-model",
        status=CandidatePlanStatus.APPROVED,
        execution_graph=steps,
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_execute_replans_when_observer_signal_is_present(orchestrator: Orchestrator, fake_llm):
    candidate = _candidate_plan(
        [
            ExecutionStep(
                step_id=1,
                task="Generate output",
                prompt_template_id="default",
                assigned_model="executor-model",
                dependencies=[],
            ),
            ExecutionStep(
                step_id=2,
                task="Use output",
                prompt_template_id="default",
                assigned_model="executor-model",
                dependencies=[1],
            ),
        ]
    )
    plan = Plan(
        session_id="test-session",
        user_intent="Test intent",
        status=PlanStatus.APPROVED,
        approved_candidate_id=candidate.candidate_id,
        selected_candidate_id=candidate.candidate_id,
        candidate_plans=[candidate],
        execution_graph=[ExecutionStep(**step.model_dump()) for step in candidate.execution_graph],
    )
    fake_llm.responder = _replan_responder

    result = await orchestrator.execute(plan)

    assert result.status == PlanStatus.COMPLETED
    assert result.metadata["observer_replan_count"] == 1
    assert [step.task for step in result.execution_graph] == [
        "Generate output (refined)",
        "Use refined output",
    ]
    assert result.final_output == {
        "step_1": "completed: Generate output (refined)",
        "step_2": "completed: Use refined output",
    }
    outcome_events = {outcome.event_type for outcome in result.planning_outcomes}
    assert {"observer_replan_triggered", "execution_completed"} <= outcome_events
    assert "observer_replan_limit_reached" not in outcome_events


@pytest.mark.asyncio
@pytest.mark.integration
async def test_execute_fails_when_observer_replan_limit_is_reached(orchestrator: Orchestrator, fake_llm):
    plan = Plan(
        session_id="test-session",
        user_intent="Test intent",
        status=PlanStatus.APPROVED,
        metadata={
            "observer_replan_count": 1,
            "max_replans_per_session": 1,
        },
        execution_graph=[
            ExecutionStep(
                step_id=1,
                task="Run work",
                prompt_template_id="default",
                assigned_model="executor-model",
            )
        ],
    )
    fake_llm.responder = _drift_responder

    result = await orchestrator.execute(plan)

    assert result.status == PlanStatus.FAILED
    assert result.metadata["observer_replan_count"] == 1
    outcome_events = {outcome.event_type for outcome in result.planning_outcomes}
    assert "observer_replan_limit_reached" in outcome_events
    assert "observer_replan_triggered" not in outcome_events
