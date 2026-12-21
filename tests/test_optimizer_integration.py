"""Integration tests for the optimizer API routes over real services and the tmp DB."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from planweaver.api.dependencies import get_orchestrator
from planweaver.db.database import get_session
from planweaver.db.models import UserRating

pytestmark = pytest.mark.integration

RUBRIC_KEYS = {
    "completeness",
    "feasibility",
    "constraint_satisfaction",
    "dependency_correctness",
    "risk_coverage",
    "verification_quality",
    "adaptability",
    "cost_realism",
    "time_realism",
    "execution_readiness",
}
RUBRIC_SCORES = {
    "completeness": 8.0,
    "feasibility": 7.0,
    "constraint_satisfaction": 6.0,
    "dependency_correctness": 7.0,
    "risk_coverage": 6.5,
    "verification_quality": 7.5,
    "adaptability": 6.0,
    "cost_realism": 7.0,
    "time_realism": 7.0,
    "execution_readiness": 8.0,
}
# (8 + 7 + 6 + 7 + 6.5 + 7.5 + 6 + 7 + 7 + 8) / 10
RUBRIC_MEAN = 7.0
RUBRIC_RESPONSE = json.dumps(
    {
        "rubric_scores": RUBRIC_SCORES,
        "strengths": ["Clear ordered steps"],
        "weaknesses": ["No cost breakdown"],
        "blocking_issues": [],
        "confidence": 0.7,
    }
)

ANALYSIS = {
    "identified_constraints": [],
    "missing_information": [],
    "suggested_approach": "Deliver in phases",
    "estimated_complexity": "medium",
}
SEED_STEPS = [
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

RATING_SCORES = {
    "feasibility": 8.0,
    "cost_efficiency": 7.0,
    "time_efficiency": 9.0,
    "complexity": 6.5,
    "risk_level": 7.5,
}
RATING_MEAN = 7.6


def _prompt_text(call: dict) -> str:
    """Flatten everything that was sent to the vendor (litellm messages or gemini contents)."""
    if call.get("messages"):
        return "\n".join(str(message.get("content", "")) for message in call["messages"])
    chunks = []
    for message in call.get("contents") or []:
        for part in message.get("parts", []):
            chunks.append(part.get("text", ""))
    return "\n".join(chunks)


def _seed_session(client, fake_llm, intent: str = "Plan a data migration") -> str:
    """Create a real session (with a seeded candidate) through the API."""
    fake_llm.queue(json.dumps(ANALYSIS))
    fake_llm.queue(json.dumps(SEED_STEPS))
    response = client.post("/api/v1/sessions", json={"user_intent": intent})
    assert response.status_code == 200
    return response.json()["session_id"]


def _optimizer_responder(call: dict) -> str:
    prompt = _prompt_text(call)
    if "task decomposition expert" in prompt:
        return json.dumps(ANALYSIS)
    if "expert task decomposer" in prompt:
        return json.dumps(SEED_STEPS)
    if "planning optimization expert" in prompt:
        return json.dumps(
            {
                "execution_graph": [
                    {
                        "step_id": 1,
                        "task": "Run the migration checklist",
                        "prompt_template_id": "default",
                        "assigned_model": "executor-model",
                        "dependencies": [],
                    }
                ],
                "metadata": {
                    "step_count": 1,
                    "complexity_score": "low",
                    "optimization_notes": "Collapsed into a checklist",
                    "estimated_time_minutes": 10,
                    "estimated_cost_usd": 0.02,
                },
            }
        )
    if "Rate this plan:" in prompt:
        return json.dumps({"ratings": RATING_SCORES, "reasoning": "Solid plan."})
    raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/manual
# ---------------------------------------------------------------------------


def test_manual_plan_normalizes_evaluates_ranks_and_persists(client, fake_llm):
    session_id = _seed_session(client, fake_llm)
    fake_llm.responder = lambda call: RUBRIC_RESPONSE

    response = client.post(
        "/api/v1/optimizer/manual",
        json={
            "session_id": session_id,
            "title": "Warehouse cutover",
            "plan_text": ("Collect raw events\nTransform and validate records\nLoad into the warehouse"),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    normalized = payload["normalized_plan"]
    plan_id = normalized["id"]

    assert normalized["source_type"] == "manual"
    assert normalized["title"] == "Warehouse cutover"
    assert [step["description"] for step in normalized["steps"]] == [
        "Collect raw events",
        "Transform and validate records",
        "Load into the warehouse",
    ]
    assert any("success criteria" in warning.lower() for warning in normalized["normalization_warnings"])

    evaluations = payload["evaluations"]
    assert set(evaluations) == {"claude-3.5-sonnet", "gpt-4o", "deepseek-chat"}
    for judge_model, evaluation in evaluations.items():
        assert evaluation["plan_id"] == plan_id
        assert evaluation["judge_model"] == judge_model
        assert set(evaluation["rubric_scores"]) == RUBRIC_KEYS
        assert evaluation["overall_score"] == RUBRIC_MEAN

    ranking = payload["ranking"]
    assert [item["plan_id"] for item in ranking] == [plan_id]
    assert ranking[0]["rank"] == 1
    assert ranking[0]["final_score"] == RUBRIC_MEAN

    # The manual plan was registered on the session as a candidate.
    session = client.get(f"/api/v1/sessions/{session_id}").json()
    manual_candidates = [candidate for candidate in session["candidate_plans"] if candidate["source_type"] == "manual"]
    assert [candidate["title"] for candidate in manual_candidates] == ["Warehouse cutover"]
    assert [step["task"] for step in manual_candidates[0]["execution_graph"]] == [
        "Collect raw events",
        "Transform and validate records",
        "Load into the warehouse",
    ]

    # Normalized plan + evaluations were persisted under the session.
    results = client.get(f"/api/v1/optimizer/results/{session_id}")
    assert results.status_code == 200
    persisted = results.json()
    assert [record["id"] for record in persisted["normalized_plans"]] == [plan_id]
    assert {record["judge_model"] for record in persisted["evaluations"]} == set(evaluations)
    assert {record["plan_id"] for record in persisted["evaluations"]} == {plan_id}


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/compare
# ---------------------------------------------------------------------------

STRONG_PLAN = {
    "title": "Phased migration",
    "description": "Move in three verified stages",
    "success_criteria": ["Zero downtime cutover"],
    "constraints": ["Keep the existing public API"],
    "risks": ["Data drift", "Rollback failure"],
    "fallbacks": ["Restore from snapshot"],
    "estimated_time_minutes": 120,
    "estimated_cost_usd": 15,
    "steps": [
        {
            "step_id": "s1",
            "description": "Audit current data",
            "validation": ["Inventory signed off"],
        },
        {
            "step_id": "s2",
            "description": "Migrate in batches",
            "dependencies": ["s1"],
            "validation": ["Row counts match"],
        },
        {
            "step_id": "s3",
            "description": "Cut over traffic",
            "dependencies": ["s2"],
            "validation": ["Smoke tests pass"],
        },
    ],
}

WEAK_PLAN = {
    "title": "Big bang",
    "description": "Replace everything at once",
    "steps": [{"step_id": "w1", "description": "Swap the database"}],
}


def test_compare_endpoint_ranks_stronger_plan_and_persists_comparison(client, fake_llm):
    session_id = _seed_session(client, fake_llm)
    # Judge failure forces the evaluator's offline heuristic path for deterministic scores.
    fake_llm.fail_models = {"judge-a"}

    response = client.post(
        "/api/v1/optimizer/compare",
        json={
            "session_id": session_id,
            "plans": [STRONG_PLAN, WEAK_PLAN],
            "judge_models": ["judge-a"],
        },
    )

    assert response.status_code == 200
    payload = response.json()

    ids_by_title = {plan["title"]: plan["id"] for plan in payload["normalized_plans"]}
    assert set(ids_by_title) == {"Phased migration", "Big bang"}
    strong_id = ids_by_title["Phased migration"]
    weak_id = ids_by_title["Big bang"]

    assert set(payload["evaluations"]) == {strong_id, weak_id}
    for plan_id in (strong_id, weak_id):
        assert set(payload["evaluations"][plan_id]) == {"judge-a"}
        evaluation = payload["evaluations"][plan_id]["judge-a"]
        assert evaluation["plan_id"] == plan_id
        assert set(evaluation["rubric_scores"]) == RUBRIC_KEYS
    assert (
        payload["evaluations"][strong_id]["judge-a"]["overall_score"]
        > payload["evaluations"][weak_id]["judge-a"]["overall_score"]
    )

    comparisons = payload["comparisons"]
    assert len(comparisons) == 1
    comparison = comparisons[0]
    assert comparison["left_plan_id"] == strong_id
    assert comparison["right_plan_id"] == weak_id
    assert comparison["winner_plan_id"] == strong_id
    assert comparison["margin"] in {"narrow", "moderate", "clear"}
    assert comparison["judge_model"] == "aggregate"

    ranking = payload["ranking"]
    assert [item["plan_id"] for item in ranking] == [strong_id, weak_id]
    assert [item["rank"] for item in ranking] == [1, 2]

    persisted = client.get(f"/api/v1/optimizer/results/{session_id}").json()
    assert [record["winner_plan_id"] for record in persisted["pairwise_comparisons"]] == [strong_id]
    assert {record["id"] for record in persisted["normalized_plans"]} == {
        strong_id,
        weak_id,
    }


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/optimize
# ---------------------------------------------------------------------------


def test_optimize_accepts_short_legacy_proposal_id_and_reports_missing_candidate(client, fake_llm):
    response = client.post("/api/v1/optimizer/optimize", json={"selected_proposal_id": "1"})

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "Candidate" in detail
    assert "1" in detail


def test_optimize_generates_and_persists_variant_for_seeded_candidate(client, fake_llm):
    fake_llm.responder = _optimizer_responder
    orch = get_orchestrator()
    plan = orch.start_session("Plan a migration")
    candidate_id = plan.candidate_plans[0].candidate_id

    response = client.post(
        "/api/v1/optimizer/optimize",
        json={
            "session_id": plan.session_id,
            "candidate_id": candidate_id,
            "optimization_types": ["simplified"],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == plan.session_id
    # The rating path (status/ratings) is covered by test_optimize_reports_completed_rating_for_seeded_candidate.
    assert len(payload["variants"]) == 1
    variant = payload["variants"][0]
    assert variant["variant_type"] == "simplified"
    assert variant["parent_candidate_id"] == candidate_id
    assert [step["task"] for step in variant["execution_graph"]] == ["Run the migration checklist"]

    results = client.get(f"/api/v1/optimizer/results/{plan.session_id}")
    assert results.status_code == 200
    persisted = results.json()
    assert [record["id"] for record in persisted["variants"]] == [variant["id"]]
    assert persisted["variants"][0]["variant_type"] == "simplified"

    session = client.get(f"/api/v1/sessions/{plan.session_id}").json()
    variant_candidates = [
        candidate for candidate in session["candidate_plans"] if candidate["parent_candidate_id"] == candidate_id
    ]
    assert [candidate["title"] for candidate in variant_candidates] == ["Simplified variant"]
    assert variant_candidates[0]["metadata"]["origin"] == "optimizer"


def test_optimize_reports_completed_rating_for_seeded_candidate(client, fake_llm):
    fake_llm.responder = _optimizer_responder
    orch = get_orchestrator()
    plan = orch.start_session("Plan a migration")
    candidate_id = plan.candidate_plans[0].candidate_id

    response = client.post(
        "/api/v1/optimizer/optimize",
        json={
            "session_id": plan.session_id,
            "candidate_id": candidate_id,
            "optimization_types": ["simplified"],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert candidate_id in payload["ratings"]


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/rate
# ---------------------------------------------------------------------------


def test_rate_plans_returns_contract_entry_for_each_plan_id(client):
    plan_ids = ["plan-alpha-0001", "plan-beta-0002"]

    response = client.post("/api/v1/optimizer/rate", json={"plan_ids": plan_ids})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["rating_id"]
    assert set(payload["ratings"]) == set(plan_ids)
    for plan_id in plan_ids:
        entry = payload["ratings"][plan_id]
        assert set(entry) == {"plan_id", "ratings", "average_score"}
        assert entry["plan_id"] == plan_id
        assert entry["ratings"] == {}
        assert 0.0 <= entry["average_score"] <= 10.0


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/user-rating + GET /state
# ---------------------------------------------------------------------------


def test_user_rating_persists_rating_and_state_endpoint_responds(client, fake_llm):
    session_id = _seed_session(client, fake_llm)
    session = client.get(f"/api/v1/sessions/{session_id}").json()
    candidate_id = session["candidate_plans"][0]["candidate_id"]

    response = client.post(
        "/api/v1/optimizer/user-rating",
        json={
            "plan_id": candidate_id,
            "rating": 4,
            "comment": "Solid plan",
            "rationale": "Clear ordering",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["saved"] is True
    assert payload["rating_id"]

    db = get_session()
    try:
        row = db.execute(
            select(
                UserRating.plan_id,
                UserRating.rating,
                UserRating.comment,
                UserRating.rationale,
            ).where(UserRating.id == payload["rating_id"])
        ).one()
        # NOTE: the route's candidate->session resolution is not asserted: it looks up a
        # session using plan_id[:36] (the candidate uuid), so the row stores the candidate
        # id in session_id instead of the owning session.
        assert row.plan_id == candidate_id
        assert row.rating == 4
        assert row.comment == "Solid plan"
        assert row.rationale == "Clear ordering"
    finally:
        db.close()

    state = client.get(f"/api/v1/optimizer/state/{session_id}")
    assert state.status_code == 200
    assert state.json()["status"] == "idle"


def test_user_rating_persists_candidate_under_owning_session(client, fake_llm):
    session_id = _seed_session(client, fake_llm)
    session = client.get(f"/api/v1/sessions/{session_id}").json()
    candidate_id = session["candidate_plans"][0]["candidate_id"]

    response = client.post(
        "/api/v1/optimizer/user-rating",
        json={"plan_id": candidate_id, "rating": 5, "comment": "Great"},
    )

    assert response.status_code == 200
    db = get_session()
    try:
        row = db.execute(select(UserRating.session_id, UserRating.rating).filter_by(plan_id=candidate_id)).one()
        assert row.session_id == session_id
        assert row.rating == 5
    finally:
        db.close()


@pytest.mark.parametrize("invalid_rating", [0, 9])
def test_user_rating_rejects_out_of_range_rating(client, invalid_rating):
    response = client.post(
        "/api/v1/optimizer/user-rating",
        json={"plan_id": "plan-0000000001", "rating": invalid_rating},
    )

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# GET /api/v1/optimizer/results/{session_id}
# ---------------------------------------------------------------------------


def test_results_for_unknown_session_returns_empty_collections(client):
    response = client.get("/api/v1/optimizer/results/unknown-session")

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == "unknown-session"
    for key in (
        "variants",
        "ratings",
        "normalized_plans",
        "evaluations",
        "pairwise_comparisons",
    ):
        assert payload[key] == []


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/manual with unknown session
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_manual_plan_rejects_unknown_session_without_persisting(client):
    response = client.post(
        "/api/v1/optimizer/manual",
        json={
            "session_id": "does-not-exist",
            "title": "Unknown session plan",
            "plan_text": "Collect raw events\nTransform records",
        },
    )

    assert response.status_code == 400
    assert "does-not-exist" in response.json()["detail"]

    persisted = client.get("/api/v1/optimizer/results/does-not-exist").json()
    assert persisted["normalized_plans"] == []
    assert persisted["evaluations"] == []


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/normalize
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_normalize_returns_canonical_plan_from_raw_payload(client):
    response = client.post(
        "/api/v1/optimizer/normalize",
        json={
            "session_id": "sess-normalize",
            "plan": {
                "id": "plan-normalize-001",
                "title": "Warehouse cutover",
                "description": "Move the warehouse in stages",
                "execution_graph": [
                    {
                        "step_id": 1,
                        "task": "Audit the current database",
                        "assigned_model": "executor-model",
                        "dependencies": [],
                    },
                    {
                        "step_id": 2,
                        "task": "Cut over production traffic",
                        "dependencies": [1],
                    },
                ],
            },
            "source_type": "llm_generated",
            "source_model": "planner-model",
            "planning_style": "phased",
            "persist": False,
        },
    )

    assert response.status_code == 200
    normalized = response.json()["normalized_plan"]
    assert normalized["title"] == "Warehouse cutover"
    assert normalized["summary"] == "Move the warehouse in stages"
    assert [step["description"] for step in normalized["steps"]] == [
        "Audit the current database",
        "Cut over production traffic",
    ]
    assert normalized["source_type"] == "llm_generated"
    assert normalized["source_model"] == "planner-model"
    assert normalized["planning_style"] == "phased"
    assert any("success criteria" in warning.lower() for warning in normalized["normalization_warnings"])


@pytest.mark.integration
def test_normalize_rejects_unsupported_source_type(client):
    response = client.post(
        "/api/v1/optimizer/normalize",
        json={"plan": {"title": "Unsupported source"}, "source_type": "not-a-source"},
    )

    assert response.status_code == 400
    assert "source_type" in response.json()["detail"]


# ---------------------------------------------------------------------------
# POST /api/v1/optimizer/evaluate
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_evaluate_returns_evaluations_and_ranking_for_each_plan(client, fake_llm):
    # Judge failure forces the evaluator's offline heuristic path for deterministic scores.
    fake_llm.fail_models = {"judge-a"}

    response = client.post(
        "/api/v1/optimizer/evaluate",
        json={
            "session_id": "sess-evaluate",
            "plans": [STRONG_PLAN, WEAK_PLAN],
            "judge_models": ["judge-a"],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["normalized_plans"]) == 2
    ids_by_title = {plan["title"]: plan["id"] for plan in payload["normalized_plans"]}
    assert set(ids_by_title) == {"Phased migration", "Big bang"}
    strong_id = ids_by_title["Phased migration"]
    weak_id = ids_by_title["Big bang"]

    assert set(payload["evaluations"]) == {strong_id, weak_id}
    for plan_id in (strong_id, weak_id):
        assert set(payload["evaluations"][plan_id]) == {"judge-a"}
        evaluation = payload["evaluations"][plan_id]["judge-a"]
        assert evaluation["plan_id"] == plan_id
        assert set(evaluation["rubric_scores"]) == RUBRIC_KEYS

    ranking = payload["ranking"]
    assert len(ranking) == 2
    assert [item["plan_id"] for item in ranking] == [strong_id, weak_id]
    scores = [item["final_score"] for item in ranking]
    assert scores == sorted(scores, reverse=True)
    assert [item["rank"] for item in ranking] == [1, 2]
