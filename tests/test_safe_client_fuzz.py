"""Property tests for the SafeRedis allowlist: nothing outside READ_ONLY_COMMANDS reaches the connection.

``hypothesis`` is a dev dependency only. Every test runs (0 skipped); the model of "reached the connection" is the
parent ``redis.Redis`` / ``Pipeline`` method that SafeRedis calls after ``check`` passes.
"""

from __future__ import annotations

import contextlib
from unittest import mock

import pytest
import redis
from hypothesis import example, given, settings
from hypothesis import strategies as st
from redis.client import Pipeline

from mcp_elasticache_ops.safe_client import (
    CONFIG_GET_PREFIXES,
    FORBIDDEN_COMMANDS,
    MAX_COMMANDLOG_COUNT,
    MAX_HISTOGRAM_COMMANDS,
    MAX_HISTOGRAM_NAME_LEN,
    READ_ONLY_COMMANDS,
    ReadOnlyViolation,
    SafeRedis,
    check,
    command_key,
)

SETTINGS = settings(max_examples=200, deadline=None)

ALLOWED_KEYS = sorted(READ_ONLY_COMMANDS)
BLANKS = st.text(alphabet=" \t\r\n\x00", max_size=3)
TOKEN = st.one_of(
    st.text(max_size=12),
    st.binary(max_size=12),
    st.integers(min_value=-(10**12), max_value=10**12),
    st.floats(allow_nan=True, allow_infinity=True),
    st.none(),
    st.booleans(),
)


def _case(word: str, flips: list[bool]) -> str:
    return "".join(c.upper() if flips[i % len(flips)] else c.lower() for i, c in enumerate(word))


@st.composite
def commands(draw) -> tuple:
    """A command shaped like an allowlisted one (random case, str or bytes, blanks, extra args) or pure noise."""
    if not draw(st.booleans()):
        return tuple(draw(st.lists(TOKEN, max_size=6)))
    key = draw(st.sampled_from(ALLOWED_KEYS + sorted(FORBIDDEN_COMMANDS)))
    flips = draw(st.lists(st.booleans(), min_size=1, max_size=4))
    words = [_case(w, flips) for w in key.split(" ")]
    if draw(st.booleans()):  # "CLUSTER INFO" in one token
        words = [" ".join(words)]
    if draw(st.booleans()):
        words[0] = draw(BLANKS) + words[0]
    as_bytes = draw(st.booleans())
    head = [w.encode() if as_bytes else w for w in words]
    return (*head, *draw(st.lists(TOKEN, max_size=5)))


def _passes(args: tuple) -> bool:
    try:
        check(args)
    except ReadOnlyViolation:
        return False
    return True


@SETTINGS
@given(commands())
def test_check_only_passes_allowlisted_commands(args):
    if _passes(args):
        assert command_key(args) in READ_ONLY_COMMANDS
        assert command_key(args) not in FORBIDDEN_COMMANDS


@SETTINGS
@given(commands())
def test_execute_command_forwards_only_allowlisted_commands(args):
    client = SafeRedis(host="127.0.0.1", port=1)
    sent: list[tuple] = []
    try:
        patched = mock.patch.object(redis.Redis, "execute_command", lambda self, *a, **kw: sent.append(a))
        with patched, contextlib.suppress(ReadOnlyViolation):
            client.execute_command(*args)
    finally:
        client.close()
    if sent:
        assert command_key(sent[0]) in READ_ONLY_COMMANDS
    assert bool(sent) == _passes(args)


@SETTINGS
@given(st.lists(commands(), min_size=1, max_size=4))
def test_pipeline_queues_only_allowlisted_commands(batch):
    client = SafeRedis(host="127.0.0.1", port=1)
    queued: list[tuple] = []
    try:
        with mock.patch.object(Pipeline, "pipeline_execute_command", lambda self, *a, **kw: queued.append(a)):
            pipe = client.pipeline()
            for args in batch:
                with contextlib.suppress(ReadOnlyViolation):
                    pipe.execute_command(*args)
    finally:
        client.close()
    assert all(command_key(a) in READ_ONLY_COMMANDS for a in queued)
    assert len(queued) == sum(_passes(a) for a in batch)


@SETTINGS
@given(st.lists(commands(), min_size=1, max_size=4))
def test_pipeline_execute_rechecks_a_tampered_stack(batch):
    client = SafeRedis(host="127.0.0.1", port=1)
    try:
        pipe = client.pipeline()
        pipe.command_stack.extend((a, {}) for a in batch)  # bypass queueing: execute() must still refuse
        if all(_passes(a) for a in batch):
            return  # nothing to refuse; running it would need a live server
        try:
            pipe.execute()
        except ReadOnlyViolation:
            return
        raise AssertionError("a disallowed command in the stack was not refused")
    finally:
        client.close()


# --------------------------------------------------------------------------- bounded commands


@SETTINGS
@given(st.integers().filter(lambda n: not 1 <= n <= MAX_COMMANDLOG_COUNT), st.sampled_from(["slow", "large-request"]))
def test_commandlog_get_rejects_counts_out_of_range(count, kind):
    assert not _passes(("COMMANDLOG", "GET", count, kind))


@SETTINGS
@given(st.integers(1, MAX_COMMANDLOG_COUNT), st.sampled_from(["slow", "LARGE-REQUEST", "Large-Reply"]))
def test_commandlog_get_accepts_in_range(count, kind):
    assert _passes(("commandlog", "get", count, kind))


@SETTINGS
@given(st.text(max_size=20).filter(lambda t: t.lower() not in ("slow", "large-request", "large-reply")))
def test_commandlog_rejects_unknown_types(kind):
    assert not _passes(("COMMANDLOG", "GET", 10, kind))
    assert not _passes(("COMMANDLOG", "LEN", kind))


@SETTINGS
@given(st.sampled_from(["RESET", "HELP", "reset", "Help"]), st.lists(TOKEN, max_size=3))
def test_commandlog_never_allows_reset_or_help(sub, rest):
    assert not _passes(("COMMANDLOG", sub, *rest))


@SETTINGS
@given(
    st.lists(st.sampled_from(["get", "set", "config|get", "client"]), min_size=MAX_HISTOGRAM_COMMANDS + 1, max_size=40)
)
def test_histogram_rejects_too_many_names(names):
    assert not _passes(("LATENCY", "HISTOGRAM", *names))


def _is_histogram_word(part: str, extra: str = "") -> bool:
    body = part.replace("_", "")
    if extra:
        body = body.replace(extra, "")
    return bool(part) and part.isascii() and part[0].isalpha() and body.isalnum()


def _histogram_name_is_legit(name: str) -> bool:
    """A command word, or ``container|sub`` (the form Redis uses for subcommands, e.g. ``config|get``)."""
    if len(name) > MAX_HISTOGRAM_NAME_LEN:
        return False
    head, sep, sub = name.partition("|")
    if not _is_histogram_word(head):
        return False
    return not sep or _is_histogram_word(sub, extra="-")


@SETTINGS
@example("A|A")  # container|sub filter: read-only on a real server, was rejected by the old oracle
@example("config|get")
@given(st.text(min_size=1, max_size=80).filter(lambda t: not t.isalnum() or len(t) > MAX_HISTOGRAM_NAME_LEN))
def test_histogram_rejects_names_that_are_not_plain_words(name):
    if _histogram_name_is_legit(name):
        return
    assert not _passes(("LATENCY", "HISTOGRAM", name))


@pytest.mark.parametrize("name", ["A|A", "config|get", "client|list", "get", "x" * MAX_HISTOGRAM_NAME_LEN])
def test_histogram_accepts_plain_and_container_sub_names(name):
    assert _passes(("LATENCY", "HISTOGRAM", name))


@pytest.mark.parametrize(
    "name",
    [
        "a|",
        "|a",
        "a||b",
        "a|b|c",
        "a b",
        "a\n",
        "a\x00",
        "a;b",
        "-a",
        "a-b|c",
        "a|b c",
        "x" * (MAX_HISTOGRAM_NAME_LEN + 1),
    ],
)
def test_histogram_rejects_malformed_names(name):
    assert not _passes(("LATENCY", "HISTOGRAM", name))


@SETTINGS
@given(st.lists(TOKEN, min_size=1, max_size=4))
def test_cluster_links_takes_no_arguments(extra):
    assert not _passes(("CLUSTER", "LINKS", *extra))


def _config_get_is_legit(name: str, wild: str) -> bool:
    """A prefix from CONFIG_GET_PREFIXES plus one trailing ``*``. Parameter names are case-insensitive on the server."""
    return wild == "*" and name.lower().startswith(CONFIG_GET_PREFIXES) and not set("*?[]\\") & set(name)


@SETTINGS
@example("LAZYFREE-", "*")  # allowed prefix + trailing *, upper case: read-only on a real server
@example("SET-MAX-", "*")
@example("HASH-MAX-", "*")
@example("requirepass", "*")
@example("masterauth", "*")
@example("", "*")
@example("maxmemory", "**")
@example("slowlog-", "*?")
@given(st.text(min_size=1, max_size=40), st.text(alphabet="*?[]\\", min_size=1, max_size=4))
def test_config_get_rejects_unlisted_or_wildcard_parameters(name, wild):
    if _config_get_is_legit(name, wild):
        assert _passes(("CONFIG", "GET", name + wild))
    else:
        assert not _passes(("CONFIG", "GET", name + wild))


@pytest.mark.parametrize("pattern", ["lazyfree-*", "LAZYFREE-*", "SlowLog-*", "maxmemory*", "slowlog-log-slower-than"])
def test_config_get_accepts_allowed_prefix_with_trailing_star(pattern):
    assert _passes(("CONFIG", "GET", pattern))


@pytest.mark.parametrize(
    "pattern", ["*", "requirepass*", "masterauth", "slowlog-*?", "slowlog-**", "slow*", "*slowlog-", "[a]*"]
)
def test_config_get_rejects_broad_or_secret_patterns(pattern):
    assert not _passes(("CONFIG", "GET", pattern))


def _allowed_subcommands(family: str) -> frozenset[str]:
    """Subcommands of ``family`` that READ_ONLY_COMMANDS allows, derived from the code."""
    prefix = family + " "
    return frozenset(k.split(" ", 1)[1] for k in READ_ONLY_COMMANDS if k.startswith(prefix))


def _first_token_upper(rest: list) -> str | None:
    if not rest:
        return None
    first = rest[0]
    if isinstance(first, bytes):
        return first.decode("utf-8", errors="replace").upper()
    if isinstance(first, str):
        return first.upper()
    return None


BARE_FAMILIES = ("PUBSUB", "ACL", "XINFO", "COMMANDLOG")


@pytest.mark.parametrize("family", BARE_FAMILIES)
def test_bare_family_has_allowed_subcommands(family):
    assert family in FORBIDDEN_COMMANDS
    assert _allowed_subcommands(family), family


@SETTINGS
@given(st.lists(TOKEN, max_size=4))
@example(["channels"])
@example(["whoami"])
@example(["groups"])
@example([b"CHANNELS"])
@example(["get"])
def test_forbidden_commands_never_pass_with_any_arguments(rest):
    first = _first_token_upper(rest)
    for key in sorted(FORBIDDEN_COMMANDS):
        # A bare family name with an allowed subcommand is a legitimate READ_ONLY_COMMANDS entry, not a bypass.
        if " " not in key and first in _allowed_subcommands(key):
            continue
        assert not _passes((*key.split(" "), *rest)), key
        assert not _passes((key, *rest)), key


@SETTINGS
@given(st.lists(TOKEN, max_size=4))
def test_bare_family_refuses_every_first_token_outside_the_allowed_subcommands(rest):
    first = _first_token_upper(rest)
    for family in BARE_FAMILIES:
        allowed = _allowed_subcommands(family)
        if first in allowed:
            continue
        assert not _passes((family, *rest)), family


@pytest.mark.parametrize("family", BARE_FAMILIES)
def test_bare_family_allowed_subcommands_are_recognised_by_the_guard(family):
    for sub in sorted(_allowed_subcommands(family)):
        assert command_key((family, sub)) == f"{family} {sub}"
        assert command_key((family, sub)) in READ_ONLY_COMMANDS
        assert command_key((family.lower(), sub.lower())) == f"{family} {sub}"
        assert _passes((family,)) is False


@pytest.mark.parametrize(
    "args", [("PUBSUB", "CHANNELS"), ("ACL", "WHOAMI"), ("XINFO", "GROUPS", "k"), ("COMMANDLOG", "GET", 1, "slow")]
)
def test_allowed_family_subcommands_pass(args):
    assert _passes(args)


@pytest.mark.parametrize(
    "args",
    [
        ("PUBSUB", "HELP"),
        ("ACL", "LIST"),
        ("XINFO", "STREAM", "k"),
        ("COMMANDLOG", "RESET"),
        ("COMMANDLOG", "RESET", "slow"),
        ("ACL", "LOG", "RESET"),
    ],
)
def test_forbidden_family_subcommands_are_refused(args):
    assert not _passes(args)


@given(count=st.integers(min_value=-(10**12), max_value=10**12))
@SETTINGS
def test_slowlog_get_count_property(count):
    from mcp_elasticache_ops.safe_client import MAX_SLOWLOG_COUNT

    if 1 <= count <= MAX_SLOWLOG_COUNT:
        check(("SLOWLOG", "GET", count))
    else:
        with contextlib.suppress(ReadOnlyViolation):
            check(("SLOWLOG", "GET", count))
            raise AssertionError(f"SLOWLOG GET {count} passed the cap")


@given(n=st.integers(min_value=0, max_value=30_000), width=st.integers(min_value=0, max_value=3))
@SETTINGS
def test_limit_reply_never_exceeds_caps(n, width):
    from mcp_elasticache_ops.safe_client import MAX_REPLY_ITEMS, MAX_REPLY_TEXT_CHARS, limit_reply, reply_truncation

    items = limit_reply([0] * n)
    assert len(items) <= MAX_REPLY_ITEMS
    assert (reply_truncation(items) is not None) == (n > MAX_REPLY_ITEMS)
    text = limit_reply("y" * (MAX_REPLY_TEXT_CHARS + width - 1))
    assert len(text) <= MAX_REPLY_TEXT_CHARS
    assert (reply_truncation(text) is not None) == (width > 1)
