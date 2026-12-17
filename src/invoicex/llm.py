"""The only module that talks to the Anthropic API.

It sends one structured-output request and hands back a plain dict, so the rest of
the package can be tested with a fake client that returns canned responses.
"""

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Self

import anthropic

from invoicex.errors import LLMError, RefusalError

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class LLMSettings:
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    max_tokens: int = MAX_TOKENS

    @classmethod
    def from_env(cls) -> Self:
        return cls(
            model=os.environ.get("LLM_MODEL") or DEFAULT_MODEL,
            effort=os.environ.get("LLM_EFFORT") or DEFAULT_EFFORT,
        )


@dataclass
class StructuredResponse:
    data: dict[str, Any]
    model: str


def create_client() -> anthropic.Anthropic:
    try:
        client = anthropic.Anthropic()
    except anthropic.AnthropicError as exc:
        raise LLMError(f"could not create the Anthropic client: {exc}") from exc
    # Without credentials the SDK only fails once a request is sent, with a bare
    # TypeError. Checking here gives a message that says what to fix.
    if client.api_key is None and client.auth_token is None and client.credentials is None:
        raise LLMError("no Anthropic credentials found; set ANTHROPIC_API_KEY")
    return client


def request_json(
    client: anthropic.Anthropic,
    settings: LLMSettings,
    *,
    system: str,
    content: list[dict[str, Any]],
    schema: dict[str, Any],
) -> StructuredResponse:
    # The SDK already retries 429s, 5xx and connection errors with backoff, so
    # anything that reaches these handlers has exhausted its retries.
    try:
        response = client.beta.messages.create(
            model=settings.model,
            max_tokens=settings.max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={
                "effort": settings.effort,
                "format": {"type": "json_schema", "schema": schema},
            },
            # On a policy decline the API re-runs the request on a fallback model
            # inside the same call instead of returning an empty refusal.
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
    except anthropic.RateLimitError as exc:
        raise LLMError(f"rate limited by the Anthropic API ({_request_id(exc)})", 429) from exc
    except anthropic.AuthenticationError as exc:
        raise LLMError("the Anthropic API rejected the API key", 401) from exc
    except anthropic.BadRequestError as exc:
        raise LLMError(f"the Anthropic API rejected the request: {exc.message}", 400) from exc
    except anthropic.APIStatusError as exc:
        message = f"Anthropic API error {exc.status_code} ({_request_id(exc)}): {exc.message}"
        raise LLMError(message, exc.status_code) from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError(f"could not reach the Anthropic API: {exc}") from exc

    if any(block.type == "fallback" for block in response.content):
        log.info("%s declined; the request was answered by %s", settings.model, response.model)
    return StructuredResponse(data=_read_json(response, settings), model=response.model)


def _request_id(exc: anthropic.APIStatusError) -> str:
    return f"request id {exc.request_id}" if exc.request_id else "no request id"


def _read_json(response: Any, settings: LLMSettings) -> dict[str, Any]:
    if response.stop_reason == "refusal":
        details = response.stop_details
        raise RefusalError(
            getattr(details, "category", None), getattr(details, "explanation", None)
        )
    if response.stop_reason == "max_tokens":
        raise LLMError(
            f"output was cut off at max_tokens={settings.max_tokens} before the JSON was complete"
        )
    if response.stop_reason != "end_turn":
        raise LLMError(f"unexpected stop_reason {response.stop_reason!r}")

    # Thinking blocks can precede the answer; only text blocks carry the JSON.
    text = "".join(block.text for block in response.content if block.type == "text")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError("model output was not valid JSON") from exc
    if not isinstance(data, dict):
        raise LLMError("model output was JSON but not an object")
    return data
