"""Unit tests for the ExecutionRouter against real models and a faked vendor LLM."""

from __future__ import annotations

import pytest

from planweaver.models.plan import ExecutionStep, Plan, PlanStatus, StepStatus
from planweaver.services.llm_gateway import LLMGateway
from planweaver.services.router import MAX_RETRIES, ExecutionRouter
from planweaver.services.template_engine import TemplateEngine


def _step(
    step_id: int,
    task: str | None = None,
    dependencies: list[int] | None = None,
    assigned_model: str = "test-model",
    status: StepStatus = StepStatus.PENDING,
) -> ExecutionStep:
    return ExecutionStep(
        step_id=step_id,
        task=task or f"Task {step_id}",
        prompt_template_id="default",
        assigned_model=assigned_model,
        dependencies=list(dependencies or []),
        status=status,
    )


@pytest.fixture
def router() -> ExecutionRouter:
    return ExecutionRouter(
        llm_gateway=LLMGateway(),
        template_engine=TemplateEngine("scenarios"),
    )


@pytest.fixture
def no_sleep(monkeypatch):
    """Replace the shared asyncio.sleep with a no-op for retry tests."""
    from planweaver.services import router as router_module

    async def _noop_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(router_module.asyncio, "sleep", _noop_sleep)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "expected_message"),
    [
        pytest.param(
            [_step(1), _step(1)],
            "duplicate step_id",
            id="duplicate-step-ids",
        ),
        pytest.param(
            [_step(1, dependencies=[1])],
            "Step 1 cannot depend on itself",
            id="self-dependency",
        ),
        pytest.param(
            [_step(1, dependencies=[99])],
            "Step 1 depends on missing step 99",
            id="missing-dependency",
        ),
        pytest.param(
            [_step(1, dependencies=[2]), _step(2, dependencies=[1])],
            r"dependency cycle at step [12]",
            id="dependency-cycle",
        ),
    ],
)
async def test_execute_plan_rejects_invalid_graph(
    router: ExecutionRouter,
    fake_llm,
    steps: list[ExecutionStep],
    expected_message: str,
):
    plan = Plan(user_intent="Validate the graph", execution_graph=steps)

    with pytest.raises(ValueError, match=expected_message):
        await router.execute_plan(plan)

    assert fake_llm.calls == []


def test_get_executable_steps_respects_dependencies(router: ExecutionRouter):
    plan = Plan(
        user_intent="Dependency order",
        execution_graph=[
            _step(1),
            _step(2, dependencies=[1]),
            _step(3, dependencies=[1]),
            _step(4, dependencies=[2]),
        ],
    )

    assert [s.step_id for s in router.get_executable_steps(plan)] == [1]

    plan.execution_graph[0].status = StepStatus.COMPLETED
    assert [s.step_id for s in router.get_executable_steps(plan)] == [2, 3]

    plan.execution_graph[1].status = StepStatus.COMPLETED
    assert [s.step_id for s in router.get_executable_steps(plan)] == [3, 4]


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([], id="empty-graph"),
        pytest.param([_step(1, status=StepStatus.COMPLETED)], id="all-completed"),
        pytest.param(
            [_step(1, status=StepStatus.FAILED), _step(2, dependencies=[1])],
            id="blocked-by-failed-step",
        ),
    ],
)
def test_get_executable_steps_returns_empty_when_nothing_is_ready(router: ExecutionRouter, steps: list[ExecutionStep]):
    plan = Plan(user_intent="No executable steps", execution_graph=steps)

    assert router.get_executable_steps(plan) == []


@pytest.mark.asyncio
async def test_execute_plan_runs_steps_in_dependency_order_and_aggregates_outputs(router: ExecutionRouter, fake_llm):
    plan = Plan(
        user_intent="Execute a dependency chain",
        execution_graph=[
            _step(1, task="Collect requirements"),
            _step(2, task="Design solution", dependencies=[1]),
            _step(3, task="Implement solution", dependencies=[2]),
        ],
    )
    fake_llm.queue("out-1", "out-2", "out-3")

    await router.execute_plan(plan)

    assert plan.status == PlanStatus.COMPLETED
    expected_outputs = ["out-1", "out-2", "out-3"]
    for step, expected_output in zip(plan.execution_graph, expected_outputs):
        assert step.status == StepStatus.COMPLETED
        assert step.output == expected_output
        assert step.started_at is not None
        assert step.completed_at is not None
        assert step.completed_at >= step.started_at
        assert step.error is None

    assert plan.final_output == {
        "step_1": "out-1",
        "step_2": "out-2",
        "step_3": "out-3",
    }
    assert len(fake_llm.calls) == 3
    prompts = [call["messages"][0]["content"] for call in fake_llm.calls]
    assert "Collect requirements" in prompts[0]
    assert "Design solution" in prompts[1]
    assert "Implement solution" in prompts[2]


@pytest.mark.asyncio
async def test_execute_plan_fails_after_retries_without_running_dependents(router: ExecutionRouter, fake_llm, no_sleep):
    fake_llm.fail_models = {"test-model"}
    plan = Plan(
        user_intent="Fail the first step",
        execution_graph=[
            _step(1, task="Failing task"),
            _step(2, task="Dependent task", dependencies=[1]),
        ],
    )

    await router.execute_plan(plan)

    assert plan.status == PlanStatus.FAILED
    failing_step, dependent_step = plan.execution_graph
    assert failing_step.status == StepStatus.FAILED
    assert failing_step.error is not None
    assert f"Failed after {MAX_RETRIES} attempts" in failing_step.error
    assert dependent_step.status == StepStatus.PENDING
    assert dependent_step.output is None
    assert dependent_step.started_at is None
    assert len(fake_llm.calls) == MAX_RETRIES
    assert all("Failing task" in call["messages"][0]["content"] for call in fake_llm.calls)


@pytest.mark.asyncio
async def test_execute_plan_recovers_from_transient_failure(router: ExecutionRouter, fake_llm, no_sleep):
    attempts = {"count": 0}

    def responder(_call: dict) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("boom")
        return "recovered"

    fake_llm.responder = responder
    plan = Plan(user_intent="Recover transiently", execution_graph=[_step(1)])

    await router.execute_plan(plan)

    step = plan.execution_graph[0]
    assert step.status == StepStatus.COMPLETED
    assert step.output == "recovered"
    assert plan.status == PlanStatus.COMPLETED
    assert len(fake_llm.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override_model", "expected_model"),
    [
        pytest.param(None, "test-model", id="step-assigned-model"),
        pytest.param("override-model", "override-model", id="explicit-override"),
    ],
)
async def test_execute_step_model_selection(
    router: ExecutionRouter,
    fake_llm,
    override_model: str | None,
    expected_model: str,
):
    plan = Plan(
        user_intent="Choose a model",
        execution_graph=[_step(1, assigned_model="test-model")],
    )
    step = plan.execution_graph[0]
    fake_llm.queue("done")

    await router.execute_step(step, plan, {}, model=override_model)

    assert fake_llm.calls[-1]["model"] == expected_model
    assert step.status == StepStatus.COMPLETED
    assert step.output == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_override", "expected_model"),
    [
        pytest.param(None, "test-model", id="step-assigned-model"),
        pytest.param("override-model", "override-model", id="plan-model-override"),
    ],
)
async def test_execute_plan_applies_model_override_to_every_step(
    router: ExecutionRouter,
    fake_llm,
    model_override: str | None,
    expected_model: str,
):
    plan = Plan(
        user_intent="Override model for all steps",
        execution_graph=[
            _step(1, assigned_model="test-model"),
            _step(2, assigned_model="test-model"),
        ],
    )
    fake_llm.queue("first", "second")

    await router.execute_plan(plan, model_override=model_override)

    assert plan.status == PlanStatus.COMPLETED
    assert {call["model"] for call in fake_llm.calls} == {expected_model}
    assert plan.final_output == {"step_1": "first", "step_2": "second"}


@pytest.mark.asyncio
async def test_execute_plan_with_empty_graph_completes(router: ExecutionRouter, fake_llm):
    plan = Plan(user_intent="Nothing to execute", execution_graph=[])

    await router.execute_plan(plan)

    assert plan.status == PlanStatus.COMPLETED
    assert plan.final_output == {}
    assert fake_llm.calls == []
