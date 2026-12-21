"""The README promises that an invalid value stops startup with a clear error, for every transport."""

import os
import subprocess
import sys

import pytest


def _start(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    # stdin is closed: a server that did start serves nothing and exits 0, so only a refusal gives a non-zero code.
    return subprocess.run(
        [sys.executable, "-I", "-m", "mcp_elasticache_ops", *args],
        env={"PATH": os.environ.get("PATH", ""), **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"ELASTICACHE_PORT": "abc"}, "ELASTICACHE_PORT must be an integer"),
        ({"ELASTICACHE_TLS_CA_FILE": "/nonexistent/ca.pem"}, "ELASTICACHE_TLS_CA_FILE does not exist"),
        ({"ELASTICACHE_TIMEOUT": "0"}, "ELASTICACHE_TIMEOUT must be greater than 0"),
        ({"ELASTICACHE_PASSWORD_FILE": "/nonexistent/pw"}, "ELASTICACHE_PASSWORD_FILE"),
        ({"ELASTICACHE_USE_IAM_AUTH": "true"}, "ELASTICACHE_USE_IAM_AUTH requires ELASTICACHE_TLS"),
        (
            {"ELASTICACHE_HOST": "rediss://app:S3cr3t@my-rg.cache.amazonaws.com:6379/0"},
            "ELASTICACHE_HOST must be a host name",
        ),
        ({"MEMCACHED_NODES": "not-a-node"}, "MEMCACHED_NODES entries must be host:port"),
        ({"ELASTICACHE_REGIONS": "mars-1"}, "ELASTICACHE_REGIONS entries must be AWS region names"),
        ({"AWS_MAX_ATTEMPTS": "99"}, "AWS_MAX_ATTEMPTS must be between"),
        ({"MCP_MAX_OUTPUT_CHARS": "5"}, "MCP_MAX_OUTPUT_CHARS must be between"),
    ],
)
@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_invalid_env_stops_startup(env, message, transport):
    proc = _start(env, "--transport", transport, "--port", "1")
    assert proc.returncode == 2, proc.stderr
    assert message in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "S3cr3t" not in proc.stderr + proc.stdout


def test_valid_env_still_starts():
    proc = _start({"ELASTICACHE_PORT": "6380", "ELASTICACHE_TIMEOUT": "2"}, "--transport", "stdio")
    assert proc.returncode == 0, proc.stderr
