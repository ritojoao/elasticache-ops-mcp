"""Bearer-token check for the HTTP transport.

The stdio transport is reached only by the process that spawned the server. Over HTTP anyone who can reach the port
can call every tool, and the AWS tools run with the server's credentials, so a non-loopback bind needs a token.
"""

from __future__ import annotations

import hmac
import ipaddress

from fastmcp.server.auth import AccessToken, TokenVerifier


class StaticBearerToken(TokenVerifier):
    """Accept exactly one bearer token, compared in constant time."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token.encode("utf-8")

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode("utf-8"), self._token):
            return None
        return AccessToken(token=token, client_id="mcp-elasticache-ops", scopes=[])


def is_loopback(host: str) -> bool:
    """True for addresses only this machine can reach: ``localhost``, 127.0.0.0/8 and ``::1``."""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        return False  # a hostname or a wildcard such as 0.0.0.0 resolves beyond this machine
