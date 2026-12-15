"""Runtime settings for the opt-in local MCP server.

Owns three things the router, the translator factory and the HTTP middleware
all need without importing each other:

* the enabled flag, persisted in ``<app data>/mcp-settings.json`` so the
  toggle survives a backend restart (``KOMA_MCP_ENABLED=1`` still forces it on);
* a per-process bearer token that external MCP clients present instead of the
  desktop session secret, which never leaves the app;
* ``<app data>/mcp-connection.json`` (url + token), rewritten on every enable
  and removed on disable, so a stdio proxy can follow the backend's dynamic
  port across restarts.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import shutil
import sys
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

MCP_SETTINGS_FILE = "mcp-settings.json"
MCP_CONNECTION_FILE = "mcp-connection.json"
MCP_PROXY_DIR = "mcp"
MCP_PROXY_FILE = "koma_mcp_stdio.py"
_BUNDLED_PROXY = Path(__file__).resolve().parent.parent / "mini_backend_tools" / MCP_PROXY_FILE

_lock = threading.Lock()
_token = secrets.token_urlsafe(32)
_enabled: bool | None = None


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def app_data_dir() -> Path | None:
    raw = os.getenv("KOMA_APP_DATA_DIR", "").strip()
    return Path(raw) if raw else None


def _read_persisted_enabled() -> bool:
    data_dir = app_data_dir()
    if data_dir is None:
        return False
    try:
        payload = json.loads((data_dir / MCP_SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("enabled") is True


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def mcp_token() -> str:
    return _token


def token_matches(candidate: str | None) -> bool:
    value = (candidate or "").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return bool(value) and hmac.compare_digest(value.encode("utf-8"), _token.encode("utf-8"))


_bound_port: int | None = None


def set_bound_port(port: int) -> None:
    """Record the port the server actually listens on.

    The desktop shell starts the sidecar with ``PORT=0`` and the OS picks a
    free port, so the environment alone cannot tell clients where to connect.
    """
    global _bound_port
    _bound_port = port if port > 0 else None


def active_port() -> int | None:
    if _bound_port is not None:
        return _bound_port
    raw = os.getenv("PORT", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def endpoint_url() -> str | None:
    port = active_port()
    return None if port is None else f"http://127.0.0.1:{port}/mcp"


def is_enabled() -> bool:
    global _enabled
    with _lock:
        if _enabled is None:
            _enabled = _env_flag("KOMA_MCP_ENABLED") or _read_persisted_enabled()
            if _enabled:
                _write_connection_file_locked()
        return _enabled


def set_enabled(enabled: bool, *, persist: bool = True) -> bool:
    global _enabled
    with _lock:
        _enabled = bool(enabled)
        data_dir = app_data_dir()
        if persist and data_dir is not None:
            try:
                _write_json_atomic(data_dir / MCP_SETTINGS_FILE, {"enabled": _enabled})
            except OSError:
                logger.warning("mcp.settings.persist_failed", exc_info=True)
        if _enabled:
            _write_connection_file_locked()
        else:
            _remove_connection_file_locked()
        return _enabled


def reset_for_tests(enabled: bool) -> None:
    global _enabled
    with _lock:
        _enabled = bool(enabled)


def proxy_script_path() -> Path | None:
    data_dir = app_data_dir()
    return None if data_dir is None else data_dir / MCP_PROXY_DIR / MCP_PROXY_FILE


def client_command() -> str | None:
    """Ready-to-paste command registering the stdio proxy with Claude Code."""
    script = proxy_script_path()
    if script is None:
        return None
    python = "python" if sys.platform == "win32" else "python3"
    return f'claude mcp add koma -- {python} "{script}"'


def _install_proxy_locked() -> None:
    """Copy the stdio proxy to a path that survives app updates."""
    target = proxy_script_path()
    if target is None or not _BUNDLED_PROXY.is_file():
        return
    try:
        if target.is_file() and target.read_bytes() == _BUNDLED_PROXY.read_bytes():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_BUNDLED_PROXY, target)
    except OSError:
        logger.warning("mcp.proxy.install_failed", exc_info=True)


def _write_connection_file_locked() -> None:
    data_dir = app_data_dir()
    url = endpoint_url()
    if data_dir is None or url is None:
        return
    _install_proxy_locked()
    try:
        _write_json_atomic(
            data_dir / MCP_CONNECTION_FILE,
            {"url": url, "token": _token, "pid": os.getpid()},
        )
    except OSError:
        logger.warning("mcp.connection_file.write_failed", exc_info=True)


def _remove_connection_file_locked() -> None:
    data_dir = app_data_dir()
    if data_dir is None:
        return
    try:
        (data_dir / MCP_CONNECTION_FILE).unlink(missing_ok=True)
    except OSError:
        logger.warning("mcp.connection_file.remove_failed", exc_info=True)


def withdraw_connection_file() -> None:
    """Remove this process's connection file on shutdown; the setting is kept."""
    path = connection_file_path()
    if path is None:
        return
    with _lock:
        try:
            owner = json.loads(path.read_text(encoding="utf-8")).get("pid")
        except (OSError, ValueError, AttributeError):
            return
        if owner == os.getpid():
            _remove_connection_file_locked()


def connection_file_path() -> Path | None:
    data_dir = app_data_dir()
    return None if data_dir is None else data_dir / MCP_CONNECTION_FILE
