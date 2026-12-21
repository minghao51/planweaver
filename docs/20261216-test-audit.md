# Test audit — pass 1 (no code changes)

Date: 2026-12-16
Scope: backend `tests/` (13 files, 88 tests: 87 passed, 1 skipped). Frontend `src/**/*.test.*` and `e2e/*.spec.ts` are a separate pass.
Baseline: `uv run pytest` → 87 passed, 1 skipped, 1.93s. Coverage **60%** branch (3183 stmts, 1114 miss).

## Cross-cutting findings (test infrastructure)

1. **Two module trees.** `tests/test_api.py`, `test_api_context.py`, `test_planner.py`, `test_candidate_flow.py`, `test_llm_gateway.py` and `conftest.py` import/patch `src.planweaver.*`. `src.planweaver` and `planweaver` are two distinct module objects over the same files, so those tests exercise a separate copy of the app (own `lru_cache` settings, own orchestrator singleton, own limiter). Patches applied through one path do not affect objects created through the other.
2. **Dead fixture.** `conftest.mock_llm_gateway` patches `src.planweaver.services.llm_gateway.completion` and then sets `gateway._complete` / `gateway._acomplete`, which `LLMGateway` does not have. The fixture is a no-op. Its only consumer (`test_planner_context.py`) never calls the LLM.
3. **Tests use the developer's database.** `conftest.setup_database` runs `init_db()`, `run_migrations()` and at teardown `Base.metadata.drop_all(bind=engine)` against `sqlite:///./planweaver.db` (the dev DB file). Running pytest wipes local data, and tests share rows with each other.
4. **Markers unused.** `integration` and `e2e` are declared in `pyproject.toml` and never applied. Backend has zero tests at those levels; `tests/test_e2e_context.py` is a unit test of list appends.
5. **Coverage gate absent.** `--cov` is on, no floor, no changed-line check.
6. **The biggest production gaps have no tests at all**: `cli.py` 0%, `services/router.py` 15%, `api/routers/stream.py` 17%, `services/optimizer_service.py` 20%, `github_analyzer.py` 14%, `web_search_service.py` 21%, `model_rater.py` 23%, `variant_generator.py` 30%.

## Per-test verdicts

Legend: KEEP = keep as is (small tidy allowed), MERGE = fold into a parametrized sibling, REWRITE = same behaviour, rewritten at the public boundary with real objects, DELETE = remove, no unique behaviour lost.

### tests/test_api.py (11)

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `TestAPI::test_create_session_requires_user_intent` | `POST /sessions` rejects a body without `user_intent` (422) | schema made `user_intent` optional → empty sessions persisted | KEEP (one of the two copies) |
| `TestAPI::test_create_session_returns_session_id` | response carries `session_id` | serializer drops `session_id`; session created but unaddressable | REWRITE — real Orchestrator + tmp DB, assert 200, `session_id`, and `GET /sessions/{id}` returns it |
| `TestAPI::test_get_session_not_found` | unknown id → 404, not 500 | repo `.first()` returning `None` handled as 500 | REWRITE on tmp DB (real repo, no mock) |
| `TestAPI::test_list_models_returns_models` | `/models` envelope `{models:[…]}` with `id` | response model drops `id`; empty model catalog | REWRITE — seed `AvailableModel` rows in tmp DB through real `LLMGateway` |
| `TestAPI::test_list_scenarios_returns_scenarios` | `/scenarios` returns `{scenarios:[…]}` | broken YAML silently swallowed by `_load_scenarios` → empty list | REWRITE — real `TemplateEngine` over the repo's `scenarios/` |
| `TestAPI::test_list_sessions_returns_history` | `/sessions` history envelope + `total`/`offset` | pagination envelope drift; `serialize_session_history_item` losing fields | REWRITE — save 2 sessions to tmp DB, assert order/filters/pagination |
| `TestAPIValidation::test_sessions_endpoint_requires_user_intent` | duplicate of #1 | — | DELETE (exact duplicate) |
| `TestAPIValidation::test_execute_requires_approved_plan` | `POST /execute` on non-APPROVED → 400 | guard removed → plan executed unapproved | REWRITE — tmp DB with BRAINSTORMING plan, assert 400 and status unchanged |
| `TestAPIValidation::test_optimizer_accepts_short_proposal_ids` | short id like `"1"` accepted (`candidate_id or selected_proposal_id`, `[:36]` truncation) | `IndexError`/422 on short ids after request-schema change | REWRITE — real route + real `OptimizerService` on tmp DB with a seeded candidate, fake vendor |
| `TestAPIValidation::test_manual_plan_endpoint_returns_normalized_plan` | `/optimizer/manual` returns `normalized_plan` + `evaluations` + `ranking` | normalizer bypassed/dropped from response; ranking shape change | REWRITE — 90-line canned mock dict replaced by real `OptimizerService` (fake vendor, offline evaluator path), assert derived values |
| `TestAPIValidation::test_compare_endpoint_returns_pairwise_comparisons` | `/optimizer/compare` returns comparisons with a winner | ranking/comparison regression (4 chained mocks currently hide it) | REWRITE — real normalizer + evaluator + pairwise, fake vendor, assert winner is the stronger plan |

### tests/test_api_context.py (5)

All five patch `get_orchestrator_factory` and `get_context_service` (our code) and assert the mocked values come back.

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_add_github_context` | `POST /context/github` → 200 `{context_id, source_type}` and context attached to session | context fetched but never persisted onto the plan | REWRITE — real service, fake PyGithub client, tmp DB, verify via `GET /context` |
| `test_list_contexts` | `GET /context` returns contexts with `full_content` stripped from metadata | leaking full file body in the list response | REWRITE on tmp DB; assert `full_content` absent (currently unasserted) |
| `test_add_web_search_context` | `POST /context/web-search` | default query from `user_intent` broken; context not attached | MERGE with the GitHub/upload route tests, parametrized per source |
| `test_upload_file_context` | `POST /context/upload` returns 200 | router MIME allow-list removed; upload accepted but unusable | REWRITE — real upload, parametrize allowed/disallowed MIME + over-10MB → 400 (router guards currently untested because the mock bypasses them) |
| `test_context_not_found_session` | unknown session → 404 on context routes | 500 when session missing | REWRITE on tmp DB |

### tests/test_candidate_flow.py (3)

Real `Orchestrator` + real DB, but `orchestrator.planner.analyze_intent` / `decompose_into_steps` are replaced with mocks (our code).

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_start_session_seeds_candidate_and_context_suggestions` | `start_session` seeds one candidate with a normalized plan AND a codebase-intent context suggestion | seed candidate dropped; suggestion heuristic removed | REWRITE — real Planner + fake vendor LLM; assertions unchanged |
| `test_select_proposal_creates_candidates_and_approve_candidate_activates_graph` | selecting a proposal creates baseline/fast/risk_averse/cost_aware candidates; approving one copies its graph into `plan.execution_graph` | a planning style dropped by refactor; approval not activating the graph | REWRITE (fake vendor); split approval assertions into their own test |
| `test_refine_candidate_updates_execution_graph_and_records_outcomes` | `edit_step` propagates to approved candidate + session graph, records outcome and revision | edit applied to the candidate but not to the session graph; revision log lost | REWRITE (fake vendor) |

### tests/test_comparison_service.py (12)

Planner collaborator mocked; 9 of 12 assert private helpers (`_estimate_time`, `_estimate_cost`, `_infer_step_complexity`, `_extract_risks`, `_find_common_steps`, `_has_similar_step`, `_calculate_complexity_score`, `_graph_cache`).

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_compare_proposals_requires_at_least_two` | `compare_proposals` raises `ValueError` for <2 proposals | guard removed → empty/invalid comparison | KEEP, parametrize 0 and 1 |
| `test_compare_proposals_creates_comparison` | comparison object has `common_steps`, `unique_steps_by_proposal`, `time_comparison`, `cost_comparison` | diff logic returns nothing / keys renamed | REWRITE — assert values: shared step appears in `common_steps`, divergent steps in `unique_steps_by_proposal` |
| `test_estimate_time_weights_complexity` | complex steps cost more time than simple ones | complexity multiplier collapsed (all 2.5 → 2 or 0) | REWRITE via `time_comparison` of two proposals |
| `test_estimate_cost_returns_valid_decimal` | cost is a non-negative `Decimal` | float leaking into Decimal field; zeroed pricing table | REWRITE via `cost_comparison`: >0 and expensive model > cheap model |
| `test_infer_complexity_from_keywords` | High/Low/Medium classification | keyword table broken → every step "Medium" | MERGE into one parametrized public test on `StepSummary.complexity` |
| `test_extract_risks_identifies_keywords` | risk phrases surface for production/migration/external steps | risk extraction returning [] | MERGE with above (assert `all_risk_factors` non-empty, not exact wording) |
| `test_find_common_steps_no_proposals` | `_find_common_steps([]) == []` | — (unreachable through public API: <2 proposals raises) | DELETE |
| `test_estimate_time_no_steps` | `_estimate_time([]) == 0` | — (same) | DELETE |
| `test_has_similar_step_exact_match` | identical steps match | dedup removed → same step shows as unique per proposal | MERGE into parametrized public test (identical / reworded / unrelated) |
| `test_has_similar_step_fuzzy_match` | "Create database schema" vs "Update database schema" match | rewording duplicates common steps | MERGE (same test) |
| `test_calculate_complexity_score` | overall High/Low from step mix | `complexity_comparison` always "Medium" | REWRITE via `complexity_comparison` |
| `test_clear_cache` | `clear_cache()` empties `_graph_cache` | — (asserts private dict) | REWRITE as cost invariant: repeated `compare_proposals` for the same proposal calls `decompose_into_steps` once |

### tests/test_context_service.py (8)

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_context_service_creation` | attributes are not None | — (tautology) | DELETE |
| `test_add_github_context` | analyzer output → `ExternalContext` mapping (`repo_name`, `language`, summary, url) | metadata keys renamed; github context loses repo name → planner can't reference it | REWRITE — fake PyGithub `Github` client, real `GitHubAnalyzer` + `ContextService` (also covers URL parsing) |
| `test_add_web_search_context` | web search → context mapping | mapping broken | DELETE as written (permanently skipped without a Tavily key, and it mocks our own service) → replaced by a REWRITE that fakes `TavilyClient` so it always runs |
| `test_web_search_not_configured` | `ValueError` when no Tavily key | missing-key path raising something else / silently returning None | REWRITE — construct `ContextService(Settings(tavily_api_key=None))`, no attribute poking |
| `test_add_file_context_text` | text upload → context (`filename`, `file_type`, summary) | extension casing/type handling broken | MERGE into parametrized test (.txt/.md/.json) |
| `test_add_file_context_pdf` | PDF text extraction path | PDF branch removed/broken (real PDF bytes) | MERGE into the same parametrized test (pdf case explicit) |
| `test_file_too_large` | >10MB rejected with `ValueError` | limit removed or unit error (MB vs bytes) | KEEP + parametrize boundary (10MB accepted, 10MB+1 rejected) |
| `test_unsupported_file_type` | `.exe` rejected | allow-list replaced by "allow all" | MERGE into a parametrized validation test |

### tests/test_e2e_context.py (3) + tests/test_orchestrator_context.py (5)

All patch `planweaver.orchestrator.Planner` (our code); the "workflow" tests exercise list append + repository round trip only.

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_complete_github_workflow` | context added → survives `get_session` | contexts lost on save/load | MERGE into one persistence test (fake vendor) |
| `test_multiple_contexts_workflow` | three contexts appended in order | order scrambled by persistence | MERGE (same) |
| `test_context_persistence_through_workflow` | contexts passed to `start_session` are persisted | `external_contexts` argument ignored | MERGE (same) |
| `test_add_external_context` | add + visible on returned plan | — (dup of merge group) | MERGE |
| `test_start_session_with_contexts` | len == 2 | — | MERGE |
| `test_add_multiple_contexts` | len == 2 in order | — | MERGE |
| `test_get_session_includes_contexts` | reload includes contexts | — | MERGE |
| `test_model_overrides_persist_through_repository` | planner/executor overrides survive save/load | override lost on reload; private sentinel keys leaking into `locked_constraints` | KEEP — move to `test_orchestrator_model_overrides.py`, add assertion that sentinels do not leak |

### tests/test_llm_gateway.py (15)

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_complete_returns_content` | `complete` returns content/model/usage from litellm | response envelope drift | KEEP |
| `test_complete_with_json_mode` | JSON mode repairs model output | invalid JSON passed through to caller | REWRITE — feed broken JSON from the faked vendor, assert returned content parses; drop `assert_called_once` on our patched `json_repair` |
| `test_get_available_models_returns_list` | fallback catalog is a non-empty list with `id`/`name` | catalog shape change | MERGE into one contract test |
| `test_get_available_models_contains_gemini` | fallback list still has a gemini entry | — (asserts our own data constant, brittle to model list edits) | MERGE |
| `test_get_available_models_contains_google_provider` | fallback list still has google provider | — (third copy of the same assertion) | MERGE — the merged test asserts DB rows win over the fallback (currently untested) |
| `test_acomplete_returns_content` | async path returns content | `await` dropped / wrong extraction | KEEP |
| `test_repair_json_handles_invalid_json` | `_repair_json` returns a str | — (tautology on a private helper) | DELETE (covered by the JSON-mode rewrite) |
| `test_is_gemini_model_with_gemini_prefix` | gemini ids route to google SDK | routing condition inverted | MERGE into one parametrized routing test |
| `test_is_gemini_model_with_models_prefix` | `models/…` also routes to google | prefix list truncated | MERGE |
| `test_is_gemini_model_with_non_gemini` | other providers don't route to google | over-broad prefix match | MERGE |
| `test_convert_messages_for_gemini` | system→user, assistant→model mapping | wrong role mapping → Gemini rejects chat requests | MERGE into routing test, asserting the payload handed to the faked google SDK |
| `test_complete_routes_to_gemini_for_gemini_model` | gemini path returns text | wrong client chosen | REWRITE — fake `genai.Client` (vendor) instead of patching our `_get_gemini_client`; drop call-count assert |
| `test_complete_fallback_to_litellm_for_non_gemini` | non-gemini path uses litellm | provider misrouting | KEEP; drop `assert_called_once`, assert model/content |
| `test_complete_gemini_with_json_mode` | Gemini request asks for `application/json` | JSON mode dropped on the Gemini path | MERGE into routing test (assert the config passed to the vendor SDK) |
| `test_acomplete_routes_to_gemini_for_gemini_model` | async gemini path | async routing diverged from sync | MERGE (parametrize sync/async × model) |

### tests/test_optimizer_services.py (8) — all filler

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_init` (VariantGenerator) | attribute not None | — | DELETE |
| `test_get_system_prompt_simplified` | prompt text contains "SIMPLIFIED" | — (asserts prompt wording, not behaviour) | DELETE |
| `test_get_system_prompt_enhanced` | prompt contains "error handling" | — | DELETE |
| `test_get_system_prompt_cost_optimized` | prompt contains "cheaper models" | — | DELETE |
| `test_init` (ModelRater) | class constant equals an exact list | — | DELETE |
| `test_criteria_defined` | three strings in a constant | — | DELETE |
| `test_get_error_rating` | error rating shape | — (private helper shape) | REWRITE into the real behaviour: `rate_plan` survives one failing judge (fake vendor raises for one model) |
| `test_init` (OptimizerService) | attributes not None | — (patches our own constructors) | DELETE |

Replacement: one `VariantGenerator.generate_variant` test — fake vendor records prompt (original steps must appear) and returns JSON; unparseable output raises (currently untested).

### tests/test_plan_evaluation_pipeline.py (3)

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_plan_normalizer_builds_manual_plan_from_text` | text → steps + warnings + default verification appended | placeholder step missing; warning lost | KEEP, parametrize (text, structured steps, empty input) |
| `test_plan_evaluator_returns_heuristic_rubric_scores` | offline/heuristic evaluation returns full rubric, score > 0 | rubric criterion dropped; exception escapes instead of fallback | KEEP (replace bare `Mock()` with a tiny stub gateway) |
| `test_pairwise_comparison_ranks_higher_scoring_plan_first` | stronger plan wins and ranks first | ranking inverted / rank numbering off | KEEP; add margin and preference-factor assertions |

### tests/test_planner.py (7)

Mock gateway (vendor boundary) is fine; the `patch("src.planweaver.services.planner.LLMGateway")` lines are dead (the gateway is injected).

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_analyze_intent_returns_analysis` | `analyze_intent` returns the four analysis keys | — weak: passes even when the parser falls back, so "parser ignores the model output" is NOT caught | REWRITE — assert the values come from the fake's JSON |
| `test_analyze_intent_handles_json_error` | unparseable output → conservative fallback (`complexity: unknown`) | crash on malformed JSON | MERGE with above, parametrized (valid → parsed, garbage → fallback) |
| `test_create_initial_plan_returns_plan` | intent/status/session_id set | — misses the real logic: analysis constraints → `locked_constraints`, missing info → `open_questions` | REWRITE — assert constraints and questions seeded from the fake analysis |
| `test_decompose_into_steps_returns_steps` | JSON array → `ExecutionStep` list, PENDING | steps dropped; status wrong | REWRITE — assert field mapping incl. `dependencies` |
| `test_decompose_handles_json_error` | garbage → single fallback step | crash / empty graph blocks planning | MERGE (parametrized fallback case); assert fallback is non-empty rather than only the exact string |
| `test_generate_strawman_proposals` | JSON → proposals with title | proposals lost | REWRITE — assert derived fields too (`id` position, `why_suggested` with/without context) |
| `test_generate_strawman_handles_json_error` | garbage → `[]` | crash | MERGE with above |

### tests/test_orchestrator_model_overrides.py (5)

All five patch `planweaver.orchestrator.Planner` and `ExecutionRouter` (our code) and assert with `assert_called_once_with` / `assert_awaited_once_with` — call-argument assertions on our own collaborators.

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_start_session_stores_only_explicit_overrides` | an explicit `planner_model`/`executor_model` is stored on the plan and used for the initial call | override stored but ignored (model falls back to default) | REWRITE — real Orchestrator + real Planner + fake vendor recording the model actually called; assert `plan.planner_model`/`plan.executor_model` and vendor-visible model |
| `test_start_session_without_overrides_keeps_override_fields_empty` | no override → plan fields stay `None` and the default model is used | default model leaking into the override field, so later sessions are pinned to it | REWRITE (same fixture, parametrized with the explicit case) |
| `test_follow_up_planner_calls_use_plan_override` | proposal generation and question answering use the plan's override over the orchestrator default | follow-up calls silently reverting to the orchestrator default (wrong model billed) | REWRITE — assert the model seen by the fake vendor for both follow-up calls |
| `test_execute_uses_executor_override_when_present` | `execute` passes the plan's executor override to the router | executor override dropped, steps run on the default model | REWRITE — real Orchestrator + ExecutionRouter, fake vendor, assert the model used per step |
| `test_execute_uses_step_assigned_models_as_fallback` | with no override, each step's `assigned_model` is used | fallback collapsed to one default model | REWRITE (same test, parametrized over override present/absent) |

### tests/test_planner_context.py (3)

Asserts private `_build_planner_prompt` and literal prompt strings ("AVAILABLE CONTEXT", "Context Source 1 (GITHUB)").

| Test | Protects | Bug it would catch | Verdict |
|---|---|---|---|
| `test_planner_includes_context_in_prompt` | attached context reaches the model prompt | context fetched and stored but never sent to the model | REWRITE — real Planner + fake vendor capturing messages; assert context summary appears in what the vendor received (no literal prompt headings) |
| `test_planner_without_context` | no context section when none attached | empty-context header noise / crash | MERGE (parametrized 0/1/2 contexts) |
| `test_planner_with_multiple_contexts` | multiple contexts all included | only first context sent | MERGE |

## Important behaviours with NO test

Execution path (highest risk, 15% covered)
- `ExecutionRouter._validate_execution_graph` via public entry: duplicate ids, self-dependency, missing dependency, dependency cycle → `ValueError`.
- Dependency-ordered execution: a step never runs before its dependencies are COMPLETED; ready steps run; `final_output` aggregation.
- Retry/backoff: failure after `MAX_RETRIES` marks the step FAILED and sets `PlanStatus.FAILED`; transient failure recovers.
- `PlanStatus` transitions: APPROVED → EXECUTING → COMPLETED/FAILED, and empty graph behaviour.
- `Orchestrator.execute` refuses non-APPROVED plans; `approve_plan` refuses an empty graph.
- `Orchestrator.get_next_executable_step`.

Planning/candidate logic
- `Planner.regenerate_steps_from_point`: downstream closure, preserved steps, dependency remap, "(refined)" fallback when the LLM fails, unknown step id → `ValueError`.
- `Planner.suggest_context_sources`: keyword → suggestion mapping, suppression when that source type is already attached.
- `Planner.refine_plan`: answers mark questions answered, become locked constraints, and trigger decomposition only when all are answered.
- `Orchestrator.branch_candidate`, `register_manual_candidate`, `refine_candidate` with `add_step`/`delete_step`/`regenerate_from_step`, and the `Unsupported refine operation` error.
- `Orchestrator._context_reference_labels` (`github:repo`, `file_upload:name`, `web_search:query`) and `_steps_from_normalized_plan` (string step ids → int, dependency remap, model fallback).
- `Orchestrator.add_external_context` on an unknown session → `ValueError`.

Persistence & lifecycle
- `PlanRepository.save` update path vs insert path; `list_summaries` filtering (`status`, `q` ilike on intent/scenario, limit/offset).
- Full `Plan` round-trip invariant: every list field (proposals, graph, contexts, candidates, revisions, outcomes, suggestions) survives save → get unchanged.
- `cleanup_expired_sessions`: expired deleted, children deleted with it, non-expired kept, TTL ≤ 0 disables cleanup.
- `run_migrations` idempotency (second run is a no-op; `get_db_version`).

LLM gateway / vendor boundary
- `LLMGateway._get_gemini_client` without an API key → `ValueError`.
- `parse_json_response` (JSON decode failure, Pydantic schema validation failure).
- `stream_complete` chunk assembly.
- `get_available_models` DB rows taking precedence over the fallback list.

Context ingest
- `GitHubAnalyzer._parse_github_url` (with/without `.git`, extra path segments, non-github URL), file/dependency caps, `GithubException` → `ValueError`.
- `WebSearchService` summary building, snippet truncation, error wrapping.
- `FileProcessorService` 10k-char truncation and 1k preview.
- Router-level upload guards: MIME allow-list, 10MB limit (400 not 500).

API / CLI
- `/health`; 429 rate-limit handler; 422 query bounds (`limit`/`offset`); CORS.
- Session routes: `/questions`, `/proposals`, `/select`, `/approve`, `/execute`, candidate list/refine/branch, `/stream` SSE.
- Optimizer routes: `/state/{id}`, `/results/{id}`, `/rate`, `/user-rating` (1–5 validation, `plan_id[:36]` session resolution), manual candidate registration, `/normalize`.
- `cli.py` (`plan`, `execute`, `serve`) — 0%.

Invariants worth a property/parametrized test
- After any mutation, exactly one candidate is APPROVED and `plan.execution_graph == that candidate's graph`.
- Every mutating grant appends ≥1 revision and ≥1 outcome.
- `delete_step` leaves no dangling dependency; `add_step` only references existing ids.
- Normalizing an already-normalized plan produces no new warnings (idempotency).
- Persisted override sentinels never appear in `plan.locked_constraints`.

## Proposed pass 2 (tests only, no production code)

1. **Isolation + conftest** (biggest lever):
   - Point `DATABASE_URL` at a session `tmp_path` sqlite file before any `planweaver` import; drop the dev DB wipe; per-test cleanup instead of `drop_all` at session end.
   - Remove every `src.planweaver…` import/patch → single `planweaver` namespace.
   - Replace the dead `mock_llm_gateway` with a `FakeLLMGateway` stub at the vendor boundary (`planweaver.services.llm_gateway.completion` / `acompletion` / `genai.Client`), plus `fake_github` (PyGithub `Github`) and `fake_tavily` (`TavilyClient`) fixtures.
   - `TestClient` built once with the app imported from `planweaver.api.main`; no `init_db` patch.
2. Apply the verdicts above: **13 DELETE, 29 MERGE, 36 REWRITE, 10 KEEP**. Every rewrite asserts public inputs/outputs only.
3. **Add the missing high-value tests** (targeted, not filler):
   - ExecutionRouter graph validation + dependency order + failure/retry → `PlanStatus`.
   - Planner: value-carrying parse assertions, `suggest_context_sources`, `regenerate_steps_from_point`.
   - Persistence round-trip invariant + `cleanup_expired_sessions` + `list_summaries` filters.
   - Upload router guards (MIME, 10MB), `/health`, 422 bounds.
   - Optimizer manual/compare integration on tmp DB with fake vendor.
   - 3 e2e: CLI `plan` with frozen fake vendor on tmp DB; API journey create → select → approve → execute; context upload → plan references it. Mark them `e2e`.
4. **Markers + coverage**: apply `integration`/`e2e` markers so `-m "not e2e"` runs the PR set; add a modest `--cov-fail-under` floor rather than a high one (current 60% branch; recommend 60 now, raise only as tests land).
5. **CLAUDE.md rule**: "Add a test only if you can name the bug it catches. Prefer extending a parametrized test over adding a new one. Never edit an assertion just to make it pass."
6. Report coverage before/after per module and list explicitly any behaviour no longer asserted (expected: prompt heading wording, exact keyword tables, cache internals, hard-coded model catalog entries — all intentionally dropped as implementation detail).

### Behaviour that would lose its last assertion if I delete without replacement (guard rail)

- None, provided the rewrites in step 2 land: every DELETE/MERGE target's behaviour is re-asserted at a public boundary (JSON-mode repair, model routing, context-to-prompt inclusion, complexity/risk classification, cache reuse, model-catalog contract, judge-failure survival).

---

# Pass 2 — applied (2026-12-16)

Tests only. `src/` and `frontend/` are untouched (`git diff --stat -- src/` is empty). Only `pyproject.toml` (coverage floor) and `CLAUDE.md` (test rules) changed outside `tests/`.

## Verdicts applied

13 DELETE · 29 MERGE · 36 REWRITE · 10 KEEP. Deleted files: `test_planner_context.py`, `test_candidate_flow.py`, `test_orchestrator_context.py`, `test_e2e_context.py` (their behaviour lives on, merged/parametrized, in `test_planner.py` and `test_orchestrator_candidates.py`).

New files: `test_template_engine.py`, `test_persistence.py`, `test_execution_router.py`, `test_orchestrator_candidates.py`, `test_optimizer_integration.py`, `test_cli.py`, `test_e2e_api.py`, `test_middleware.py`, `test_stream.py`.

| File | collected tests |
|---|---|
| test_planner.py | 29 |
| test_plan_evaluation_pipeline.py | 29 |
| test_comparison_service.py | 29 |
| test_persistence.py | 24 |
| test_llm_gateway.py | 24 |
| test_orchestrator_candidates.py | 19 |
| test_template_engine.py | 17 |
| test_execution_router.py | 16 |
| test_orchestrator_model_overrides.py | 14 |
| test_context_service.py | 14 |
| test_api.py | 14 |
| test_api_context.py | 11 |
| test_optimizer_integration.py | 10 |
| test_middleware.py | 10 |
| test_optimizer_services.py | 6 |
| test_stream.py | 4 |
| test_cli.py | 4 |
| test_e2e_api.py | 2 |

## Test infrastructure

- `tests/conftest.py` rewritten: env (tmp `DATABASE_URL`, vendor keys, TTL, size limit) set before any `planweaver` import; temp dir removed on `pytest_sessionfinish`; session fixture runs `init_db` + `run_migrations`; per-test fixture truncates every table and clears `get_orchestrator_factory`; slowapi `limiter.enabled = False` for the suite.
- Vendor fakes only: `fake_llm` (litellm `completion`/`acompletion` + `genai.Client`), `fake_github` (PyGithub `Github`), `fake_tavily` (`TavilyClient`). No mocking of Planner, Orchestrator, ContextService, PlanRepository, LLMGateway or dependency accessors.
- Single `planweaver` namespace everywhere (`src.planweaver.*` gone).
- The developer DB is untouched: `planweaver.db` stat identical before/after repeated full runs.
- Markers now used: 6 `e2e` tests (`-m "not e2e"` → 262 passed, 6 deselected); integration tests marked `integration`.
- `pyproject.toml`: `--cov-fail-under=80` (was no floor). CLAUDE.md carries the rule plus the `--no-cov` note for targeted runs.

## Coverage before → after (branch, full suite)

| | before | after |
|---|---|---|
| **total** | **60%** | **87.7%** |
| cli.py | 0% | 78% |
| services/router.py | 15% | 96% |
| services/optimizer_service.py | 20% | 81% |
| services/github_analyzer.py | 14% | 80% |
| services/model_rater.py | 23% | 81% |
| services/variant_generator.py | 30% | 91% |
| services/planner.py | 46% | 89% |
| services/comparison_service.py | 83% | 96% |
| services/llm_gateway.py | 70% | 93% |
| services/template_engine.py | 44% | 98% |
| services/web_search_service.py | 21% | 91% |
| orchestrator.py | 63% | 93% |
| db/database.py | 53% | 82% |
| db/repositories.py | 77% | 96% |
| api/routers/stream.py | 17% | 77% |
| api/routers/sessions.py | 43% | 68% |
| api/routers/optimizer.py | 43% | 62% |
| api/routers/context.py | 71% | 82% |
| api/middleware.py | 70% | 100% |
| api/serializers.py | 78% | 100% |
| services/plan_evaluator.py | 74% | 100% |
| api/main.py | 67% | 69% |
| models/scenario.py | 43% | 43% |
| main.py | 0% | 0% (4-line entrypoint) |

Tests: 88 (87 passed, 1 skipped) → 276 collected (268 passed, 8 strict-xfailed), ~5s, deterministic across repeated runs and isolated files.

## Behaviour no longer asserted (intentional)

- Exact prompt wording / section headings (`_build_planner_prompt` strings) and variant system-prompt substrings → replaced by "attached context reaches the vendor request" and "original plan steps reach the vendor request".
- Private-helper keyword tables (`_infer_step_complexity`, `_extract_risks`, `_has_similar_step`, `_estimate_time`, `_estimate_cost`, `_calculate_complexity_score`, `_is_gemini_model`, `_convert_messages_for_gemini`, `_repair_json`, `_get_error_rating`, `_graph_cache`) → all re-asserted through public outputs; nothing dropped in behaviour.
- Hard-coded model-catalog entries (`get_available_models` fallback list) → replaced by the DB-wins contract + shape check.
- Call-argument assertions on our own mocked `Planner`/`ExecutionRouter` → replaced by vendor-visible model assertions.
- Not directly covered: `OptimizerService` end-to-end happy path for `/optimizer/optimize` ratings (xfailed, see bugs), `POST /optimizer/normalize`, `sessions.py` candidate list/outcomes error branches, `src/planweaver/main.py`.

## Production defects found (all fixed in the follow-up remediation — see `docs/20261216-defect-register.md`)

At the time of pass 2 the six defects below were captured as `@pytest.mark.xfail(strict=True)`; in the remediation pass the production issues were fixed and those tests now pass without markers. The register also covers the remaining findings (CLI approval flow, user-rating session resolution, `/manual` error mapping, unique-step dedupe, cost rounding, `stream_complete` typing, slug lookup) and records the pre-existing typing fixes made along the way.

1. `TemplateEngine` renders scenario YAML with Jinja2 `{{ var }}` while the YAML uses `{var}` → scenario prompts are emitted with literal placeholders (xfail ×2).
2. `PlanRepository._plan_to_db_payload` dumps `execution_graph` without `mode="json"` → `ExecutionStep` datetimes are not JSON-serializable, so `Orchestrator.execute` fails to persist after running steps → `POST /sessions/{id}/execute` returns 500 (xfail ×2; e2e journey stops at APPROVED).
3. `Planner._analyze_proposals_lightweight` hardcodes `gemini-2.5-flash`, ignoring `plan.planner_model` (xfail).
4. `Orchestrator.get_next_executable_step` indexes `[0]` on an empty executable list when the graph is non-empty → `IndexError` instead of `None` (xfail).
5. `OptimizerService._get_plan_data` looks up `"id"`/`"proposal_id"` while the candidate dump uses `"candidate_id"` → `/optimizer/optimize` returns `status="partial"` and empty `ratings` (xfail).
6. `api/routers/stream.py` breaks out of the poll loop right after emitting `step_failed`, so `execution_failed` is never emitted for FAILED plans (xfail).
7. `cli.py` `plan`/`execute` call `orchestrator.execute(plan)` without `await` → `AttributeError` on the coroutine; `plan` confirm=y additionally fails in `approve_plan` because the CLI never approves a candidate.
8. `POST /optimizer/user-rating` derives `session_id` as `plan_id[:36]`, which never matches the parent session for a real candidate UUID.
9. `POST /optimizer/manual` with an unknown `session_id` returns 500 (ValueError not mapped to 400).
10. `ComparisonService._find_unique_steps` matches common steps by exact task string, so a reworded similar step appears in both `common_steps` and `unique_steps_by_proposal`.
11. `_estimate_cost` rounds to 4 decimals: a single-step `gemini-2.5-flash` plan costs `Decimal("0.0")`.
12. `LLMGateway.stream_complete` is annotated `AsyncIterator` but is a sync generator.
13. `TemplateEngine` keys scenarios by display name ("Code Refactoring"), so slug lookups ("code_refactoring") return `None`.

## Verification notes

- `uv run pytest -q` → 268 passed, 6 xfailed, coverage 87.68% at the end of pass 2.
- After the defect remediation (see `docs/20261216-defect-register.md`): **284 passed, 0 xfailed, coverage 89.19%**; `uv run mypy src/planweaver` → 0 errors; `uv run ruff check .` → clean; `uv run ruff format --check tests/` → clean; `src/` diff = 12 files, 140 insertions / 72 deletions, semantic hunks only.
- `uv run ruff check .` → clean. `uv run ruff format --check tests/` → clean.
- `uv run ruff format --check .` and `uv run mypy src/planweaver` still fail on pre-existing, unmodified `src/`/`scripts/` files (28 files / 10 errors) — not introduced by this work.
- Frontend tests were not touched or run (out of scope for this pass).
