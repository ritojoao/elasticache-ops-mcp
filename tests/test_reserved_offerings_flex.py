"""aws_reserved_offerings applies the same size flexibility as aws_reserved_nodes."""

import datetime as dt

import boto3
import pytest
from botocore.stub import Stubber

from mcp_elasticache_ops.config import ControlPlaneConfig
from mcp_elasticache_ops.controlplane import ControlPlane

REGION = "us-east-1"
NOW = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
YEAR = 365 * 24 * 3600


@pytest.fixture(autouse=True)
def fake_aws_env(monkeypatch, tmp_path):
    for var in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture()
def aws():
    ec = boto3.client("elasticache", region_name=REGION)

    class Session:
        def client(self, service, region_name=None, config=None):
            return ec

    cp = ControlPlane(ControlPlaneConfig(region=REGION), session_factory=Session, clock=lambda: NOW)
    with Stubber(ec) as stub:
        yield cp, stub
        stub.assert_no_pending_responses()


def _reservation(rid, node_type, product, count):
    return {
        "ReservedCacheNodeId": rid,
        "CacheNodeType": node_type,
        "ProductDescription": product,
        "CacheNodeCount": count,
        "State": "active",
        "StartTime": NOW - dt.timedelta(days=60),
        "Duration": YEAR,
    }


def _cc(cid, node_type, engine, n=1):
    return {"CacheClusterId": cid, "CacheNodeType": node_type, "Engine": engine, "NumCacheNodes": n}


def _run(aws, node_type, engine, clusters, reservations):
    cp, ec = aws
    offering = {
        "ReservedCacheNodesOfferingId": "o1",
        "CacheNodeType": node_type,
        "Duration": YEAR,
        "FixedPrice": 100.0,
        "UsagePrice": 0.0,
        "ProductDescription": engine,
        "OfferingType": "All Upfront",
        "RecurringCharges": [],
    }
    ec.add_response(
        "describe_reserved_cache_nodes_offerings",
        {"ReservedCacheNodesOfferings": [offering]},
        {"CacheNodeType": node_type, "ProductDescription": engine},
    )
    ec.add_response("describe_cache_clusters", {"CacheClusters": clusters}, {})
    ec.add_response("describe_reserved_cache_nodes", {"ReservedCacheNodes": reservations}, {})
    return cp.reserved_offerings(node_type, engine)


def test_larger_reservation_covers_smaller_running_nodes(aws):
    out = _run(
        aws,
        "cache.r7g.xlarge",
        "redis",
        [_cc("c1", "cache.r7g.xlarge", "redis", 2)],
        [_reservation("r1", "cache.r7g.2xlarge", "redis", 1)],
    )
    assert out["uncovered_nodes"] == 0
    assert out["findings"] == []


def test_partial_flex_coverage_leaves_remainder_uncovered(aws):
    out = _run(
        aws,
        "cache.r7g.xlarge",
        "redis",
        [_cc("c1", "cache.r7g.xlarge", "redis", 3)],
        [_reservation("r1", "cache.r7g.2xlarge", "redis", 1)],
    )
    assert out["uncovered_nodes"] == 1
    assert len(out["findings"]) == 1


def test_other_family_or_engine_still_uncovered(aws):
    out = _run(
        aws,
        "cache.r7g.xlarge",
        "redis",
        [_cc("c1", "cache.r7g.xlarge", "redis", 2), _cc("c2", "cache.r7g.xlarge", "memcached", 5)],
        [_reservation("r1", "cache.m7g.2xlarge", "redis", 1)],
    )
    assert out["uncovered_nodes"] == 2
