# Defect register — findings from the test audit and their remediation

Date: 2026-12-16
Companion to `docs/20261216-test-audit.md`. Every defect below was found while rewriting the backend tests; each one is now fixed with a regression test that failed before the fix and passes after it.

Status legend: FIXED = production code changed + test asserts the desired behaviour.

## Defects

| ID | Sev | Location | Root cause | Fix | Regression test(s) | Status |
|---|---|---|---|---|---|---|
| D1 | High | `db/repositories.py` `_plan_to_db_payload` | `execution_graph` dumped without `mode="json"`; executed steps carry `datetime`s → `TypeError` on save, so `POST /sessions/{id}/execute` returned 500 and results never persisted | Dump `execution_graph` with `mode="json"` (`_db_to_plan` already parses ISO strings back) | `test_orchestrator_model_overrides.py::test_execute_honours_executor_override_or_step_model`, `test_e2e_api.py::test_api_planning_journey_create_select_approve_and_execute`, `test_cli.py::test_execute_command_runs_approved_plan` | FIXED |
| D2 | High | `services/template_engine.py` `__init__` | Scenario YAML uses `{var}` placeholders but Jinja2 was configured with `{{ }}` delimiters → rendered prompts contained literal `{task}` etc. | `Environment(variable_start_string="{", variable_end_string="}")` | `test_template_engine.py::test_render_planner_prompt_includes_intent_and_context`, `::test_render_executor_prompt_includes_task_and_context` | FIXED |
| D3 | Med | `services/planner.py` `_analyze_proposals_lightweight` | Hardcoded `model="gemini-2.5-flash"`, ignoring `generate_strawman_proposals(..., model=...)` / the plan override | Added `model` parameter and threaded it from both public callers | `test_orchestrator_model_overrides.py::test_all_follow_up_proposal_calls_use_plan_override` | FIXED |
| D4 | Med | `orchestrator.py` `get_next_executable_step` | Indexed `[0]` on an empty executable list whenever the graph was non-empty → `IndexError` | Guard: return `None` when no step is executable | `test_orchestrator_candidates.py::test_get_next_executable_step_returns_none_when_nothing_executable` | FIXED |
| D5 | High | `services/optimizer_service.py` `_get_plan_data` | Looked up the original plan by `"id"`/`"proposal_id"` while a candidate dump uses `"candidate_id"` → rating always raised, `/optimizer/optimize` returned `status="partial"` with empty ratings | Match `candidate_id` too and return the `id/title/description/execution_graph/metadata` shape `ModelRater` reads | `test_optimizer_integration.py::test_optimize_reports_completed_rating_for_seeded_candidate` | FIXED |
| D6 | Med | `api/routers/stream.py` event loop | Broke out of the loop right after emitting `step_failed`, so `execution_failed` was never emitted for FAILED plans | Emit `execution_failed` for a FAILED plan before breaking | `test_stream.py::test_stream_failed_plan_emits_execution_failed` | FIXED |
| D7 | High | `cli.py` `plan` + `execute` commands | (a) `Orchestrator.execute` is async and was called without `await`; (b) `plan` confirm=y called `approve_plan` with no adopted execution graph, which raises | (a) `asyncio.run(...)` in both commands; (b) in `plan`, adopt `plan.selected_candidate_id` via `approve_candidate` when `plan.execution_graph` is empty before `approve_plan` | `test_cli.py::test_execute_command_runs_approved_plan`, `::test_plan_command_confirm_executes_seeded_candidate` | FIXED |
| D8 | Med | `api/routers/optimizer.py` `save_user_rating` + `db/repositories.py` | `session_id` derived as `plan_id[:36]` then looked up as a session id → a candidate id never resolved, ratings stored with `session_id == candidate_id` | Added `PlanRepository.session_id_for_candidate` (session id resolves to itself, else scan `candidate_plans`); route uses it with the old fallback | `test_persistence.py::test_session_id_for_candidate_resolves_session_and_candidate`, `test_optimizer_integration.py::test_user_rating_persists_candidate_under_owning_session` | FIXED |
| D9 | Med | `api/routers/optimizer.py` `/manual` | `register_manual_candidate` raised `ValueError` for an unknown `session_id` → mapped to 500, after the normalized plan had already been persisted | Validate the session before any service/persistence work → 400; also map `ValueError` → 400 | `test_optimizer_integration.py::test_manual_plan_rejects_unknown_session_without_persisting` | FIXED |
| D10 | Low | `services/comparison_service.py` `_find_unique_steps` | Excluded common steps by exact task string while `_find_common_steps` used fuzzy similarity → a step could appear in both `common_steps` and `unique_steps_by_proposal` | Extracted `_tasks_similar` and used it in both places | `test_comparison_service.py::test_common_steps_dedup_matches_identical_and_reworded_tasks` (plus no-overlap invariant assertion) | FIXED |
| D11 | Low | `services/comparison_service.py` `_estimate_cost` | Rounded to 4 decimals → a one-step `gemini-2.5-flash` plan estimated `Decimal("0.0")` | Round at 8 decimals | `test_comparison_service.py::test_cost_comparison_reflects_assigned_model_pricing` (1-step costs asserted `> 0`) | FIXED |
| D12 | Low | `services/llm_gateway.py` `stream_complete` | Annotated `AsyncIterator[dict]` but implemented as a sync generator (`async for` → `TypeError`) | Corrected annotation to `Iterator[dict]` | `test_llm_gateway.py::test_stream_complete_assembles_vendor_chunks` | FIXED |
| D13 | Med | `services/template_engine.py` | Scenarios keyed by display name (`"Code Refactoring"`), so slug lookups (`get_scenario("code_refactoring")`) returned `None` and callers silently fell back | Added filename-stem aliases; names keep precedence, `list_scenarios()` unchanged | `test_template_engine.py::test_get_scenario_resolves_filename_slug` | FIXED |

## Incidental fixes found by the static gates while touching these files

| ID | Location | Issue | Fix |
|---|---|---|---|
| T1 | `services/planner.py`, `orchestrator.py` | 10 pre-existing mypy errors: `label` inferred as `Literal[...]` then reassigned to `str`; heterogeneous `planner_kwargs` dict | Annotated `label: str`; typed `planner_kwargs: Dict[str, Any]` → `mypy src/planweaver` now reports **0 errors** (was 10) |
| T2 | `api/routers/optimizer.py` + `api/schemas.py` | Pre-existing type mismatch: schema `optimization_types: list[str]` passed to a `List[Literal[...]]` parameter (validator already enforced the same three values at runtime) | Typed the schema field as `list[Literal["simplified","enhanced","cost-optimized"]]`; runtime behaviour unchanged |
| T3 | `api/routers/context.py` upload | `file.filename` is `str | None` and was passed to `add_file_context(..., str)` → `TypeError`/500 for an unnamed upload | `filename = file.filename or "upload"` used for both the call and the response |
| T4 | `services/comparison_service.py` | Pre-existing pyright false positive on `TTLCache` generic invariance | Local `# pyright: ignore[reportAttributeAccessIssue]` on that assignment |
| T5 | `pyproject.toml` + `services/llm_gateway.py` | 51 pre-existing pyright findings (SQLAlchemy `Column[...]` descriptors in `db/repositories.py`, google-genai/litellm SDK returns and `config_kwargs` inference in `llm_gateway.py`) | Added `[tool.pyright]` config (`include`, `exclude`, `pythonVersion`, `typeCheckingMode = "basic"`) with a scoped executionEnvironment for `src/planweaver/db` relaxing the ORM-descriptor rules (mirroring the existing mypy per-module relaxation); fixed the `llm_gateway.py` findings properly by typing the three vendor-response locals `Any` and `config_kwargs: Dict[str, Any]` |
| T6 | `services/github_analyzer.py` | `GitHubAnalyzer(github_token: str = None)` received `Settings.github_token: Optional[str]` (pyright finding in `context_service.py`) | One-line annotation: `github_token: str | None = None` |
| T7 | `config.py`, `api/main.py`, `api/middleware.py`, `services/file_processor.py` | Remaining pre-existing pyright findings surfaced by a full `src/` scan: pydantic-settings `Settings()` call, Starlette exception-handler typing, `RateLimitExceeded.retry_after`, `allowed_types: list = None` | `# pyright: ignore[reportCallIssue]` on `Settings()`; handler widened to `Exception` and reads `retry_after` via `getattr`; `allowed_types: list | None = None` |
| T8 | `cli.py` `serve` | Bound `0.0.0.0` (ast-grep `no-server-bind-wildcard`) | Default bind is now `127.0.0.1` with a `PLANWEAVER_HOST` env override; the container path is unaffected because `Dockerfile.backend` launches uvicorn with an explicit `--host 0.0.0.0` |
| T9 | `pyproject.toml` (ruff) | `line-length = 120` (added in `9410e12`) contradicted the pre-refactor source files, which were laid out at 88 columns — `ruff format --check .` failed on 28 untouched files | On the original base: set 88 and reformatted the rewritten tests. After rebasing onto upstream `eff88c6` (which added new modules written at 120), upstream's 120-column convention is kept and all touched tests are formatted at 120; `ruff format --check .` passes on all 101 files |

## Known remaining findings

- No pyright findings remain across `src/planweaver` (full LSP scan: 0 diagnostics; 4 files are only reported "unconfirmed" by push-only checkers with no cached findings).
- No ast-grep findings classed as blockers remain on the changed files (accessible through fresh `lens_diagnostics` full scans).
- Library typing stubs still model SQLAlchemy 1.x descriptors; the `[tool.pyright.executionEnvironments]` override is the place to extend if new ORM modules appear.

## Verification after remediation

```
(original base)
uv run pytest -q       -> 284 passed, 1 warning, coverage 89.19% (floor 80)
uv run mypy src/planweaver -> Success: no issues found in 41 source files
uv run ruff check .    -> All checks passed
uv run ruff format --check . -> 62 files already formatted
lens_diagnostics (LSP, src/planweaver) -> 0 diagnostics across 41 files
```

No `xfail` markers remain in `tests/`.


## Rebase onto origin/main (`eff88c6`)

The branch was rebased onto `origin/main` after 8 upstream commits (multiagent framework, MCP server, observer/critic/scout/memory/session services, frontend removal, API/service interface refactor).

- 24 conflicted files resolved: remote code kept as the base, the defect fixes re-applied on the new interfaces; rewritten tests kept and adapted to the new public contracts (`IntentAnalysis`, `{"steps": [...]}`, `{"proposals": [...]}`, `reset_orchestrator` replacing `get_orchestrator_factory`, async session creation, `response_format` kwarg). Upstream test additions that were dropped by taking our rewritten files (`test_api.py` message/approve/convergence cases, observer replan cases) were re-covered at the public boundary with real objects.
- Upstream baseline (`eff88c6`, unmodified) was not green: **1 failed** (`test_template_engine_loads_nested_scenarios` references missing `data/scenarios`), **5 errors** in `test_api_context.py` (patches the removed `get_orchestrator_factory`), 386 passed, 17 skipped.
- After integration: **587 passed, 16 skipped**, coverage **87.18%** (floor 80), mypy **0 errors in 61 source files**, `ruff check .` clean, `ruff format --check .` clean (101 files, 120-col upstream convention). The 16 skips are upstream's Playwright UI e2e tests (server not running), same as baseline.
- Upstream issues observed while adapting (not fixed — product decisions for upstream):
  * `Planner.decompose_into_steps` prompt asks for a JSON array while parsing validates `{"steps": [...]}`; a compliant vendor response falls back to one generic step.
  * Planner response validation is all-or-nothing: one step missing a required field discards the whole parsed list.
  * `{"steps": []}` parses to an empty list instead of triggering the fallback; `_parse_execution_steps`/`_parse_strawman_proposals` are now dead code.
  * `ExecutionRouter.execute_plan` clears any pre-existing `plan.metadata["observer_signal"]` on entry, so the observer replan loop cannot be triggered by a pre-seeded signal.
