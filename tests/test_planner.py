import json
from decimal import Decimal

import pytest

from planweaver.models.plan import (
    CandidatePlan,
    ExecutionStep,
    ExternalContext,
    OpenQuestion,
    Plan,
    PlanSourceType,
    PlanStatus,
    StepStatus,
)
from planweaver.services.planner import Planner

ANALYSIS = {
    "identified_constraints": ["Python 3.13", "PostgreSQL"],
    "missing_information": ["Which deployment target?", "Which auth provider?"],
    "suggested_approach": "Build a server-rendered service",
    "estimated_complexity": "medium",
}

MINIMAL_ANALYSIS = {
    "identified_constraints": [],
    "missing_information": [],
    "suggested_approach": "Incremental delivery",
    "estimated_complexity": "low",
}

PROPOSALS_JSON = json.dumps(
    {
        "proposals": [
            {
                "title": "Fast path",
                "description": "Ship the minimum",
                "pros": ["Quick"],
                "cons": ["Fragile"],
                "why_suggested": "Explicit reason",
            },
            {
                "title": "Safe path",
                "description": "Build gradually",
                "pros": ["Stable", "Testable"],
                "cons": ["Slow", "Costly"],
            },
        ]
    }
)

LIGHTWEIGHT_ANALYSIS_JSON = json.dumps(
    {
        "proposals": {
            "1": {
                "estimated_step_count": 4,
                "complexity_score": "Medium",
                "estimated_time_minutes": 8,
                "estimated_cost_usd": 0.004,
                "risk_factors": ["API limits"],
            },
            "2": {
                "estimated_step_count": 6,
                "complexity_score": "High",
                "estimated_time_minutes": 12,
                "estimated_cost_usd": 0.006,
                "risk_factors": ["Migration"],
            },
        }
    }
)


@pytest.fixture
def planner(gateway):
    return Planner(llm_gateway=gateway)


def _step(step_id: int, task: str, dependencies=()) -> ExecutionStep:
    return ExecutionStep(
        step_id=step_id,
        task=task,
        prompt_template_id="default",
        assigned_model="deepseek/deepseek-chat",
        dependencies=list(dependencies),
    )


def _branch_candidate() -> CandidatePlan:
    return CandidatePlan(
        title="Refactor app",
        summary="Refactor the payments app",
        source_type=PlanSourceType.LLM_GENERATED,
        source_model="deepseek/deepseek-chat",
        execution_graph=[
            _step(1, "Analyze repository"),
            _step(2, "Design schema", [1]),
            _step(3, "Implement API", [2]),
            _step(4, "Write documentation"),
        ],
    )


def _plan_with_questions() -> Plan:
    return Plan(
        user_intent="Build API",
        open_questions=[
            OpenQuestion(question="Which datastore?"),
            OpenQuestion(question="Which deployment target?"),
        ],
    )


def _assert_valid_graph(steps: list[ExecutionStep]) -> None:
    ids = {step.step_id for step in steps}
    assert len(ids) == len(steps)
    for step in steps:
        assert set(step.dependencies) <= ids


@pytest.mark.parametrize(
    ("vendor_content", "expect_parsed"),
    [
        (json.dumps(ANALYSIS), True),
        # The vendor returning no content yields an empty string after JSON normalization,
        # which is not parseable and exercises the conservative fallback.
        (None, False),
    ],
    ids=["valid-json", "empty-response-fallback"],
)
def test_analyze_intent_returns_parsed_analysis_or_fallback(planner, fake_llm, vendor_content, expect_parsed):
    fake_llm.queue(vendor_content)
    plan = Plan(user_intent="Create a Python web app")

    result = planner.analyze_intent("Create a Python web app", plan)

    if expect_parsed:
        assert result.identified_constraints == ANALYSIS["identified_constraints"]
        assert result.missing_information == ANALYSIS["missing_information"]
        assert result.suggested_approach == ANALYSIS["suggested_approach"]
        assert result.estimated_complexity == ANALYSIS["estimated_complexity"]
    else:
        assert result.identified_constraints == []
        assert result.missing_information == ["Unable to parse analysis"]
        assert result.suggested_approach == "Manual review needed"
        assert result.estimated_complexity == "medium"


@pytest.mark.parametrize(
    ("missing_information", "expected_questions"),
    [
        (
            ["Which deployment target?", "Which auth provider?"],
            ["Which deployment target?", "Which auth provider?"],
        ),
        ([], []),
    ],
    ids=["open-questions", "no-open-questions"],
)
def test_create_initial_plan_seeds_analysis_and_leaves_graph_empty(
    planner, fake_llm, missing_information, expected_questions
):
    fake_llm.queue(json.dumps({**ANALYSIS, "missing_information": missing_information}))

    plan = planner.create_initial_plan("Create a Python web app", scenario_name="code_refactoring")

    assert plan.user_intent == "Create a Python web app"
    assert plan.scenario_name == "code_refactoring"
    assert plan.status == PlanStatus.BRAINSTORMING
    assert plan.session_id
    assert set(plan.locked_constraints) == {"Python 3.13", "PostgreSQL"}
    assert [q.question for q in plan.open_questions] == expected_questions
    assert all(not q.answered and q.answer is None for q in plan.open_questions)
    assert plan.execution_graph == []


def test_decompose_into_steps_maps_model_output(planner, fake_llm):
    fake_llm.queue(
        json.dumps(
            {
                "steps": [
                    {
                        "step_id": 1,
                        "task": "Set up project",
                        "prompt_template_id": "setup",
                        "assigned_model": "claude-3-5-sonnet",
                        "dependencies": [],
                    },
                    {
                        "step_id": 2,
                        "task": "Implement API",
                        "prompt_template_id": "api",
                        "assigned_model": "openai/gpt-4o",
                        "dependencies": [1],
                    },
                ]
            }
        )
    )

    steps = planner.decompose_into_steps(
        "Build an API", locked_constraints={"language": "Python"}, model="openai/gpt-4o"
    )

    assert [
        (
            step.step_id,
            step.task,
            step.prompt_template_id,
            step.assigned_model,
            step.dependencies,
            step.status,
        )
        for step in steps
    ] == [
        (
            1,
            "Set up project",
            "setup",
            "claude-3-5-sonnet",
            [],
            StepStatus.PENDING,
        ),
        (
            2,
            "Implement API",
            "api",
            "openai/gpt-4o",
            [1],
            StepStatus.PENDING,
        ),
    ]
    assert fake_llm.calls[-1]["model"] == "openai/gpt-4o"


@pytest.mark.parametrize(
    "vendor_content",
    [
        "not json",
        '{"steps": [{"step_id": 1, "task": "missing required fields"}]}',
    ],
    ids=["prose", "json-object"],
)
def test_decompose_into_steps_falls_back_to_single_step(planner, fake_llm, vendor_content):
    fake_llm.queue(vendor_content)

    steps = planner.decompose_into_steps("Build an API", {}, model="openai/gpt-4o")

    assert len(steps) == 1
    step = steps[0]
    assert step.step_id == 1
    assert step.task
    assert step.prompt_template_id == "default"
    assert step.assigned_model == "openai/gpt-4o"
    assert step.dependencies == []
    assert step.status == StepStatus.PENDING


def test_generate_strawman_proposals_maps_fields_and_defaults(planner, fake_llm):
    fake_llm.queue(PROPOSALS_JSON)

    proposals = planner.generate_strawman_proposals("Create app")

    assert [proposal.id for proposal in proposals] == ["1", "2"]
    assert [proposal.title for proposal in proposals] == ["Fast path", "Safe path"]
    assert [proposal.description for proposal in proposals] == [
        "Ship the minimum",
        "Build gradually",
    ]
    assert [proposal.pros for proposal in proposals] == [
        ["Quick"],
        ["Stable", "Testable"],
    ]
    assert [proposal.cons for proposal in proposals] == [
        ["Fragile"],
        ["Slow", "Costly"],
    ]
    assert [proposal.context_references for proposal in proposals] == [[], []]
    assert [proposal.confidence for proposal in proposals] == [0.65, 0.65]
    assert [proposal.planning_style for proposal in proposals] == [
        "baseline",
        "baseline",
    ]
    assert proposals[0].why_suggested == "Explicit reason"
    assert proposals[1].why_suggested


def test_generate_strawman_proposals_carries_context_references(planner, fake_llm):
    plan = Plan(
        user_intent="Create app",
        external_contexts=[
            ExternalContext(
                source_type="github",
                content_summary="repo summary",
                metadata={"repo_name": "acme/app"},
            ),
            ExternalContext(
                source_type="file_upload",
                content_summary="spec summary",
                metadata={"filename": "spec.pdf"},
            ),
            ExternalContext(
                source_type="web_search",
                content_summary="search summary",
                metadata={"query": "fastapi"},
            ),
        ],
    )
    fake_llm.queue(PROPOSALS_JSON)

    proposals = planner.generate_strawman_proposals("Create app", plan=plan)

    expected = ["github:acme/app", "file_upload:spec.pdf", "web_search:fastapi"]
    assert [proposal.context_references for proposal in proposals] == [
        expected,
        expected,
    ]
    assert all(proposal.why_suggested for proposal in proposals)


@pytest.mark.parametrize(
    "vendor_content",
    ["not json", '{"title": "Only an object"}'],
    ids=["prose", "json-object"],
)
def test_generate_strawman_proposals_returns_empty_for_malformed(planner, fake_llm, vendor_content):
    fake_llm.queue(vendor_content)

    assert planner.generate_strawman_proposals("Create app") == []


def test_generate_proposals_with_analysis_threads_model_to_lightweight_call(planner, fake_llm):
    fake_llm.queue(PROPOSALS_JSON, LIGHTWEIGHT_ANALYSIS_JSON)

    proposals = planner.generate_proposals_with_analysis("Create app", model="openai/gpt-4o")

    assert fake_llm.models_called == ["openai/gpt-4o", "openai/gpt-4o"]
    assert [
        (
            proposal.proposal_id,
            proposal.title,
            proposal.estimated_step_count,
            proposal.complexity_score,
            proposal.estimated_time_minutes,
            proposal.estimated_cost_usd,
            proposal.risk_factors,
        )
        for proposal in proposals
    ] == [
        ("1", "Fast path", 4, "Medium", 8, Decimal("0.004"), ["API limits"]),
        ("2", "Safe path", 6, "High", 12, Decimal("0.006"), ["Migration"]),
    ]


@pytest.mark.parametrize(
    "context_specs",
    [
        [],
        [
            (
                "github",
                "## GitHub Repo: acme-app\nLanguage: Python",
                {"repo_name": "acme-app"},
            )
        ],
        [
            (
                "github",
                "## GitHub Repo: acme-app\nLanguage: Python",
                {"repo_name": "acme-app"},
            ),
            (
                "web_search",
                "## Web Search: FastAPI best practices\nPin dependency versions",
                {"query": "fastapi"},
            ),
        ],
    ],
    ids=["no-context", "one-context", "two-contexts"],
)
def test_analyze_intent_sends_attached_context_summaries_to_vendor(planner, fake_llm, context_specs):
    contexts = [
        ExternalContext(
            source_type=source_type,
            content_summary=summary,
            metadata=metadata,
        )
        for source_type, summary, metadata in context_specs
    ]
    fake_llm.queue(json.dumps(MINIMAL_ANALYSIS))
    plan = Plan(user_intent="Build API", external_contexts=contexts)

    result = planner.analyze_intent("Build API", plan)

    assert result.identified_constraints == MINIMAL_ANALYSIS["identified_constraints"]
    assert result.missing_information == MINIMAL_ANALYSIS["missing_information"]
    assert result.suggested_approach == MINIMAL_ANALYSIS["suggested_approach"]
    assert result.estimated_complexity == MINIMAL_ANALYSIS["estimated_complexity"]
    messages = fake_llm.calls[-1]["messages"]
    prompt_text = "\n".join(message["content"] for message in messages)
    assert "Build API" in prompt_text
    for context in contexts:
        assert context.content_summary in prompt_text


@pytest.mark.parametrize(
    ("intent", "existing_types", "expected_types"),
    [
        ("Refactor a GitHub repo", [], {"github"}),
        ("Modernize the codebase", [], {"github"}),
        ("latest best practices for migrations", [], {"web_search"}),
        ("upload the spec document pdf", [], {"file_upload"}),
        ("write a poem", [], set()),
        ("Refactor a GitHub repo", ["github"], set()),
        ("latest best practices for migrations", ["web_search"], set()),
        ("upload the spec document pdf", ["file_upload"], set()),
    ],
    ids=[
        "github-repo",
        "codebase",
        "web-search",
        "file-upload",
        "neutral",
        "suppress-github",
        "suppress-web-search",
        "suppress-file-upload",
    ],
)
def test_suggest_context_sources(planner, intent, existing_types, expected_types):
    existing = [
        ExternalContext(source_type=source_type, content_summary=f"summary for {source_type}")
        for source_type in existing_types
    ]

    suggestions = planner.suggest_context_sources(intent, existing)

    assert {suggestion.suggestion_type for suggestion in suggestions} == expected_types
    for suggestion in suggestions:
        if suggestion.suggestion_type == "web_search":
            assert suggestion.suggested_query == f"best practices for {intent}"


def test_refine_plan_partial_answers_keep_brainstorming(planner, fake_llm):
    plan = _plan_with_questions()
    first, second = plan.open_questions

    planner.refine_plan(plan, {first.id: "PostgreSQL"})

    assert first.answered is True
    assert first.answer == "PostgreSQL"
    assert second.answered is False
    assert second.answer is None
    assert plan.locked_constraints == {first.id: "PostgreSQL"}
    assert plan.status == PlanStatus.BRAINSTORMING
    assert plan.execution_graph == []


def test_refine_plan_all_answers_decompose_and_await_approval(planner, fake_llm):
    plan = _plan_with_questions()
    first, second = plan.open_questions
    fake_llm.queue(
        json.dumps(
            {
                "steps": [
                    {
                        "step_id": 1,
                        "task": "Provision PostgreSQL",
                        "prompt_template_id": "db",
                        "assigned_model": "claude-3-5-sonnet",
                        "dependencies": [],
                    },
                    {
                        "step_id": 2,
                        "task": "Deploy to Fly.io",
                        "prompt_template_id": "deploy",
                        "assigned_model": "claude-3-5-sonnet",
                        "dependencies": [1],
                    },
                ]
            }
        )
    )

    planner.refine_plan(plan, {first.id: "PostgreSQL", second.id: "Fly.io"})

    assert all(question.answered for question in plan.open_questions)
    assert [question.answer for question in plan.open_questions] == [
        "PostgreSQL",
        "Fly.io",
    ]
    assert plan.locked_constraints == {
        first.id: "PostgreSQL",
        second.id: "Fly.io",
    }
    assert plan.status == PlanStatus.AWAITING_APPROVAL
    assert [(step.step_id, step.task, step.dependencies) for step in plan.execution_graph] == [
        (1, "Provision PostgreSQL", []),
        (2, "Deploy to Fly.io", [1]),
    ]


def test_regenerate_steps_from_point_replaces_downstream_closure(planner, fake_llm):
    candidate = _branch_candidate()
    fake_llm.queue(
        json.dumps(
            {
                "steps": [
                    {
                        "step_id": 5,
                        "task": "Design v2 schema",
                        "prompt_template_id": "schema",
                        "assigned_model": "claude-3-5-sonnet",
                        "dependencies": [1],
                    },
                    {
                        "step_id": 7,
                        "task": "Implement v2 API",
                        "prompt_template_id": "api",
                        "assigned_model": "claude-3-5-sonnet",
                        "dependencies": [5],
                    },
                ]
            }
        )
    )

    steps = planner.regenerate_steps_from_point(
        user_intent="Refactor the payments app",
        locked_constraints={"language": "Python"},
        candidate=candidate,
        regenerate_from_step_id=2,
    )

    assert [(step.step_id, step.task) for step in steps] == [
        (1, "Analyze repository"),
        (2, "Design v2 schema"),
        (3, "Implement v2 API"),
        (4, "Write documentation"),
    ]
    _assert_valid_graph(steps)
    by_id = {step.step_id: step for step in steps}
    assert by_id[2].dependencies == [1]
    assert by_id[3].dependencies == [2]
    assert by_id[4].dependencies == []
    assert all(step.status == StepStatus.PENDING for step in steps)


@pytest.mark.parametrize(
    "failure_mode",
    ["vendor-failure", "malformed-json"],
)
def test_regenerate_steps_from_point_fallback_keeps_valid_graph(planner, fake_llm, failure_mode):
    candidate = _branch_candidate()
    if failure_mode == "vendor-failure":
        fake_llm.fail_models = {"deepseek/deepseek-chat"}
    else:
        fake_llm.queue("not json")

    steps = planner.regenerate_steps_from_point(
        user_intent="Refactor the payments app",
        locked_constraints={"language": "Python"},
        candidate=candidate,
        regenerate_from_step_id=2,
    )

    _assert_valid_graph(steps)
    assert [step.step_id for step in steps] == [1, 2, 4]
    by_id = {step.step_id: step for step in steps}
    assert by_id[1].task == "Analyze repository"
    assert by_id[2].task
    assert by_id[4].task == "Write documentation"


@pytest.mark.parametrize("step_id", [None, 99], ids=["none", "unknown-id"])
def test_regenerate_steps_from_point_rejects_invalid_step_id(planner, fake_llm, step_id):
    candidate = _branch_candidate()

    with pytest.raises(ValueError):
        planner.regenerate_steps_from_point(
            user_intent="Refactor the payments app",
            locked_constraints={},
            candidate=candidate,
            regenerate_from_step_id=step_id,
        )
