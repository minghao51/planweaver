"""Integration tests for candidate planning flows and context persistence."""

from __future__ import annotations

import json
import re

import pytest

from planweaver.models.plan import (
    CandidatePlanStatus,
    ExecutionStep,
    ExternalContext,
    ManualPlanSubmission,
    NormalizedStep,
    Plan,
    PlanStatus,
    StepStatus,
    StrawmanProposal,
)
from planweaver.orchestrator import Orchestrator

ANALYSIS = {
    "identified_constraints": [],
    "missing_information": [],
    "suggested_approach": "Deliver incrementally",
    "estimated_complexity": "medium",
}


def _vendor_steps(*tasks_with_dependencies: tuple[str, list[int]]) -> list[dict]:
    return [
        {
            "step_id": index,
            "task": task,
            "prompt_template_id": "default",
            "assigned_model": "claude-3-5-sonnet",
            "dependencies": list(dependencies),
        }
        for index, (task, dependencies) in enumerate(tasks_with_dependencies, start=1)
    ]


def _prompt_text(call: dict) -> str:
    if call.get("messages"):
        return "\n".join(str(message.get("content", "")) for message in call["messages"])
    chunks = []
    for message in call.get("contents") or []:
        for part in message.get("parts", []):
            chunks.append(part.get("text", ""))
    return "\n".join(chunks)


def _make_responder(
    *,
    steps_by_style: dict[str, list[dict]] | None = None,
    regenerate_steps: list[dict] | None = None,
):
    styles = steps_by_style or {}

    def responder(call: dict) -> str:
        prompt = _prompt_text(call)
        if "task decomposition expert" in prompt:
            return json.dumps(ANALYSIS)
        if "expert task decomposer" in prompt:
            style_match = re.search(r'"planning_style":\s*"([^"]+)"', prompt)
            style = style_match.group(1) if style_match else "baseline"
            return json.dumps(
                {
                    "steps": styles.get(
                        style,
                        styles.get("baseline", _vendor_steps(("Default step", []))),
                    )
                }
            )
        if "strategic advisor" in prompt:
            return json.dumps(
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
        if "analyzing planning proposals" in prompt:
            return json.dumps(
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
        if "refining only part of an execution plan" in prompt:
            if regenerate_steps is None:
                raise AssertionError("Regenerate steps were not scripted")
            return json.dumps({"steps": regenerate_steps})
        raise AssertionError(f"Unscripted LLM prompt: {prompt[:120]}")

    return responder


def _approved_candidate(
    orchestrator: Orchestrator,
    fake_llm,
    steps: list[dict],
    regenerate_steps: list[dict] | None = None,
):
    fake_llm.responder = _make_responder(
        steps_by_style={"baseline": steps},
        regenerate_steps=regenerate_steps,
    )
    plan = orchestrator.start_session("Refine a candidate plan")
    candidate = plan.candidate_plans[0]
    orchestrator.approve_candidate(plan, candidate.candidate_id)
    return plan, candidate


@pytest.mark.integration
def test_start_session_seeds_candidate_and_context_suggestions(orchestrator: Orchestrator, fake_llm):
    vendor_steps = _vendor_steps(
        ("Map the repository structure", []),
        ("Extract shared helpers", [1]),
    )
    fake_llm.responder = _make_responder(steps_by_style={"baseline": vendor_steps})

    plan = orchestrator.start_session("Refactor a GitHub planning repo")

    assert len(plan.candidate_plans) == 1
    candidate = plan.candidate_plans[0]
    assert candidate.normalized_plan_id is not None
    assert candidate.metadata["origin"] == "seed"
    assert [step.step_id for step in candidate.execution_graph] == [1, 2]
    assert [step.task for step in candidate.execution_graph] == [
        "Map the repository structure",
        "Extract shared helpers",
    ]
    assert [step.dependencies for step in candidate.execution_graph] == [[], [1]]
    assert plan.context_suggestions
    assert plan.context_suggestions[0].suggestion_type == "github"


@pytest.mark.integration
def test_select_proposal_creates_four_styles_and_approve_candidate_activates_graph(
    orchestrator: Orchestrator, fake_llm
):
    vendor_steps_by_style = {
        "baseline": _vendor_steps(("Baseline step 1", []), ("Baseline step 2", [1])),
        "fast": _vendor_steps(("Fast plan", [])),
        "risk_averse": _vendor_steps(("Risk-aware plan", [])),
        "cost_aware": _vendor_steps(("Cost-aware plan", [])),
    }
    fake_llm.responder = _make_responder(steps_by_style=vendor_steps_by_style)
    plan = orchestrator.start_session("Plan a migration")
    plan.strawman_proposals = [
        StrawmanProposal(
            id="1",
            title="Guided rollout",
            description="Use phased delivery with validation",
        ),
        StrawmanProposal(
            id="2",
            title="Big bang",
            description="Replace everything at once",
        ),
    ]
    orchestrator.plan_repository.save(plan)

    updated = orchestrator.select_proposal(plan, "1")

    generated = [candidate for candidate in updated.candidate_plans if candidate.proposal_id == "1"]
    assert {candidate.planning_style for candidate in generated} == {
        "baseline",
        "fast",
        "risk_averse",
        "cost_aware",
    }
    baseline = next(candidate for candidate in generated if candidate.planning_style == "baseline")
    assert updated.selected_candidate_id == baseline.candidate_id
    assert updated.locked_constraints["selected_approach"] == "Guided rollout"
    assert updated.locked_constraints["approach_description"] == "Use phased delivery with validation"
    assert [step.task for step in baseline.execution_graph] == [
        "Baseline step 1",
        "Baseline step 2",
    ]

    approved = orchestrator.approve_candidate(updated, baseline.candidate_id)

    assert approved.approved_candidate_id == baseline.candidate_id
    assert approved.status == PlanStatus.AWAITING_APPROVAL
    assert [(step.step_id, step.task) for step in approved.execution_graph] == [
        (step.step_id, step.task) for step in baseline.execution_graph
    ]
    approved_candidates = [
        candidate for candidate in approved.candidate_plans if candidate.status == CandidatePlanStatus.APPROVED
    ]
    assert [candidate.candidate_id for candidate in approved_candidates] == [baseline.candidate_id]
    assert any(
        outcome.event_type == "candidate_approved" and outcome.candidate_id == baseline.candidate_id
        for outcome in approved.planning_outcomes
    )
    assert any(
        revision.revision_type == "approved" and revision.candidate_id == baseline.candidate_id
        for revision in approved.candidate_revisions
    )

    fast = next(candidate for candidate in generated if candidate.planning_style == "fast")
    reapproved = orchestrator.approve_candidate(approved, fast.candidate_id)
    approved_after_second = [
        candidate for candidate in reapproved.candidate_plans if candidate.status == CandidatePlanStatus.APPROVED
    ]
    assert [candidate.candidate_id for candidate in approved_after_second] == [fast.candidate_id]
    assert reapproved.approved_candidate_id == fast.candidate_id
    assert [step.task for step in reapproved.execution_graph] == ["Fast plan"]


@pytest.mark.integration
def test_select_unknown_proposal_raises(orchestrator: Orchestrator, fake_llm):
    plan = Plan(
        user_intent="Choose a proposal",
        strawman_proposals=[StrawmanProposal(id="1", title="Only proposal", description="desc")],
    )

    with pytest.raises(ValueError, match="not found"):
        orchestrator.select_proposal(plan, "missing-proposal")

    assert fake_llm.calls == []


@pytest.mark.integration
def test_refine_candidate_edit_step_updates_approved_graph(orchestrator: Orchestrator, fake_llm):
    plan, candidate = _approved_candidate(
        orchestrator,
        fake_llm,
        _vendor_steps(("Original step", []), ("Ship result", [1])),
    )

    updated = orchestrator.refine_candidate(plan, candidate.candidate_id, "edit_step", step_id=1, task="Updated step")

    assert updated.execution_graph[0].task == "Updated step"
    assert updated.execution_graph[1].dependencies == [1]
    assert plan.execution_graph[0].task == "Updated step"
    assert any(
        outcome.event_type == "candidate_refined" and outcome.metadata.get("operation") == "edit_step"
        for outcome in plan.planning_outcomes
    )
    assert any(revision.revision_type == "edit_step" for revision in plan.candidate_revisions)


@pytest.mark.integration
def test_refine_candidate_delete_step_removes_dangling_dependency(orchestrator: Orchestrator, fake_llm):
    plan, candidate = _approved_candidate(
        orchestrator,
        fake_llm,
        _vendor_steps(("First step", []), ("Second step", [1])),
    )

    updated = orchestrator.refine_candidate(plan, candidate.candidate_id, "delete_step", step_id=1)

    assert [step.step_id for step in updated.execution_graph] == [2]
    assert updated.execution_graph[0].dependencies == []
    assert [step.step_id for step in plan.execution_graph] == [2]
    assert plan.execution_graph[0].dependencies == []
    assert any(revision.revision_type == "delete_step" for revision in plan.candidate_revisions)


@pytest.mark.integration
def test_refine_candidate_add_step_assigns_next_id_and_dependency(orchestrator: Orchestrator, fake_llm):
    plan, candidate = _approved_candidate(
        orchestrator,
        fake_llm,
        _vendor_steps(("First step", []), ("Second step", [1])),
    )

    updated = orchestrator.refine_candidate(
        plan,
        candidate.candidate_id,
        "add_step",
        task="Third step",
        insert_after_step_id=1,
    )

    added = next(step for step in updated.execution_graph if step.step_id == 3)
    assert added.task == "Third step"
    assert added.dependencies == [1]
    assert any(step.step_id == 3 and step.task == "Third step" for step in plan.execution_graph)
    assert any(revision.revision_type == "add_step" for revision in plan.candidate_revisions)


@pytest.mark.integration
def test_refine_candidate_regenerate_from_step_normalizes_graph(orchestrator: Orchestrator, fake_llm):
    replacement_steps = _vendor_steps(
        ("Regenerated step two", []),
        ("Regenerated step three", [2]),
    )
    plan, candidate = _approved_candidate(
        orchestrator,
        fake_llm,
        _vendor_steps(("One", []), ("Two", [1]), ("Three", [2])),
        regenerate_steps=replacement_steps,
    )

    updated = orchestrator.refine_candidate(plan, candidate.candidate_id, "regenerate_from_step", step_id=2)

    step_ids = [step.step_id for step in updated.execution_graph]
    assert step_ids == [1, 2, 3]
    assert [step.step_id for step in updated.execution_graph if step.step_id >= 2] == [
        2,
        3,
    ]
    assert len(step_ids) == len(set(step_ids))
    existing_ids = set(step_ids)
    assert all(set(step.dependencies) <= existing_ids for step in updated.execution_graph)
    assert [step.task for step in updated.execution_graph] == [
        "One",
        "Regenerated step two",
        "Regenerated step three",
    ]
    assert [step.task for step in plan.execution_graph] == [
        "One",
        "Regenerated step two",
        "Regenerated step three",
    ]
    assert any(
        outcome.event_type == "candidate_refined" and outcome.metadata.get("operation") == "regenerate_from_step"
        for outcome in plan.planning_outcomes
    )
    assert any(revision.revision_type == "regenerate_from_step" for revision in plan.candidate_revisions)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("operation", "kwargs", "message"),
    [
        pytest.param("explode", {}, "Unsupported refine operation", id="unknown-operation"),
        pytest.param(
            "edit_step",
            {"step_id": 1},
            "edit_step requires step_id and task",
            id="edit-missing-task",
        ),
        pytest.param(
            "delete_step",
            {"step_id": 99},
            "Step 99 not found",
            id="delete-unknown-step",
        ),
    ],
)
def test_refine_candidate_rejects_invalid_operations(
    orchestrator: Orchestrator,
    fake_llm,
    operation: str,
    kwargs: dict,
    message: str,
):
    fake_llm.responder = _make_responder(
        steps_by_style={"baseline": _vendor_steps(("Original step", []), ("Ship result", [1]))}
    )
    plan = orchestrator.start_session("Refine errors")
    candidate = plan.candidate_plans[0]

    with pytest.raises(ValueError, match=message):
        orchestrator.refine_candidate(plan, candidate.candidate_id, operation, **kwargs)


@pytest.mark.integration
def test_branch_candidate_copies_graph_and_records_lineage(orchestrator: Orchestrator, fake_llm):
    plan, source = _approved_candidate(
        orchestrator,
        fake_llm,
        _vendor_steps(("First step", []), ("Second step", [1])),
    )

    branch = orchestrator.branch_candidate(plan, source.candidate_id, title="Experiment branch")

    assert branch.parent_candidate_id == source.candidate_id
    assert branch.status == CandidatePlanStatus.DRAFT
    assert [step.task for step in branch.execution_graph] == [step.task for step in source.execution_graph]
    assert any(
        revision.revision_type == "branched" and revision.candidate_id == branch.candidate_id
        for revision in plan.candidate_revisions
    )
    assert any(
        outcome.event_type == "candidate_branched" and outcome.candidate_id == branch.candidate_id
        for outcome in plan.planning_outcomes
    )

    original_task = source.execution_graph[0].task
    branch.execution_graph[0].task = "Mutated branch step"
    stored_source = plan.get_candidate_by_id(source.candidate_id)
    assert stored_source.execution_graph[0].task == original_task


@pytest.mark.integration
def test_register_manual_candidate_remaps_dependencies(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _make_responder()
    plan = orchestrator.start_session("Manual planning")
    submission = ManualPlanSubmission(
        title="Manual rollout",
        summary="Human authored plan",
        steps=[
            NormalizedStep(step_id="step-1", description="Prepare environment"),
            NormalizedStep(step_id="step-2", description="Deploy service", dependencies=["step-1"]),
        ],
    )

    candidate = orchestrator.register_manual_candidate(plan.session_id, submission)

    assert candidate.planning_style == "manual"
    assert candidate.status == CandidatePlanStatus.SELECTED
    graph = candidate.execution_graph
    assert [step.step_id for step in graph] == [1, 2]
    assert all(isinstance(step.step_id, int) for step in graph)
    assert [step.task for step in graph] == ["Prepare environment", "Deploy service"]
    assert graph[1].dependencies == [1]
    persisted = orchestrator.get_session(plan.session_id)
    assert persisted is not None
    assert persisted.selected_candidate_id == candidate.candidate_id
    assert any(
        revision.revision_type == "manual" and revision.candidate_id == candidate.candidate_id
        for revision in persisted.candidate_revisions
    )


@pytest.mark.integration
def test_register_manual_candidate_unknown_session_raises(orchestrator: Orchestrator, fake_llm):
    submission = ManualPlanSubmission(title="Manual rollout")

    with pytest.raises(ValueError, match="not found"):
        orchestrator.register_manual_candidate("unknown-session", submission)

    assert fake_llm.calls == []


@pytest.mark.integration
def test_external_contexts_persist_and_candidate_references_follow(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _make_responder()
    ctx1 = ExternalContext(
        source_type="github",
        source_url="https://github.com/acme/repo-x",
        content_summary="Repository summary",
        metadata={"repo_name": "repo-x"},
    )
    ctx2 = ExternalContext(
        source_type="file_upload",
        content_summary="Uploaded spec summary",
        metadata={"filename": "spec.md"},
    )
    ctx3 = ExternalContext(
        source_type="web_search",
        content_summary="Search summary",
        metadata={"query": "best practices"},
    )

    plan = orchestrator.start_session("Use attached context", external_contexts=[ctx1, ctx2])
    initial = orchestrator.get_session(plan.session_id)
    assert initial is not None
    assert [context.id for context in initial.external_contexts] == [ctx1.id, ctx2.id]
    assert [context.source_type for context in initial.external_contexts] == [
        "github",
        "file_upload",
    ]

    updated = orchestrator.add_external_context(plan.session_id, ctx3)
    assert [context.id for context in updated.external_contexts] == [
        ctx1.id,
        ctx2.id,
        ctx3.id,
    ]

    persisted = orchestrator.get_session(plan.session_id)
    assert persisted is not None
    assert [context.id for context in persisted.external_contexts] == [
        ctx1.id,
        ctx2.id,
        ctx3.id,
    ]
    assert [context.source_type for context in persisted.external_contexts] == [
        "github",
        "file_upload",
        "web_search",
    ]
    assert persisted.candidate_plans
    for candidate in persisted.candidate_plans:
        assert candidate.context_references == [
            "github:repo-x",
            "file_upload:spec.md",
            "web_search:best practices",
        ]


@pytest.mark.integration
def test_add_external_context_unknown_session_raises(orchestrator: Orchestrator, fake_llm):
    context = ExternalContext(source_type="web_search", content_summary="Search summary")

    with pytest.raises(ValueError, match="not found"):
        orchestrator.add_external_context("unknown-session", context)

    assert fake_llm.calls == []


@pytest.mark.integration
def test_get_next_executable_step_returns_first_ready_step(orchestrator: Orchestrator):
    first = ExecutionStep(
        step_id=1,
        task="First step",
        prompt_template_id="default",
        assigned_model="test-model",
    )
    second = ExecutionStep(
        step_id=2,
        task="Second step",
        prompt_template_id="default",
        assigned_model="test-model",
        dependencies=[1],
    )
    plan = Plan(user_intent="Next step", execution_graph=[first, second])

    assert orchestrator.get_next_executable_step(plan) is first

    first.status = StepStatus.COMPLETED
    assert orchestrator.get_next_executable_step(plan) is second


@pytest.mark.integration
def test_get_next_executable_step_returns_none_for_empty_graph(
    orchestrator: Orchestrator,
):
    plan = Plan(user_intent="Empty graph", execution_graph=[])

    assert orchestrator.get_next_executable_step(plan) is None


@pytest.mark.integration
def test_get_next_executable_step_returns_none_when_nothing_executable(
    orchestrator: Orchestrator,
):
    blocked = ExecutionStep(
        step_id=1,
        task="Blocked step",
        prompt_template_id="default",
        assigned_model="test-model",
        status=StepStatus.FAILED,
    )
    dependent = ExecutionStep(
        step_id=2,
        task="Dependent step",
        prompt_template_id="default",
        assigned_model="test-model",
        dependencies=[1],
    )
    plan = Plan(user_intent="Blocked graph", execution_graph=[blocked, dependent])

    assert orchestrator.get_next_executable_step(plan) is None


@pytest.mark.integration
def test_list_candidates_lazily_reseeds_when_cleared(orchestrator: Orchestrator, fake_llm):
    fake_llm.responder = _make_responder()
    plan = orchestrator.start_session("Reseed candidates")
    plan.candidate_plans = []
    orchestrator.plan_repository.save(plan)

    candidates = orchestrator.list_candidates(plan)

    assert candidates
    assert candidates[0].metadata["origin"] == "seed"
    persisted = orchestrator.get_session(plan.session_id)
    assert persisted is not None
    assert [candidate.candidate_id for candidate in persisted.candidate_plans] == [candidates[0].candidate_id]
