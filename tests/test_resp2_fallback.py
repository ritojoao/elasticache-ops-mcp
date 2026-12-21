"""Engines without ``HELLO`` (Redis 5.x, still offered by ElastiCache) must work: redis-py 8 opens RESP3."""

import socket
import threading
from typing import BinaryIO

import pytest
import redis

from mcp_elasticache_ops import dataplane
from mcp_elasticache_ops.safe_client import SafeRedis

INFO = b"# Server\r\nredis_version:5.0.6\r\nredis_mode:standalone\r\nrole:master\r\nuptime_in_seconds:10\r\n"


def _read_command(f: BinaryIO) -> list[bytes] | None:
    """One RESP array of bulk strings; None when the client closed."""
    head = f.readline()
    if not head:
        return None
    n = int(head[1:])
    args = []
    for _ in range(n):
        size = int(f.readline()[1:])
        args.append(f.read(size))
        f.read(2)
    return args


@pytest.fixture()
def redis5():
    """A server that speaks RESP2 only and answers HELLO the way Redis 5 does."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    seen: list[bytes] = []

    def handle(conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as f:  # one reader per connection: the client pipelines commands
            while (args := _read_command(f)) is not None:
                name = args[0].upper()
                seen.append(name)
                if name == b"HELLO":
                    conn.sendall(b"-ERR unknown command `HELLO`, with args beginning with: `3`, \r\n")
                elif name == b"PING":
                    conn.sendall(b"+PONG\r\n")
                elif name == b"INFO":
                    conn.sendall(b"$%d\r\n%s\r\n" % (len(INFO), INFO))
                else:
                    conn.sendall(b"-ERR no such thing\r\n")

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield srv.getsockname()[1], seen
    srv.close()


def test_a_client_falls_back_to_resp2_when_hello_is_unknown(redis5):
    port, seen = redis5
    client = SafeRedis(host="127.0.0.1", port=port, decode_responses=True, socket_timeout=2)
    assert client.ping() is True
    assert client.info()["redis_version"] == "5.0.6"
    assert client.connection_pool.connection_kwargs["protocol"] == 2
    assert seen.count(b"HELLO") == 1, "RESP3 is tried once, then the client stays on RESP2"


def test_node_info_and_health_work_on_an_engine_without_hello(redis5):
    port, _ = redis5
    client = SafeRedis(host="127.0.0.1", port=port, decode_responses=True, socket_timeout=2)
    assert dataplane.server_info(client, "server")["info"]["redis_version"] == "5.0.6"


def test_other_errors_are_not_swallowed(redis5):
    port, _ = redis5
    client = SafeRedis(host="127.0.0.1", port=port, decode_responses=True, socket_timeout=2)
    with pytest.raises(redis.exceptions.ResponseError, match="no such thing"):
        client.execute_command("TIME")


def test_a_client_made_from_a_url_falls_back_too(redis5):
    port, _ = redis5
    client = SafeRedis.from_url(f"redis://127.0.0.1:{port}/0", decode_responses=True, socket_timeout=2)
    assert client.info()["redis_version"] == "5.0.6"


def test_later_connections_stay_on_resp2(redis5):
    port, seen = redis5
    client = SafeRedis(host="127.0.0.1", port=port, decode_responses=True, socket_timeout=2)
    assert client.ping() is True
    client.connection_pool.disconnect()
    client.connection_pool.reset()  # the next command builds a new connection object
    assert client.ping() is True
    assert seen.count(b"HELLO") == 1, "a new connection must not try RESP3 again"
