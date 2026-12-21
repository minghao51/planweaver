"""Integration tests for the SSE execution stream route."""

from __future__ import annotations

import json

import pytest

from planweaver.db.repositories import PlanRepository
from planweaver.models.plan import ExecutionStep, Plan, PlanStatus, StepStatus

pytestmark = pytest.mark.integration


def _parse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        lines = block.splitlines()
        event_type = next(line[len("event: ") :] for line in lines if line.startswith("event: "))
        data = next(line[len("data: ") :] for line in lines if line.startswith("data: "))
        events.append((event_type, json.loads(data)))
    return events


def _completed_plan(session_id: str, output: str = "Step finished") -> Plan:
    return Plan(
        session_id=session_id,
        user_intent="Stream a completed execution",
        status=PlanStatus.COMPLETED,
        execution_graph=[
            ExecutionStep(
                step_id=1,
                task="Audit the current database",
                prompt_template_id="default",
                assigned_model="executor-model",
                status=StepStatus.COMPLETED,
                output=output,
            )
        ],
    )


def _failed_plan(session_id: str) -> Plan:
    return Plan(
        session_id=session_id,
        user_intent="Stream a failed execution",
        status=PlanStatus.FAILED,
        execution_graph=[
            ExecutionStep(
                step_id=1,
                task="Cut over production traffic",
                prompt_template_id="default",
                assigned_model="executor-model",
                status=StepStatus.FAILED,
                error="Connection refused",
            )
        ],
    )


def test_stream_unknown_session_returns_sse_error_event(client):
    response = client.get("/api/v1/sessions/does-not-exist/stream")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_events(response.text)
    assert len(events) == 1
    event_type, data = events[0]
    assert event_type == "error"
    assert "session not found" in data["message"].lower()


def test_stream_completed_plan_emits_connected_step_completed_and_execution_complete(
    client,
):
    session_id = "sess-stream-completed"
    PlanRepository().save(_completed_plan(session_id, output="Migration audited"))

    response = client.get(f"/api/v1/sessions/{session_id}/stream")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_events(response.text)
    assert [event_type for event_type, _ in events] == [
        "connected",
        "step_completed",
        "execution_complete",
    ]
    assert events[0][1]["session_id"] == session_id
    assert events[1][1]["step_id"] == 1
    assert events[1][1]["task"] == "Audit the current database"
    assert events[1][1]["output"] == "Migration audited"
    assert events[2][1]["total_steps"] == 1
    assert events[2][1]["completed"] == 1


def test_stream_failed_plan_emits_step_failed_with_error(client):
    session_id = "sess-stream-failed"
    PlanRepository().save(_failed_plan(session_id))

    response = client.get(f"/api/v1/sessions/{session_id}/stream")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_events(response.text)
    assert [event_type for event_type, _ in events][:2] == ["connected", "step_failed"]
    assert events[1][1]["step_id"] == 1
    assert events[1][1]["error"] == "Connection refused"


def test_stream_failed_plan_emits_execution_failed(client):
    session_id = "sess-stream-execution-failed"
    PlanRepository().save(_failed_plan(session_id))

    response = client.get(f"/api/v1/sessions/{session_id}/stream")

    event_types = [event_type for event_type, _ in _parse_events(response.text)]
    assert "execution_failed" in event_types
