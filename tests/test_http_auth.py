"""HTTP transport authentication: token config, loopback guard, and a real server that rejects missing tokens."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from mcp_elasticache_ops import server
from mcp_elasticache_ops.config import ConfigError, http_allowed_hosts, http_auth_token
from mcp_elasticache_ops.http_auth import StaticBearerToken, is_loopback

TOKEN = secrets.token_hex(16)  # generated per run: no fixed token-shaped literal in the repo


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("MCP_AUTH_TOKEN", "MCP_AUTH_TOKEN_FILE", "MCP_ALLOW_UNAUTHENTICATED", "MCP_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.1.2.3", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("0.0.0.0", False),
        ("::", False),
        ("10.0.0.5", False),
        ("my-host.internal", False),
    ],
)
def test_is_loopback(host, expected):
    assert is_loopback(host) is expected


def test_token_unset_is_none():
    assert http_auth_token() is None


def test_token_from_env(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    assert http_auth_token() == TOKEN


def test_token_from_file(monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(f))
    assert http_auth_token() == TOKEN


def test_empty_token_file_is_rejected(monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_text("\n", encoding="utf-8")
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(f))
    with pytest.raises(ConfigError, match="is empty"):
        http_auth_token()


def test_weak_token_from_file_names_the_file(monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_text("short", encoding="utf-8")
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(f))
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN_FILE"):
        http_auth_token()


def test_token_file_that_is_not_utf8_is_a_config_error(monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_bytes(TOKEN.encode() + b"\xff\xfe")
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(f))
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN_FILE .* not valid UTF-8") as err:
        http_auth_token()
    assert TOKEN not in str(err.value)


def test_token_file_that_is_not_utf8_stops_startup_cleanly(monkeypatch, tmp_path, capsys):
    f = tmp_path / "token"
    f.write_bytes(TOKEN.encode() + b"\xff\xfe")
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(f))
    with pytest.raises(SystemExit) as exc:
        server._http_auth(_parser(), "127.0.0.1", allow_unauthenticated=False)
    assert exc.value.code == 2
    assert "not valid UTF-8" in capsys.readouterr().err


def test_missing_token_file_names_the_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_AUTH_TOKEN_FILE", str(tmp_path / "absent"))
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN_FILE .* cannot read"):
        http_auth_token()


def test_allowed_hosts_parsing(monkeypatch):
    assert http_allowed_hosts() == []
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", " ops.example , ops.example:* ")
    assert http_allowed_hosts() == ["ops.example", "ops.example:*"]
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "http://ops.example/")
    with pytest.raises(ConfigError):
        http_allowed_hosts()


@pytest.mark.parametrize("bad", ["short", "has space in the middle of it", "x" * 15])
def test_weak_token_is_rejected(monkeypatch, bad):
    monkeypatch.setenv("MCP_AUTH_TOKEN", bad)
    with pytest.raises(ConfigError, match="at least 16"):
        http_auth_token()


async def test_verifier_accepts_only_the_token():
    v = StaticBearerToken(TOKEN)
    assert (await v.verify_token(TOKEN)) is not None
    assert (await v.verify_token(TOKEN[:-1] + ("1" if TOKEN[-1] == "0" else "0"))) is None
    assert (await v.verify_token("")) is None


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog="t")


def test_loopback_without_token_is_allowed():
    assert server._http_auth(_parser(), "127.0.0.1", allow_unauthenticated=False) is None


def test_public_bind_without_token_is_refused(capsys):
    with pytest.raises(SystemExit) as exc:
        server._http_auth(_parser(), "0.0.0.0", allow_unauthenticated=False)
    assert exc.value.code == 2
    assert "MCP_AUTH_TOKEN" in capsys.readouterr().err


def test_public_bind_without_token_allowed_explicitly():
    assert server._http_auth(_parser(), "0.0.0.0", allow_unauthenticated=True) is None


def test_public_bind_with_token(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    assert isinstance(server._http_auth(_parser(), "0.0.0.0", allow_unauthenticated=False), StaticBearerToken)


def test_bad_token_stops_startup(monkeypatch, capsys):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "short")
    with pytest.raises(SystemExit):
        server._http_auth(_parser(), "127.0.0.1", allow_unauthenticated=False)
    assert "at least 16" in capsys.readouterr().err


def test_main_refuses_public_bind_without_token():
    proc = subprocess.run(
        [sys.executable, "-I", "-m", "mcp_elasticache_ops", "--transport", "http", "--host", "0.0.0.0", "--port", "1"],
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 2
    assert "refusing to serve http" in proc.stderr


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _initialize(port: int, token: str | None, extra: dict[str, str] | None = None) -> int:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    headers.update(extra or {})
    req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_http_server_requires_the_token():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-I", "-m", "mcp_elasticache_ops", "--transport", "http", "--port", str(port)],
        env={"PATH": os.environ.get("PATH", ""), "MCP_AUTH_TOKEN": TOKEN, "ELASTICACHE_CONTROL_PLANE": "false"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 45
        while True:
            try:
                status = _initialize(port, None)
                break
            except OSError:
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise
                time.sleep(0.3)
        assert status == 401
        assert _initialize(port, "wrong-token-wrong-token-wrong") == 401
        assert _initialize(port, TOKEN) == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _start(port: int, env: dict[str, str]) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-I", "-m", "mcp_elasticache_ops", "--transport", "http", "--port", str(port)],
        env={"PATH": os.environ.get("PATH", ""), "ELASTICACHE_CONTROL_PLANE": "false", **env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 45
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return proc
        except OSError:
            if time.monotonic() > deadline or proc.poll() is not None:
                proc.kill()
                raise
            time.sleep(0.3)


def test_loopback_server_rejects_foreign_host_and_origin():
    """DNS rebinding: a page on another site must not reach a loopback server, even without a token."""
    port = _free_port()
    proc = _start(port, {})
    try:
        assert _initialize(port, None) == 200
        assert _initialize(port, None, {"Host": "evil.example"}) == 421
        assert _initialize(port, None, {"Origin": "http://evil.example"}) == 403
        assert _initialize(port, None, {"Origin": f"http://localhost:{port}"}) == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_allowed_hosts_lets_a_local_proxy_keep_the_client_host():
    """A reverse proxy on the same machine forwards over loopback with the public Host; MCP_ALLOWED_HOSTS admits it."""
    port = _free_port()
    proc = _start(port, {"MCP_AUTH_TOKEN": TOKEN, "MCP_ALLOWED_HOSTS": "ops.example,ops.example:*"})
    try:
        assert _initialize(port, TOKEN, {"Host": "ops.example"}) == 200
        assert _initialize(port, TOKEN, {"Host": "evil.example"}) == 421
        assert _initialize(port, None, {"Host": "ops.example"}) == 401
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _run_main(monkeypatch, argv):
    """Run server.main(argv) with mcp.run replaced by a recorder; returns the recorded keyword arguments."""
    calls: list[dict] = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
    monkeypatch.setattr(server.mcp, "auth", None)
    server.main(argv)
    return calls


def test_main_http_passes_bind_and_guard_settings_to_fastmcp(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "ops.example, ops.example:*")
    (call,) = _run_main(monkeypatch, ["--transport", "http", "--host", "127.0.0.1", "--port", "8123"])
    assert call["transport"] == "http"
    assert (call["host"], call["port"]) == ("127.0.0.1", 8123)
    assert call["host_origin_protection"] == "auto"
    assert call["allowed_hosts"] == ["ops.example", "ops.example:*"]
    assert server.mcp.auth is None


def test_main_http_without_allowed_hosts_passes_none(monkeypatch):
    (call,) = _run_main(monkeypatch, ["--transport", "http"])
    assert call["allowed_hosts"] is None


def test_main_http_installs_the_bearer_verifier(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    _run_main(monkeypatch, ["--transport", "http", "--host", "0.0.0.0"])
    assert isinstance(server.mcp.auth, StaticBearerToken)


def test_main_http_public_bind_without_token_never_starts(monkeypatch, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http", "--host", "0.0.0.0"])
    assert exc.value.code == 2
    assert calls == []
    assert "MCP_AUTH_TOKEN" in capsys.readouterr().err


def test_main_http_allow_unauthenticated_env_flag(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_UNAUTHENTICATED", "true")
    (call,) = _run_main(monkeypatch, ["--transport", "http", "--host", "0.0.0.0"])
    assert call["host"] == "0.0.0.0"
    assert server.mcp.auth is None


def test_main_http_bad_allowed_hosts_stops_startup(monkeypatch, capsys):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "bad host")
    calls: list[dict] = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http"])
    assert exc.value.code == 2
    assert calls == []
    assert "MCP_ALLOWED_HOSTS" in capsys.readouterr().err


def test_main_stdio_never_touches_http_settings(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    (call,) = _run_main(monkeypatch, ["--transport", "stdio"])
    assert call == {"transport": "stdio", "show_banner": False}
    assert server.mcp.auth is None
