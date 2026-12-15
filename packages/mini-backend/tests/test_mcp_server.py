from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import mcp_settings
from models.translation.agent_bridge import AGENT_BRIDGE
from models.translation.base_translator import TranslationInputRegion
from models.translation.errors import TranslatorConfigurationError
from models.translation.factory import (
    get_translation_engine,
    list_translation_models,
)
from models.translation.providers.mcp_agent import McpAgentTranslatorEngine
from routers.mcp_server import MCP_TOOL_DEFINITIONS, reset_mcp_state
from routers.mcp_server import router as mcp_router
from services.mcp_app_bridge import APP_BRIDGE

SECRET = "sec"
SESSION = {"x-koma-local-session": SECRET}


def _app(*, enabled: bool = True) -> FastAPI:
    reset_mcp_state(enabled=enabled)
    app = FastAPI()
    app.state.mcp_session_secret = SECRET
    app.include_router(mcp_router)
    return app


def _rpc(method: str, params: dict[str, Any] | None = None, request_id: int = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return _rpc("tools/call", {"name": name, "arguments": arguments or {}})


def _tool_json(response: httpx.Response) -> Any:
    result = response.json()["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


@pytest.fixture(autouse=True)
def _clean_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KOMA_APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PORT", "54321")
    monkeypatch.delenv("KOMA_MCP_ENABLED", raising=False)
    yield
    reset_mcp_state(enabled=False)


# ── access control & protocol ─────────────────────────────────────────────


def test_disabled_server_refuses_everything() -> None:
    client = TestClient(_app(enabled=False))
    assert client.post("/mcp", json=_rpc("initialize"), headers=SESSION).status_code == 403


def test_origin_and_credentials_are_enforced() -> None:
    client = TestClient(_app())
    evil = {"Origin": "https://evil.example", **SESSION}
    assert client.post("/mcp", json=_rpc("initialize"), headers=evil).status_code == 403
    wrong = {"x-koma-local-session": "nope"}
    assert client.post("/mcp", json=_rpc("initialize"), headers=wrong).status_code == 401
    bad_token = {"Authorization": "Bearer nope"}
    assert client.post("/mcp", json=_rpc("initialize"), headers=bad_token).status_code == 401

    token = {"Authorization": f"Bearer {mcp_settings.mcp_token()}"}
    assert client.post("/mcp", json=_rpc("initialize"), headers=token).status_code == 200
    assert client.post("/mcp", json=_rpc("initialize"), headers=SESSION).status_code == 200


def test_initialize_negotiates_version_and_explains_the_workflow() -> None:
    client = TestClient(_app())
    known = client.post(
        "/mcp", json=_rpc("initialize", {"protocolVersion": "2025-03-26"}), headers=SESSION
    ).json()["result"]
    assert known["protocolVersion"] == "2025-03-26"
    assert "koma_next_translation_job" in known["instructions"]

    unknown = client.post(
        "/mcp", json=_rpc("initialize", {"protocolVersion": "1999-01-01"}), headers=SESSION
    ).json()["result"]
    assert unknown["protocolVersion"] == "2025-06-18"


def test_notifications_get_202_and_ping_answers() -> None:
    client = TestClient(_app())
    note = client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=SESSION
    )
    assert note.status_code == 202 and note.content == b""
    assert client.post("/mcp", json=_rpc("ping"), headers=SESSION).json()["result"] == {}
    assert client.get("/mcp/config").json()["client_last_seen_seconds_ago"] is not None
    assert client.get("/mcp").status_code == 405


def test_tools_list_and_unknown_tool() -> None:
    client = TestClient(_app())
    tools = client.post("/mcp", json=_rpc("tools/list"), headers=SESSION).json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"koma_get_workspace", "koma_set_translations", "koma_next_translation_job"} <= names
    assert len(tools) == len(MCP_TOOL_DEFINITIONS)
    unknown = client.post("/mcp", json=_call("koma_nope"), headers=SESSION).json()
    assert unknown["error"]["code"] == -32602


# ── settings & connection file ────────────────────────────────────────────


def test_config_toggle_persists_and_publishes_connection(tmp_path: Path) -> None:
    client = TestClient(_app(enabled=False))
    body = client.post("/mcp/config", json={"enabled": True}).json()
    assert body["enabled"] is True
    assert body["endpoint"] == "http://127.0.0.1:54321/mcp"

    proxy = tmp_path / mcp_settings.MCP_PROXY_DIR / mcp_settings.MCP_PROXY_FILE
    assert proxy.is_file()
    assert body["proxy_script"] == str(proxy)
    assert str(proxy) in body["client_command"]

    connection = json.loads((tmp_path / mcp_settings.MCP_CONNECTION_FILE).read_text())
    assert connection["url"] == "http://127.0.0.1:54321/mcp"
    assert connection["token"] == mcp_settings.mcp_token()
    assert json.loads((tmp_path / mcp_settings.MCP_SETTINGS_FILE).read_text()) == {"enabled": True}

    client.post("/mcp/config", json={"enabled": False})
    assert not (tmp_path / mcp_settings.MCP_CONNECTION_FILE).exists()
    assert json.loads((tmp_path / mcp_settings.MCP_SETTINGS_FILE).read_text()) == {"enabled": False}


def test_enabled_flag_is_read_back_after_restart(tmp_path: Path) -> None:
    (tmp_path / mcp_settings.MCP_SETTINGS_FILE).write_text('{"enabled": true}')
    mcp_settings._enabled = None  # simulate a fresh process
    assert mcp_settings.is_enabled() is True
    assert (tmp_path / mcp_settings.MCP_CONNECTION_FILE).exists()


def test_withdraw_keeps_files_of_other_processes(tmp_path: Path) -> None:
    path = tmp_path / mcp_settings.MCP_CONNECTION_FILE
    path.write_text('{"url": "x", "token": "y", "pid": -1}')
    mcp_settings.withdraw_connection_file()
    assert path.exists()


# ── agent translator ──────────────────────────────────────────────────────


def test_agent_engine_availability_follows_the_mcp_toggle() -> None:
    reset_mcp_state(enabled=False)
    option = next(m for m in list_translation_models() if m["key"] == "mcp_agent")
    assert option["available"] is False
    reset_mcp_state(enabled=True)
    option = next(m for m in list_translation_models() if m["key"] == "mcp_agent")
    assert option["available"] is True
    assert isinstance(get_translation_engine("mcp_agent"), McpAgentTranslatorEngine)


async def test_agent_round_trip_through_mcp_tools() -> None:
    app = _app()
    engine = McpAgentTranslatorEngine()
    regions = [
        TranslationInputRegion(id="r1", text="こんにちは"),
        TranslationInputRegion(id="r2", text="ありがとう"),
    ]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        translate = asyncio.create_task(engine.translate(regions, "ja", "pt-br"))
        claimed = await client.post(
            "/mcp", json=_call("koma_next_translation_job", {"wait_seconds": 5}), headers=SESSION
        )
        jobs = _tool_json(claimed)["jobs"]
        assert len(jobs) == 1
        job = jobs[0]
        assert job["target_language"] == "pt-br"
        assert [r["text"] for r in job["regions"]] == ["こんにちは", "ありがとう"]

        submitted = await client.post(
            "/mcp",
            json=_call(
                "koma_submit_translation",
                {"job_id": job["job_id"], "translations": [{"index": 0, "text": "Olá"}]},
            ),
            headers=SESSION,
        )
        assert _tool_json(submitted)["missing_indexes"] == [1]

    results = await asyncio.wait_for(translate, timeout=5)
    assert [r.translated_text for r in results] == ["Olá", ""]
    assert results[0].translator_model_key == "mcp_agent"
    assert AGENT_BRIDGE.status()["pending_jobs"] == 0


async def test_agent_engine_fails_clearly_when_nobody_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "models.translation.providers.mcp_agent._claim_timeout_seconds", lambda: 0.5
    )
    engine = McpAgentTranslatorEngine()
    with pytest.raises(TranslatorConfigurationError, match="no agent picked up"):
        await engine.translate([TranslationInputRegion(id="r", text="a")], "ja", "en")
    assert AGENT_BRIDGE.status()["pending_jobs"] == 0


def test_submit_to_unknown_job_is_a_tool_error() -> None:
    client = TestClient(_app())
    res = client.post(
        "/mcp",
        json=_call("koma_submit_translation", {"job_id": "tr-missing", "translations": []}),
        headers=SESSION,
    ).json()["result"]
    assert res["isError"] is True and "Unknown or expired job" in res["content"][0]["text"]


# ── app bridge ────────────────────────────────────────────────────────────


def test_project_tools_explain_when_the_window_is_not_connected() -> None:
    client = TestClient(_app())
    res = client.post("/mcp", json=_call("koma_get_workspace"), headers=SESSION).json()["result"]
    assert res["isError"] is True
    assert "not connected" in res["content"][0]["text"]


def test_bridge_poll_reports_disabled_server() -> None:
    client = TestClient(_app(enabled=False))
    assert client.post("/mcp/bridge/poll", json={"wait_seconds": 0}).json() == {
        "enabled": False,
        "commands": [],
    }


async def _serve_one_command(client: httpx.AsyncClient, reply: Any, *, ok: bool = True) -> dict[str, Any]:
    for _ in range(50):
        polled = (await client.post("/mcp/bridge/poll", json={"wait_seconds": 1})).json()
        if polled["commands"]:
            command = polled["commands"][0]
            await client.post(
                "/mcp/bridge/result",
                json={
                    "command_id": command["command_id"],
                    "ok": ok,
                    "result": reply if ok else None,
                    "error": None if ok else reply,
                },
            )
            return command
    raise AssertionError("no command delivered")


async def test_project_tool_is_forwarded_to_the_app_and_answered() -> None:
    app = _app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        await client.post("/mcp/bridge/poll", json={"wait_seconds": 0})  # app comes online
        call = asyncio.create_task(
            client.post("/mcp", json=_call("koma_get_page", {"page_id": "p1"}), headers=SESSION)
        )
        command = await _serve_one_command(client, {"page_id": "p1", "regions": []})
        assert command["name"] == "koma_get_page" and command["args"] == {"page_id": "p1"}
        assert _tool_json(await call) == {"page_id": "p1", "regions": []}

        failing = asyncio.create_task(
            client.post("/mcp", json=_call("koma_set_active_page", {"page_id": "x"}), headers=SESSION)
        )
        await _serve_one_command(client, "Page not found: x", ok=False)
        result = (await failing).json()["result"]
        assert result["isError"] is True and "Page not found" in result["content"][0]["text"]


async def test_view_page_is_returned_as_image_content() -> None:
    app = _app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        await client.post("/mcp/bridge/poll", json={"wait_seconds": 0})
        call = asyncio.create_task(
            client.post("/mcp", json=_call("koma_view_page", {"page_id": "p1"}), headers=SESSION)
        )
        await _serve_one_command(
            client,
            {"page_id": "p1", "mime_type": "image/jpeg", "data_base64": "AAAA", "width": 10, "height": 20},
        )
        content = (await call).json()["result"]["content"]
    assert content[0] == {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"}
    assert json.loads(content[1]["text"]) == {
        "page_id": "p1",
        "mime_type": "image/jpeg",
        "width": 10,
        "height": 20,
    }
    assert APP_BRIDGE.app_connected() is True


def test_endpoint_uses_the_bound_port_not_port_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    # The desktop shell launches the sidecar with PORT=0 and the OS picks the port.
    monkeypatch.setenv("PORT", "0")
    monkeypatch.setattr(mcp_settings, "_bound_port", None)
    assert mcp_settings.endpoint_url() is None

    mcp_settings.set_bound_port(51234)
    assert mcp_settings.endpoint_url() == "http://127.0.0.1:51234/mcp"
