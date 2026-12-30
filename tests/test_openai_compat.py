import time
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth import create_api_key, get_current_api_key
from app.cache import ResponseCache
from app.db import RequestLog, get_db, init_db
from app.errors import ProviderError
from app.main import app, get_response_cache, get_router
from app.openai_compat import ChatCompletion, CompletionRequest
from app.providers.gemini import GeminiProvider
from app.providers.groq import GroqProvider
from app.providers.ollama import OllamaProvider
from app.schemas import ChatResponse

BODY = {"model": "mock-1", "messages": [{"role": "user", "content": "Hello ModelMux"}]}
PATH = "/v1/chat/completions"


@pytest.mark.parametrize("name", ["max_tokens", "max_completion_tokens"])
def test_request_conversion(name):
    req = CompletionRequest.model_validate({**BODY, name: 17, "temperature": 0.25}).to_chat_request()
    assert req.max_tokens == 17
    assert req.temperature == 0.25
    assert req.messages[0].content == "Hello ModelMux"
    assert req.model == "mock-1"


@pytest.mark.parametrize(
    "extra",
    [
        {"stream": True},
        {"n": 2},
        {"tools": []},
        {"tool_choice": "auto"},
        {"response_format": {"type": "json_object"}},
        {"top_p": 1},
        {"unknown": None},
        {"max_tokens": 1, "max_completion_tokens": 2},
        {"max_completion_tokens": 4097},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]},
        {"messages": [{"role": "assistant", "content": "x", "tool_calls": []}]},
    ],
)
def test_rejects_unsupported_input(extra):
    with pytest.raises(ValidationError):
        CompletionRequest.model_validate({**BODY, **extra})


@pytest.mark.parametrize("reason", [None, "stop", "length", "content_filter"])
def test_response_conversion(reason):
    result = ChatResponse(
        text="x",
        provider="groq",
        model="alias",
        reported_model="served-model",
        tokens_in=1,
        tokens_out=2,
        latency_ms=1,
        finish_reason=reason,
    )
    completion = ChatCompletion.from_chat(result)
    assert completion.model == "served-model"
    assert completion.choices[0].finish_reason == reason
    assert completion.usage.total_tokens == 3


async def test_sdk_mock_auth_cache_and_rate_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(app.state, "redis", None, raising=False)
    monkeypatch.setenv("CONFIG_PATH", "config.mock.yaml")
    monkeypatch.setenv("MOCK_FAILURE_RATE", "0")
    engine = create_engine(f"sqlite:///{tmp_path / 'sdk.db'}")
    init_db(target_engine=engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        _, key = create_api_key(session, name="sdk", rate_limit=3)

    def db_session():
        with sessions() as session:
            yield session

    store = {}
    redis = AsyncMock()
    redis.get.side_effect = store.get
    redis.set.side_effect = lambda k, v, ex: store.update({k: v})
    monkeypatch.delitem(app.dependency_overrides, get_current_api_key, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_db, db_session)
    monkeypatch.setitem(app.dependency_overrides, get_response_cache, lambda: ResponseCache(redis))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        denied = await http.post(PATH, json=BODY)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"] == "Bearer"
        assert denied.json()["error"]["type"] == "authentication_error"
        headers = {"Authorization": f"Bearer {key}"}
        invalid = await http.post(PATH, headers=headers, json={**BODY, "top_p": "private-value"})
        assert invalid.status_code == 422
        assert invalid.json()["error"]["param"] == "top_p"
        assert "private-value" not in invalid.text
        sdk = AsyncOpenAI(base_url="http://test/v1", api_key=key, http_client=http, max_retries=0)
        start = int(time.time())
        first = await sdk.chat.completions.create(**BODY, temperature=0, max_completion_tokens=32)
        second = await sdk.chat.completions.create(**BODY, temperature=0, max_tokens=32)
        assert first.id.startswith("chatcmpl-") and first.id != second.id
        assert start <= first.created <= int(time.time())
        assert first.model == "mock-1" and first.object == "chat.completion"
        assert first.choices == second.choices
        assert first.choices[0].finish_reason == "stop"
        assert first.choices[0].message.content == "This is a mock response."
        assert first.usage.total_tokens == 7
        native = await http.post("/v1/chat", headers=headers, json={**BODY, "temperature": 0, "max_tokens": 32})
        assert native.status_code == 200
        assert native.json()["cache_hit"] is True
        assert native.json()["text"] == first.choices[0].message.content
        limited = await http.post(PATH, headers=headers, json=BODY)
        assert limited.status_code == 429
        assert int(limited.headers["retry-after"]) >= 1
        assert limited.headers["x-ratelimit-remaining"] == "0"
        assert limited.json()["error"]["type"] == "rate_limit_error"
    with sessions() as session:
        fresh, cached, native_cached = session.query(RequestLog).order_by(RequestLog.id).all()
        assert fresh.attempts and fresh.cost_usd > 0
        assert cached.cache_hit and cached.cost_usd == 0
        assert native_cached.cache_hit and native_cached.cost_usd == 0
    engine.dispose()


async def test_provider_error_hides_upstream_details(monkeypatch):
    def unavailable_router():
        raise ProviderError("private upstream URL, credentials and prompt", status_code=504)

    monkeypatch.setitem(app.dependency_overrides, get_router, unavailable_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(PATH, json=BODY)
    assert response.status_code == 504
    assert response.json()["error"]["type"] == "server_error"
    assert "private" not in response.text


@pytest.mark.parametrize(
    ("adapter", "payload", "reason", "model"),
    [
        (GroqProvider, {"model": "served", "choices": [{"finish_reason": "length"}]}, "length", "served"),
        (
            GeminiProvider,
            {"modelVersion": "served", "candidates": [{"finishReason": "SAFETY"}]},
            "content_filter",
            "served",
        ),
        (GeminiProvider, {"candidates": [{"finishReason": "MAX_TOKENS"}]}, "length", "mock-1"),
        (OllamaProvider, {"model": "served", "done_reason": "length"}, "length", "served"),
        (OllamaProvider, {"done": True}, None, "mock-1"),
    ],
)
async def test_adapter_finish_metadata(adapter, payload, reason, model):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as http:
        provider = adapter(client=http) if adapter is OllamaProvider else adapter(api_key="test", client=http)
        result = await provider.complete(CompletionRequest.model_validate(BODY).to_chat_request())
    completion = ChatCompletion.from_chat(result)
    assert completion.choices[0].finish_reason == reason
    assert completion.model == model
