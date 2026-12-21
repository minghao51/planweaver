import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import planweaver.services.llm_gateway as llm_gateway_module
from planweaver.config import get_settings
from planweaver.db.database import get_session
from planweaver.db.models import AvailableModel
from planweaver.services.llm_gateway import LLMGateway

MESSAGES = [{"role": "user", "content": "Hello"}]


class _SampleSchema(BaseModel):
    key: str
    count: int = 0


def test_complete_returns_content_model_and_usage(gateway, fake_llm):
    fake_llm.queue("test response")

    result = gateway.complete(
        model="deepseek/deepseek-chat",
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=256,
    )

    assert result == {
        "content": "test response",
        "model": "deepseek/deepseek-chat",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    call = fake_llm.calls[-1]
    assert call["vendor"] == "litellm"
    assert call["messages"] == [{"role": "user", "content": "hello"}]
    assert call["max_tokens"] == 256


@pytest.mark.parametrize(
    "raw_content",
    [
        '{"key": "value"',
        '```json\n{"key": "value"}\n```',
        '{"key": "value",}',
    ],
    ids=["truncated", "fenced", "trailing-comma"],
)
def test_complete_json_mode_repairs_payload(gateway, fake_llm, raw_content):
    fake_llm.queue(raw_content)

    result = gateway.complete(
        model="deepseek/deepseek-chat",
        messages=MESSAGES,
        json_mode=True,
    )

    assert json.loads(result["content"]) == {"key": "value"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_vendor"),
    [
        ("gemini-2.5-flash", "gemini"),
        ("models/gemini-2.5-flash", "gemini"),
        ("gemini-3-flash", "gemini"),
        ("deepseek/deepseek-chat", "litellm"),
        ("openai/gpt-4o", "litellm"),
        ("anthropic/claude-3-5-sonnet-20241022", "litellm"),
    ],
)
async def test_routing_sync_and_async(gateway, fake_llm, model, expected_vendor):
    fake_llm.queue("sync reply", "async reply")

    sync_result = gateway.complete(model=model, messages=MESSAGES)

    assert sync_result["content"] == "sync reply"
    assert sync_result["model"] == model
    assert fake_llm.calls[-1]["vendor"] == expected_vendor

    async_result = await gateway.acomplete(model=model, messages=MESSAGES)

    assert async_result["content"] == "async reply"
    assert async_result["model"] == model
    assert fake_llm.calls[-1]["vendor"] == expected_vendor
    assert fake_llm.models_called == [model, model]


def test_complete_converts_messages_for_gemini_vendor_payload(gateway, fake_llm):
    fake_llm.queue("gemini reply")

    result = gateway.complete(
        model="gemini-2.5-flash",
        messages=[
            {"role": "user", "content": "Hello"},
            {"role": "system", "content": "You are helpful"},
            {"role": "assistant", "content": "Hi there!"},
        ],
    )

    assert result["content"] == "gemini reply"
    call = fake_llm.calls[-1]
    assert call["vendor"] == "gemini"
    assert call["model"] == "gemini-2.5-flash"
    assert [content["role"] for content in call["contents"]] == [
        "user",
        "user",
        "model",
    ]
    assert [content["parts"][0]["text"] for content in call["contents"]] == [
        "Hello",
        "You are helpful",
        "Hi there!",
    ]


def test_complete_gemini_json_mode_sets_vendor_config_and_repairs(gateway, fake_llm):
    fake_llm.queue('```json\n{"key": "value"}\n```')

    result = gateway.complete(
        model="gemini-2.5-flash",
        messages=MESSAGES,
        json_mode=True,
        max_tokens=512,
    )

    assert json.loads(result["content"]) == {"key": "value"}
    config = fake_llm.calls[-1]["config"]
    assert config.response_mime_type == "application/json"
    assert config.max_output_tokens == 512


@pytest.mark.parametrize(
    ("content", "schema", "expected"),
    [
        ('{"key": "value", "count": 2}', None, {"key": "value", "count": 2}),
        ('```json\n{"key": "value"}\n```', None, {"key": "value"}),
        (
            '{"key": "value", "count": 2}',
            _SampleSchema,
            {"key": "value", "count": 2},
        ),
        ('{"key": "value"}', _SampleSchema, {"key": "value", "count": 0}),
    ],
    ids=["plain-json", "fenced-json", "schema-valid", "schema-defaults"],
)
def test_parse_json_response_parses_and_validates(gateway, content, schema, expected):
    assert gateway.parse_json_response(content, schema=schema) == expected


@pytest.mark.parametrize(
    ("content", "schema"),
    [
        (None, None),
        ('{"key": 123, "count": "many"}', _SampleSchema),
        ('{"count": 2}', _SampleSchema),
        ("not json", _SampleSchema),
    ],
    ids=["empty-response", "wrong-types", "missing-required-field", "unstructured"],
)
def test_parse_json_response_rejects_invalid_or_schema_violating_content(gateway, content, schema):
    with pytest.raises((json.JSONDecodeError, ValueError)):
        gateway.parse_json_response(content, schema=schema)


def test_stream_complete_assembles_vendor_chunks(monkeypatch):
    def chunk(content):
        return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])

    vendor_calls = []

    def fake_completion(**kwargs):
        vendor_calls.append(kwargs)
        return iter([chunk("Hel"), chunk(None), chunk("lo "), chunk("world")])

    monkeypatch.setattr(llm_gateway_module, "completion", fake_completion)

    gateway = LLMGateway()
    received = list(
        gateway.stream_complete(
            model="deepseek/deepseek-chat",
            messages=[{"role": "user", "content": "hello"}],
        )
    )

    assert [item["content"] for item in received] == ["Hel", "lo ", "world"]
    assert "".join(item["content"] for item in received) == "Hello world"
    assert all(item["model"] == "deepseek/deepseek-chat" for item in received)
    assert vendor_calls[0]["stream"] is True
    assert vendor_calls[0]["model"] == "deepseek/deepseek-chat"


def test_gemini_without_api_key_raises(fake_llm, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    try:
        gateway = LLMGateway()
        with pytest.raises(ValueError, match="API_KEY"):
            gateway.complete(model="gemini-2.5-flash", messages=MESSAGES)
    finally:
        get_settings.cache_clear()


def test_get_available_models_falls_back_when_database_empty(gateway):
    models = gateway.get_available_models()

    assert models
    assert len({model["id"] for model in models}) == len(models)
    for model in models:
        assert model["id"]
        assert model["name"]
        assert model["type"]
        assert model["provider"]


def test_get_available_models_prefers_database_rows(gateway):
    session = get_session()
    try:
        session.add_all(
            [
                AvailableModel(
                    model_id="vendor/alpha",
                    name="Alpha",
                    provider="acme",
                    type="planner",
                    is_free=True,
                    pricing_info={"input_per_million": 1.0},
                    context_length=32000,
                    is_active=True,
                ),
                AvailableModel(
                    model_id="vendor/beta",
                    name="Beta",
                    provider="acme",
                    type="executor",
                    is_free=False,
                    pricing_info=None,
                    context_length=64000,
                    is_active=True,
                ),
                AvailableModel(
                    model_id="vendor/retired",
                    name="Retired",
                    provider="acme",
                    type="planner",
                    is_free=True,
                    is_active=False,
                ),
            ]
        )
        session.commit()
    finally:
        session.close()

    models = gateway.get_available_models()

    assert {model["id"] for model in models} == {"vendor/alpha", "vendor/beta"}
    by_id = {model["id"]: model for model in models}
    assert by_id["vendor/alpha"] == {
        "id": "vendor/alpha",
        "name": "Alpha",
        "type": "planner",
        "provider": "acme",
        "is_free": True,
        "pricing_info": {"input_per_million": 1.0},
        "context_length": 32000,
    }
    assert by_id["vendor/beta"]["name"] == "Beta"
    assert by_id["vendor/beta"]["is_free"] is False
    assert by_id["vendor/beta"]["context_length"] == 64000
