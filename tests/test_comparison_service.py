import json
from decimal import Decimal

import pytest

from planweaver.models.plan import Plan, PlanStatus, StrawmanProposal
from planweaver.services.comparison_service import ProposalComparisonService
from planweaver.services.llm_gateway import LLMGateway
from planweaver.services.planner import Planner

pytestmark = pytest.mark.integration


@pytest.fixture
def service():
    return ProposalComparisonService(Planner(llm_gateway=LLMGateway()), LLMGateway())


def _plan_with_proposals(*proposal_ids: str) -> Plan:
    plan = Plan(user_intent="Ship the billing feature", status=PlanStatus.BRAINSTORMING)
    plan.strawman_proposals = [
        StrawmanProposal(
            id=proposal_id,
            title=f"Approach {proposal_id}",
            description=f"Description for {proposal_id}",
        )
        for proposal_id in proposal_ids
    ]
    return plan


def _graph_json(tasks, model: str = "gemini-2.5-flash") -> str:
    return json.dumps(
        {
            "steps": [
                {
                    "step_id": index,
                    "task": task,
                    "prompt_template_id": "default",
                    "assigned_model": model,
                    "dependencies": [],
                }
                for index, task in enumerate(tasks, start=1)
            ]
        }
    )


def _details(result):
    return {proposal.proposal_id: proposal for proposal in result.proposals}


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("proposal_ids", [[], ["p1"]])
def test_compare_proposals_requires_at_least_two(service, proposal_ids):
    plan = _plan_with_proposals("p1", "p2")

    with pytest.raises(ValueError, match="at least 2 proposals"):
        service.compare_proposals(plan, proposal_ids)


# ---------------------------------------------------------------------------
# Comparison payloads
# ---------------------------------------------------------------------------


def test_compare_proposals_populates_metrics_and_step_diff(service, fake_llm):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(
        _graph_json(["Install package", "Migrate database architecture"]),
        _graph_json(["Install package", "Write release notes"]),
    )

    result = service.compare_proposals(plan, ["p1", "p2"])

    assert result.session_id == plan.session_id
    assert [proposal.proposal_id for proposal in result.proposals] == ["p1", "p2"]
    details = _details(result)
    assert [s.task for s in details["p1"].full_execution_graph] == [
        "Install package",
        "Migrate database architecture",
    ]
    assert [s.task for s in details["p2"].full_execution_graph] == [
        "Install package",
        "Write release notes",
    ]

    assert [step.task for step in result.common_steps] == ["Install package"]
    assert [step.task for step in result.unique_steps_by_proposal["p1"]] == ["Migrate database architecture"]
    assert [step.task for step in result.unique_steps_by_proposal["p2"]] == ["Write release notes"]

    assert result.time_comparison["p1"] > result.time_comparison["p2"] > 0
    assert set(result.cost_comparison) == {"p1", "p2"}
    for cost in result.cost_comparison.values():
        assert isinstance(cost, Decimal)
        assert cost > 0


# ---------------------------------------------------------------------------
# Time weighting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("low_task", "high_task"),
    [
        ("Install package", "Migrate database architecture"),
        ("Verify output", "Deploy service"),
        ("Backup config files", "Refactor payment module"),
    ],
)
def test_time_comparison_weights_step_complexity(service, fake_llm, low_task, high_task):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(_graph_json([low_task]), _graph_json([high_task]))

    result = service.compare_proposals(plan, ["p1", "p2"])

    assert result.time_comparison["p2"] > result.time_comparison["p1"] > 0


# ---------------------------------------------------------------------------
# Cost by model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expensive_model", "cheap_model"),
    [
        ("claude-3.5-sonnet", "gemini-2.5-flash"),
        # Prefix match against the claude pricing entry.
        ("claude-3.5-sonnet-2024", "gemini-2.5-flash"),
        ("openai/gpt-4o", "deepseek-chat"),
    ],
)
@pytest.mark.parametrize("step_count", [1, 2])
def test_cost_comparison_reflects_assigned_model_pricing(service, fake_llm, expensive_model, cheap_model, step_count):
    plan = _plan_with_proposals("p1", "p2")
    tasks = [f"Install package {index}" for index in range(step_count)]
    fake_llm.queue(
        _graph_json(tasks, model=expensive_model),
        _graph_json(tasks, model=cheap_model),
    )

    result = service.compare_proposals(plan, ["p1", "p2"])

    expensive = result.cost_comparison["p1"]
    cheap = result.cost_comparison["p2"]
    assert isinstance(expensive, Decimal)
    assert isinstance(cheap, Decimal)
    assert expensive > cheap
    assert expensive > 0
    assert cheap > 0
    if cheap_model == "gemini-2.5-flash":
        # claude-3.5-sonnet must cost more than gemini-2.5-flash for the same
        # step count, including single-step plans.
        assert expensive > cheap


# ---------------------------------------------------------------------------
# Complexity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("task", "expected_complexity"),
    [
        ("Migrate database", "High"),
        ("Deploy service", "High"),
        ("Install package", "Low"),
        ("Verify output", "Low"),
        ("Update config", "Medium"),
        ("Modify template", "Medium"),
    ],
)
def test_step_complexity_classification_via_common_steps(service, fake_llm, task, expected_complexity):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(_graph_json([task]), _graph_json([task]))

    result = service.compare_proposals(plan, ["p1", "p2"])

    assert [step.task for step in result.common_steps] == [task]
    assert result.common_steps[0].complexity == expected_complexity


@pytest.mark.parametrize(
    ("tasks", "expected"),
    [
        (["Migrate database", "Deploy service", "Install package"], "High"),
        (["Install package", "Verify output", "Migrate database"], "Low"),
        (["Migrate database", "Install package", "Update config"], "Medium"),
    ],
)
def test_complexity_comparison_summarises_step_mix(service, fake_llm, tasks, expected):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(
        _graph_json(tasks),
        _graph_json(["Install package", "Verify output"]),
    )

    result = service.compare_proposals(plan, ["p1", "p2"])

    assert result.complexity_comparison["p1"] == expected
    assert result.complexity_comparison["p2"] == "Low"


# ---------------------------------------------------------------------------
# Risks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "risky_task",
    [
        "Deploy to production",
        "Migrate user database",
        "Call external API",
    ],
)
def test_risk_factors_flag_risky_steps(service, fake_llm, risky_task):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(_graph_json([risky_task]), _graph_json(["Install package"]))

    result = service.compare_proposals(plan, ["p1", "p2"])

    details = _details(result)
    assert details["p1"].all_risk_factors
    assert details["p2"].all_risk_factors == []


# ---------------------------------------------------------------------------
# Step dedup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("task_p1", "task_p2", "expected_common"),
    [
        (
            "Create project structure",
            "Create project structure",
            ["Create project structure"],
        ),
        (
            "Create database schema",
            "Update database schema",
            ["Create database schema"],
        ),
        ("Install package", "Write release notes", []),
    ],
)
def test_common_steps_dedup_matches_identical_and_reworded_tasks(service, fake_llm, task_p1, task_p2, expected_common):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(_graph_json([task_p1]), _graph_json([task_p2]))

    result = service.compare_proposals(plan, ["p1", "p2"])

    assert [step.task for step in result.common_steps] == expected_common
    if expected_common:
        assert result.unique_steps_by_proposal["p1"] == []
        assert result.unique_steps_by_proposal["p2"] == []
    else:
        assert [step.task for step in result.unique_steps_by_proposal["p1"]] == [task_p1]
        assert [step.task for step in result.unique_steps_by_proposal["p2"]] == [task_p2]

    common_tasks = {step.task for step in result.common_steps}
    for unique_steps in result.unique_steps_by_proposal.values():
        assert not common_tasks & {step.task for step in unique_steps}


# ---------------------------------------------------------------------------
# Cache behaviour and error handling
# ---------------------------------------------------------------------------


def test_repeated_comparison_reuses_cached_graphs_until_cleared(service, fake_llm):
    plan = _plan_with_proposals("p1", "p2")
    payload_p1 = _graph_json(["Install package", "Verify output"])
    payload_p2 = _graph_json(["Install package", "Write release notes"])
    fake_llm.queue(payload_p1, payload_p2, payload_p1, payload_p2)

    first = service.compare_proposals(plan, ["p1", "p2"])
    assert len(fake_llm.calls) == 2

    second = service.compare_proposals(plan, ["p1", "p2"])
    assert len(fake_llm.calls) == 2
    assert second.model_dump() == first.model_dump()

    service.clear_cache()
    third = service.compare_proposals(plan, ["p1", "p2"])
    assert len(fake_llm.calls) == 4
    assert third.model_dump() == first.model_dump()


def test_compare_proposals_records_generation_error_for_unknown_proposal(service, fake_llm):
    plan = _plan_with_proposals("p1", "p2")
    fake_llm.queue(_graph_json(["Install package"]))

    result = service.compare_proposals(plan, ["p1", "missing"])

    assert [proposal.proposal_id for proposal in result.proposals] == ["p1", "missing"]
    details = _details(result)
    missing = details["missing"]
    assert missing.generation_error
    assert "missing" in missing.generation_error
    assert missing.full_execution_graph == []
    assert missing.accurate_time_estimate == 0
    assert missing.accurate_cost_estimate == Decimal("0")
    assert missing.all_risk_factors == []
    assert result.time_comparison["missing"] == 0
    assert result.cost_comparison["missing"] == Decimal("0")
    assert result.complexity_comparison["missing"] == "Medium"

    good = details["p1"]
    assert good.generation_error is None
    assert [step.task for step in good.full_execution_graph] == ["Install package"]
