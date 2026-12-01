"""Groq chat-completion client.

Wraps the async Groq SDK with:

* bounded retries + exponential backoff for transient failures (SRS NFR-004),
* a manual retry loop so only *retryable* errors are retried, and
* translation of provider errors into the application's error hierarchy so no
  Groq-specific detail (or secret) leaks past this boundary (SRS FR-032/NFR-011).

The ``groq`` SDK is imported lazily so the application can boot (and its
non-LLM endpoints be exercised) without the provider dependency installed.
"""

from __future__ import annotations

import asyncio
import logging
import random
from functools import lru_cache
from typing import Any

from app.core.config import Settings, get_settings
from app.core.exceptions import ProviderError, RateLimitError
from app.llm.base import ChatResult, Message

logger = logging.getLogger(__name__)


class GroqChatModel:
    """Concrete :class:`~app.llm.base.ChatModel` backed by Groq."""

    # Upper bound for a single backoff sleep so a run never stalls indefinitely.
    _MAX_RETRY_DELAY = 10.0

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        if not self._settings.groq_api_key:
            raise ProviderError(
                "GROQ_API_KEY is not configured.", code="groq_not_configured"
            )
        try:
            from groq import AsyncGroq
        except ImportError as exc:  # pragma: no cover - optional dependency path
            raise ProviderError(
                "The 'groq' package is not installed.", code="groq_unavailable"
            ) from exc
        self._client = AsyncGroq(
            api_key=self._settings.groq_api_key,
            timeout=float(self._settings.groq_timeout_seconds),
            max_retries=0,  # retries handled below
        )

    @property
    def model_name(self) -> str:
        return self._settings.groq_model

    @staticmethod
    def _backoff_delay(exc: Exception, base: float) -> float:
        """Sleep for the provider's ``Retry-After`` when given, else exponential backoff."""
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None:
            retry_after = headers.get("retry-after")
            if retry_after is not None:
                try:
                    return min(float(retry_after), GroqChatModel._MAX_RETRY_DELAY)
                except (TypeError, ValueError):
                    pass
        return min(base, GroqChatModel._MAX_RETRY_DELAY) + random.uniform(0, 0.25)

    async def chat(
        self,
        messages: list[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> ChatResult:
        import groq

        settings = self._settings
        kwargs: dict = {
            "model": settings.groq_model,
            "messages": messages,
            "temperature": settings.groq_temperature if temperature is None else temperature,
            "max_tokens": settings.groq_max_tokens if max_tokens is None else max_tokens,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        retryable = (groq.RateLimitError, groq.APITimeoutError, groq.APIConnectionError)
        models_to_try = [settings.groq_model]
        backup_model = (
            "openai/gpt-oss-20b"
            if settings.groq_model == "openai/gpt-oss-120b"
            else "openai/gpt-oss-120b"
        )
        if backup_model not in models_to_try:
            models_to_try.append(backup_model)

        last_exc: Exception | None = None
        for idx, current_model in enumerate(models_to_try):
            kwargs["model"] = current_model
            if current_model.startswith("openai/gpt-oss"):
                kwargs["reasoning_effort"] = "low"
            else:
                kwargs.pop("reasoning_effort", None)
            has_next_model = idx + 1 < len(models_to_try)
            delay = 0.5
            attempt = 0
            while attempt < settings.groq_max_retries:
                attempt += 1
                try:
                    response = await self._client.chat.completions.create(**kwargs)
                    return self._to_result(response)
                except groq.AuthenticationError as exc:
                    raise ProviderError(
                        "Groq rejected the API credentials.", code="groq_auth_error"
                    ) from exc
                except groq.BadRequestError as exc:
                    raise ProviderError(
                        "Groq rejected the request parameters.", code="groq_bad_request"
                    ) from exc
                except retryable as exc:
                    last_exc = exc
                    if isinstance(exc, groq.RateLimitError) and has_next_model:
                        logger.warning(
                            "groq_rate_limit_switching_model",
                            extra={"model": current_model},
                        )
                        break
                    if attempt >= settings.groq_max_retries:
                        logger.warning(
                            "groq_retries_exhausted_for_model",
                            extra={"model": current_model, "attempts": attempt},
                        )
                        break
                    await asyncio.sleep(min(self._backoff_delay(exc, delay), 2.0))
                    delay = min(delay * 2, self._MAX_RETRY_DELAY)
                except groq.APIStatusError as exc:
                    last_exc = exc
                    status = getattr(exc, "status_code", 0)
                    if status >= 500 and attempt < settings.groq_max_retries:
                        logger.warning(
                            "groq_server_error",
                            extra={"model": current_model, "status": status},
                        )
                        await asyncio.sleep(min(self._backoff_delay(exc, delay), 2.0))
                        delay = min(delay * 2, self._MAX_RETRY_DELAY)
                        continue
                    break

        if isinstance(last_exc, retryable):
            raise RateLimitError(
                "Groq is temporarily unavailable or rate limiting requests.",
                code="groq_unavailable",
            ) from last_exc
        raise ProviderError(
            "Groq returned an error response.", code="groq_error"
        ) from (last_exc or RuntimeError("Unknown Groq error"))

    async def chat_stream(
        self,
        messages: list[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_token: Any | None = None,
    ) -> ChatResult:
        settings = self._settings
        kwargs: dict = {
            "model": settings.groq_model,
            "messages": messages,
            "temperature": settings.groq_temperature if temperature is None else temperature,
            "max_tokens": settings.groq_max_tokens if max_tokens is None else max_tokens,
            "stream": True,
        }

        models_to_try = [settings.groq_model]
        backup_model = (
            "openai/gpt-oss-20b"
            if settings.groq_model == "openai/gpt-oss-120b"
            else "openai/gpt-oss-120b"
        )
        if backup_model not in models_to_try:
            models_to_try.append(backup_model)

        for current_model in models_to_try:
            kwargs["model"] = current_model
            if current_model.startswith("openai/gpt-oss"):
                kwargs["reasoning_effort"] = "low"
            else:
                kwargs.pop("reasoning_effort", None)
            try:
                stream = await self._client.chat.completions.create(**kwargs)
                content_parts: list[str] = []
                async for chunk in stream:
                    delta = chunk.choices[0].delta.content if chunk.choices else ""
                    if delta:
                        content_parts.append(delta)
                        if on_token is not None:
                            res = on_token(delta)
                            if asyncio.iscoroutine(res):
                                await res
                full_content = "".join(content_parts)
                if not full_content.strip():
                    logger.warning(
                        "groq_stream_empty_content",
                        extra={"model": current_model},
                    )
                    continue
                return ChatResult(
                    content=full_content,
                    model=current_model,
                    prompt_tokens=None,
                    completion_tokens=None,
                    finish_reason="stop",
                )
            except Exception as exc:
                logger.warning(
                    "groq_stream_failed_trying_next",
                    extra={"model": current_model, "error": str(exc)},
                )
                continue

        # If streaming fails on all candidates, fallback to normal non-streaming chat
        return await self.chat(messages, temperature=temperature, max_tokens=max_tokens)

    @staticmethod
    def _to_result(response: object) -> ChatResult:
        choice = response.choices[0]  # type: ignore[attr-defined]
        usage = getattr(response, "usage", None)
        return ChatResult(
            content=choice.message.content or "",
            model=getattr(response, "model", "") or "",
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            finish_reason=getattr(choice, "finish_reason", None),
        )


@lru_cache
def get_chat_model() -> GroqChatModel:
    """Process-wide cached chat model (lazy: constructs Groq client on first use)."""
    return GroqChatModel()
