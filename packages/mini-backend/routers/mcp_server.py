"""Opt-in local MCP server (Streamable HTTP, JSON responses).

Two groups of tools share one endpoint:

* project tools (``koma_get_workspace`` … ``koma_qa_report``) are forwarded
  through ``APP_BRIDGE`` to the running UI, which owns the real project;
* agent-translator tools (``koma_next_translation_job`` /
  ``koma_submit_translation``) serve the ``mcp_agent`` translation engine, so
  an MCP client can act as the translator of the normal pipeline.

Access: the server must be enabled (Settings → Integrations), the Origin must
be loopback/desktop, and the caller presents either the per-process MCP bearer
token (external clients, read from ``mcp-connection.json``) or the desktop
session secret (the app itself).
"""
from __future__ import annotations

import hmac
import json
import os
import time
from typing import Any, Final
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from core import mcp_settings
from core.version import APP_VERSION
from models.translation.agent_bridge import AGENT_BRIDGE, AgentBridgeError
from services.mcp_app_bridge import APP_BRIDGE, AppBridgeError

router = APIRouter(tags=["mcp"])

SUPPORTED_PROTOCOL_VERSIONS: Final = ("2025-06-18", "2025-03-26", "2024-11-05")
_MAX_AGENT_WAIT_SECONDS: Final = 50.0
_client_last_seen: float | None = None

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_DESKTOP_ORIGINS = frozenset(
    {
        "app://local",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    }
)
_ALLOWED_EXT_SCHEMES = ("chrome-extension://", "moz-extension://")

SERVER_INSTRUCTIONS: Final = (
    "KŌMA Studio is a manga/comic translation studio. Project tools act on the "
    "pages open in the KŌMA window: koma_get_workspace lists pages and pipeline "
    "settings, koma_get_page returns a page's text regions (OCR text and "
    "translation per region), koma_view_page shows the original or the rendered "
    "page, koma_set_translations rewrites translations (the render updates "
    "live), koma_run_pipeline runs detect→OCR→translate→clean→render on every "
    "page and koma_run_page_stage re-runs one stage on one page. To translate "
    "with your own reasoning instead of a built-in engine, call "
    "koma_set_pipeline_options with models.getTranslations='mcp_agent', start "
    "koma_run_pipeline, then loop koma_next_translation_job → "
    "koma_submit_translation until koma_get_workspace reports the run finished. "
    "Translate dialogue naturally for the target language, keep each region's "
    "meaning and length close to the bubble size, and keep names consistent."
)


def get_mcp_state() -> dict[str, Any]:
    return {"enabled": mcp_settings.is_enabled()}


def reset_mcp_state(*, enabled: bool | None = None) -> None:
    global _client_last_seen
    _client_last_seen = None
    mcp_settings.reset_for_tests(bool(enabled))
    AGENT_BRIDGE.reset()
    APP_BRIDGE.reset()


def is_allowed_mcp_origin(origin: str | None) -> bool:
    if not origin:
        return True
    cleaned = origin.strip().rstrip("/")
    if cleaned in _DESKTOP_ORIGINS or cleaned.startswith(_ALLOWED_EXT_SCHEMES):
        return True
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _session_secret(request: Request) -> str:
    expected = getattr(request.app.state, "mcp_session_secret", None)
    if expected is None:
        expected = (os.getenv("KOMA_LOCAL_API_SESSION_SECRET") or "").strip()
    return str(expected or "")


def _validate_mcp_access(
    request: Request,
    origin: str | None,
    session_header: str | None,
    authorization: str | None,
) -> None:
    if not mcp_settings.is_enabled():
        raise HTTPException(status_code=403, detail="MCP server is disabled")
    if not is_allowed_mcp_origin(origin):
        raise HTTPException(status_code=403, detail="Untrusted Origin for MCP endpoint")
    if mcp_settings.token_matches(authorization):
        return
    expected_secret = _session_secret(request)
    if expected_secret:
        provided = (session_header or "").strip()
        if not provided or not hmac.compare_digest(provided, expected_secret):
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing MCP bearer token / x-koma-local-session",
            )


# ── Settings ────────────────────────────────────────────────────────────────


class McpConfigUpdate(BaseModel):
    enabled: bool


def _seconds_since(timestamp: float | None) -> float | None:
    return None if timestamp is None else round(time.time() - timestamp, 1)


def _config_payload() -> dict[str, Any]:
    connection_file = mcp_settings.connection_file_path()
    proxy_script = mcp_settings.proxy_script_path()
    return {
        "enabled": mcp_settings.is_enabled(),
        "endpoint": mcp_settings.endpoint_url(),
        "connection_file": None if connection_file is None else str(connection_file),
        "proxy_script": None if proxy_script is None else str(proxy_script),
        "client_command": mcp_settings.client_command(),
        "tool_count": len(MCP_TOOL_DEFINITIONS),
        "app_connected": APP_BRIDGE.app_connected(),
        "client_last_seen_seconds_ago": _seconds_since(_client_last_seen),
        "agent": AGENT_BRIDGE.status(),
    }


@router.get("/mcp/config")
async def get_mcp_config() -> dict[str, Any]:
    return _config_payload()


@router.post("/mcp/config")
async def set_mcp_config(payload: McpConfigUpdate) -> dict[str, Any]:
    mcp_settings.set_enabled(payload.enabled)
    if not payload.enabled:
        AGENT_BRIDGE.reset()
        APP_BRIDGE.reset()
    return _config_payload()


# ── UI bridge (session-protected by the app middleware) ─────────────────────


class BridgePollRequest(BaseModel):
    wait_seconds: float = 20.0


class BridgeResultRequest(BaseModel):
    command_id: str
    ok: bool
    result: Any = None
    error: str | None = None


@router.post("/mcp/bridge/poll")
async def bridge_poll(payload: BridgePollRequest) -> dict[str, Any]:
    if not mcp_settings.is_enabled():
        return {"enabled": False, "commands": []}
    return {"enabled": True, "commands": await APP_BRIDGE.poll(payload.wait_seconds)}


@router.post("/mcp/bridge/result")
async def bridge_result(payload: BridgeResultRequest) -> dict[str, Any]:
    accepted = APP_BRIDGE.resolve(
        payload.command_id, ok=payload.ok, result=payload.result, error=payload.error
    )
    return {"accepted": accepted}


# ── Tool catalog ────────────────────────────────────────────────────────────

_PAGE_ID = {"type": "string", "description": "Page id from koma_get_workspace"}
_STAGE_ENUM = ["detectText", "recognizeText", "getTranslations", "segmentText", "cleanImage", "render"]


def _schema(properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


MCP_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "koma_status",
        "description": "MCP bridge health: whether the KŌMA window is connected and how many agent translation jobs are waiting.",
        "inputSchema": _schema(),
    },
    {
        "name": "koma_get_workspace",
        "description": "List the open pages (id, name, chapter, size, pipeline stage reached), the active page, languages, the selected model per stage, enabled steps and whether a pipeline run is in progress.",
        "inputSchema": _schema(),
    },
    {
        "name": "koma_get_page",
        "description": "Text regions of one page: id, bbox [x1,y1,x2,y2], OCR text, translation, notes, lock state and the text actually rendered.",
        "inputSchema": _schema({"page_id": _PAGE_ID}, ["page_id"]),
    },
    {
        "name": "koma_view_page",
        "description": "Look at a page as an image: 'original' (source scan) or 'rendered' (current result with typeset translations).",
        "inputSchema": _schema(
            {
                "page_id": _PAGE_ID,
                "layer": {"type": "string", "enum": ["original", "rendered"], "default": "rendered"},
                "max_size": {"type": "integer", "minimum": 256, "maximum": 2400, "default": 1600},
            },
            ["page_id"],
        ),
    },
    {
        "name": "koma_set_active_page",
        "description": "Show a page in the KŌMA editor.",
        "inputSchema": _schema({"page_id": _PAGE_ID}, ["page_id"]),
    },
    {
        "name": "koma_set_translations",
        "description": "Rewrite the translation of regions on a page (review/fix). The typeset render follows the new text unless the region's render text was edited by hand. Locked regions are skipped.",
        "inputSchema": _schema(
            {
                "page_id": _PAGE_ID,
                "translations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "region_id": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["region_id", "text"],
                        "additionalProperties": False,
                    },
                },
            },
            ["page_id", "translations"],
        ),
    },
    {
        "name": "koma_set_pipeline_options",
        "description": "Change pipeline settings: source/target language, the model per stage (use 'mcp_agent' for getTranslations to translate yourself) and which optional steps run.",
        "inputSchema": _schema(
            {
                "source_language": {"type": "string", "description": "e.g. ja, ko, zh, en"},
                "target_language": {"type": "string", "description": "e.g. pt-br, en, es"},
                "models": {
                    "type": "object",
                    "description": "Stage → model key, e.g. {\"getTranslations\": \"mcp_agent\"}",
                    "additionalProperties": {"type": "string"},
                },
                "steps": {
                    "type": "object",
                    "description": "Optional steps on/off: recognizeText, getTranslations, segmentText, cleanImage, render",
                    "additionalProperties": {"type": "boolean"},
                },
            }
        ),
    },
    {
        "name": "koma_list_models",
        "description": "Model options per stage with availability, to pick keys for koma_set_pipeline_options.",
        "inputSchema": _schema({"stage": {"type": "string", "enum": _STAGE_ENUM[:-1]}}),
    },
    {
        "name": "koma_run_pipeline",
        "description": "Start the automatic pipeline on every open page (same as the Run button). Returns immediately; poll koma_get_workspace for progress and, with mcp_agent selected, serve koma_next_translation_job meanwhile.",
        "inputSchema": _schema(),
    },
    {
        "name": "koma_run_page_stage",
        "description": "Re-run one stage on one page (e.g. redo OCR or translation after fixes) and wait for it. Requires the page to have been processed up to that stage once.",
        "inputSchema": _schema(
            {"page_id": _PAGE_ID, "stage": {"type": "string", "enum": _STAGE_ENUM[:-1]}},
            ["page_id", "stage"],
        ),
    },
    {
        "name": "koma_stop_pipeline",
        "description": "Stop the running pipeline.",
        "inputSchema": _schema(),
    },
    {
        "name": "koma_qa_report",
        "description": "Find regions with empty, untranslated or leftover-source-script translations.",
        "inputSchema": _schema({"page_ids": {"type": "array", "items": {"type": "string"}}}),
    },
    {
        "name": "koma_next_translation_job",
        "description": "Agent translator: claim pages waiting for translation (when getTranslations uses 'mcp_agent'). Long-polls up to wait_seconds. Each job has regions [{index, text}] in reading order; answer with koma_submit_translation.",
        "inputSchema": _schema(
            {
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": _MAX_AGENT_WAIT_SECONDS, "default": 25},
                "max_jobs": {"type": "integer", "minimum": 1, "maximum": 20, "default": 4},
            }
        ),
    },
    {
        "name": "koma_submit_translation",
        "description": "Agent translator: answer a claimed job with one translation per region index.",
        "inputSchema": _schema(
            {
                "job_id": {"type": "string"},
                "translations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "text": {"type": "string"},
                            "notes": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["index", "text"],
                        "additionalProperties": False,
                    },
                },
            },
            ["job_id", "translations"],
        ),
    },
    {
        "name": "koma_release_translation_job",
        "description": "Agent translator: give a claimed job back to the queue without answering it.",
        "inputSchema": _schema({"job_id": {"type": "string"}}, ["job_id"]),
    },
]

_APP_TOOL_TIMEOUTS: Final[dict[str, float]] = {
    "koma_get_workspace": 30.0,
    "koma_get_page": 30.0,
    "koma_view_page": 90.0,
    "koma_set_active_page": 30.0,
    "koma_set_translations": 30.0,
    "koma_set_pipeline_options": 30.0,
    "koma_list_models": 30.0,
    "koma_run_pipeline": 60.0,
    "koma_run_page_stage": 1800.0,
    "koma_stop_pipeline": 60.0,
    "koma_qa_report": 60.0,
}


class ToolInputError(ValueError):
    pass


def _text_content(payload: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]


def _int_arg(args: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"'{name}' must be a number")
    return max(low, min(high, int(value)))


async def _agent_tool(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    if name == "koma_next_translation_job":
        wait_value = args.get("wait_seconds", 25)
        if isinstance(wait_value, bool) or not isinstance(wait_value, (int, float)):
            raise ToolInputError("'wait_seconds' must be a number")
        wait = max(0.0, min(_MAX_AGENT_WAIT_SECONDS, float(wait_value)))
        max_jobs = _int_arg(args, "max_jobs", 4, 1, 20)
        jobs = await AGENT_BRIDGE.next_jobs(wait, max_jobs)
        return _text_content(
            {"jobs": [job.describe() for job in jobs], "queue": AGENT_BRIDGE.status()}
        )

    if name == "koma_submit_translation":
        job_id = str(args.get("job_id", "")).strip()
        raw = args.get("translations")
        if not job_id or not isinstance(raw, list):
            raise ToolInputError("'job_id' and a 'translations' array are required")
        items: list[dict[str, object]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise ToolInputError("each translation must be an object {index, text}")
            index = entry.get("index")
            text = entry.get("text")
            if isinstance(index, bool) or not isinstance(index, int) or not isinstance(text, str):
                raise ToolInputError("each translation needs an integer 'index' and a string 'text'")
            item: dict[str, object] = {"index": index, "text": text}
            notes = entry.get("notes")
            if isinstance(notes, list):
                item["notes"] = [str(note) for note in notes if str(note).strip()]
            items.append(item)
        try:
            job = AGENT_BRIDGE.submit(job_id, items)
        except AgentBridgeError as exc:
            raise ToolInputError(str(exc)) from exc
        answered = {item["index"] for item in items}
        missing = [i for i in range(len(job.texts)) if i not in answered]
        return _text_content({"job_id": job_id, "accepted": True, "missing_indexes": missing})

    if name == "koma_release_translation_job":
        job_id = str(args.get("job_id", "")).strip()
        return _text_content({"job_id": job_id, "released": AGENT_BRIDGE.release(job_id)})

    raise KeyError(name)


async def _app_tool(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    result = await APP_BRIDGE.call(name, args, timeout=_APP_TOOL_TIMEOUTS[name])
    if name == "koma_view_page" and isinstance(result, dict) and "data_base64" in result:
        meta = {k: v for k, v in result.items() if k != "data_base64"}
        return [
            {
                "type": "image",
                "data": result["data_base64"],
                "mimeType": str(result.get("mime_type") or "image/jpeg"),
            },
            *_text_content(meta),
        ]
    return _text_content(result)


async def _call_tool(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    if name == "koma_status":
        return _text_content(
            {
                "app_connected": APP_BRIDGE.app_connected(),
                "app_last_poll_seconds_ago": APP_BRIDGE.seconds_since_poll(),
                "agent_queue": AGENT_BRIDGE.status(),
                "version": APP_VERSION,
            }
        )
    if name in _APP_TOOL_TIMEOUTS:
        return await _app_tool(name, args)
    return await _agent_tool(name, args)


_TOOL_NAMES: Final = frozenset(tool["name"] for tool in MCP_TOOL_DEFINITIONS)


# ── JSON-RPC endpoint ───────────────────────────────────────────────────────


class JsonRpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


def _rpc_result(request_id: int | str | None, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: int | str | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


@router.get("/mcp")
async def mcp_get_not_supported() -> Response:
    # This server answers every POST with JSON and never opens an SSE stream.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/mcp", response_model=None)
async def handle_mcp_rpc(
    request: Request,
    payload: JsonRpcRequest,
    origin: str | None = Header(default=None),
    x_koma_local_session: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any] | Response:
    _validate_mcp_access(request, origin, x_koma_local_session, authorization)
    global _client_last_seen
    _client_last_seen = time.time()

    if payload.id is None or payload.method.startswith("notifications/"):
        return Response(status_code=202)

    if payload.method == "initialize":
        requested = str(payload.params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return _rpc_result(
            payload.id,
            {
                "protocolVersion": version,
                "serverInfo": {"name": "koma-studio-mcp", "version": APP_VERSION},
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": SERVER_INSTRUCTIONS,
            },
        )

    if payload.method == "ping":
        return _rpc_result(payload.id, {})

    if payload.method == "tools/list":
        return _rpc_result(payload.id, {"tools": MCP_TOOL_DEFINITIONS})

    if payload.method == "tools/call":
        tool_name = str(payload.params.get("name", ""))
        if tool_name not in _TOOL_NAMES:
            return _rpc_error(payload.id, -32602, f"Unknown tool: {tool_name}")
        raw_args = payload.params.get("arguments")
        tool_args = raw_args if isinstance(raw_args, dict) else {}
        try:
            content = await _call_tool(tool_name, tool_args)
        except (ToolInputError, AppBridgeError) as exc:
            return _rpc_result(
                payload.id,
                {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            )
        return _rpc_result(payload.id, {"content": content, "isError": False})

    return _rpc_error(payload.id, -32601, f"Method not found: {payload.method}")


__all__ = [
    "MCP_TOOL_DEFINITIONS",
    "get_mcp_state",
    "is_allowed_mcp_origin",
    "reset_mcp_state",
    "router",
]
