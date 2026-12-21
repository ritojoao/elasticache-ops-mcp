"""A user without ``+client|setname`` (a normal read-only ElastiCache RBAC user) must still be diagnosed.

redis-py sends ``CLIENT SETNAME`` on every new connection when ``client_name`` is set. A user that may not
run it got ``NOPERM`` on its first command, so every ``node_*`` tool failed or reported every section
unavailable, although INFO, SLOWLOG and the rest were allowed.
"""

import socket
import threading

import pytest
import redis

from mcp_elasticache_ops import connection, dataplane
from mcp_elasticache_ops.config import DataPlaneConfig
from mcp_elasticache_ops.safe_client import SafeRedis

INFO = b"# Server\r\nredis_version:7.4.0\r\nredis_mode:standalone\r\nrole:master\r\nuptime_in_seconds:10\r\n"
HELLO_REPLY = (
    b"%7\r\n+server\r\n+redis\r\n+version\r\n+7.4.0\r\n+proto\r\n:3\r\n+id\r\n:1\r\n"
    b"+mode\r\n+standalone\r\n+role\r\n+master\r\n+modules\r\n*0\r\n"
)
NOPERM = b"-NOPERM User ro has no permissions to run the 'client|setname' command\r\n"


def _read_command(conn: socket.socket) -> list[bytes] | None:
    f = conn.makefile("rb")
    head = f.readline()
    if not head:
        return None
    args = []
    for _ in range(int(head[1:])):
        size = int(f.readline()[1:])
        args.append(f.read(size))
        f.read(2)
    return args


@pytest.fixture()
def restricted_server():
    """A RESP3 server whose only user may not run CLIENT SETNAME; every other command used here is allowed."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    seen: list[tuple[bytes, ...]] = []

    def handle(conn: socket.socket) -> None:
        with conn:
            while (args := _read_command(conn)) is not None:
                seen.append(tuple(a.upper() for a in args[:2]))
                name = args[0].upper()
                if name == b"HELLO":
                    conn.sendall(HELLO_REPLY)
                elif name == b"CLIENT" and args[1].upper() == b"SETNAME":
                    conn.sendall(NOPERM)
                elif name == b"CLIENT":
                    conn.sendall(b"+OK\r\n")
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


def _client(port: int) -> SafeRedis:
    cfg = DataPlaneConfig(host="127.0.0.1", port=port, tls=False, socket_timeout=2)
    return connection.build_client(cfg)


def test_the_client_connects_without_a_name_when_setname_is_denied(restricted_server):
    port, seen = restricted_server
    client = _client(port)
    assert client.ping() is True
    assert client.info()["redis_version"] == "7.4.0"
    assert client.connection_pool.connection_kwargs["client_name"] is None
    setnames = [c for c in seen if c == (b"CLIENT", b"SETNAME")]
    assert len(setnames) == 1, "the name is tried once, then given up for the life of the client"


def test_a_node_tool_reads_through_a_user_that_cannot_set_the_name(restricted_server):
    port, _ = restricted_server
    assert dataplane.server_info(_client(port), "server")["info"]["redis_version"] == "7.4.0"


def test_other_errors_are_not_swallowed(restricted_server):
    port, _ = restricted_server
    client = _client(port)
    with pytest.raises(redis.exceptions.ResponseError, match="no such thing"):
        client.execute_command("TIME")


def test_the_name_is_still_sent_when_the_user_may_set_it(monkeypatch):
    """No fallback state on a normal client: the name stays in the connection settings."""
    cfg = DataPlaneConfig(host="127.0.0.1", port=1, tls=False)
    client = connection.build_client(cfg)
    assert client.connection_pool.connection_kwargs["client_name"] == "mcp-elasticache-ops"


@pytest.mark.parametrize(
    ("message", "dropped"),
    [
        ("User ro has no permissions to run the 'client|setname' command", True),
        ("this user has no permissions to run the 'client' command or its subcommand", True),  # Redis 6.x
        ("User ro has no permissions to run the 'info' command", False),
        ("User ro has no permissions to run the 'client|list' command", False),
    ],
)
def test_only_a_denied_client_command_drops_the_name(message, dropped):
    client = _client(1)
    assert client._drop_client_name(redis.exceptions.NoPermissionError(message)) is dropped
    assert (client.connection_pool.connection_kwargs["client_name"] is None) is dropped


def test_the_handshake_sends_no_client_setinfo(restricted_server):
    """CLIENT SETINFO is denied to a read-only user and lands in ACL LOG on every new connection.

    node_acl_log then counted the server's own handshake as denied commands and raised an "ACL spike" warning.
    """
    port, seen = restricted_server
    client = _client(port)
    assert client.ping() is True
    assert (b"CLIENT", b"SETINFO") not in seen
