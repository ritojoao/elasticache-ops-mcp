"""users() and user_groups() flag partial results when the companion list call fails."""

import pytest
from botocore.exceptions import ClientError

from mcp_elasticache_ops.config import ControlPlaneConfig
from mcp_elasticache_ops.controlplane import ControlPlane

USER = {
    "UserId": "u1",
    "UserName": "u1",
    "Status": "active",
    "Engine": "redis",
    "AccessString": "on ~* +@all",
    "Authentication": {"Type": "password", "PasswordCount": 1},
    "UserGroupIds": [],
}
GROUP = {"UserGroupId": "g1", "Status": "active", "Engine": "redis", "UserIds": ["u1"], "ReplicationGroups": ["rg"]}


class FakeClient:
    def __init__(self, deny: set[str]):
        self.deny = deny

    def _call(self, op, key, item):
        if op in self.deny:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, op)
        return {key: [item]}

    def describe_users(self, **kwargs):
        return self._call("describe_users", "Users", USER)

    def describe_user_groups(self, **kwargs):
        return self._call("describe_user_groups", "UserGroups", GROUP)


class FakeSession:
    def __init__(self, deny: set[str]):
        self.deny = deny

    def client(self, *args, **kwargs):
        return FakeClient(self.deny)


def plane(deny: set[str]) -> ControlPlane:
    return ControlPlane(ControlPlaneConfig.from_env(), session_factory=lambda: FakeSession(deny))


@pytest.fixture(autouse=True)
def fake_env(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def test_users_ok_has_no_partial():
    out = plane(set()).users()
    assert "partial" not in out
    assert "notes" not in out


def test_users_partial_when_groups_denied():
    ok = plane(set()).users()
    out = plane({"describe_user_groups"}).users()
    assert out["partial"] is True
    assert out["notes"] == ["user groups unavailable: its findings are skipped"]
    assert out["count"] == 1
    assert 0 < len(out["findings"]) < len(ok["findings"])


def test_user_groups_ok_has_no_partial():
    out = plane(set()).user_groups()
    assert "partial" not in out
    assert "notes" not in out


def test_user_groups_partial_when_users_denied():
    out = plane({"describe_users"}).user_groups()
    assert out["partial"] is True
    assert out["notes"] == ["users unavailable: its findings are skipped"]
    assert out["count"] == 1
