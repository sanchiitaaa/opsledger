"""LLM client interface with Gemini (google-genai) and scripted test implementations."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from backend.config import DEFAULT_GEMINI_MODEL, LLM_MAX_RETRIES, LLM_TIMEOUT_MS


class ToolSpec(BaseModel):
    """JSON-schema description of a model-callable tool."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    parameters: dict[str, Any]


class ToolCall(BaseModel):
    """Structured tool invocation emitted by an LLM."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMMessage(BaseModel):
    """Provider-agnostic conversation turn passed into an LLM client."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    role: Literal["user", "model", "tool"]
    text: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_result: dict[str, Any] | None = None
    raw_model_parts: list[Any] | None = None


class LLMResponse(BaseModel):
    """Provider-agnostic response from one model call."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    text: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    raw_model_parts: list[Any] | None = None
    model: str = ""
    attempts: int = 1


class LLMError(RuntimeError):
    """Raised when the LLM backend cannot complete a request."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class LLMClient(Protocol):
    """Minimal single-method interface for agent model calls."""

    model_name: str

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
    ) -> LLMResponse: ...


def _is_retryable_status(exc: Exception) -> bool:
    """Return True for HTTP 429 or 5xx errors from google-genai or httpx."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int) and (code == 429 or 500 <= code < 600):
        return True
    text = str(exc)
    return any(tok in text for tok in ("429", "RESOURCE_EXHAUSTED", "500", "502", "503", "504"))


class GeminiLLMClient:
    """Official Google GenAI SDK wrapper with timeout and bounded 429/5xx retries."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str | None = None,
        timeout_ms: int = LLM_TIMEOUT_MS,
        max_retries: int = LLM_MAX_RETRIES,
    ) -> None:
        self._api_key = api_key.strip()
        self.model_name = (model or "").strip() or DEFAULT_GEMINI_MODEL
        self._timeout_ms = timeout_ms
        self._max_retries = max_retries
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if not self._api_key:
            raise LLMError(
                "LLM_UNCONFIGURED",
                "GEMINI_API_KEY is not configured.",
                retryable=False,
            )
        if self._client is None:
            from google import genai
            from google.genai import types

            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=self._timeout_ms),
            )
        return self._client

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
    ) -> LLMResponse:
        from google.genai import types

        client = self._get_client()

        contents: list[types.Content] = []
        for msg in messages:
            if msg.role == "user":
                contents.append(
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=msg.text or "")],
                    )
                )
            elif msg.role == "model":
                if msg.raw_model_parts:
                    contents.append(types.Content(role="model", parts=msg.raw_model_parts))
                else:
                    parts: list[types.Part] = []
                    if msg.text:
                        parts.append(types.Part.from_text(text=msg.text))
                    for tc in msg.tool_calls:
                        parts.append(
                            types.Part.from_function_call(name=tc.name, args=tc.arguments)
                        )
                    contents.append(types.Content(role="model", parts=parts))
            elif msg.role == "tool":
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_function_response(
                                name=msg.tool_name or "tool",
                                response=msg.tool_result or {},
                            )
                        ],
                    )
                )

        declarations = [
            types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=t.parameters,
            )
            for t in tools
        ]
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=[types.Tool(function_declarations=declarations)] if declarations else None,
            temperature=0.0,
        )

        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 2):
            try:
                response = client.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                )
                candidates = getattr(response, "candidates", None) or []
                raw_parts: list[Any] = []
                tool_calls: list[ToolCall] = []
                text_chunks: list[str] = []

                if candidates and getattr(candidates[0], "content", None):
                    raw_parts = list(candidates[0].content.parts or [])
                    for idx, part in enumerate(raw_parts):
                        fc = getattr(part, "function_call", None)
                        if fc is not None:
                            raw_args = dict(getattr(fc, "args", None) or {})
                            tool_calls.append(
                                ToolCall(
                                    id=getattr(fc, "id", None) or f"fc-{attempt}-{idx}",
                                    name=fc.name,
                                    arguments=raw_args,
                                )
                            )
                        part_text = getattr(part, "text", None)
                        if part_text:
                            text_chunks.append(part_text)

                return LLMResponse(
                    text="\n".join(text_chunks).strip() or None,
                    tool_calls=tool_calls,
                    raw_model_parts=raw_parts or None,
                    model=self.model_name,
                    attempts=attempt,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_retryable_status(exc) and attempt <= self._max_retries:
                    time.sleep(0.5 * (2 ** (attempt - 1)))
                    continue
                break

        code = "LLM_RATE_LIMIT" if last_exc and _is_retryable_status(last_exc) else "LLM_ERROR"
        raise LLMError(
            code,
            f"Gemini model call failed: {type(last_exc).__name__ if last_exc else 'unknown'}",
            retryable=bool(last_exc and _is_retryable_status(last_exc)),
        ) from last_exc


ScriptItem = LLMResponse | Exception | Callable[[list[LLMMessage], list[ToolSpec]], LLMResponse]


class ScriptedLLMClient:
    """Deterministic fake LLM client for unit and integration tests (no network)."""

    def __init__(self, script: list[ScriptItem], model_name: str = "scripted-fake") -> None:
        self._script = list(script)
        self._cursor = 0
        self.model_name = model_name
        self.calls: list[tuple[str, list[LLMMessage], list[ToolSpec]]] = []

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
    ) -> LLMResponse:
        self.calls.append((system_instruction, list(messages), list(tools)))
        if self._cursor >= len(self._script):
            raise LLMError("SCRIPT_EXHAUSTED", "No more scripted LLM responses available.")
        item = self._script[self._cursor]
        self._cursor += 1
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(messages, tools)
        return item.model_copy(update={"model": item.model or self.model_name})
