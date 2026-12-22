"""Thin wrapper around the Anthropic SDK so every call shares the same settings."""
from __future__ import annotations

import logging

import anthropic

log = logging.getLogger(__name__)

# Server-side refusal fallback ("default" routing) is supported on these models.
FALLBACK_MODELS = {"claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

_client: anthropic.AsyncAnthropic | None = None


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(max_retries=3)
    return _client


async def create(model: str, *, effort: str = "low", **kwargs):
    """messages.create with effort set, adaptive thinking (model default), and
    a refusal fallback on models that support it."""
    output_config = dict(kwargs.pop("output_config", {}) or {})
    output_config.setdefault("effort", effort)
    if model in FALLBACK_MODELS:
        resp = await client().beta.messages.create(
            model=model,
            output_config=output_config,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            **kwargs,
        )
    else:
        resp = await client().messages.create(model=model, output_config=output_config, **kwargs)
    if resp.stop_reason == "refusal":
        log.warning("Model declined request: %s", getattr(resp, "stop_details", None))
    return resp


def text_of(resp) -> str:
    """The answer. Anything said before a web lookup ("Let me check their site") isn't part of it."""
    blocks = list(resp.content)
    after = max((i + 1 for i, b in enumerate(blocks) if b.type.endswith("_tool_result")), default=0)
    return "".join(b.text for b in blocks[after:] if b.type == "text").strip()
