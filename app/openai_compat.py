"""Wire format for the supported subset of OpenAI Chat Completions."""

import logging
import time
import uuid
from typing import Annotated, Literal, Self

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from starlette.exceptions import HTTPException

from app.errors import ProviderError
from app.schemas import MAX_MESSAGES, MAX_TOTAL_CONTENT_CHARS, ChatRequest, ChatResponse, FinishReason, Message


class TextMessage(Message):
    model_config = ConfigDict(extra="forbid", strict=True)


TokenLimit = Annotated[int, Field(ge=1, le=4096)]


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    messages: list[TextMessage] = Field(min_length=1, max_length=MAX_MESSAGES)
    temperature: float = Field(default=1.0, ge=0, le=2)
    max_tokens: TokenLimit | None = None
    max_completion_tokens: TokenLimit | None = None
    stream: bool = Field(default=False, json_schema_extra={"const": False})
    n: int = Field(default=1, ge=1, le=1)

    @field_validator("stream")
    @classmethod
    def non_streaming(cls, value: bool) -> bool:
        if value:
            raise PydanticCustomError("stream_unsupported", "Streaming is unsupported.")
        return value

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            raise PydanticCustomError("token_limits_conflict", "Supply only one token limit.")
        if sum(len(m.content) for m in self.messages) > MAX_TOTAL_CONTENT_CHARS:
            raise PydanticCustomError("message_size", "Combined message content exceeds the gateway limit.")
        return self

    def to_chat_request(self) -> ChatRequest:
        return ChatRequest(
            model=self.model,
            messages=self.messages,
            temperature=self.temperature,
            max_tokens=self.max_completion_tokens or self.max_tokens or 256,
        )


class AssistantMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str


class Choice(BaseModel):
    index: int = 0
    message: AssistantMessage
    finish_reason: FinishReason | None


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletion(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage

    @classmethod
    def from_chat(cls, result: ChatResponse) -> Self:
        return cls(
            id=f"chatcmpl-{uuid.uuid4().hex}",
            created=int(time.time()),
            model=result.reported_model or result.model,
            choices=[Choice(message=AssistantMessage(content=result.text), finish_reason=result.finish_reason)],
            usage=Usage(
                prompt_tokens=result.tokens_in,
                completion_tokens=result.tokens_out,
                total_tokens=result.tokens_in + result.tokens_out,
            ),
        )


class ErrorDetail(BaseModel):
    type: str
    message: str
    param: str | None = None
    code: str | None = None


class CompletionError(BaseModel):
    error: ErrorDetail


def error_response(status: int, *, headers=None, param=None, message=None) -> JSONResponse:
    kind, default_message = {
        401: ("authentication_error", "A valid ModelMux API key is required."),
        403: ("permission_error", "Access denied."),
        429: ("rate_limit_error", "Rate limit exceeded."),
    }.get(
        status,
        ("invalid_request_error", "Invalid request.") if status < 500 else ("server_error", "Gateway request failed."),
    )
    return JSONResponse(
        status_code=status,
        headers=headers,
        content=CompletionError(
            error=ErrorDetail(type=kind, message=message or default_message, param=param)
        ).model_dump(),
    )


class CompletionRoute(APIRoute):
    """Translate errors at the route boundary, including failures in dependencies."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                first = exc.errors()[0]
                # Only return recognized parameter names. Arbitrary keys can contain secrets.
                known = set(CompletionRequest.model_fields) | {
                    "content",
                    "role",
                    "top_p",
                    "tools",
                    "tool_choice",
                    "tool_calls",
                    "response_format",
                    "functions",
                    "function_call",
                    "stream_options",
                }
                param = ".".join(str(x) for x in first["loc"][1:] if isinstance(x, int) or x in known) or None
                message = (
                    "Unsupported parameter." if first["type"] == "extra_forbidden" else "Invalid request parameter."
                )
                if first["type"] in {"token_limits_conflict", "message_size", "stream_unsupported"}:
                    message = first["msg"]
                return error_response(422, param=param, message=message)
            except HTTPException as exc:
                return error_response(exc.status_code, headers=exc.headers)
            except ProviderError as exc:
                return error_response(exc.status_code)
            except Exception as exc:
                logging.getLogger(__name__).error("Chat completion failed (%s)", type(exc).__name__)
                return error_response(500)

        return handle
