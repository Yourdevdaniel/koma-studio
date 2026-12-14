"""In-process job queue between the ``mcp_agent`` translator and an MCP client.

The translate stage parks each request here as a job; an external agent
(e.g. Claude Code connected through the local MCP server) long-polls for the
next job, translates it, and submits the result, which resolves the waiting
engine. ``concurrent.futures.Future`` keeps the hand-off safe regardless of
which thread or event loop each side runs on.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field

_POLL_INTERVAL_SECONDS = 0.25


@dataclass(slots=True)
class AgentTranslationJob:
    job_id: str
    source_language: str
    target_language: str
    translation_mode: str
    extra_context: str
    notes_allowed: bool
    texts: tuple[str, ...]
    created_at: float = field(default_factory=time.time)
    claimed_at: float | None = None
    future: Future[list[dict[str, object]]] = field(default_factory=Future)

    def describe(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "source_language": self.source_language,
            "target_language": self.target_language,
            "translation_mode": self.translation_mode,
            "extra_context": self.extra_context,
            "notes_allowed": self.notes_allowed,
            "regions": [{"index": i, "text": text} for i, text in enumerate(self.texts)],
        }


class AgentBridgeError(RuntimeError):
    pass


class AgentTranslationBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, AgentTranslationJob] = {}
        self._last_agent_seen: float | None = None

    # ── engine side ──────────────────────────────────────────────────────
    def enqueue(
        self,
        *,
        source_language: str,
        target_language: str,
        translation_mode: str,
        extra_context: str,
        notes_allowed: bool,
        texts: list[str],
    ) -> AgentTranslationJob:
        job = AgentTranslationJob(
            job_id=f"tr-{uuid.uuid4().hex[:10]}",
            source_language=source_language,
            target_language=target_language,
            translation_mode=translation_mode,
            extra_context=extra_context,
            notes_allowed=notes_allowed,
            texts=tuple(texts),
        )
        with self._lock:
            self._jobs[job.job_id] = job
        return job

    def discard(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.pop(job_id, None)
        if job is not None and not job.future.done():
            job.future.cancel()

    # ── agent side ───────────────────────────────────────────────────────
    def _claim(self, max_jobs: int) -> list[AgentTranslationJob]:
        claimed: list[AgentTranslationJob] = []
        with self._lock:
            self._last_agent_seen = time.time()
            for job in sorted(self._jobs.values(), key=lambda j: j.created_at):
                if len(claimed) >= max_jobs:
                    break
                if job.claimed_at is None and not job.future.done():
                    job.claimed_at = time.time()
                    claimed.append(job)
        return claimed

    async def next_jobs(self, wait_seconds: float, max_jobs: int = 1) -> list[AgentTranslationJob]:
        """Claim up to ``max_jobs`` pending jobs, long-polling up to ``wait_seconds``."""
        deadline = time.monotonic() + max(0.0, wait_seconds)
        limit = max(1, max_jobs)
        while True:
            jobs = self._claim(limit)
            if jobs or time.monotonic() >= deadline:
                return jobs
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    def submit(self, job_id: str, translations: list[dict[str, object]]) -> AgentTranslationJob:
        with self._lock:
            job = self._jobs.pop(job_id, None)
            self._last_agent_seen = time.time()
        if job is None:
            raise AgentBridgeError(
                f"Unknown or expired job: {job_id} (it may have timed out or been cancelled)"
            )
        if not job.future.done():
            job.future.set_result(translations)
        return job

    def release(self, job_id: str) -> bool:
        """Put a claimed job back in the queue (agent gave up on it)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            job.claimed_at = None
            return True

    def status(self) -> dict[str, object]:
        with self._lock:
            pending = sum(1 for j in self._jobs.values() if j.claimed_at is None)
            claimed = sum(1 for j in self._jobs.values() if j.claimed_at is not None)
            seen = self._last_agent_seen
        return {
            "pending_jobs": pending,
            "claimed_jobs": claimed,
            "agent_last_seen_seconds_ago": None if seen is None else round(time.time() - seen, 1),
        }

    def reset(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
            self._last_agent_seen = None
        for job in jobs:
            if not job.future.done():
                job.future.cancel()


AGENT_BRIDGE = AgentTranslationBridge()
