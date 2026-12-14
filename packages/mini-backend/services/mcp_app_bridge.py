"""Command bus between MCP tools and the running desktop UI.

The project (pages, regions, pipeline state) lives in the UI, not in the
sidecar. MCP tools that read or change it enqueue a command here; the UI
long-polls ``/mcp/bridge/poll``, executes the command against its real stores
and posts the outcome to ``/mcp/bridge/result``, which resolves the waiting
tool call.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

_POLL_INTERVAL_SECONDS = 0.1
# The UI polls continuously while MCP is enabled; a longer silence means the
# window is closed, still loading, or running an older build without the bridge.
_APP_STALE_AFTER_SECONDS = 15.0


class AppBridgeError(RuntimeError):
    pass


class AppNotConnectedError(AppBridgeError):
    pass


@dataclass(slots=True)
class AppCommand:
    command_id: str
    name: str
    args: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    delivered: bool = False
    future: Future[Any] = field(default_factory=Future)

    def payload(self) -> dict[str, Any]:
        return {"command_id": self.command_id, "name": self.name, "args": self.args}


class AppCommandBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._commands: dict[str, AppCommand] = {}
        self._last_poll: float | None = None

    # ── UI side ──────────────────────────────────────────────────────────
    def _take_pending(self) -> list[AppCommand]:
        with self._lock:
            self._last_poll = time.time()
            pending = [c for c in self._commands.values() if not c.delivered]
            for command in pending:
                command.delivered = True
        return sorted(pending, key=lambda c: c.created_at)

    async def poll(self, wait_seconds: float) -> list[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, min(wait_seconds, 30.0))
        while True:
            commands = self._take_pending()
            if commands or time.monotonic() >= deadline:
                return [c.payload() for c in commands]
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    def resolve(self, command_id: str, *, ok: bool, result: Any, error: str | None) -> bool:
        with self._lock:
            command = self._commands.pop(command_id, None)
        if command is None or command.future.done():
            return False
        if ok:
            command.future.set_result(result)
        else:
            command.future.set_exception(AppBridgeError(error or "The app reported an error"))
        return True

    # ── MCP side ─────────────────────────────────────────────────────────
    def app_connected(self) -> bool:
        with self._lock:
            last = self._last_poll
        return last is not None and time.time() - last < _APP_STALE_AFTER_SECONDS

    def seconds_since_poll(self) -> float | None:
        with self._lock:
            last = self._last_poll
        return None if last is None else round(time.time() - last, 1)

    async def call(self, name: str, args: dict[str, Any], *, timeout: float) -> Any:
        if not self.app_connected():
            raise AppNotConnectedError(
                "The KŌMA window is not connected to the MCP bridge. Open KŌMA Studio "
                "(a build that includes the MCP bridge) and keep the MCP server enabled "
                "in Settings → Integrations."
            )
        command = AppCommand(command_id=uuid.uuid4().hex[:12], name=name, args=args)
        with self._lock:
            self._commands[command.command_id] = command
        try:
            return await asyncio.wait_for(asyncio.wrap_future(command.future), timeout=timeout)
        except TimeoutError as exc:
            raise AppBridgeError(
                f"The app did not answer '{name}' within {int(timeout)}s"
            ) from exc
        finally:
            with self._lock:
                self._commands.pop(command.command_id, None)

    def reset(self) -> None:
        with self._lock:
            commands = list(self._commands.values())
            self._commands.clear()
            self._last_poll = None
        for command in commands:
            if not command.future.done():
                command.future.cancel()


APP_BRIDGE = AppCommandBus()
