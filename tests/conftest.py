"""Shared pytest fixtures for PlanWeaver backend tests.

Isolation happens before any ``planweaver`` module is imported: ``planweaver.db.database``
builds its engine from ``get_settings().database_url`` at import time, so the environment
must point at a throwaway sqlite file first.
"""

import os
import shutil
import tempfile
from collections import deque
from types import SimpleNamespace

# --- Environment must be configured before importing any planweaver module. ---
_TMP_DIR = tempfile.mkdtemp(prefix="planweaver-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DIR}/test.db"
os.environ["GOOGLE_API_KEY"] = "test-key"
os.environ["GEMINI_API_KEY"] = ""
os.environ["TAVILY_API_KEY"] = ""
os.environ["GITHUB_TOKEN"] = ""
os.environ["SESSION_TTL_DAYS"] = "7"
os.environ["MAX_FILE_SIZE_MB"] = "10"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from github import GithubException  # noqa: E402
from sqlalchemy import delete  # noqa: E402

from planweaver.config import Settings, get_settings  # noqa: E402

# Drop any settings cached from a previous import (with the developer's env) before the
# database module reads DATABASE_URL.
get_settings.cache_clear()

import planweaver.services.github_analyzer as github_analyzer_module  # noqa: E402
import planweaver.services.llm_gateway as llm_gateway_module  # noqa: E402
import planweaver.services.web_search_service as web_search_module  # noqa: E402
from planweaver.api.main import app as fastapi_app  # noqa: E402
from planweaver.db import database  # noqa: E402
from planweaver.db.models import Base  # noqa: E402
from planweaver.db.repositories import PlanRepository  # noqa: E402
from planweaver.orchestrator import Orchestrator  # noqa: E402
from planweaver.services.llm_gateway import LLMGateway  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


def _reset_database():
    """Delete every row from every table without touching the schema."""
    with database.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(delete(table))


@pytest.fixture(scope="session", autouse=True)
def _database():
    """Create the throwaway database schema and relax rate limiting for tests."""
    database.init_db()
    database.run_migrations()

    from planweaver.api.middleware import limiter

    limiter.enabled = False
    yield


@pytest.fixture(autouse=True)
def _isolated_state():
    """Give each test an empty database and a fresh orchestrator singleton."""
    from planweaver.api.dependencies import reset_orchestrator

    _reset_database()
    reset_orchestrator()
    yield
    _reset_database()
    reset_orchestrator()


# --- Vendor-boundary fakes -------------------------------------------------------


class FakeVendorLLM:
    """Fakes only the vendor calls made by LLMGateway (litellm and google-genai)."""

    def __init__(self):
        self.calls: list[dict] = []
        self._queue: deque[str] = deque()
        self.responder = None
        self.fail_models: set[str] = set()

    @property
    def models_called(self) -> list[str]:
        return [call["model"] for call in self.calls]

    def queue(self, *responses: str) -> None:
        self._queue.extend(responses)

    def _next_content(self, call: dict) -> str:
        model = call["model"]
        if model in self.fail_models:
            raise RuntimeError(f"vendor failure for {model}")
        if self._queue:
            return self._queue.popleft()
        if self.responder is not None:
            return self.responder(call)
        raise AssertionError(f"Unscripted LLM call to {model}")

    @staticmethod
    def _litellm_response(content: str):
        usage = SimpleNamespace(dict=lambda: {"prompt_tokens": 10, "completion_tokens": 5})
        choices = [SimpleNamespace(message=SimpleNamespace(content=content))]
        return SimpleNamespace(choices=choices, usage=usage)

    def completion(self, *args, **kwargs):
        call = {
            "vendor": "litellm",
            "model": kwargs.get("model"),
            "messages": kwargs.get("messages"),
            "max_tokens": kwargs.get("max_tokens"),
            "config": None,
        }
        self.calls.append(call)
        return self._litellm_response(self._next_content(call))

    async def acompletion(self, *args, **kwargs):
        call = {
            "vendor": "litellm",
            "model": kwargs.get("model"),
            "messages": kwargs.get("messages"),
            "max_tokens": kwargs.get("max_tokens"),
            "config": None,
        }
        self.calls.append(call)
        return self._litellm_response(self._next_content(call))

    def client_factory(self, api_key=None, **kwargs):
        return _FakeGeminiClient(self)

    def _gemini_generate(self, model: str, contents, config):
        call = {
            "vendor": "gemini",
            "model": model,
            "contents": contents,
            "max_tokens": None,
            "config": config,
        }
        self.calls.append(call)
        return SimpleNamespace(text=self._next_content(call))


class _FakeGeminiModels:
    def __init__(self, fake: FakeVendorLLM):
        self._fake = fake

    def generate_content(self, model, contents, config=None, **kwargs):
        return self._fake._gemini_generate(model, contents, config)


class _FakeGeminiClient:
    def __init__(self, fake: FakeVendorLLM):
        self.models = _FakeGeminiModels(fake)


@pytest.fixture
def fake_llm(monkeypatch):
    """Scriptable fake at the litellm / google-genai vendor boundary."""
    fake = FakeVendorLLM()
    monkeypatch.setattr(llm_gateway_module, "completion", fake.completion)
    monkeypatch.setattr(llm_gateway_module, "acompletion", fake.acompletion)
    monkeypatch.setattr(llm_gateway_module.genai, "Client", fake.client_factory)
    return fake


class _FakeGitHubContent:
    def __init__(self, name: str, path: str, content: bytes):
        self.name = name
        self.path = path
        self.type = "file"
        self.decoded_content = content
        self.size = len(content)


class _FakeContentList(list):
    """List of fake contents that also proxies PyGithub file attributes to its first item."""

    @property
    def name(self):
        return self[0].name

    @property
    def path(self):
        return self[0].path

    @property
    def type(self):
        return self[0].type

    @property
    def decoded_content(self):
        return self[0].decoded_content

    @property
    def size(self):
        return self[0].size


class _FakeGitHubRepo:
    def __init__(self, owner: str, name: str):
        self.name = name
        self.description = f"Fake repository {name}"
        self.language = "Python"
        self.stargazers_count = 42
        self.html_url = f"https://github.com/{owner}/{name}"
        self.files = {
            "README.md": _FakeGitHubContent(
                "README.md",
                "README.md",
                f"# {name}\n\nFake repository used by tests.\n".encode(),
            ),
            "requirements.txt": _FakeGitHubContent(
                "requirements.txt",
                "requirements.txt",
                b"fastapi>=0.109.0\nsqlalchemy>=2.0.0\n",
            ),
            "main.py": _FakeGitHubContent(
                "main.py",
                "main.py",
                b"print('hello from the fake repository')\n",
            ),
        }

    def get_contents(self, path: str):
        if path == "":
            return _FakeContentList(self.files.values())
        if path in self.files:
            return _FakeContentList([self.files[path]])
        raise GithubException(404, {"message": f"Not Found: {path}"})

    def get_readme(self):
        return self.files["README.md"]


class FakeGitHubClient:
    """Fake PyGithub client; usable as a drop-in for the Github constructor."""

    def __init__(self):
        self.repos: dict[str, _FakeGitHubRepo] = {}
        self.missing_repos: set[str] = set()

    def __call__(self, *args, **kwargs):
        return self

    def get_repo(self, full_name: str):
        owner, sep, name = full_name.partition("/")
        lowered = full_name.lower()
        unknown = (
            not sep
            or not owner
            or not name
            or full_name in self.missing_repos
            or name in self.missing_repos
            or any(marker in lowered for marker in ("missing", "unknown", "nonexistent", "does-not-exist"))
        )
        if unknown:
            raise GithubException(404, {"message": f"Repository {full_name} not found"})
        if full_name not in self.repos:
            self.repos[full_name] = _FakeGitHubRepo(owner, name)
        return self.repos[full_name]


@pytest.fixture
def fake_github(monkeypatch):
    """Fake PyGithub client; no network calls."""
    fake = FakeGitHubClient()
    monkeypatch.setattr(github_analyzer_module, "Github", fake)
    return fake


class FakeTavilyClient:
    """Fake Tavily client recording search kwargs, returning two canned results."""

    def __init__(self):
        self.calls: list[dict] = []
        self.next_response: dict | None = None

    def search(self, **kwargs):
        self.calls.append(kwargs)
        if self.next_response is not None:
            return self.next_response
        query = str(kwargs.get("query", ""))
        return {
            "results": [
                {
                    "title": f"Result 1 for {query}",
                    "url": "https://example.com/result-1",
                    "content": f"First fake search result for {query}.",
                },
                {
                    "title": f"Result 2 for {query}",
                    "url": "https://example.com/result-2",
                    "content": f"Second fake search result for {query}.",
                },
            ],
            "answer": f"Fake answer for {query}",
        }


@pytest.fixture
def fake_tavily(monkeypatch):
    """Fake TavilyClient; no network calls."""
    fake = FakeTavilyClient()
    monkeypatch.setattr(web_search_module, "TavilyClient", lambda *a, **kw: fake)
    return fake


# --- Compatibility fixtures used by the newer modules' tests ----------------------


@pytest.fixture
def mock_llm_response():
    def _mock_response(content: str, json_mode: bool = False):
        usage = SimpleNamespace(dict=lambda: {"prompt_tokens": 100, "completion_tokens": 50})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=usage,
        )

    return _mock_response


@pytest.fixture
def mock_llm_gateway(fake_llm):
    if fake_llm.responder is None:
        fake_llm.responder = lambda call: "test response"
    return LLMGateway()


@pytest.fixture
def llm_gateway():
    return LLMGateway()


@pytest.fixture
def sample_plan_data():
    return {
        "session_id": "test-session-123",
        "user_intent": "Create a web app",
        "scenario_name": "code_refactoring",
        "status": "brainstorming",
        "locked_constraints": {},
        "open_questions": [{"id": "q1", "question": "What framework?", "answer": None, "answered": False}],
        "strawman_proposals": [],
        "execution_graph": [],
    }


@pytest.fixture
def sample_execution_step():
    return {
        "step_id": 1,
        "task": "Create project structure",
        "prompt_template_id": "create_dirs",
        "assigned_model": "claude-3-5-sonnet",
        "dependencies": [],
        "status": "pending",
    }


# --- Shared real-object fixtures -------------------------------------------------


@pytest.fixture
def settings():
    # All Settings fields have defaults; Pyright misreads the pydantic-settings signature.
    return Settings()  # pyright: ignore[reportCallIssue]


@pytest.fixture
def gateway():
    return LLMGateway()


@pytest.fixture
def plan_repository():
    return PlanRepository()


@pytest.fixture
def orchestrator(fake_llm):
    return Orchestrator()


@pytest.fixture
def app():
    return fastapi_app


@pytest.fixture
def client():
    return TestClient(fastapi_app)
