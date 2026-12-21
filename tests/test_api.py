"""Integration tests for session, metadata, and health API routes."""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from planweaver.api.dependencies import get_orchestrator
from planweaver.api.middleware import rate_limit_exception_handler
from planweaver.db.database import get_session as get_db_session
from planweaver.db.models import AvailableModel
from planweaver.models.plan import (
    CandidatePlan,
    CandidatePlanStatus,
    ExecutionStep,
    Plan,
    PlanSourceType,
    PlanStatus,
)

pytestmark = pytest.mark.integration

PLANNER_ANALYSIS_WITH_QUESTION = (
    '{"identified_constraints": [], '
    '"missing_information": ["What tech stack should the app use?"], '
    '"suggested_approach": "Outline the app architecture", '
    '"estimated_complexity": "medium"}'
)
PLANNER_ANALYSIS_WITHOUT_QUESTIONS = (
    '{"identified_constraints": [], '
    '"missing_information": [], '
    '"suggested_approach": "Deliver in phases", '
    '"estimated_complexity": "medium"}'
)
CANDIDATE_STEPS = [
    {
        "step_id": 1,
        "task": "Audit the current database",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [],
    },
    {
        "step_id": 2,
        "task": "Cut over production traffic",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [1],
    },
]
EXPECTED_SCENARIOS = {
    "Blog Post Generation",
    "Code Refactoring",
    "Data Analysis Report",
    "Market Competitor Analysis",
}


def _prompt_text(call: dict) -> str:
    if call.get("messages"):
        return "\n".join(str(message.get("content", "")) for message in call["messages"])
    chunks = []
    for message in call.get("contents") or []:
        for part in message.get("parts", []):
            chunks.append(part.get("text", ""))
    return "\n".join(chunks)


def _negotiator_output(
    intent: str,
    *,
    response_message: str,
    state_transition: str | None = None,
) -> str:
    return json.dumps(
        {
            "intent": intent,
            "response_message": response_message,
            "mutations": [],
            "state_transition": state_transition,
            "clarification_questions": [],
            "confidence": 0.9,
        }
    )


def _negotiator_responder(*outputs: str):
    responses = iter(outputs)

    def responder(call: dict) -> str:
        prompt = _prompt_text(call)
        assert "You are a planning assistant called the Negotiator" in prompt
        return next(responses)

    return responder


def _single_step(task: str = "Run the rollout", assigned_model: str = "test-model") -> ExecutionStep:
    return ExecutionStep(
        step_id=1,
        task=task,
        prompt_template_id="default",
        assigned_model=assigned_model,
    )


@pytest.fixture
def two_seeded_sessions(client, fake_llm):
    fake_llm.queue(PLANNER_ANALYSIS_WITH_QUESTION)
    first = client.post("/api/v1/sessions", json={"user_intent": "Create a web app"})
    assert first.status_code == 200
    first_id = first.json()["session_id"]

    fake_llm.queue(PLANNER_ANALYSIS_WITH_QUESTION)
    second = client.post("/api/v1/sessions", json={"user_intent": "Plan a mobile game"})
    assert second.status_code == 200
    second_id = second.json()["session_id"]

    orch = get_orchestrator()
    plan = orch.get_session(second_id)
    assert plan is not None
    orch.approve_candidate(plan, plan.candidate_plans[0].candidate_id)

    return first_id, second_id


@pytest.mark.parametrize("payload", [{}, {"user_intent": ""}])
def test_create_session_requires_user_intent(client, payload):
    response = client.post("/api/v1/sessions", json=payload)

    assert response.status_code == 422


def test_create_session_then_get_session_round_trip(client, fake_llm):
    fake_llm.queue(PLANNER_ANALYSIS_WITH_QUESTION)

    response = client.post("/api/v1/sessions", json={"user_intent": "Create a web app"})

    assert response.status_code == 200
    created = response.json()
    session_id = created["session_id"]
    assert isinstance(session_id, str) and session_id
    assert created["status"] == "BRAINSTORMING"
    assert [q["question"] for q in created["open_questions"]] == ["What tech stack should the app use?"]

    fetched = client.get(f"/api/v1/sessions/{session_id}")
    assert fetched.status_code == 200
    detail = fetched.json()
    assert detail["session_id"] == session_id
    assert detail["user_intent"] == "Create a web app"
    assert detail["status"] == "BRAINSTORMING"
    assert [q["question"] for q in detail["open_questions"]] == ["What tech stack should the app use?"]
    assert detail["external_contexts"] == []
    assert detail["execution_graph"] == []


def test_get_session_unknown_id_returns_404(client):
    response = client.get("/api/v1/sessions/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"] == "Session not found"


def test_list_sessions_returns_history_with_pagination(client, two_seeded_sessions):
    first_id, second_id = two_seeded_sessions

    response = client.get("/api/v1/sessions")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    assert payload["limit"] == 50
    assert payload["offset"] == 0
    sessions = {item["session_id"]: item for item in payload["sessions"]}
    assert set(sessions) == {first_id, second_id}
    assert sessions[first_id]["user_intent"] == "Create a web app"
    assert sessions[first_id]["status"] == "BRAINSTORMING"
    assert sessions[first_id]["scenario_name"] == "default"
    assert sessions[second_id]["user_intent"] == "Plan a mobile game"
    assert sessions[second_id]["status"] == "AWAITING_APPROVAL"

    page = client.get("/api/v1/sessions", params={"limit": 1, "offset": 0})
    assert page.status_code == 200
    page_payload = page.json()
    assert page_payload["total"] == 2
    assert page_payload["limit"] == 1
    assert page_payload["offset"] == 0
    assert len(page_payload["sessions"]) == 1


def test_list_sessions_query_filters_matching_intent(client, two_seeded_sessions):
    first_id, second_id = two_seeded_sessions

    response = client.get("/api/v1/sessions", params={"q": "web"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert [session["session_id"] for session in payload["sessions"]] == [first_id]

    response = client.get("/api/v1/sessions", params={"q": "MOBILE"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert [session["session_id"] for session in payload["sessions"]] == [second_id]


@pytest.mark.parametrize("params", [{"limit": 0}, {"offset": -1}])
def test_list_sessions_rejects_invalid_pagination(client, params):
    response = client.get("/api/v1/sessions", params=params)

    assert response.status_code == 422


def test_list_models_returns_only_active_db_models(client):
    db = get_db_session()
    try:
        db.add_all(
            [
                AvailableModel(
                    model_id="active-planner",
                    name="Active Planner",
                    provider="provider-one",
                    type="planner",
                    is_active=True,
                ),
                AvailableModel(
                    model_id="active-executor",
                    name="Active Executor",
                    provider="provider-two",
                    type="executor",
                    is_active=True,
                ),
                AvailableModel(
                    model_id="inactive-model",
                    name="Inactive Model",
                    provider="provider-three",
                    type="both",
                    is_active=False,
                ),
            ]
        )
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/models")

    assert response.status_code == 200
    models = response.json()["models"]
    assert {model["id"] for model in models} == {"active-planner", "active-executor"}
    by_id = {model["id"]: model for model in models}
    assert by_id["active-planner"]["name"] == "Active Planner"
    assert by_id["active-planner"]["type"] == "planner"
    assert by_id["active-planner"]["provider"] == "provider-one"
    assert by_id["active-executor"]["name"] == "Active Executor"
    assert by_id["active-executor"]["type"] == "executor"
    assert by_id["active-executor"]["provider"] == "provider-two"


def test_list_scenarios_returns_shipped_scenarios(client):
    response = client.get("/api/v1/scenarios")

    assert response.status_code == 200
    scenarios = response.json()["scenarios"]
    assert len(scenarios) == 4
    assert set(scenarios) == EXPECTED_SCENARIOS


def test_approve_and_execute_guards_reject_unready_session(client, fake_llm):
    fake_llm.queue(PLANNER_ANALYSIS_WITH_QUESTION)
    created = client.post("/api/v1/sessions", json={"user_intent": "Create a web app"})
    assert created.status_code == 200
    session_id = created.json()["session_id"]

    approve = client.post(f"/api/v1/sessions/{session_id}/approve")
    assert approve.status_code == 400
    assert "No execution steps to approve" in approve.json()["detail"]

    execute = client.post(f"/api/v1/sessions/{session_id}/execute")
    assert execute.status_code == 400
    assert execute.json()["detail"] == "Plan must be approved before execution"

    fetched = client.get(f"/api/v1/sessions/{session_id}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "BRAINSTORMING"


def test_approve_returns_validation_errors_as_400(client, plan_repository):
    plan = Plan(
        user_intent="Approve a rejected candidate",
        status=PlanStatus.AWAITING_APPROVAL,
        execution_graph=[_single_step("Kept execution graph")],
    )
    candidate = CandidatePlan(
        session_id=plan.session_id,
        title="Empty candidate",
        summary="No executable steps",
        source_type=PlanSourceType.LLM_GENERATED,
        source_model="test-model",
        status=CandidatePlanStatus.SELECTED,
        execution_graph=[],
    )
    plan.candidate_plans.append(candidate)
    plan.selected_candidate_id = candidate.candidate_id
    plan_repository.save(plan)

    response = client.post(f"/api/v1/sessions/{plan.session_id}/approve")

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert candidate.candidate_id in detail
    assert "critical issues" in detail


def test_done_transition_prefers_execution_complete_over_cancel(client, fake_llm, plan_repository):
    plan = Plan(
        user_intent="Finish the rollout",
        status=PlanStatus.EXECUTING,
        execution_graph=[_single_step()],
    )
    plan_repository.save(plan)
    fake_llm.responder = _negotiator_responder(
        _negotiator_output(
            "approve",
            response_message="Execution is complete.",
            state_transition="done",
        )
    )

    response = client.post(
        f"/api/v1/sessions/{plan.session_id}/message",
        json={"content": "Approve the completed run"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"] == "approve"
    assert payload["state_transition"] == "done"
    assert payload["state"] == "done"
    assert payload["session"]["status"] == "EXECUTING"


def test_message_endpoint_handles_brainstorming_plan_status(client, fake_llm, plan_repository):
    plan = Plan(
        user_intent="Refine the rollout",
        status=PlanStatus.BRAINSTORMING,
    )
    plan_repository.save(plan)
    fake_llm.responder = _negotiator_responder(
        _negotiator_output(
            "ask_question",
            response_message="What tradeoffs matter most?",
        )
    )

    response = client.post(
        f"/api/v1/sessions/{plan.session_id}/message",
        json={"content": "What should we optimize for?"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"] == "ask_question"
    assert payload["state"] == "planning"
    assert payload["session"]["status"] == "BRAINSTORMING"


def test_message_endpoint_preserves_valid_plan_status_for_done_transition(client, fake_llm, plan_repository):
    plan = Plan(
        user_intent="Refine the rollout",
        status=PlanStatus.AWAITING_APPROVAL,
    )
    plan_repository.save(plan)
    fake_llm.responder = _negotiator_responder(
        _negotiator_output(
            "reject",
            response_message="Stopping here.",
            state_transition="done",
        )
    )

    response = client.post(
        f"/api/v1/sessions/{plan.session_id}/message",
        json={"content": "Cancel this"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"] == "reject"
    assert payload["state_transition"] == "done"
    assert payload["state"] == "done"
    assert payload["session"]["status"] == "AWAITING_APPROVAL"


def test_message_endpoint_persists_convergence_across_requests(client, fake_llm, plan_repository):
    plan = Plan(
        user_intent="Refine the rollout",
        status=PlanStatus.AWAITING_APPROVAL,
        execution_graph=[_single_step("Draft the rollout checklist")],
    )
    plan_repository.save(plan)
    status_output = _negotiator_output(
        "status_query",
        response_message="Still waiting for approval.",
    )
    fake_llm.responder = _negotiator_responder(status_output, status_output)

    first = client.post(
        f"/api/v1/sessions/{plan.session_id}/message",
        json={"content": "Status?"},
    )
    second = client.post(
        f"/api/v1/sessions/{plan.session_id}/message",
        json={"content": "Status now?"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["convergence_status"]["rounds_without_change"] == 1
    assert second.json()["convergence_status"]["rounds_without_change"] == 2


def test_candidate_routes_approve_refine_branch_and_outcomes(client, fake_llm):
    fake_llm.queue(PLANNER_ANALYSIS_WITHOUT_QUESTIONS)
    fake_llm.queue(json.dumps({"steps": CANDIDATE_STEPS}))
    plan = get_orchestrator().start_session("Plan a data migration")
    session_id = plan.session_id
    candidate_id = plan.candidate_plans[0].candidate_id

    approved = client.post(f"/api/v1/sessions/{session_id}/candidates/{candidate_id}/approve")
    assert approved.status_code == 200
    approved_payload = approved.json()
    assert approved_payload["approved_candidate_id"] == candidate_id
    assert approved_payload["status"] == "AWAITING_APPROVAL"
    assert [step["task"] for step in approved_payload["execution_graph"]] == [
        "Audit the current database",
        "Cut over production traffic",
    ]
    assert approved_payload["execution_graph"][1]["dependencies"] == [1]

    refined = client.post(
        f"/api/v1/sessions/{session_id}/candidates/{candidate_id}/refine",
        json={"operation": "edit_step", "step_id": 1, "task": "Updated step"},
    )
    assert refined.status_code == 200
    refined_payload = refined.json()
    assert refined_payload["candidate"]["execution_graph"][0]["task"] == "Updated step"
    assert refined_payload["execution_graph"][0]["task"] == "Updated step"

    branched = client.post(
        f"/api/v1/sessions/{session_id}/candidates/{candidate_id}/branch",
        json={"title": "Branch"},
    )
    assert branched.status_code == 200
    branch_payload = branched.json()
    assert branch_payload["candidate"]["parent_candidate_id"] == candidate_id
    assert branch_payload["candidate"]["title"] == "Branch"
    assert branch_payload["candidate"]["execution_graph"][0]["task"] == "Updated step"

    listed = client.get(f"/api/v1/sessions/{session_id}/candidates")
    assert listed.status_code == 200
    listed_payload = listed.json()
    candidates_by_id = {candidate["candidate_id"]: candidate for candidate in listed_payload["candidates"]}
    assert set(candidates_by_id) == {
        candidate_id,
        branch_payload["candidate"]["candidate_id"],
    }
    assert listed_payload["selected_candidate_id"] == candidate_id
    assert listed_payload["approved_candidate_id"] == candidate_id

    outcomes = client.get(f"/api/v1/sessions/{session_id}/outcomes")
    assert outcomes.status_code == 200
    outcome_events = {outcome["event_type"] for outcome in outcomes.json()["outcomes"]}
    assert {
        "candidate_approved",
        "candidate_refined",
        "candidate_branched",
    } <= outcome_events

    invalid = client.post(
        f"/api/v1/sessions/{session_id}/candidates/{candidate_id}/refine",
        json={"operation": "unknown_operation"},
    )
    assert invalid.status_code == 400
    assert "Unsupported refine operation" in invalid.json()["detail"]


def test_health_returns_healthy(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_rate_limit_exception_handler_returns_429_contract():
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "client": ("127.0.0.1", 1),
        }
    )

    exc: Any = SimpleNamespace(retry_after=30)
    response = rate_limit_exception_handler(request, exc)

    assert response.status_code == 429
    body = json.loads(bytes(response.body))
    assert "rate limit" in body["detail"].lower()
    assert body["retry_after"] == "30"
    assert response.headers["Retry-After"] == "30"
