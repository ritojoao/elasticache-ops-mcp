"""keyspace_sample keeps the raw key name for every command it sends, so a key that is not UTF-8 is still measured."""

import pytest
import redis

from mcp_elasticache_ops import dataplane

from .fakes import FakeRedis

RAW = b"bin:\xff\xfe"


def _info():
    return {"used_memory": 100, "maxmemory": 1000, "maxmemory_policy": "allkeys-lru"}


def test_non_utf8_key_is_sent_back_as_the_same_bytes_and_shown_escaped():
    r = FakeRedis(infos={"memory": _info()}, data={RAW: ("string", 5176, -1, 5000), b"plain": ("string", 56, -1, 1)})
    out = dataplane.keyspace_sample(r, sample_size=100)
    row = next(k for k in out["big_keys_by_bytes"] if k["key"].startswith("bin:"))
    assert row["key"] == "bin:\\xff\\xfe"
    assert row["type"] == "string" and row["bytes"] == 5176
    assert any(cmd[-1] == RAW for cmd in r.sent), "the raw name must reach the server"
    assert not any(cmd[-1] == "bin:\\xff\\xfe" for cmd in r.sent), "the escaped label is not a key"


def test_scan_asks_for_undecoded_names():
    seen = {}

    class Spy(FakeRedis):
        def scan(self, cursor=0, match=None, count=10, **options):
            seen.update(options)
            return super().scan(cursor, match, count)

    dataplane.keyspace_sample(Spy(infos={"memory": _info()}, data={b"a": ("string", 1, -1, 1)}), sample_size=10)
    assert seen.get("NEVER_DECODE") is True


@pytest.mark.integration
def test_non_utf8_key_on_a_real_engine(safe, redis_url):
    admin = redis.Redis.from_url(redis_url, decode_responses=False)
    admin.set(b"nonutf8:\xff\xfe", "v" * 5000)
    try:
        out = dataplane.keyspace_sample(safe, sample_size=10_000, match="nonutf8:*")
    finally:
        admin.delete(b"nonutf8:\xff\xfe")
        admin.close()
    (row,) = out["big_keys_by_bytes"]
    assert row["key"] == "nonutf8:\\xff\\xfe"
    assert row["type"] == "string" and row["bytes"] > 5000
    assert row["ttl_ms"] == -1
