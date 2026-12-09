"""Failover correlation must include the 300 s metric bucket that contains the event."""

from __future__ import annotations

import datetime as dt

import pytest

from mcp_elasticache_ops.controlplane import triage, triage_events
from mcp_elasticache_ops.controlplane.triage_events import METRIC_PERIOD_SECONDS, _failover_findings
from tests.test_controlplane_findings import Fake, metric_result, plane, rg

NOW = dt.datetime(2026, 11, 12, 12, 0, tzinfo=dt.UTC)
MSG = "Failover from primary node rg1-001 to replica node rg1-002 completed"


def _event(minutes_ago: float, naive: bool = False) -> list[dict]:
    when = NOW - dt.timedelta(minutes=minutes_ago)
    if naive:
        when = when.replace(tzinfo=None)
    return [{"Date": when, "Message": MSG, "SourceIdentifier": "rg1"}]


def _series(metric: str, minutes_ago: list[float], values: list[float], naive: bool = False) -> dict:
    stamps = []
    for m in minutes_ago:
        t = NOW - dt.timedelta(minutes=m)
        stamps.append(t.replace(tzinfo=None).isoformat() if naive else t.isoformat())
    return {"rg1-002": {metric: {"timestamps": stamps, "values": values}}}


def _run(events: list[dict], series: dict) -> str:
    out = _failover_findings(events, NOW, series, "rg1", 6)
    assert len(out) == 1
    return out[0]["message"]


def test_lag_in_event_bucket_is_reported():
    # Event at 11:03 falls in the bucket that starts at 11:00.
    msg = _run(_event(57), _series("ReplicationLag", [60], [40.0]))
    assert "ReplicationLag peaked at 40.0s" in msg
    assert "no ReplicationLag or CurrConnections impact visible" not in msg


def test_lag_in_event_bucket_with_naive_datetimes():
    msg = _run(_event(57, naive=True), _series("ReplicationLag", [60], [40.0], naive=True))
    assert "ReplicationLag peaked at 40.0s" in msg


def test_lag_in_previous_bucket_is_not_counted():
    # Bucket 10:55-11:00 ended before the event at 11:03.
    msg = _run(_event(57), _series("ReplicationLag", [65], [40.0]))
    assert "no ReplicationLag or CurrConnections impact visible" in msg


def test_lag_bucket_starting_exactly_at_event_is_counted():
    msg = _run(_event(60), _series("ReplicationLag", [60], [40.0]))
    assert "ReplicationLag peaked at 40.0s 0 min after the event" in msg


def test_lag_bucket_one_period_before_event_is_not_counted():
    # Bucket 10:55-11:00 does not contain an event at exactly 11:00.
    msg = _run(_event(60), _series("ReplicationLag", [65], [40.0]))
    assert "no ReplicationLag or CurrConnections impact visible" in msg


def test_connection_drop_in_event_bucket_is_reported():
    # Baseline 100 connections before 11:00, drop to 10 in the 11:00 bucket that holds the event at 11:03.
    series = _series("CurrConnections", [75, 70, 65, 60], [100.0, 100.0, 100.0, 10.0])
    msg = _run(_event(57), series)
    assert "CurrConnections dropped 90%" in msg


def test_event_bucket_is_not_used_as_baseline():
    # The bucket holding the event is mixed, so it must not feed the baseline.
    series = _series("CurrConnections", [60], [10.0])
    msg = _run(_event(57), series)
    assert "no ReplicationLag or CurrConnections impact visible" in msg


def _periods(call) -> set[int]:
    ec = Fake(
        {
            "describe_replication_groups": {"ReplicationGroups": [rg()]},
            "describe_serverless_caches": {
                "ServerlessCaches": [{"ServerlessCacheName": "sc", "Status": "available", "Engine": "valkey"}]
            },
        }
    )
    cw = Fake({"get_metric_data": metric_result({})})
    call(plane(ec, cw))
    queries = [q for name, kw in cw.calls if name == "get_metric_data" for q in kw["MetricDataQueries"]]
    assert queries
    return {q["MetricStat"]["Period"] for q in queries}


@pytest.mark.parametrize("tool", ["triage", "serverless_triage"])
def test_triage_metric_period_is_the_failover_bucket_period(tool, monkeypatch):
    def call(cp):
        return getattr(cp, tool)("prod" if tool == "triage" else "sc")

    assert _periods(call) == {METRIC_PERIOD_SECONDS}
    # Call sites read the constant at call time, so changing it moves the query and the bucket together.
    monkeypatch.setattr(triage, "METRIC_PERIOD_SECONDS", 600)
    monkeypatch.setattr(triage_events, "METRIC_PERIOD_SECONDS", 600)
    assert _periods(call) == {600}
