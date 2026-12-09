"""SafePipeline recovers once from the first-command handshake failures that SafeRedis.execute_command handles."""

import pytest
import redis
from redis.client import Pipeline

from mcp_elasticache_ops.safe_client import ReadOnlyViolation, SafePipeline, SafeRedis

NO_HELLO = redis.exceptions.ResponseError("unknown command `HELLO`, with args beginning with: `3`, ")
NO_SETNAME = redis.exceptions.NoPermissionError("User ro has no permissions to run the 'client|setname' command")


class Fake:
    """Stands in for redis-py's Pipeline.execute: fails with the queued errors, then answers. Empties the stack."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.stacks = []

    def __call__(self, pipe, raise_on_error=True):
        self.stacks.append([args for args, _ in pipe.command_stack])
        pipe.command_stack = []
        if self.errors:
            raise self.errors.pop(0)
        return [b"none", 0]


def _client(**kwargs):
    return SafeRedis(host="127.0.0.1", port=1, client_name="x", **kwargs)


def _queued(client):
    pipe = client.pipeline()
    pipe.type("k")
    pipe.dbsize()
    return pipe


def test_hello_failure_switches_to_resp2_and_retries_with_the_same_commands(monkeypatch):
    fake = Fake([NO_HELLO])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    client = _client()
    assert _queued(client).execute() == [b"none", 0]
    assert client.connection_pool.connection_kwargs["protocol"] == 2
    assert len(fake.stacks) == 2 and fake.stacks[0] == fake.stacks[1] == [("TYPE", "k"), ("DBSIZE",)]


def test_setname_failure_drops_the_client_name_and_retries(monkeypatch):
    fake = Fake([NO_SETNAME])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    client = _client()
    assert _queued(client).execute() == [b"none", 0]
    assert client.connection_pool.connection_kwargs["client_name"] is None
    assert len(fake.stacks) == 2


def test_retry_is_bounded_to_one(monkeypatch):
    fake = Fake([NO_HELLO, NO_HELLO, NO_HELLO])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    with pytest.raises(redis.exceptions.ResponseError, match="HELLO"):
        _queued(_client()).execute()
    assert len(fake.stacks) == 2


def test_a_genuine_error_is_raised_without_retry(monkeypatch):
    fake = Fake([redis.exceptions.ResponseError("WRONGTYPE Operation against a key")])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    client = _client()
    with pytest.raises(redis.exceptions.ResponseError, match="WRONGTYPE"):
        _queued(client).execute()
    assert len(fake.stacks) == 1
    assert client.connection_pool.connection_kwargs["client_name"] == "x"


def test_a_genuine_permission_error_keeps_the_client_name(monkeypatch):
    fake = Fake([redis.exceptions.NoPermissionError("User ro has no permissions to run the 'dbsize' command")])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    client = _client()
    with pytest.raises(redis.exceptions.NoPermissionError):
        _queued(client).execute()
    assert len(fake.stacks) == 1 and client.connection_pool.connection_kwargs["client_name"] == "x"


def test_a_pipeline_built_without_an_owner_does_not_retry(monkeypatch):
    fake = Fake([NO_HELLO])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    client = _client()
    pipe = SafePipeline(client.connection_pool, client.response_callbacks, False, None)
    pipe.type("k")
    with pytest.raises(redis.exceptions.ResponseError):
        pipe.execute()
    assert len(fake.stacks) == 1


def test_the_guard_runs_before_anything_is_sent(monkeypatch):
    fake = Fake([])
    monkeypatch.setattr(Pipeline, "execute", lambda *a, **k: fake(*a, **k))
    pipe = _client().pipeline()
    pipe.command_stack.append((("SET", "k", "v"), {}))
    with pytest.raises(ReadOnlyViolation):
        pipe.execute()
    assert fake.stacks == []


def test_transactions_stay_refused():
    client = _client()
    with pytest.raises(ReadOnlyViolation):
        client.pipeline(transaction=True)
    with pytest.raises(ReadOnlyViolation):
        client.pipeline().multi()
