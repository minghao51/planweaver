"""End-to-end API journeys against the real FastAPI app, real services and tmp DB."""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.e2e

ANALYSIS_WITHOUT_QUESTIONS = {
    "identified_constraints": [],
    "missing_information": [],
    "suggested_approach": "Deliver in verified phases",
    "estimated_complexity": "medium",
}
JOURNEY_STEPS = [
    {
        "step_id": 1,
        "task": "Inventory legacy tables",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [],
    },
    {
        "step_id": 2,
        "task": "Cut over reads",
        "prompt_template_id": "default",
        "assigned_model": "executor-model",
        "dependencies": [1],
    },
]
JOURNEY_PROPOSALS = [
    {
        "title": "Phased migration",
        "description": "Move in verified phases with a rollback checkpoint",
        "pros": ["Lower risk", "Reversible"],
        "cons": ["Takes longer"],
    }
]
LIGHTWEIGHT_ANALYSIS = {
    "1": {
        "estimated_step_count": 2,
        "complexity_score": "Medium",
        "estimated_time_minutes": 10,
        "estimated_cost_usd": 0.004,
        "risk_factors": ["Cutover window", "Data drift"],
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


def _journey_responder(call: dict) -> str:
    prompt = _prompt_text(call)
    if prompt.startswith("Task:"):
        task = prompt.removeprefix("Task:").split("\n", 1)[0].strip()
        return f"completed: {task}"
    if "task decomposition expert" in prompt:
        return json.dumps(ANALYSIS_WITHOUT_QUESTIONS)
    if "expert task decomposer" in prompt:
        return json.dumps({"steps": JOURNEY_STEPS})
    if "strategic advisor" in prompt:
        return json.dumps({"proposals": JOURNEY_PROPOSALS})
    if "analyzing planning proposals" in prompt:
        return json.dumps(LIGHTWEIGHT_ANALYSIS)
    raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")


def test_api_planning_journey_create_select_approve_and_execute(client, fake_llm):
    fake_llm.responder = _journey_responder

    # 1. Create the session: intent analysis + baseline candidate decomposition.
    created = client.post("/api/v1/sessions", json={"user_intent": "Plan a migration"})
    assert created.status_code == 200
    session_id = created.json()["session_id"]
    assert created.json()["status"] == "BRAINSTORMING"

    # 2. Generate strawman proposals (plus lightweight analysis).
    proposals = client.get(f"/api/v1/sessions/{session_id}/proposals")
    assert proposals.status_code == 200
    proposal_list = proposals.json()["proposals"]
    assert [proposal["id"] for proposal in proposal_list] == ["1"]
    assert proposal_list[0]["title"] == "Phased migration"

    # 3. Select a proposal: one candidate per planning style is decomposed.
    selected = client.post(f"/api/v1/sessions/{session_id}/proposals/1/select")
    assert selected.status_code == 200
    selected_payload = selected.json()
    proposal_candidates = [
        candidate for candidate in selected_payload["candidate_plans"] if candidate["proposal_id"] == "1"
    ]
    assert {candidate["planning_style"] for candidate in proposal_candidates} == {
        "baseline",
        "fast",
        "risk_averse",
        "cost_aware",
    }
    baseline = next(candidate for candidate in proposal_candidates if candidate["planning_style"] == "baseline")
    assert selected_payload["selected_candidate_id"] == baseline["candidate_id"]
    assert selected_payload["locked_constraints"]["selected_approach"] == "Phased migration"

    # 4. Adopt the baseline candidate graph, then approve the session plan.
    adopted = client.post(f"/api/v1/sessions/{session_id}/candidates/{baseline['candidate_id']}/approve")
    assert adopted.status_code == 200
    adopted_payload = adopted.json()
    assert adopted_payload["approved_candidate_id"] == baseline["candidate_id"]
    assert [step["task"] for step in adopted_payload["execution_graph"]] == [
        "Inventory legacy tables",
        "Cut over reads",
    ]

    approved = client.post(f"/api/v1/sessions/{session_id}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "APPROVED"

    # 5. The approved session exposes the adopted graph and the approval outcome.
    approved_detail = client.get(f"/api/v1/sessions/{session_id}")
    assert approved_detail.status_code == 200
    approved_payload = approved_detail.json()
    assert approved_payload["status"] == "APPROVED"
    assert [step["task"] for step in approved_payload["execution_graph"]] == [
        "Inventory legacy tables",
        "Cut over reads",
    ]
    assert approved_payload["execution_graph"][1]["dependencies"] == [1]
    assert any(outcome["event_type"] == "plan_approved" for outcome in approved_payload["planning_outcomes"])

    # 6. Execute the approved plan: both steps run in dependency order.
    executed = client.post(f"/api/v1/sessions/{session_id}/execute", json={})
    assert executed.status_code == 200
    executed_payload = executed.json()
    assert executed_payload["status"] == "COMPLETED"
    expected_outputs = {
        "step_1": "completed: Inventory legacy tables",
        "step_2": "completed: Cut over reads",
    }
    assert executed_payload["final_output"] == expected_outputs
    assert [step["status"] for step in executed_payload["execution_graph"]] == [
        "COMPLETED",
        "COMPLETED",
    ]
    for step in executed_payload["execution_graph"]:
        assert step["output"] == expected_outputs[f"step_{step['step_id']}"]

    # 7. The completed session persists the outputs and the execution outcome.
    final = client.get(f"/api/v1/sessions/{session_id}")
    assert final.status_code == 200
    final_payload = final.json()
    assert final_payload["status"] == "COMPLETED"
    assert final_payload["final_output"] == expected_outputs
    assert [step["status"] for step in final_payload["execution_graph"]] == [
        "COMPLETED",
        "COMPLETED",
    ]
    assert any(outcome["event_type"] == "execution_completed" for outcome in final_payload["planning_outcomes"])


def test_api_context_upload_journey_attaches_context_and_references(client, fake_llm):
    fake_llm.queue(json.dumps(ANALYSIS_WITHOUT_QUESTIONS))
    fake_llm.queue(json.dumps({"steps": JOURNEY_STEPS}))
    created = client.post("/api/v1/sessions", json={"user_intent": "Plan a migration"})
    assert created.status_code == 200
    session_id = created.json()["session_id"]

    upload = client.post(
        f"/api/v1/sessions/{session_id}/context/upload",
        files={
            "file": (
                "cutover-notes.txt",
                b"Use phased rollout with rollback checkpoints.\n",
                "text/plain",
            )
        },
    )
    assert upload.status_code == 200
    upload_payload = upload.json()
    assert upload_payload["source_type"] == "file_upload"
    assert upload_payload["filename"] == "cutover-notes.txt"
    assert upload_payload["status"] == "added"

    detail = client.get(f"/api/v1/sessions/{session_id}")
    assert detail.status_code == 200
    payload = detail.json()
    assert [context["source_type"] for context in payload["external_contexts"]] == ["file_upload"]
    uploaded_context = payload["external_contexts"][0]
    assert uploaded_context["id"] == upload_payload["context_id"]
    assert uploaded_context["metadata"]["filename"] == "cutover-notes.txt"
    assert "phased rollout" in uploaded_context["content_summary"]

    assert payload["candidate_plans"]
    assert payload["candidate_plans"][0]["context_references"] == ["file_upload:cutover-notes.txt"]
