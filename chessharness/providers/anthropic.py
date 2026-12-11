"""
Anthropic (Claude) provider.

Anthropic's API separates the system prompt from user/assistant turns,
so the system message is extracted from the messages list and passed
via the dedicated `system` parameter.

All claude-3+ models support vision.
"""

from __future__ import annotations

import base64
from typing import Any

import anthropic

from chessharness.providers.base import (
    DEFAULT_NETWORK_TIMEOUT,
    REASONING_EFFORTS,
    LLMProvider,
    Message,
    ProviderError,
    close_resource,
)

# The Messages API requires max_tokens. These are ceilings, not budgets: the
# model stops when it's done. Non-streaming stays lower so the SDK doesn't
# refuse the request for exceeding its HTTP timeout estimate.
_COMPLETE_MAX_TOKENS = 16_000
_STREAM_MAX_TOKENS = 64_000

_VISION_PREFIXES = (
    "claude-3",
    "claude-opus",
    "claude-sonnet",
    "claude-haiku",
)


class AnthropicProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        model: str,
        supports_vision_override: bool | None = None,
    ) -> None:
        self._model = model
        self._supports_vision_override = supports_vision_override
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            timeout=DEFAULT_NETWORK_TIMEOUT,
        )
        self._closed = False
        self._last_response_metadata: dict[str, object] | None = None

    async def close(self) -> None:
        """Close the provider's persistent HTTP connection pool."""

        if self._closed:
            return
        await close_resource(self._client)
        self._closed = True

    @property
    def supports_vision(self) -> bool:
        if self._supports_vision_override is not None:
            return self._supports_vision_override
        return any(self._model.startswith(p) for p in _VISION_PREFIXES)

    @property
    def last_response_metadata(self) -> dict[str, object] | None:
        return self._last_response_metadata

    async def complete(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ) -> str:
        self._last_response_metadata = None
        try:
            system_content = next(
                (m.content for m in messages if m.role == "system"), ""
            )
            user_messages = self._build_api_messages(
                [m for m in messages if m.role != "system"]
            )
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=_COMPLETE_MAX_TOKENS,
                system=system_content,
                messages=user_messages,  # type: ignore[arg-type]
                **_effort_kwargs(reasoning_effort),
            )
            self._last_response_metadata = _message_metadata(response)
            block = response.content[0]
            return (block.text if hasattr(block, "text") else "").strip()
        except Exception as exc:
            raise ProviderError("anthropic", str(exc), cause=exc) from exc

    async def stream(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ):
        self._last_response_metadata = None
        try:
            system_content = next(
                (m.content for m in messages if m.role == "system"), ""
            )
            user_messages = self._build_api_messages(
                [m for m in messages if m.role != "system"]
            )
            async with self._client.messages.stream(
                model=self._model,
                max_tokens=_STREAM_MAX_TOKENS,
                system=system_content,
                messages=user_messages,  # type: ignore[arg-type]
                **_effort_kwargs(reasoning_effort),
            ) as stream:
                async for text in stream.text_stream:
                    yield text
                get_final_message = getattr(stream, "get_final_message", None)
                if callable(get_final_message):
                    self._last_response_metadata = _message_metadata(
                        await get_final_message(),
                    )
        except Exception as exc:
            raise ProviderError("anthropic", str(exc), cause=exc) from exc

    def _build_api_messages(self, messages: list[Message]) -> list[dict]:
        result: list[dict] = []
        for msg in messages:
            if msg.image_bytes and self.supports_vision:
                b64 = base64.b64encode(msg.image_bytes).decode()
                result.append({
                    "role": msg.role,
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": b64,
                            },
                        },
                        {"type": "text", "text": msg.content},
                    ],
                })
            else:
                result.append({"role": msg.role, "content": msg.content})
        return result


def _effort_kwargs(reasoning_effort: str | None) -> dict[str, Any]:
    """Effort goes in output_config; omit it to keep the model's default."""
    if reasoning_effort in REASONING_EFFORTS:
        return {"output_config": {"effort": reasoning_effort}}
    return {}


def _message_metadata(message: Any) -> dict[str, object]:
    metadata: dict[str, object] = {}
    if message is None:
        return metadata

    for key in ("id", "model", "stop_reason", "stop_sequence"):
        value = getattr(message, key, None)
        if value is not None:
            metadata[key] = value

    usage = getattr(message, "usage", None)
    if usage is not None:
        usage_metadata = {}
        for key in ("input_tokens", "output_tokens"):
            value = getattr(usage, key, None)
            if value is not None:
                usage_metadata[key] = value
        if usage_metadata:
            metadata["usage"] = usage_metadata
    return metadata
