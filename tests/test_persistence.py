from datetime import datetime, timedelta, timezone
from typing import cast

import pytest
from sqlalchemy import select

from planweaver.config import get_settings
from planweaver.db import database
from planweaver.db.models import ExecutionLog, SessionModel
from planweaver.db.repositories import (
    EXECUTOR_OVERRIDE_KEY,
    PLANNER_OVERRIDE_KEY,
    PlanRepository,
)
from planweaver.models.plan import (
    CandidatePlan,
    CandidatePlanRevision,
    CandidatePlanStatus,
    ContextSuggestion,
    ExecutionStep,
    ExternalContext,
    OpenQuestion,
    Plan,
    PlanningOutcome,
    PlanSourceType,
    PlanStatus,
    StepStatus,
    StrawmanProposal,
)

pytestmark = pytest.mark.integration


def _step(step_id: int, task: str, dependencies=None, status=StepStatus.PENDING):
    return ExecutionStep(
        step_id=step_id,
        task=task,
        prompt_template_id="default",
        assigned_model="gemini-2.5-flash",
        status=status,
        dependencies=dependencies or [],
        output={"result": task} if status == StepStatus.COMPLETED else None,
    )


def _fully_populated_plan() -> Plan:
    fixed_time = datetime(2026, 1, 15, 12, 30, tzinfo=timezone.utc)
    session_id = "sess-roundtrip"
    candidate_id = "cand-1"

    execution_graph = [
        _step(1, "Install dependencies", status=StepStatus.COMPLETED),
        _step(2, "Deploy service", dependencies=[1]),
    ]
    plan = Plan(
        session_id=session_id,
        status=PlanStatus.APPROVED,
        user_intent="Ship the billing feature",
        scenario_name="payments",
        locked_constraints={"language": "python", "region": "eu"},
        open_questions=[
            OpenQuestion(
                id="q-1",
                question="Which database?",
                answered=True,
                answer="Postgres",
                rationale="Managed service available",
                context_references=["github:acme/billing"],
                confidence=0.85,
            )
        ],
        strawman_proposals=[
            StrawmanProposal(
                id="prop-1",
                title="Managed rollout",
                description="Use the managed pipeline",
                pros=["Low risk"],
                cons=["Vendor lock-in"],
                selected=True,
                why_suggested="Fits the existing deployment",
                context_references=["github:acme/billing"],
                confidence=0.7,
                planning_style="baseline",
                parent_candidate_id="cand-parent",
            )
        ],
        execution_graph=execution_graph,
        external_contexts=[
            ExternalContext(
                id="ctx-1",
                source_type="github",
                source_url="https://github.com/acme/billing",
                content_summary="Billing repository summary",
                metadata={"repo_name": "acme/billing", "language": "Python"},
                created_at=fixed_time,
            )
        ],
        candidate_plans=[
            CandidatePlan(
                candidate_id=candidate_id,
                session_id=session_id,
                title="Baseline candidate",
                summary="Candidate summary",
                source_type=PlanSourceType.LLM_GENERATED,
                source_model="planner-a",
                planning_style="baseline",
                parent_candidate_id="cand-parent",
                proposal_id="prop-1",
                status=CandidatePlanStatus.APPROVED,
                normalized_plan_id="norm-1",
                normalized_plan={"title": "Baseline candidate", "steps": 2},
                execution_graph=execution_graph,
                context_references=["github:acme/billing"],
                confidence=0.75,
                why_suggested="Derived from the selected proposal",
                metadata={"origin": "test"},
                created_at=fixed_time,
                updated_at=fixed_time,
            )
        ],
        candidate_revisions=[
            CandidatePlanRevision(
                revision_id="rev-1",
                candidate_id=candidate_id,
                session_id=session_id,
                revision_type="add_step",
                title="Added deploy step",
                summary="Appended deployment",
                execution_graph=[_step(2, "Deploy service", dependencies=[1])],
                note="User requested explicit deploy",
                metadata={"author": "user"},
                created_at=fixed_time,
            )
        ],
        planning_outcomes=[
            PlanningOutcome(
                outcome_id="out-1",
                session_id=session_id,
                candidate_id=candidate_id,
                event_type="approved",
                summary="Candidate approved",
                metadata={"source": "api"},
                created_at=fixed_time,
            )
        ],
        context_suggestions=[
            ContextSuggestion(
                id="sug-1",
                suggestion_type="web_search",
                title="Look up deployment guide",
                description="Search for deployment best practices",
                reason="Intent mentions deployment",
                suggested_query="billing deployment guide",
                confidence=0.6,
            )
        ],
        selected_candidate_id=candidate_id,
        approved_candidate_id=candidate_id,
        planner_model="planner-override",
        executor_model="executor-override",
        final_output={"status": "done", "steps": [1, 2]},
    )
    return plan


def _query_session_row(session_id: str) -> SessionModel | None:
    db = database.get_session()
    try:
        return db.get(SessionModel, session_id)
    finally:
        db.close()


def _insert_session(
    session_id: str,
    *,
    expires_at=None,
    updated_at=None,
    user_intent: str = "Test intent",
) -> None:
    db = database.get_session()
    try:
        db.add(
            SessionModel(
                id=session_id,
                user_intent=user_intent,
                expires_at=expires_at,
                updated_at=updated_at or datetime.now(timezone.utc),
            )
        )
        db.commit()
    finally:
        db.close()


def _insert_log(session_id: str, step_id: int = 1) -> None:
    db = database.get_session()
    try:
        db.add(
            ExecutionLog(
                session_id=session_id,
                step_id=step_id,
                step_task="Test step",
                model_used="gemini-2.5-flash",
                prompt_sent="Do the thing",
            )
        )
        db.commit()
    finally:
        db.close()


def _session_exists(session_id: str) -> bool:
    return _query_session_row(session_id) is not None


def _log_session_ids() -> set[str]:
    db = database.get_session()
    try:
        rows = db.execute(select(ExecutionLog.session_id)).scalars().all()
    finally:
        db.close()
    return {str(session_id) for session_id in rows}


# ---------------------------------------------------------------------------
# Round-trip invariant
# ---------------------------------------------------------------------------


def test_plan_round_trip_preserves_every_field(plan_repository):
    plan = _fully_populated_plan()

    plan_repository.save(plan)
    loaded = plan_repository.get(plan.session_id)

    assert loaded is not None
    assert loaded.created_at is not None
    assert loaded.updated_at is not None
    assert loaded.model_dump(exclude={"created_at", "updated_at"}) == plan.model_dump(
        exclude={"created_at", "updated_at"}
    )


# ---------------------------------------------------------------------------
# Model overrides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("planner_model", "executor_model"),
    [
        ("p-override", "e-override"),
        ("p-override", None),
        (None, "e-override"),
    ],
)
def test_model_overrides_survive_and_sentinels_never_leak(plan_repository, planner_model, executor_model):
    plan = Plan(
        session_id="sess-overrides",
        user_intent="Keep overrides",
        locked_constraints={"tone": "concise"},
        planner_model=planner_model,
        executor_model=executor_model,
    )

    plan_repository.save(plan)
    loaded = plan_repository.get(plan.session_id)

    assert loaded is not None
    assert loaded.planner_model == planner_model
    assert loaded.executor_model == executor_model
    assert loaded.locked_constraints == {"tone": "concise"}
    assert PLANNER_OVERRIDE_KEY not in loaded.locked_constraints
    assert EXECUTOR_OVERRIDE_KEY not in loaded.locked_constraints


# ---------------------------------------------------------------------------
# Save update path
# ---------------------------------------------------------------------------


def test_save_updates_existing_session_in_place(plan_repository):
    plan = Plan(
        session_id="sess-update",
        user_intent="Update me",
        status=PlanStatus.BRAINSTORMING,
        execution_graph=[_step(1, "Install dependencies")],
    )
    plan_repository.save(plan)

    plan.status = PlanStatus.AWAITING_APPROVAL
    plan.add_step(_step(2, "Deploy service", dependencies=[1]))
    plan_repository.save(plan)

    loaded = plan_repository.get(plan.session_id)
    assert loaded is not None
    assert loaded.status == PlanStatus.AWAITING_APPROVAL
    assert [step.task for step in loaded.execution_graph] == [
        "Install dependencies",
        "Deploy service",
    ]

    summaries = plan_repository.list_summaries()
    assert summaries["total"] == 1
    assert [row["session_id"] for row in summaries["sessions"]] == ["sess-update"]


# ---------------------------------------------------------------------------
# session_id_for_candidate
# ---------------------------------------------------------------------------


def test_session_id_for_candidate_resolves_session_and_candidate(plan_repository):
    plan = Plan(
        session_id="proj_xyz",
        user_intent="Resolve candidate owners",
        candidate_plans=[
            CandidatePlan(
                candidate_id="cand-abc",
                session_id="proj_xyz",
                title="Candidate ABC",
                summary="Candidate summary",
                source_type=PlanSourceType.LLM_GENERATED,
                source_model="planner-a",
            )
        ],
    )
    plan_repository.save(plan)

    assert plan_repository.session_id_for_candidate("cand-abc") == "proj_xyz"
    assert plan_repository.session_id_for_candidate("proj_xyz") == "proj_xyz"
    assert plan_repository.session_id_for_candidate("unknown-id") is None


# ---------------------------------------------------------------------------
# list_summaries
# ---------------------------------------------------------------------------


def _seed_summary_plans(plan_repository):
    plans = [
        (
            Plan(
                session_id="sess-1",
                user_intent="Build billing service",
                scenario_name="payments",
                status=PlanStatus.BRAINSTORMING,
            ),
            datetime(2026, 1, 10, tzinfo=timezone.utc),
        ),
        (
            Plan(
                session_id="sess-2",
                user_intent="Migrate analytics pipeline",
                scenario_name="data-platform",
                status=PlanStatus.APPROVED,
            ),
            datetime(2026, 1, 11, tzinfo=timezone.utc),
        ),
        (
            Plan(
                session_id="sess-3",
                user_intent="Roll out mobile app",
                scenario_name="Billing rollout",
                status=PlanStatus.APPROVED,
            ),
            datetime(2026, 1, 12, tzinfo=timezone.utc),
        ),
    ]
    for plan, updated_at in plans:
        plan_repository.save(plan)
        db = database.get_session()
        try:
            row = db.get(SessionModel, plan.session_id)
            assert row is not None
            setattr(row, "updated_at", updated_at)
            db.commit()
        finally:
            db.close()
    return plans


def test_list_summaries_orders_newest_first(plan_repository):
    _seed_summary_plans(plan_repository)

    summaries = plan_repository.list_summaries()

    assert summaries["total"] == 3
    assert [row["session_id"] for row in summaries["sessions"]] == [
        "sess-3",
        "sess-2",
        "sess-1",
    ]
    by_id = {row["session_id"]: row for row in summaries["sessions"]}
    assert by_id["sess-3"]["user_intent"] == "Roll out mobile app"
    assert by_id["sess-3"]["scenario_name"] == "Billing rollout"
    assert by_id["sess-3"]["status"] == PlanStatus.APPROVED.value
    assert by_id["sess-3"]["created_at"]
    assert by_id["sess-3"]["updated_at"]


@pytest.mark.parametrize(
    ("limit", "offset", "expected_ids"),
    [
        (2, 0, ["sess-3", "sess-2"]),
        (2, 2, ["sess-1"]),
        (1, 1, ["sess-2"]),
        (10, 5, []),
    ],
)
def test_list_summaries_paging(plan_repository, limit, offset, expected_ids):
    _seed_summary_plans(plan_repository)

    summaries = plan_repository.list_summaries(limit=limit, offset=offset)

    assert summaries["total"] == 3
    assert summaries["limit"] == limit
    assert summaries["offset"] == offset
    assert [row["session_id"] for row in summaries["sessions"]] == expected_ids


@pytest.mark.parametrize(
    ("status", "expected_ids"),
    [
        ("APPROVED", ["sess-3", "sess-2"]),
        ("BRAINSTORMING", ["sess-1"]),
        ("COMPLETED", []),
    ],
)
def test_list_summaries_status_filter(plan_repository, status, expected_ids):
    _seed_summary_plans(plan_repository)

    summaries = plan_repository.list_summaries(status=status)

    assert summaries["total"] == len(expected_ids)
    assert [row["session_id"] for row in summaries["sessions"]] == expected_ids


@pytest.mark.parametrize(
    ("query", "expected_ids"),
    [
        ("BILLING", ["sess-3", "sess-1"]),  # scenario for sess-3, intent for sess-1
        ("MIGRATE", ["sess-2"]),  # intent, case-insensitive
        ("DATA-PLATFORM", ["sess-2"]),  # scenario, case-insensitive
        ("no-such-session", []),
    ],
)
def test_list_summaries_query_filter(plan_repository, query, expected_ids):
    _seed_summary_plans(plan_repository)

    summaries = plan_repository.list_summaries(query=query)

    assert summaries["total"] == len(expected_ids)
    assert [row["session_id"] for row in summaries["sessions"]] == expected_ids


# ---------------------------------------------------------------------------
# cleanup_expired_sessions
# ---------------------------------------------------------------------------


def test_cleanup_expired_sessions_deletes_expired_and_child_rows():
    now = datetime.now(timezone.utc)
    _insert_session(
        "sess-expired",
        expires_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )
    _insert_session(
        "sess-fresh",
        expires_at=now + timedelta(days=10),
        updated_at=now,
    )
    _insert_log("sess-expired")
    _insert_log("sess-fresh", step_id=2)

    deleted = database.cleanup_expired_sessions()

    assert deleted == 1
    assert not _session_exists("sess-expired")
    assert _session_exists("sess-fresh")
    assert _log_session_ids() == {"sess-fresh"}


@pytest.mark.parametrize(
    ("age_days", "expect_deleted"),
    [(10, True), (1, False)],
)
def test_cleanup_expired_sessions_null_expiry_uses_updated_at(age_days, expect_deleted):
    now = datetime.now(timezone.utc)
    session_id = f"sess-null-expiry-{age_days}"
    _insert_session(
        session_id,
        expires_at=None,
        updated_at=now - timedelta(days=age_days),
    )

    deleted = database.cleanup_expired_sessions()

    assert deleted == (1 if expect_deleted else 0)
    assert _session_exists(session_id) is (not expect_deleted)


@pytest.fixture
def ttl_zero_settings(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_DAYS", "0")
    get_settings.cache_clear()
    settings = get_settings()
    monkeypatch.setattr(database, "settings", settings)
    yield settings
    get_settings.cache_clear()


def test_cleanup_expired_sessions_disabled_when_ttl_zero(ttl_zero_settings):
    assert ttl_zero_settings.session_ttl_days == 0
    now = datetime.now(timezone.utc)
    _insert_session(
        "sess-expired",
        expires_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )

    deleted = database.cleanup_expired_sessions()

    assert deleted == 0
    assert _session_exists("sess-expired")


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def _db_version() -> int:
    db = database.get_session()
    try:
        return database.get_db_version(db)
    finally:
        db.close()


def test_run_migrations_is_idempotent():
    expected_version = max(migration["version"] for migration in database.MIGRATIONS)
    assert expected_version > 0
    assert _db_version() == expected_version

    database.run_migrations()
    assert _db_version() == expected_version

    database.run_migrations()
    assert _db_version() == expected_version


# ---------------------------------------------------------------------------
# TTL stamping on save
# ---------------------------------------------------------------------------


def test_save_stamps_future_expires_at_with_default_ttl(plan_repository):
    before = datetime.now(timezone.utc)
    plan = Plan(session_id="sess-ttl-default", user_intent="Stamp expiry")

    plan_repository.save(plan)

    row = _query_session_row(plan.session_id)
    assert row is not None
    expires_at = cast(datetime | None, row.expires_at)
    assert expires_at is not None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    assert expires_at > before
    assert expires_at <= before + timedelta(days=8)


def test_save_does_not_stamp_expires_at_when_ttl_disabled(ttl_zero_settings):
    assert ttl_zero_settings.session_ttl_days == 0
    repository = PlanRepository()
    plan = Plan(session_id="sess-ttl-disabled", user_intent="No expiry")

    repository.save(plan)

    row = _query_session_row(plan.session_id)
    assert row is not None
    assert row.expires_at is None
