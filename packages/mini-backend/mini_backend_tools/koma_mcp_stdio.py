#!/usr/bin/env python3
"""stdio ⇄ HTTP proxy for the KŌMA Studio local MCP server.

The desktop sidecar listens on a random loopback port that changes every
launch, and accepts external clients only with a per-process bearer token.
Both are published in ``mcp-connection.json`` inside the app data folder while
the MCP server is enabled. This proxy re-reads that file for every message, so
an MCP client configured once keeps working across KŌMA restarts.

The sidecar copies this file to ``<app data>/mcp/koma_mcp_stdio.py`` when
the MCP server is enabled, so the path stays stable across app updates:

    claude mcp add koma -- python "<app data>/mcp/koma_mcp_stdio.py"

Standard library only. Override the file location with
``KOMA_MCP_CONNECTION_FILE`` if KŌMA uses a non-default data folder.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

APP_IDENTIFIER = "com.komastudio.desktop"
CONNECTION_FILE = "mcp-connection.json"
TOOLS_CACHE_FILE = "mcp-tools-cache.json"
REQUEST_TIMEOUT_SECONDS = 1900  # koma_run_page_stage may wait up to 30 min
NOT_RUNNING = (
    "KŌMA Studio is not reachable. Open KŌMA Studio and enable "
    "Settings → Integrations → Local MCP server, then retry."
)

_write_lock = threading.Lock()


def _app_data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_IDENTIFIER


def _connection_file() -> Path:
    override = os.environ.get("KOMA_MCP_CONNECTION_FILE", "").strip()
    if override:
        return Path(override)
    # The installed copy lives in <app data>/mcp/, next to the app's own files.
    beside_install = Path(__file__).resolve().parent.parent / CONNECTION_FILE
    if beside_install.parent.name == APP_IDENTIFIER:
        return beside_install
    return _app_data_dir() / CONNECTION_FILE


def _tools_cache_file() -> Path:
    return _connection_file().with_name(TOOLS_CACHE_FILE)


def _read_connection() -> dict[str, str] | None:
    try:
        payload = json.loads(_connection_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict) and payload.get("url") and payload.get("token"):
        return {"url": str(payload["url"]), "token": str(payload["token"])}
    return None


def _send(message: dict[str, Any]) -> None:
    line = json.dumps(message, ensure_ascii=False)
    with _write_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _post(message: dict[str, Any]) -> dict[str, Any] | None:
    """Forward one JSON-RPC message; None means 'no response body' (202)."""
    connection = _read_connection()
    if connection is None:
        raise ConnectionError(NOT_RUNNING)
    request = urllib.request.Request(
        connection["url"],
        data=json.dumps(message).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {connection['token']}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read()
            if response.status == 202 or not body:
                return None
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise ConnectionError(f"KŌMA MCP HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(NOT_RUNNING) from exc


def _offline_answer(message: dict[str, Any], reason: str) -> dict[str, Any] | None:
    """Keep the client usable while KŌMA is closed: tools stay listed (from the
    last successful listing) and every call explains how to fix it."""
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        requested = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": requested,
                "serverInfo": {"name": "koma-studio-mcp-proxy", "version": "1"},
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": reason,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        try:
            tools = json.loads(_tools_cache_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tools = []
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}
    if method == "tools/call":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"content": [{"type": "text", "text": reason}], "isError": True},
        }
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": reason}}


def _remember_tools(response: dict[str, Any]) -> None:
    tools = (response.get("result") or {}).get("tools")
    if not isinstance(tools, list):
        return
    try:
        _tools_cache_file().write_text(json.dumps(tools), encoding="utf-8")
    except OSError:
        pass


def _handle(message: dict[str, Any]) -> None:
    is_request = "id" in message and message.get("id") is not None
    try:
        response = _post(message)
    except ConnectionError as exc:
        if is_request:
            answer = _offline_answer(message, str(exc))
            if answer is not None:
                _send(answer)
        return
    if response is None or not is_request:
        return
    if message.get("method") == "tools/list":
        _remember_tools(response)
    _send(response)


def main() -> int:
    # JSON-RPC over stdio is UTF-8; Windows consoles default to a legacy codepage.
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(message, dict):
            continue
        # Each message gets its own thread: a long tool call (pipeline run,
        # agent long-poll) must not block pings or parallel calls.
        threading.Thread(target=_handle, args=(message,), daemon=True).start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
