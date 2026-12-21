from pathlib import Path

import pytest

from planweaver.services.template_engine import TemplateEngine

SCENARIOS_DIR = Path(__file__).resolve().parents[1] / "scenarios"

EXPECTED_SCENARIOS = {
    "Blog Post Generation",
    "Code Refactoring",
    "Data Analysis Report",
    "Market Competitor Analysis",
}


@pytest.fixture
def engine():
    return TemplateEngine(str(SCENARIOS_DIR))


def test_loads_shipped_scenarios(engine):
    assert set(engine.list_scenarios()) == EXPECTED_SCENARIOS


def test_get_scenario_returns_loaded_scenario(engine):
    scenario = engine.get_scenario("Code Refactoring")

    assert scenario is not None
    assert scenario.name == "Code Refactoring"
    assert [field.name for field in scenario.input_schema.fields] == [
        "source_files",
        "target_language",
        "framework",
    ]


def test_get_scenario_resolves_filename_slug(engine):
    scenario = engine.get_scenario("code_refactoring")

    assert scenario is not None
    assert scenario.name == "Code Refactoring"


def test_get_scenario_unknown_returns_none(engine):
    assert engine.get_scenario("no-such-scenario") is None


def test_render_planner_prompt_includes_intent_and_context(engine):
    rendered = engine.render_planner_prompt(
        "Code Refactoring",
        user_intent="Modernize the billing service",
        context={"constraints": "Python 3.13"},
    )

    assert "Modernize the billing service" in rendered
    assert "Python 3.13" in rendered


def test_render_planner_prompt_unknown_scenario_falls_back_to_intent(engine):
    rendered = engine.render_planner_prompt(
        "no-such-scenario",
        user_intent="Modernize the billing service",
        context={"constraints": "Python 3.13"},
    )

    assert "Modernize the billing service" in rendered


def test_render_executor_prompt_includes_task_and_context(engine):
    rendered = engine.render_executor_prompt(
        "Code Refactoring",
        step_task="Refactor the billing module",
        context={"locked_constraints": "Python 3.13", "previous_outputs": "none"},
    )

    assert "Refactor the billing module" in rendered
    assert "Python 3.13" in rendered


def test_render_executor_prompt_unknown_scenario_falls_back_to_task(engine):
    rendered = engine.render_executor_prompt(
        "no-such-scenario",
        step_task="Refactor the billing module",
        context={"locked_constraints": "Python 3.13"},
    )

    assert "Refactor the billing module" in rendered


@pytest.mark.parametrize(
    ("scenario_name", "required_field"),
    [
        ("Blog Post Generation", "topic"),
        ("Data Analysis Report", "data_source"),
        ("Market Competitor Analysis", "industry"),
    ],
)
def test_validate_input_requires_required_fields(engine, scenario_name, required_field):
    ok, errors = engine.validate_input(scenario_name, {})

    assert ok is False
    assert any(required_field in error for error in errors)

    ok, errors = engine.validate_input(scenario_name, {required_field: "value"})

    assert (ok, errors) == (True, [])


@pytest.mark.parametrize(
    ("scenario_name", "required_field"),
    [
        ("Blog Post Generation", "title"),
        ("Code Refactoring", "code"),
        ("Data Analysis Report", "statistics"),
        ("Market Competitor Analysis", "competitors_data"),
    ],
)
def test_validate_output_requires_required_fields(engine, scenario_name, required_field):
    scenario = engine.get_scenario(scenario_name)
    complete_output = {field.name: "value" for field in scenario.output_schema.fields}

    ok, errors = engine.validate_output(scenario_name, complete_output)
    assert (ok, errors) == (True, [])

    incomplete_output = {key: value for key, value in complete_output.items() if key != required_field}
    ok, errors = engine.validate_output(scenario_name, incomplete_output)

    assert ok is False
    assert any(required_field in error for error in errors)


def test_unknown_scenario_validation_passes(engine):
    assert engine.validate_input("no-such-scenario", {}) == (True, [])
    assert engine.validate_output("no-such-scenario", {}) == (True, [])


def test_nonexistent_scenarios_path_lists_nothing():
    engine = TemplateEngine("/nonexistent/path")

    assert engine.list_scenarios() == []
    assert engine.get_scenario("Code Refactoring") is None
