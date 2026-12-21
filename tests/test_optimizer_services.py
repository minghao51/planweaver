"""Unit tests for the optimizer building blocks: variant generation and model rating."""

from __future__ import annotations

import json

import pytest

from planweaver.services.model_rater import ModelRater
from planweaver.services.variant_generator import VariantGenerator

VARIANT_TYPES = ["simplified", "enhanced", "cost-optimized"]

RATING_SCORES = {
    "feasibility": 8.0,
    "cost_efficiency": 7.0,
    "time_efficiency": 9.0,
    "complexity": 6.5,
    "risk_level": 7.5,
}
# (8.0 + 7.0 + 9.0 + 6.5 + 7.5) / 5
RATING_MEAN = 7.6

PROPOSAL = {
    "title": "Database migration plan",
    "description": "Move the warehouse to Postgres",
    "execution_graph": [
        {
            "step_id": 1,
            "task": "Audit legacy schemas",
            "assigned_model": "gpt-4o",
            "status": "PENDING",
        },
        {
            "step_id": 2,
            "task": "Provision the new database",
            "assigned_model": "gpt-4o",
            "status": "PENDING",
        },
    ],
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


# ---------------------------------------------------------------------------
# VariantGenerator.generate_variant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant_type", VARIANT_TYPES)
def test_generate_variant_returns_vendor_payload_and_sends_original_plan(fake_llm, variant_type):
    vendor_payload = {
        "execution_graph": [
            {
                "step_id": 1,
                "task": "Audit schemas and provision the new database",
                "prompt_template_id": "default",
                "assigned_model": "gpt-4o",
                "dependencies": [],
            }
        ],
        "metadata": {
            "step_count": 1,
            "complexity_score": "medium",
            "optimization_notes": "Merged audit and provisioning",
            "estimated_time_minutes": 25,
            "estimated_cost_usd": 0.04,
        },
    }
    fake_llm.queue(json.dumps(vendor_payload))

    result = VariantGenerator().generate_variant(PROPOSAL, variant_type)

    assert result == vendor_payload
    assert fake_llm.models_called == ["claude-3.5-sonnet"]
    vendor_prompt = _prompt_text(fake_llm.calls[-1])
    assert PROPOSAL["title"] in vendor_prompt
    assert "Audit legacy schemas" in vendor_prompt


def test_generate_variant_raises_when_vendor_returns_no_content(fake_llm):
    # An empty vendor completion cannot be parsed into a variant payload.
    # (Free-form text such as "not json" is repaired by LLMGateway's json_mode into a
    #  JSON string instead of raising, so it is not a parse-failure input.)
    fake_llm.queue(None)

    with pytest.raises((json.JSONDecodeError, ValueError)):
        VariantGenerator().generate_variant(PROPOSAL, "simplified")


# ---------------------------------------------------------------------------
# ModelRater.rate_plan
# ---------------------------------------------------------------------------


def test_rate_plan_returns_rating_per_model_from_vendor(fake_llm):
    fake_llm.responder = lambda call: json.dumps({"ratings": RATING_SCORES, "reasoning": "Solid, low-risk plan."})

    ratings = ModelRater().rate_plan(PROPOSAL, models=["m1", "m2"])

    assert set(ratings) == {"m1", "m2"}
    for model_name in ("m1", "m2"):
        rating = ratings[model_name]
        assert rating["model_name"] == model_name
        assert rating["ratings"] == RATING_SCORES
        assert rating["overall_score"] == RATING_MEAN
        assert rating["reasoning"] == "Solid, low-risk plan."
    assert fake_llm.models_called == ["m1", "m2"]
    for call in fake_llm.calls:
        assert PROPOSAL["title"] in _prompt_text(call)


def test_rate_plan_survives_one_failing_judge_with_error_rating(fake_llm):
    fake_llm.fail_models = {"m2"}
    fake_llm.responder = lambda call: json.dumps({"ratings": RATING_SCORES, "reasoning": "Solid, low-risk plan."})

    ratings = ModelRater().rate_plan(PROPOSAL, models=["m1", "m2"])

    assert ratings["m1"]["model_name"] == "m1"
    assert ratings["m1"]["overall_score"] == RATING_MEAN

    error_rating = ratings["m2"]
    assert error_rating["model_name"] == "error"
    assert error_rating["overall_score"] == 5.0
    assert set(error_rating["ratings"]) == set(RATING_SCORES)
    assert all(score == 5.0 for score in error_rating["ratings"].values())
    assert "vendor failure for m2" in error_rating["reasoning"]
