"""Translator that hands each request to an external agent through the local MCP server.

The engine never calls a model itself: it parks the regions as a job on
``AGENT_BRIDGE`` and waits for an MCP client (``koma_next_translation_job`` /
``koma_submit_translation``) to answer. With no agent connected the job times
out and the stage fails with a message saying what to do, instead of silently
passing the source text through.
"""
from __future__ import annotations

import asyncio

from models.translation.agent_bridge import AGENT_BRIDGE, AgentTranslationJob
from models.translation.base_translator import (
    BaseTranslator,
    TranslationRequest,
    TranslationTextResult,
)
from models.translation.errors import TranslatorConfigurationError
from models.translation.parsing import _translation_payload
from models.translation.providers._common import env_int, payload_from_parsed

MCP_AGENT_TRANSLATOR_KEY = "mcp_agent"


def _claim_timeout_seconds() -> int:
    """How long a job may wait for an agent to pick it up."""
    return env_int("KOMA_MCP_AGENT_CLAIM_TIMEOUT", default=300, minimum=10)


def _answer_timeout_seconds() -> int:
    """How long a claimed job may wait for the agent's answer."""
    return env_int("KOMA_MCP_AGENT_ANSWER_TIMEOUT", default=1200, minimum=30)


async def _await_answer(job: AgentTranslationJob) -> list[dict[str, object]]:
    waiter = asyncio.wrap_future(job.future)
    loop = asyncio.get_running_loop()
    claim_deadline = loop.time() + _claim_timeout_seconds()
    answer_deadline: float | None = None
    while True:
        done, _ = await asyncio.wait({waiter}, timeout=1.0)
        if done:
            return waiter.result()
        now = loop.time()
        if job.claimed_at is None:
            answer_deadline = None
            if now >= claim_deadline:
                raise TimeoutError("unclaimed")
        else:
            if answer_deadline is None:
                answer_deadline = now + _answer_timeout_seconds()
            if now >= answer_deadline:
                raise TimeoutError("unanswered")


class McpAgentTranslatorEngine(BaseTranslator):
    key = MCP_AGENT_TRANSLATOR_KEY
    name = "MCP agent (Claude Code)"
    provider_label = "MCP agent"

    async def _translate(self, request: TranslationRequest) -> list[TranslationTextResult]:
        regions = list(request.regions)
        job = AGENT_BRIDGE.enqueue(
            source_language=request.source_language,
            target_language=request.target_language,
            translation_mode=request.translation_mode,
            extra_context=request.extra_context,
            notes_allowed=request.notes_allowed,
            texts=[region.text.strip() for region in regions],
        )
        try:
            raw_items = await _await_answer(job)
        except TimeoutError as exc:
            # Configuration error on purpose: it is not retryable, so the
            # fallback chain neither quota-blocks this engine nor swaps it out.
            if str(exc) == "unclaimed":
                detail = (
                    "no agent picked up the page. Enable the local MCP server "
                    "(Settings → Integrations) and keep an MCP client such as Claude Code "
                    "connected and polling koma_next_translation_job."
                )
            else:
                detail = "the agent took the page but never submitted a translation."
            raise TranslatorConfigurationError(f"MCP agent: {detail}") from exc
        finally:
            AGENT_BRIDGE.discard(job.job_id)

        by_index: dict[int, dict[str, object]] = {}
        for item in raw_items:
            index = item.get("index")
            if isinstance(index, int) and not isinstance(index, bool):
                by_index[index] = item

        results: list[TranslationTextResult] = []
        for index, region in enumerate(regions):
            item = by_index.get(index, {})
            text = item.get("text")
            notes = item.get("notes")
            payload = payload_from_parsed(
                _translation_payload(text if isinstance(text, str) else "", notes)
            )
            results.append(
                self._result(
                    region,
                    payload.text,
                    payload.notes if request.notes_allowed else (),
                )
            )
        return results
