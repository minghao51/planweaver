import json
from decimal import Decimal

import pytest

from planweaver.models.plan import (
    ComparisonMargin,
    EvaluationVerdict,
    ManualPlanSubmission,
    NormalizedPlan,
    NormalizedStep,
    PlanEvaluation,
    PlanSourceType,
)
from planweaver.services.pairwise_comparison_service import PairwiseComparisonService
from planweaver.services.plan_evaluator import PlanEvaluator
from planweaver.services.plan_normalizer import PlanNormalizer

DEFAULT_MANUAL_VERIFICATION = "Verify the outcome against the requested goal."


# ---------------------------------------------------------------------------
# PlanNormalizer.normalize_manual_plan
# ---------------------------------------------------------------------------


def test_normalize_manual_plan_from_text_builds_ordered_steps():
    normalizer = PlanNormalizer()

    normalized = normalizer.normalize_manual_plan(
        ManualPlanSubmission(
            title="Manual rollout plan",
            plan_text="""
            Audit current deployment
            Prepare a rollback path
            Deploy and validate
            """,
        )
    )

    assert normalized.source_type == PlanSourceType.MANUAL
    assert normalized.source_model == "human"
    assert normalized.planning_style == "manual"
    assert [step.description for step in normalized.steps] == [
        "Audit current deployment",
        "Prepare a rollback path",
        "Deploy and validate",
    ]
    assert [step.step_id for step in normalized.steps] == ["step-1", "step-2", "step-3"]
    assert any("success criteria" in warning.lower() for warning in normalized.normalization_warnings)
    assert normalized.steps[-1].validation == [DEFAULT_MANUAL_VERIFICATION]
    assert all(not step.validation for step in normalized.steps[:-1])


@pytest.mark.parametrize(
    (
        "submission",
        "expected_descriptions",
        "expected_step_ids",
        "expect_placeholder_warning",
        "expect_success_criteria_warning",
        "expect_default_verification_warning",
        "expected_last_validation",
    ),
    [
        pytest.param(
            ManualPlanSubmission(
                title="Structured steps",
                plan_text="This text must be ignored\nbecause steps were supplied",
                steps=[
                    NormalizedStep(step_id="s-1", description="Provision cluster"),
                    NormalizedStep(step_id="s-2", description="Roll out service"),
                ],
            ),
            ["Provision cluster", "Roll out service"],
            ["s-1", "s-2"],
            False,
            True,
            True,
            [DEFAULT_MANUAL_VERIFICATION],
            id="structured-steps",
        ),
        pytest.param(
            ManualPlanSubmission(title="Empty manual submission"),
            None,
            None,
            True,
            True,
            False,
            None,
            id="title-only-empty",
        ),
        pytest.param(
            ManualPlanSubmission(
                title="Manual with criteria",
                plan_text="Do the single thing",
                success_criteria=["Service responds with 200"],
            ),
            ["Do the single thing"],
            ["step-1"],
            False,
            False,
            True,
            [DEFAULT_MANUAL_VERIFICATION],
            id="explicit-success-criteria",
        ),
        pytest.param(
            ManualPlanSubmission(
                title="Manual with validation",
                plan_text="Run the checks",
                steps=[
                    NormalizedStep(
                        step_id="s-1",
                        description="Run the checks",
                        validation=["Checks pass"],
                    )
                ],
            ),
            ["Run the checks"],
            ["s-1"],
            False,
            True,
            False,
            ["Checks pass"],
            id="existing-validation",
        ),
    ],
)
def test_normalize_manual_plan_variants(
    submission,
    expected_descriptions,
    expected_step_ids,
    expect_placeholder_warning,
    expect_success_criteria_warning,
    expect_default_verification_warning,
    expected_last_validation,
):
    normalizer = PlanNormalizer()

    normalized = normalizer.normalize_manual_plan(submission)

    assert normalized.source_type == PlanSourceType.MANUAL
    assert normalized.title == submission.title
    if expected_descriptions is None:
        # Empty input gets a non-empty placeholder step with its own validation.
        assert len(normalized.steps) == 1
        assert normalized.steps[0].description
        assert normalized.steps[0].validation
    else:
        assert [step.description for step in normalized.steps] == expected_descriptions
        assert [step.step_id for step in normalized.steps] == expected_step_ids
    if expected_last_validation is not None:
        assert normalized.steps[-1].validation == expected_last_validation

    lowered = " | ".join(normalized.normalization_warnings).lower()
    assert ("placeholder" in lowered) is expect_placeholder_warning
    assert ("success criteria" in lowered) is expect_success_criteria_warning
    assert ("default verification" in lowered) is expect_default_verification_warning
    assert normalized.success_criteria == submission.success_criteria


# ---------------------------------------------------------------------------
# PlanNormalizer.normalize_generated_plan
# ---------------------------------------------------------------------------


def test_normalize_generated_plan_maps_execution_graph_and_metadata():
    normalizer = PlanNormalizer()

    normalized = normalizer.normalize_generated_plan(
        {
            "id": "plan-42",
            "title": "Generated plan",
            "description": "A structured implementation plan",
            "success_criteria": ["Feature works end-to-end"],
            "constraints": {"language": "python"},
            "estimated_cost_usd": "12.50",
            "execution_graph": [
                {
                    "step_id": 1,
                    "task": "Capture the current behavior",
                    "validation": ["Record baseline outputs"],
                    "assigned_model": "gpt-4o",
                },
                {
                    "step_id": "step-2",
                    "task": "Implement the new flow",
                    "dependencies": [1],
                    "checks": ["Regression suite passes"],
                },
            ],
        },
        session_id="session-42",
        source_model="planner-a",
        planning_style="cost_aware",
    )

    assert normalized.id == "plan-42"
    assert normalized.session_id == "session-42"
    assert normalized.source_type == PlanSourceType.LLM_GENERATED
    assert normalized.source_model == "planner-a"
    assert normalized.planning_style == "cost_aware"
    assert normalized.title == "Generated plan"
    assert normalized.summary == "A structured implementation plan"
    assert normalized.success_criteria == ["Feature works end-to-end"]
    assert normalized.constraints == ["language: python"]
    assert normalized.estimated_cost_usd == Decimal("12.50")
    assert [step.description for step in normalized.steps] == [
        "Capture the current behavior",
        "Implement the new flow",
    ]
    assert [step.step_id for step in normalized.steps] == ["1", "step-2"]
    assert normalized.steps[0].validation == ["Record baseline outputs"]
    assert normalized.steps[0].owner_model == "gpt-4o"
    assert normalized.steps[1].dependencies == ["1"]
    assert normalized.steps[1].validation == ["Regression suite passes"]
    assert normalized.normalization_warnings == []


@pytest.mark.parametrize(
    ("raw_cost", "expected"),
    [
        ("12.50", Decimal("12.50")),
        (7.5, Decimal("7.5")),
        ("0", Decimal("0")),
        ("not-a-price", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_generated_plan_parses_estimated_cost(raw_cost, expected):
    normalizer = PlanNormalizer()

    normalized = normalizer.normalize_generated_plan(
        {
            "id": "plan-cost",
            "title": "Costed plan",
            "success_criteria": ["Budget respected"],
            "estimated_cost_usd": raw_cost,
            "execution_graph": [
                {
                    "step_id": 1,
                    "task": "Implement change",
                    "validation": ["Tests pass"],
                }
            ],
        },
        source_model="planner-a",
    )

    assert normalized.estimated_cost_usd == expected
    assert normalized.normalization_warnings == []


@pytest.mark.parametrize(
    "plan_data",
    [
        {"title": "Bare plan"},
        {"title": "Bare plan", "execution_graph": []},
        {"title": "Bare plan", "steps": []},
        {"title": "Bare plan", "steps": "not a sequence of steps"},
    ],
)
def test_normalize_generated_plan_without_steps_adds_placeholder(plan_data):
    normalizer = PlanNormalizer()

    normalized = normalizer.normalize_generated_plan(plan_data, source_model="planner-a")

    assert len(normalized.steps) == 1
    assert normalized.steps[0].description
    assert normalized.steps[0].validation
    lowered = " | ".join(normalized.normalization_warnings).lower()
    assert "placeholder" in lowered
    assert "step" in lowered
    # The placeholder carries its own validation, so no default is appended.
    assert "default verification" not in lowered


# ---------------------------------------------------------------------------
# PlanEvaluator.evaluate_plan
# ---------------------------------------------------------------------------


def _plan_with_validation(plan_id: str, *, validated: bool) -> NormalizedPlan:
    return NormalizedPlan(
        id=plan_id,
        source_type=PlanSourceType.MANUAL,
        source_model="human",
        title="Validated plan" if validated else "Unvalidated plan",
        summary="Test plan for evaluator",
        success_criteria=["Goal met"],
        steps=[
            NormalizedStep(
                step_id="step-1",
                description="Make the change",
                validation=["Run the checks"] if validated else [],
            )
        ],
    )


def test_evaluate_plan_falls_back_to_heuristic_when_judge_fails(fake_llm, gateway):
    fake_llm.fail_models = {"judge-a"}
    evaluator = PlanEvaluator(llm_gateway=gateway)
    plan = _plan_with_validation("plan-unvalidated", validated=False)

    evaluations = evaluator.evaluate_plan(plan, ["judge-a"])
    result = evaluations["judge-a"]

    assert result.plan_id == "plan-unvalidated"
    assert result.judge_model == "judge-a"
    assert set(result.rubric_scores) == set(PlanEvaluator.RUBRIC)
    assert all(0.0 <= score <= 10.0 for score in result.rubric_scores.values())
    assert 0.0 <= result.overall_score <= 10.0
    assert isinstance(result.verdict, EvaluationVerdict)
    assert result.blocking_issues
    assert result.verdict in {EvaluationVerdict.WEAK, EvaluationVerdict.REJECT}
    assert fake_llm.models_called == ["judge-a"]


def test_evaluate_plan_heuristic_penalises_missing_step_validation(fake_llm, gateway):
    fake_llm.fail_models = {"judge-a"}
    evaluator = PlanEvaluator(llm_gateway=gateway)

    unvalidated = evaluator.evaluate_plan(_plan_with_validation("plan-unvalidated", validated=False), ["judge-a"])[
        "judge-a"
    ]
    validated = evaluator.evaluate_plan(_plan_with_validation("plan-validated", validated=True), ["judge-a"])["judge-a"]

    assert validated.blocking_issues == []
    assert validated.verdict is not EvaluationVerdict.REJECT
    assert validated.overall_score > unvalidated.overall_score


@pytest.mark.parametrize(
    ("rubric_value", "blocking_issues", "expected_verdict"),
    [
        (9.0, [], EvaluationVerdict.STRONG),
        (7.0, ["No rollback defined"], EvaluationVerdict.WEAK),
        (4.0, [], EvaluationVerdict.REJECT),
    ],
)
def test_evaluate_plan_uses_online_judge_rubric_scores(
    fake_llm, gateway, rubric_value, blocking_issues, expected_verdict
):
    judge_model = "judge-b"
    fake_llm.queue(
        json.dumps(
            {
                "rubric_scores": {criterion: rubric_value for criterion in PlanEvaluator.RUBRIC},
                "strengths": ["Clear steps"],
                "weaknesses": [],
                "blocking_issues": blocking_issues,
                "confidence": 0.9,
            }
        )
    )
    evaluator = PlanEvaluator(llm_gateway=gateway)
    plan = _plan_with_validation("plan-online", validated=True)

    result = evaluator.evaluate_plan(plan, [judge_model])[judge_model]

    assert result.plan_id == "plan-online"
    assert result.judge_model == judge_model
    assert set(result.rubric_scores) == set(PlanEvaluator.RUBRIC)
    assert all(score == rubric_value for score in result.rubric_scores.values())
    assert result.overall_score == rubric_value
    assert result.verdict == expected_verdict
    assert result.blocking_issues == blocking_issues
    assert result.confidence == 0.9
    assert fake_llm.models_called == [judge_model]


# ---------------------------------------------------------------------------
# PairwiseComparisonService
# ---------------------------------------------------------------------------


def _strong_plan(normalizer: PlanNormalizer):
    return normalizer.normalize_generated_plan(
        {
            "id": "plan-strong",
            "title": "Strong plan",
            "description": "Plan with validation and fallbacks",
            "success_criteria": ["Ship without regressions"],
            "fallbacks": ["Rollback to previous version"],
            "risks": ["Deployment error"],
            "execution_graph": [
                {
                    "step_id": 1,
                    "task": "Audit current behavior",
                    "validation": ["Capture baseline results"],
                },
                {
                    "step_id": 2,
                    "task": "Implement the change",
                    "dependencies": [1],
                    "validation": ["Run regression tests"],
                },
                {
                    "step_id": 3,
                    "task": "Release gradually",
                    "dependencies": [2],
                    "validation": ["Monitor key metrics"],
                },
            ],
        },
        source_model="planner-a",
    )


def _weak_plan(normalizer: PlanNormalizer):
    return normalizer.normalize_generated_plan(
        {
            "id": "plan-weak",
            "title": "Weak plan",
            "description": "Just do the thing",
            "execution_graph": [{"step_id": 1, "task": "Make the change"}],
        },
        source_model="planner-b",
    )


@pytest.mark.integration
def test_pairwise_comparison_ranks_higher_scoring_plan_first(fake_llm, gateway):
    fake_llm.fail_models = {"judge-a"}
    normalizer = PlanNormalizer()
    evaluator = PlanEvaluator(llm_gateway=gateway)
    pairwise = PairwiseComparisonService()

    strong_plan = _strong_plan(normalizer)
    weak_plan = _weak_plan(normalizer)
    evaluations = {
        strong_plan.id: evaluator.evaluate_plan(strong_plan, ["judge-a"]),
        weak_plan.id: evaluator.evaluate_plan(weak_plan, ["judge-a"]),
    }

    comparison = pairwise.compare_pair(
        strong_plan,
        weak_plan,
        evaluations[strong_plan.id],
        evaluations[weak_plan.id],
    )
    ranking = pairwise.rank_plans([weak_plan, strong_plan], evaluations)

    assert comparison.winner_plan_id == strong_plan.id
    assert comparison.left_plan_id == strong_plan.id
    assert comparison.right_plan_id == weak_plan.id
    assert comparison.margin == ComparisonMargin.MODERATE
    assert comparison.preference_factors
    assert set(comparison.preference_factors) <= set(PlanEvaluator.RUBRIC)
    assert ranking[0].plan_id == strong_plan.id
    assert ranking[0].rank == 1
    assert ranking[1].plan_id == weak_plan.id
    assert ranking[1].rank == 2
    assert ranking[0].final_score > ranking[1].final_score


@pytest.mark.integration
@pytest.mark.parametrize(
    ("evaluated_count", "expected_plan_ids"),
    [
        (0, []),
        (1, ["plan-strong"]),
        (2, ["plan-strong", "plan-weak"]),
    ],
)
def test_rank_plans_skips_plans_without_evaluations(fake_llm, gateway, evaluated_count, expected_plan_ids):
    fake_llm.fail_models = {"judge-a"}
    normalizer = PlanNormalizer()
    evaluator = PlanEvaluator(llm_gateway=gateway)
    pairwise = PairwiseComparisonService()

    strong_plan = _strong_plan(normalizer)
    weak_plan = _weak_plan(normalizer)
    all_evaluations = {
        strong_plan.id: evaluator.evaluate_plan(strong_plan, ["judge-a"]),
        weak_plan.id: evaluator.evaluate_plan(weak_plan, ["judge-a"]),
    }
    ordered_plans = [weak_plan, strong_plan]
    evaluated_plans = [plan for plan in [strong_plan, weak_plan] if plan.id in all_evaluations][:evaluated_count]
    evaluations_by_plan = {plan.id: all_evaluations[plan.id] for plan in evaluated_plans}

    ranking = pairwise.rank_plans(ordered_plans, evaluations_by_plan)

    assert [entry.plan_id for entry in ranking] == expected_plan_ids
    assert [entry.rank for entry in ranking] == list(range(1, len(expected_plan_ids) + 1))


def _evaluation(
    plan_id: str,
    score: float,
    confidence: float,
    verdict: EvaluationVerdict,
) -> PlanEvaluation:
    return PlanEvaluation(
        plan_id=plan_id,
        judge_model="judge",
        rubric_scores={criterion: score for criterion in PlanEvaluator.RUBRIC},
        overall_score=score,
        confidence=confidence,
        verdict=verdict,
    )


def test_aggregate_evaluations_empty_input():
    evaluator = PlanEvaluator(llm_gateway=None)

    assert evaluator.aggregate_evaluations({}) == {
        "average_score": 0.0,
        "confidence": 0.0,
        "verdict": "reject",
    }


@pytest.mark.parametrize(
    ("judges", "expected"),
    [
        (
            [
                ("judge-1", 6.0, 0.5, EvaluationVerdict.WEAK),
                ("judge-2", 8.0, 0.9, EvaluationVerdict.ACCEPTABLE),
            ],
            {"average_score": 7.0, "confidence": 0.7, "verdict": "acceptable"},
        ),
        (
            [
                ("judge-1", 4.0, 0.2, EvaluationVerdict.REJECT),
                ("judge-2", 9.0, 0.8, EvaluationVerdict.STRONG),
                ("judge-3", 5.0, 0.4, EvaluationVerdict.WEAK),
            ],
            {"average_score": 6.0, "confidence": 0.47, "verdict": "strong"},
        ),
        (
            [
                ("judge-1", 5.0, 0.3, EvaluationVerdict.REJECT),
                ("judge-2", 5.0, 0.5, EvaluationVerdict.REJECT),
            ],
            {"average_score": 5.0, "confidence": 0.4, "verdict": "reject"},
        ),
    ],
)
def test_aggregate_evaluations_mixed_inputs(judges, expected):
    evaluator = PlanEvaluator(llm_gateway=None)
    evaluations = {
        judge_id: _evaluation(f"plan-{judge_id}", score, confidence, verdict)
        for judge_id, score, confidence, verdict in judges
    }

    assert evaluator.aggregate_evaluations(evaluations) == expected
