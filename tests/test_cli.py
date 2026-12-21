"""End-to-end tests for the Click CLI over a real Orchestrator and the tmp DB."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from planweaver.cli import cli
from planweaver.db.repositories import PlanRepository
from planweaver.models.plan import PlanStatus, StepStatus
from planweaver.orchestrator import Orchestrator

pytestmark = pytest.mark.e2e

ANALYSIS_WITHOUT_QUESTIONS = {
    "identified_constraints": ["Python 3.13"],
    "missing_information": [],
    "suggested_approach": "Deliver incrementally in phases",
    "estimated_complexity": "medium",
}
ANALYSIS_WITH_QUESTION = {
    "identified_constraints": [],
    "missing_information": ["Which framework?"],
    "suggested_approach": "Outline the migration before choosing a framework",
    "estimated_complexity": "medium",
}
STEPS = [
    {
        "step_id": 1,
        "task": "Audit current database",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [],
    },
    {
        "step_id": 2,
        "task": "Cut over traffic",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [1],
    },
    {
        "step_id": 3,
        "task": "Verify metrics",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [2],
    },
]
PROPOSALS = [
    {
        "title": "Phased rollout",
        "description": "Migrate in small batches with checkpoints",
        "pros": ["Lower risk", "Easy rollback"],
        "cons": ["Slower than a big bang"],
    }
]
LIGHTWEIGHT_ANALYSIS = {
    "1": {
        "estimated_step_count": 3,
        "complexity_score": "Medium",
        "estimated_time_minutes": 15,
        "estimated_cost_usd": 0.01,
        "risk_factors": ["Rollback complexity"],
    }
}


def _prompt_text(call: dict) -> str:
    """Flatten everything that was sent to the vendor (litellm messages or gemini contents)."""
    if call.get("messages"):
        return "\n".join(str(message.get("content", "")) for message in call["messages"])
    chunks = []
    for message in call.get("contents") or []:
        for part in message.get("parts", []):
            chunks.append(part.get("text", ""))
    return "\n".join(chunks)


def _cli_responder(analysis: dict):
    def responder(call: dict) -> str:
        prompt = _prompt_text(call)
        if prompt.startswith("Task:"):
            task = prompt.removeprefix("Task:").split("\n", 1)[0].strip()
            return f"completed: {task}"
        if "task decomposition expert" in prompt:
            return json.dumps(analysis)
        if "expert task decomposer" in prompt:
            return json.dumps({"steps": STEPS})
        if "strategic advisor" in prompt:
            return json.dumps({"proposals": PROPOSALS})
        if "analyzing planning proposals" in prompt:
            return json.dumps(LIGHTWEIGHT_ANALYSIS)
        raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")

    return responder


def test_plan_command_creates_session_and_shows_proposals(fake_llm):
    fake_llm.responder = _cli_responder(ANALYSIS_WITHOUT_QUESTIONS)
    runner = CliRunner()

    result = runner.invoke(cli, ["plan", "Create a web app"], input="n\n")

    assert result.exit_code == 0, result.output
    summary = PlanRepository().list_summaries()
    assert summary["total"] == 1
    session_id = summary["sessions"][0]["session_id"]
    assert f"Session created: {session_id}" in result.output
    assert "Status: BRAINSTORMING" in result.output
    assert "Phased rollout" in result.output

    plan = PlanRepository().get(session_id)
    assert plan is not None
    assert plan.user_intent == "Create a web app"
    assert plan.status == PlanStatus.BRAINSTORMING
    assert plan.candidate_plans
    assert [step.task for step in plan.candidate_plans[0].execution_graph] == [
        "Audit current database",
        "Cut over traffic",
        "Verify metrics",
    ]


def test_plan_command_confirm_executes_seeded_candidate(fake_llm):
    fake_llm.responder = _cli_responder(ANALYSIS_WITHOUT_QUESTIONS)
    runner = CliRunner()

    result = runner.invoke(cli, ["plan", "Create a web app"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Plan approved!" in result.output
    assert "Execution completed: COMPLETED" in result.output
    assert "completed: Audit current database" in result.output

    summary = PlanRepository().list_summaries()
    session_id = summary["sessions"][0]["session_id"]
    stored = PlanRepository().get(session_id)
    assert stored is not None
    assert stored.status == PlanStatus.COMPLETED
    assert len(stored.execution_graph) == len(STEPS)
    for step in stored.execution_graph:
        assert step.status == StepStatus.COMPLETED
        assert step.output
    assert stored.final_output == {
        "step_1": "completed: Audit current database",
        "step_2": "completed: Cut over traffic",
        "step_3": "completed: Verify metrics",
    }
    assert any(outcome.event_type == "execution_completed" for outcome in stored.planning_outcomes)


def test_plan_command_asks_clarifying_questions_and_records_answer(fake_llm):
    fake_llm.responder = _cli_responder(ANALYSIS_WITH_QUESTION)
    runner = CliRunner()

    result = runner.invoke(cli, ["plan", "Create a web app"], input="FastAPI\nn\n")

    assert result.exit_code == 0, result.output
    assert "Which framework?" in result.output
    summary = PlanRepository().list_summaries()
    assert summary["total"] == 1
    plan = PlanRepository().get(summary["sessions"][0]["session_id"])
    assert plan is not None
    assert plan.status == PlanStatus.AWAITING_APPROVAL
    question = plan.open_questions[0]
    assert question.question == "Which framework?"
    assert question.answered is True
    assert question.answer == "FastAPI"
    assert plan.locked_constraints[question.id] == "FastAPI"
    assert [step.task for step in plan.execution_graph] == [
        "Audit current database",
        "Cut over traffic",
        "Verify metrics",
    ]


def test_execute_command_reports_missing_session(fake_llm):
    runner = CliRunner()

    result = runner.invoke(cli, ["execute", "missing-session"])

    assert result.exit_code == 0, result.output
    assert "not found" in result.output


def test_execute_command_refuses_non_approved_session(fake_llm):
    fake_llm.responder = _cli_responder(ANALYSIS_WITHOUT_QUESTIONS)
    plan = Orchestrator().start_session("Plan a migration")
    assert plan.status == PlanStatus.BRAINSTORMING
    runner = CliRunner()

    result = runner.invoke(cli, ["execute", plan.session_id])

    assert result.exit_code == 0, result.output
    assert "APPROVED" in result.output
    stored = PlanRepository().get(plan.session_id)
    assert stored is not None
    assert stored.status == PlanStatus.BRAINSTORMING


def test_execute_command_runs_approved_plan(fake_llm):
    fake_llm.responder = _cli_responder(ANALYSIS_WITHOUT_QUESTIONS)
    orchestrator = Orchestrator()
    plan = orchestrator.start_session("Plan a migration")
    assert plan.selected_candidate_id is not None

    orchestrator.approve_candidate(plan, plan.selected_candidate_id)
    assert plan.status == PlanStatus.AWAITING_APPROVAL
    orchestrator.approve_plan(plan)
    assert plan.status == PlanStatus.APPROVED

    runner = CliRunner()
    result = runner.invoke(cli, ["execute", plan.session_id])

    assert result.exit_code == 0, result.output
    assert "Execution completed: COMPLETED" in result.output

    stored = PlanRepository().get(plan.session_id)
    assert stored is not None
    assert stored.status == PlanStatus.COMPLETED
    assert len(stored.execution_graph) == len(STEPS)
    for step in stored.execution_graph:
        assert step.status == StepStatus.COMPLETED
        assert step.output

    assert stored.final_output == {
        "step_1": "completed: Audit current database",
        "step_2": "completed: Cut over traffic",
        "step_3": "completed: Verify metrics",
    }
    assert any(outcome.event_type == "execution_completed" for outcome in stored.planning_outcomes)
