"""Integration tests for the context API routes against the real app and tmp DB."""

import pytest

from planweaver.api.dependencies import get_orchestrator

pytestmark = pytest.mark.integration

PLANNER_ANALYSIS_WITH_QUESTION = (
    '{"identified_constraints": [], '
    '"missing_information": ["Which repository should be refactored?"], '
    '"suggested_approach": "Inspect the repository before proposing changes", '
    '"estimated_complexity": "medium"}'
)


@pytest.fixture
def seeded_session(fake_llm):
    fake_llm.queue(PLANNER_ANALYSIS_WITH_QUESTION)
    orch = get_orchestrator()
    return orch.start_session("Refactor this repo")


def test_add_github_context_attaches_to_session_and_lists(client, fake_github, seeded_session):
    session_id = seeded_session.session_id
    repo_url = "https://github.com/owner/repo"

    response = client.post(
        f"/api/v1/sessions/{session_id}/context/github",
        json={"repo_url": repo_url},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_type"] == "github"
    assert payload["status"] == "added"
    assert payload["context_id"]

    listed = client.get(f"/api/v1/sessions/{session_id}/context")
    assert listed.status_code == 200
    body = listed.json()
    assert body["session_id"] == session_id
    assert len(body["contexts"]) == 1
    context = body["contexts"][0]
    assert context["id"] == payload["context_id"]
    assert context["source_type"] == "github"
    assert context["source_url"] == repo_url
    assert context["metadata"]["repo_name"] == "repo"
    assert context["metadata"]["language"] == "Python"
    assert "full_content" not in context["metadata"]

    stored = get_orchestrator().get_session(session_id)
    assert stored is not None
    assert len(stored.external_contexts) == 1
    assert stored.external_contexts[0].source_url == repo_url


@pytest.mark.parametrize(
    ("request_body", "expected_query"),
    [
        ({"query": "FastAPI best practices"}, "FastAPI best practices"),
        ({}, "best practices for: Refactor this repo"),
    ],
)
def test_add_web_search_context(client, fake_tavily, seeded_session, request_body, expected_query):
    session_id = seeded_session.session_id
    orch = get_orchestrator()
    orch.llm.settings = orch.llm.settings.model_copy(update={"tavily_api_key": "test-key"})

    response = client.post(
        f"/api/v1/sessions/{session_id}/context/web-search",
        json=request_body,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_type"] == "web_search"
    assert payload["status"] == "added"
    assert payload["query"] == expected_query
    assert payload["context_id"]
    assert len(fake_tavily.calls) == 1
    assert fake_tavily.calls[0]["query"] == expected_query

    listed = client.get(f"/api/v1/sessions/{session_id}/context")
    assert listed.status_code == 200
    contexts = listed.json()["contexts"]
    assert len(contexts) == 1
    context = contexts[0]
    assert context["source_type"] == "web_search"
    assert context["source_url"] == f"search:{expected_query}"
    assert context["metadata"]["query"] == expected_query
    assert context["metadata"]["result_count"] == 2
    assert context["metadata"]["answer"] == f"Fake answer for {expected_query}"
    assert "full_content" not in context["metadata"]


def test_add_web_search_context_without_tavily_key_returns_400(client, seeded_session):
    session_id = seeded_session.session_id
    orch = get_orchestrator()
    orch.llm.settings = orch.llm.settings.model_copy(update={"tavily_api_key": None})

    response = client.post(
        f"/api/v1/sessions/{session_id}/context/web-search",
        json={"query": "FastAPI best practices"},
    )

    assert response.status_code == 400
    assert "web search not configured" in response.json()["detail"].lower()
    stored = get_orchestrator().get_session(session_id)
    assert stored is not None
    assert stored.external_contexts == []


def test_upload_file_context_attaches_and_updates_candidate_references(client, seeded_session):
    session_id = seeded_session.session_id

    response = client.post(
        f"/api/v1/sessions/{session_id}/context/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_type"] == "file_upload"
    assert payload["filename"] == "notes.txt"
    assert payload["status"] == "added"
    assert payload["context_id"]

    listed = client.get(f"/api/v1/sessions/{session_id}/context")
    assert listed.status_code == 200
    contexts = listed.json()["contexts"]
    assert len(contexts) == 1
    context = contexts[0]
    assert context["source_type"] == "file_upload"
    assert context["metadata"]["filename"] == "notes.txt"
    assert context["metadata"]["file_type"] == ".txt"
    assert context["metadata"]["size_bytes"] == 5
    assert "full_content" not in context["metadata"]

    stored = get_orchestrator().get_session(session_id)
    assert stored is not None
    assert len(stored.external_contexts) == 1
    assert stored.external_contexts[0].metadata["full_content"] == "hello"
    assert stored.candidate_plans
    assert stored.candidate_plans[0].context_references == ["file_upload:notes.txt"]


@pytest.mark.parametrize(
    ("filename", "size_bytes", "content_type", "detail_fragment"),
    [
        ("malware.exe", 16, "application/x-msdownload", "Invalid file type"),
        ("huge.txt", 10 * 1024 * 1024 + 16, "text/plain", "10MB"),
    ],
)
def test_upload_route_guards(client, seeded_session, filename, size_bytes, content_type, detail_fragment):
    session_id = seeded_session.session_id

    response = client.post(
        f"/api/v1/sessions/{session_id}/context/upload",
        files={"file": (filename, b"x" * size_bytes, content_type)},
    )

    assert response.status_code == 400
    assert detail_fragment in response.json()["detail"]
    stored = get_orchestrator().get_session(session_id)
    assert stored is not None
    assert stored.external_contexts == []


@pytest.mark.parametrize(
    ("method", "suffix", "request_kwargs"),
    [
        ("GET", "context", {}),
        (
            "POST",
            "context/github",
            {"json": {"repo_url": "https://github.com/owner/repo"}},
        ),
        (
            "POST",
            "context/web-search",
            {"json": {"query": "FastAPI best practices"}},
        ),
        (
            "POST",
            "context/upload",
            {"files": {"file": ("notes.txt", b"hello", "text/plain")}},
        ),
    ],
)
def test_context_routes_unknown_session_return_404(client, method, suffix, request_kwargs):
    response = client.request(
        method,
        f"/api/v1/sessions/does-not-exist/{suffix}",
        **request_kwargs,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Session not found"
