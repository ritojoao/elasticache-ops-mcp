"""cluster_pubsub must not report a shard that refused its PUBSUB commands as a clean "ok"."""

from mcp_elasticache_ops import dataplane
from tests.fakes import FakeRedis
from tests.test_dataplane_unit import _fan_factory, _mem_info, _pubsub_fake, _seed

REFUSED = "10.0.0.2:6379"


def _run(refused):
    clients = {
        "10.0.0.1:6379": _pubsub_fake(channels={"a": 1}, patterns=3),
        REFUSED: refused,
        "10.0.0.3:6379": _pubsub_fake(channels={"b": 1}, patterns=2),
    }
    factory, opened = _fan_factory(clients)
    out = dataplane.cluster_pubsub(_seed(), factory, top=5)
    assert all(c.closed for c in opened)
    return out


def test_refused_shard_is_partial_and_out_of_skew():
    out = _run(FakeRedis(infos={"memory": _mem_info()}))  # every PUBSUB command refused
    assert out["partial"] is True
    assert (out["shards_ok"], out["shards_partial"]) == (2, 1)
    assert [(n["node"], n["status"]) for n in out["partial_nodes"]] == [(REFUSED, "partial")]
    assert "PUBSUB CHANNELS: unavailable" in out["partial_nodes"][0]["reason"]
    assert out["per_shard"][REFUSED]["status"] == "partial"
    refused_findings = [f for f in out["findings"] if f.get("shard") == REFUSED]
    assert [f["severity"] for f in refused_findings] == ["warning"]
    assert not any("skew" in f["message"] for f in out["findings"])
    assert out["pattern_subscriptions"] == 5


def test_healthy_cluster_stays_ok():
    out = _run(_pubsub_fake(channels={"c": 1}, patterns=2))
    assert out["partial"] is False and out["partial_nodes"] == [] and out["shards_partial"] == 0
