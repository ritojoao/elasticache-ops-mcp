"""``--port`` and ``MCP_PORT`` are validated by argparse: a clear usage error, never a traceback."""

import os
import subprocess
import sys

import pytest


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-m", "mcp_elasticache_ops", *args],
        env={"PATH": os.environ.get("PATH", ""), **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("env", "args", "message"),
    [
        ({"MCP_PORT": "abc"}, [], "must be an integer, got 'abc'"),
        ({"MCP_PORT": "70000"}, [], "must be between 1 and 65535, got 70000"),
        ({"MCP_PORT": "0"}, [], "must be between 1 and 65535, got 0"),
        ({}, ["--port", "99999"], "must be between 1 and 65535, got 99999"),
        ({}, ["--port", "abc"], "must be an integer, got 'abc'"),
    ],
)
def test_bad_port_is_a_usage_error(env, args, message):
    proc = _run(env, "--transport", "http", *args)
    assert proc.returncode == 2, proc.stderr
    assert message in proc.stderr
    assert "Traceback" not in proc.stderr


def test_port_from_the_environment_is_used_by_http(monkeypatch):
    from mcp_elasticache_ops import server

    seen: dict[str, object] = {}
    monkeypatch.setattr(server.mcp, "run", lambda **kw: seen.update(kw))
    monkeypatch.setenv("MCP_PORT", "8123")
    server.main(["--transport", "http"])
    assert seen["port"] == 8123
