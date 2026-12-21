"""Tests for the append-only movement ledger."""

import datetime as dt

import pytest

from fleet_agent.ceiling.ledger import Ledger, args_sha256


def test_append_assigns_increasing_seq(tmp_path):
    led = Ledger(tmp_path / "l" / "m.jsonl")
    assert [led.append("call_admitted", tool="a") for _ in range(3)] == [1, 2, 3]
    entry = led.read_since(0)[0][0]
    assert entry["recorded_at"].endswith("+00:00")


def test_append_rejects_unknown_kind(tmp_path):
    with pytest.raises(ValueError):
        Ledger(tmp_path / "m.jsonl").append("bogus")


@pytest.mark.parametrize("name", ["args", "arguments"])
def test_append_rejects_args_field(tmp_path, name):
    with pytest.raises(ValueError):
        Ledger(tmp_path / "m.jsonl").append("call_admitted", **{name: {"a": 1}})


def test_seq_recovered_after_restart(tmp_path):
    p = tmp_path / "m.jsonl"
    led = Ledger(p)
    led.append("call_admitted")
    led.append("call_result")
    assert Ledger(p).append("call_refused") == 3


def test_truncated_last_line_is_skipped(tmp_path):
    p = tmp_path / "m.jsonl"
    led = Ledger(p)
    led.append("call_admitted")
    led.append("call_result")
    with p.open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 3, "ki')
    led2 = Ledger(p)
    assert led2.last_seq == 2
    assert led2.append("call_refused") == 3
    entries, last = led2.read_since(0)
    assert last == 3
    assert [e["seq"] for e in entries] == [1, 2, 3]


def test_read_since_and_last_seq(tmp_path):
    led = Ledger(tmp_path / "m.jsonl")
    for _ in range(5):
        led.append("call_admitted")
    entries, last = led.read_since(3)
    assert [e["seq"] for e in entries] == [4, 5]
    assert last == 5 == led.last_seq
    assert [e["seq"] for e in led.read_since(None, limit=2)[0]] == [4, 5]


def test_none_values_dropped(tmp_path):
    led = Ledger(tmp_path / "m.jsonl")
    led.append("call_admitted", tool="t", reason=None)
    assert "reason" not in led.read_since(0)[0][0]


def test_args_sha256_stable_and_tolerant():
    assert args_sha256({"a": 1, "b": 2}) == args_sha256({"b": 2, "a": 1})
    assert args_sha256({"when": dt.datetime(2026, 1, 1)})
