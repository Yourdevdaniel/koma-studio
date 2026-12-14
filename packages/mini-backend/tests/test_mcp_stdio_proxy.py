from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

PROXY_PATH = Path(__file__).resolve().parents[1] / "mini_backend_tools" / "koma_mcp_stdio.py"


def _load_proxy() -> ModuleType:
    spec = importlib.util.spec_from_file_location("koma_mcp_stdio", PROXY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("KOMA_MCP_CONNECTION_FILE", str(tmp_path / "mcp-connection.json"))
    return _load_proxy()


def test_offline_initialize_and_calls_explain_how_to_fix(proxy: ModuleType) -> None:
    with pytest.raises(ConnectionError):
        proxy._post({"jsonrpc": "2.0", "id": 1, "method": "ping"})

    init = proxy._offline_answer(
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, "closed"
    )
    assert init["result"]["protocolVersion"] == "2025-03-26"
    call = proxy._offline_answer({"id": 2, "method": "tools/call"}, "closed")
    assert call["result"] == {"content": [{"type": "text", "text": "closed"}], "isError": True}


def test_offline_tools_list_uses_the_last_known_tools(proxy: ModuleType) -> None:
    assert proxy._offline_answer({"id": 1, "method": "tools/list"}, "x")["result"]["tools"] == []
    proxy._remember_tools({"result": {"tools": [{"name": "koma_status"}]}})
    tools = proxy._offline_answer({"id": 1, "method": "tools/list"}, "x")["result"]["tools"]
    assert tools == [{"name": "koma_status"}]


def test_forwards_with_bearer_token_and_handles_202(proxy: ModuleType, tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"auth": self.headers["Authorization"], "body": body})
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (tmp_path / "mcp-connection.json").write_text(
            json.dumps({"url": f"http://127.0.0.1:{server.server_port}/mcp", "token": "tok"})
        )
        assert proxy._post({"jsonrpc": "2.0", "id": 7, "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {},
        }
        assert proxy._post({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    finally:
        server.shutdown()
    assert [entry["auth"] for entry in seen] == ["Bearer tok", "Bearer tok"]
