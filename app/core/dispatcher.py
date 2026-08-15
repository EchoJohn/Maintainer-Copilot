"""Provider-agnostic asynchronous LLM dispatcher with retries and fallback."""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from app.core.config import LLMProvider, Settings

logger = logging.getLogger(__name__)


class LLMMessage(BaseModel):
    """One message in the provider-neutral chat format."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def content_must_not_be_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("LLM message content must not be blank")
        return normalized


class LLMRequest(BaseModel):
    """Normalized completion request shared by every model provider."""

    messages: list[LLMMessage] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=128, le=32768)
    response_format: Literal["text", "json"] = "text"
    model: str | None = Field(default=None, min_length=1)


class TokenUsage(BaseModel):
    """Provider-normalized token accounting when a provider returns it."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


class LLMResponse(BaseModel):
    """Normalized completion response returned by the dispatcher."""

    content: str = Field(min_length=1)
    provider: LLMProvider
    model: str
    finish_reason: str | None = None
    usage: TokenUsage | None = None


class ProviderError(RuntimeError):
    """An error from one provider, annotated with retry eligibility."""

    def __init__(self, provider: LLMProvider, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.provider = provider
        self.retryable = retryable


class ModelDispatchError(RuntimeError):
    """Raised after all configured provider attempts have failed."""

    def __init__(self, failures: list[str]) -> None:
        self.failures = failures
        summary = "; ".join(failures) or "no provider was configured"
        super().__init__(f"All configured LLM providers failed: {summary}")


class StructuredOutputError(ValueError):
    """Raised when a model response cannot be decoded as a JSON object."""


def _response_text(value: Any) -> str:
    """Extract text from the common string or content-block response forms."""

    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts).strip()
    return ""


def _usage_from_openai(value: Any) -> TokenUsage | None:
    if not isinstance(value, dict):
        return None
    prompt = value.get("prompt_tokens")
    completion = value.get("completion_tokens")
    total = value.get("total_tokens")
    return TokenUsage(
        input_tokens=prompt if isinstance(prompt, int) else None,
        output_tokens=completion if isinstance(completion, int) else None,
        total_tokens=total if isinstance(total, int) else None,
    )


def _usage_from_gemini(value: Any) -> TokenUsage | None:
    if not isinstance(value, dict):
        return None
    prompt = value.get("promptTokenCount")
    completion = value.get("candidatesTokenCount")
    total = value.get("totalTokenCount")
    return TokenUsage(
        input_tokens=prompt if isinstance(prompt, int) else None,
        output_tokens=completion if isinstance(completion, int) else None,
        total_tokens=total if isinstance(total, int) else None,
    )


def _usage_from_anthropic(value: Any) -> TokenUsage | None:
    if not isinstance(value, dict):
        return None
    prompt = value.get("input_tokens")
    completion = value.get("output_tokens")
    total = (prompt + completion) if isinstance(prompt, int) and isinstance(completion, int) else None
    return TokenUsage(
        input_tokens=prompt if isinstance(prompt, int) else None,
        output_tokens=completion if isinstance(completion, int) else None,
        total_tokens=total,
    )


def parse_json_object(content: str) -> dict[str, Any]:
    """Parse strict JSON while tolerating a Markdown code fence from a model."""

    candidate = content.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        candidate = "\n".join(lines).strip()

    try:
        decoded = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start < 0 or end <= start:
            raise StructuredOutputError("Model response did not contain a JSON object") from None
        try:
            decoded = json.loads(candidate[start : end + 1])
        except json.JSONDecodeError as exc:
            raise StructuredOutputError("Model response contained invalid JSON") from exc

    if not isinstance(decoded, dict):
        raise StructuredOutputError("Model response must be a JSON object")
    return decoded


class ProviderAdapter(ABC):
    """Base class for one HTTP-based provider implementation."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient, provider: LLMProvider) -> None:
        self.settings = settings
        self.client = client
        self.provider = provider

    async def _post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            response = await self.client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.provider, "provider request timed out", retryable=True) from exc
        except httpx.RequestError as exc:
            raise ProviderError(self.provider, "provider network request failed", retryable=True) from exc

        if response.status_code >= 400:
            retryable = response.status_code in {408, 425, 429} or response.status_code >= 500
            raise ProviderError(
                self.provider,
                f"provider returned HTTP {response.status_code}",
                retryable=retryable,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(self.provider, "provider returned non-JSON data", retryable=False) from exc
        if not isinstance(data, dict):
            raise ProviderError(self.provider, "provider returned an invalid JSON object", retryable=False)
        return data

    @abstractmethod
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Complete a normalized request through this provider."""


class OpenAICompatibleAdapter(ProviderAdapter):
    """Adapter for OpenAI, Codex, and OpenAI-protocol local model servers."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self.settings.provider_api_key(self.provider)
        if self.provider != LLMProvider.OPENAI_COMPATIBLE and not api_key:
            raise ProviderError(self.provider, "provider API key is not configured", retryable=False)

        model = request.model or self.settings.provider_model(self.provider)
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "messages": [message.model_dump() for message in request.messages],
            "temperature": request.temperature
            if request.temperature is not None
            else self.settings.llm_temperature,
            "max_tokens": request.max_tokens or self.settings.llm_max_tokens,
        }
        if request.response_format == "json":
            payload["response_format"] = {"type": "json_object"}

        data = await self._post_json(
            f"{self.settings.provider_base_url(self.provider)}/chat/completions",
            headers,
            payload,
        )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(self.provider, "provider response did not include a choice", retryable=False)
        choice = choices[0]
        message = choice.get("message")
        content = _response_text(message.get("content") if isinstance(message, dict) else None)
        if not content:
            raise ProviderError(self.provider, "provider response contained no text", retryable=False)
        finish_reason = choice.get("finish_reason")
        return LLMResponse(
            content=content,
            provider=self.provider,
            model=model,
            finish_reason=finish_reason if isinstance(finish_reason, str) else None,
            usage=_usage_from_openai(data.get("usage")),
        )


class AnthropicAdapter(ProviderAdapter):
    """Adapter for the Anthropic Messages API."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self.settings.provider_api_key(self.provider)
        if not api_key:
            raise ProviderError(self.provider, "provider API key is not configured", retryable=False)

        model = request.model or self.settings.provider_model(self.provider)
        system_parts = [message.content for message in request.messages if message.role == "system"]
        messages: list[dict[str, str]] = []
        for message in request.messages:
            if message.role == "system":
                continue
            role = "assistant" if message.role == "assistant" else "user"
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += f"\n\n{message.content}"
            else:
                messages.append({"role": role, "content": message.content})
        if not messages:
            messages = [{"role": "user", "content": "Return an empty JSON object."}]
        if messages[0]["role"] != "user":
            messages.insert(0, {"role": "user", "content": "Continue from the supplied context."})

        if request.response_format == "json":
            system_parts.append("Return only one valid JSON object. Do not wrap it in Markdown.")
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": request.max_tokens or self.settings.llm_max_tokens,
            "temperature": request.temperature
            if request.temperature is not None
            else self.settings.llm_temperature,
            "messages": messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)

        data = await self._post_json(
            f"{self.settings.provider_base_url(self.provider)}/v1/messages",
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            payload,
        )
        content = _response_text(data.get("content"))
        if not content:
            raise ProviderError(self.provider, "provider response contained no text", retryable=False)
        stop_reason = data.get("stop_reason")
        return LLMResponse(
            content=content,
            provider=self.provider,
            model=model,
            finish_reason=stop_reason if isinstance(stop_reason, str) else None,
            usage=_usage_from_anthropic(data.get("usage")),
        )


class GeminiAdapter(ProviderAdapter):
    """Adapter for Google's Gemini generateContent API."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self.settings.provider_api_key(self.provider)
        if not api_key:
            raise ProviderError(self.provider, "provider API key is not configured", retryable=False)

        model = request.model or self.settings.provider_model(self.provider)
        system_parts = [message.content for message in request.messages if message.role == "system"]
        contents: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role == "system":
                continue
            role = "model" if message.role == "assistant" else "user"
            part = {"text": message.content}
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": role, "parts": [part]})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Return an empty JSON object."}]}]
        if contents[0]["role"] != "user":
            contents.insert(0, {"role": "user", "parts": [{"text": "Continue from the supplied context."}]})

        generation_config: dict[str, Any] = {
            "temperature": request.temperature
            if request.temperature is not None
            else self.settings.llm_temperature,
            "maxOutputTokens": request.max_tokens or self.settings.llm_max_tokens,
        }
        if request.response_format == "json":
            generation_config["responseMimeType"] = "application/json"
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        data = await self._post_json(
            f"{self.settings.provider_base_url(self.provider)}/models/{model}:generateContent",
            {"Accept": "application/json", "Content-Type": "application/json", "x-goog-api-key": api_key},
            payload,
        )
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise ProviderError(self.provider, "provider response did not include a candidate", retryable=False)
        candidate = candidates[0]
        candidate_content = candidate.get("content")
        parts = candidate_content.get("parts") if isinstance(candidate_content, dict) else None
        content = _response_text(parts)
        if not content:
            raise ProviderError(self.provider, "provider response contained no text", retryable=False)
        finish_reason = candidate.get("finishReason")
        return LLMResponse(
            content=content,
            provider=self.provider,
            model=model,
            finish_reason=finish_reason if isinstance(finish_reason, str) else None,
            usage=_usage_from_gemini(data.get("usageMetadata")),
        )


class ModelDispatcher:
    """Dispatch requests to a configured primary provider with optional fallback."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client or httpx.AsyncClient(timeout=settings.llm_timeout_seconds)
        self._owns_client = client is None
        self._adapters: dict[LLMProvider, ProviderAdapter] = {
            LLMProvider.OPENAI: OpenAICompatibleAdapter(settings, self._client, LLMProvider.OPENAI),
            LLMProvider.CODEX: OpenAICompatibleAdapter(settings, self._client, LLMProvider.CODEX),
            LLMProvider.OPENAI_COMPATIBLE: OpenAICompatibleAdapter(
                settings, self._client, LLMProvider.OPENAI_COMPATIBLE
            ),
            LLMProvider.ANTHROPIC: AnthropicAdapter(settings, self._client, LLMProvider.ANTHROPIC),
            LLMProvider.GEMINI: GeminiAdapter(settings, self._client, LLMProvider.GEMINI),
        }

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Complete a request, retrying transient failures and then trying fallback."""

        providers = [self.settings.llm_primary_provider]
        if (
            self.settings.llm_fallback_provider is not None
            and self.settings.llm_fallback_provider not in providers
        ):
            providers.append(self.settings.llm_fallback_provider)

        failures: list[str] = []
        for provider in providers:
            adapter = self._adapters[provider]
            for attempt in range(self.settings.llm_max_retries + 1):
                try:
                    return await adapter.complete(request)
                except ProviderError as exc:
                    failures.append(f"{provider.value}: {exc}")
                    logger.warning(
                        "LLM provider failure provider=%s attempt=%d retryable=%s",
                        provider.value,
                        attempt + 1,
                        exc.retryable,
                    )
                    if not exc.retryable or attempt >= self.settings.llm_max_retries:
                        break
                    delay = self.settings.llm_retry_base_delay_seconds * (2**attempt)
                    if delay:
                        await asyncio.sleep(delay)

        raise ModelDispatchError(failures)

    async def aclose(self) -> None:
        """Close the internally owned HTTP client during application shutdown."""

        if self._owns_client:
            await self._client.aclose()
