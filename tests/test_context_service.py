"""Unit and real-IO tests for ContextService and its collaborator services."""

import io

import pytest
from PyPDF2 import PdfWriter

from planweaver.config import Settings
from planweaver.services.context_service import ContextService
from planweaver.services.file_processor import MAX_CONTENT_CHARS, PREVIEW_CHARS
from planweaver.services.llm_gateway import LLMGateway


def _service(**settings_overrides) -> ContextService:
    return ContextService(Settings(**settings_overrides), LLMGateway())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "expected_repo"),
    [
        ("https://github.com/owner/repo", "repo"),
        ("https://github.com/owner/repo.git", "repo"),
    ],
)
async def test_add_github_context(fake_github, url, expected_repo):
    service = _service(tavily_api_key=None)

    context = await service.add_github_context(url)

    assert context.source_type == "github"
    assert context.source_url == url
    assert expected_repo in context.content_summary
    assert context.metadata["repo_name"] == expected_repo
    assert context.metadata["language"] == "Python"
    assert context.metadata["stars"] == 42
    assert context.metadata["file_structure"]
    assert context.metadata["dependencies"]["python"] == [
        "fastapi>=0.109.0",
        "sqlalchemy>=2.0.0",
    ]


@pytest.mark.asyncio
async def test_add_github_context_unknown_repo_raises(fake_github):
    service = _service(tavily_api_key=None)

    with pytest.raises(ValueError, match="Failed to analyze GitHub repository"):
        await service.add_github_context("https://github.com/owner/missing")


@pytest.mark.asyncio
async def test_add_web_search_context(fake_tavily):
    service = _service(tavily_api_key="test-key")
    query = "FastAPI best practices"

    context = await service.add_web_search_context(query)

    assert context.source_type == "web_search"
    assert context.source_url == f"search:{query}"
    assert context.metadata["query"] == query
    assert context.metadata["result_count"] == 2
    assert context.metadata["answer"] == f"Fake answer for {query}"
    assert query in context.content_summary
    assert f"Fake answer for {query}" in context.content_summary
    assert fake_tavily.calls[0]["query"] == query


@pytest.mark.asyncio
async def test_web_search_not_configured():
    service = _service(tavily_api_key=None)

    with pytest.raises(ValueError) as exc_info:
        await service.add_web_search_context("FastAPI best practices")

    assert "web search not configured" in str(exc_info.value).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content", "expected_type"),
    [
        ("notes.txt", b"hello world", ".txt"),
        ("plan.md", b"# Title", ".md"),
        ("data.json", b'{"a": 1}', ".json"),
        ("README.MD", b"upper", ".md"),
    ],
)
async def test_add_file_context(filename, content, expected_type):
    service = _service(tavily_api_key=None)

    context = await service.add_file_context(filename, content)

    assert context.source_type == "file_upload"
    assert context.metadata["filename"] == filename
    assert context.metadata["file_type"] == expected_type
    assert context.metadata["size_bytes"] == len(content)
    assert context.metadata["full_content"] == content.decode()
    assert f"## Uploaded File: {filename}" in context.content_summary
    assert f"**Type:** {expected_type}" in context.content_summary
    assert content.decode() in context.content_summary


@pytest.mark.asyncio
async def test_add_file_context_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    pdf_bytes = buffer.getvalue()

    service = _service(tavily_api_key=None)

    context = await service.add_file_context("doc.pdf", pdf_bytes)

    assert context.source_type == "file_upload"
    assert context.metadata["filename"] == "doc.pdf"
    assert context.metadata["file_type"] == ".pdf"
    assert context.metadata["size_bytes"] == len(pdf_bytes)
    assert "## Uploaded File: doc.pdf" in context.content_summary
    assert "**Type:** .pdf" in context.content_summary
    assert "### Content Preview:" in context.content_summary


@pytest.mark.asyncio
async def test_file_content_truncates_to_max_and_summary_preview():
    service = _service(tavily_api_key=None)
    content = b"q" * 20_000

    context = await service.add_file_context("big.txt", content)

    full_content = context.metadata["full_content"]
    assert len(full_content) < len(content)
    assert full_content.startswith("q" * MAX_CONTENT_CHARS)
    assert full_content.endswith("... (truncated)")
    assert context.metadata["size_bytes"] == 20_000
    assert context.content_summary.count("q") == PREVIEW_CHARS
    assert len(context.content_summary) < 20_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content", "error_fragment"),
    [
        ("large.txt", b"x" * (10 * 1024 * 1024 + 1), "File too large"),
        ("malware.exe", b"some content", "Unsupported file type"),
    ],
)
async def test_add_file_context_rejects_invalid_files(filename, content, error_fragment):
    service = _service(tavily_api_key=None)

    with pytest.raises(ValueError) as exc_info:
        await service.add_file_context(filename, content)

    assert error_fragment in str(exc_info.value)


@pytest.mark.asyncio
async def test_add_file_context_accepts_exactly_10mb():
    service = _service(tavily_api_key=None)
    content = b"q" * (10 * 1024 * 1024)

    context = await service.add_file_context("max.txt", content)

    assert context.metadata["file_type"] == ".txt"
    assert context.metadata["size_bytes"] == 10 * 1024 * 1024
    assert context.metadata["full_content"].startswith("q" * MAX_CONTENT_CHARS)
