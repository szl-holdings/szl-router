"""Offline tests: a route-receipt emit skipped because SZL_RECEIPT_SINK is unset
must be visible (counted, logged once) and must never contact the documented
fallback URL (ADR-0020, OP-05).

No real network: urllib.request.urlopen and threading.Thread are replaced with
recorders, so any attempt to send would be observed without a socket.
"""
from __future__ import annotations

import io
import sys
import threading
import urllib.request

import pytest

from szl_router import core


@pytest.fixture
def fresh_counter(monkeypatch):
    monkeypatch.setattr(core, "_RECEIPT_SINK_UNSET_COUNT", 0)
    monkeypatch.setattr(core, "_RECEIPT_SINK_UNSET_LOGGED", False)


@pytest.fixture
def no_network(monkeypatch):
    calls: list[str] = []

    def _urlopen(req, *args, **kwargs):
        calls.append(getattr(req, "full_url", str(req)))
        raise AssertionError("network must not be used in this test")

    class _NoThread:
        def __init__(self, *args, **kwargs):
            calls.append("thread")

        def start(self):
            calls.append("thread-start")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(threading, "Thread", _NoThread)
    return calls


def _emit():
    core._emit_route_receipt(model="szl-fast", decision="served",
                             provenance=None, attempts=[])


def test_unset_sink_is_counted_and_logged_once(monkeypatch, capsys, fresh_counter, no_network):
    monkeypatch.delenv("SZL_RECEIPT_SINK", raising=False)
    _emit()
    _emit()
    _emit()
    assert core.receipt_sink_unset_count() == 3
    err = capsys.readouterr().err
    assert err.count("SZL_RECEIPT_SINK unset") == 1
    assert "NOT_CONFIGURED" in err
    assert no_network == [], "unset sink must not send or start a sender thread"


def test_empty_sink_counts_as_unset(monkeypatch, fresh_counter, no_network):
    monkeypatch.setenv("SZL_RECEIPT_SINK", "")
    _emit()
    assert core.receipt_sink_unset_count() == 1
    assert no_network == []


def test_configured_sink_is_not_counted_as_unset(monkeypatch, fresh_counter, no_network):
    monkeypatch.setenv("SZL_RECEIPT_SINK", "http://127.0.0.1:9")
    _emit()
    assert core.receipt_sink_unset_count() == 0
    # The configured path starts its daemon sender thread (recorded, not run).
    assert "thread" in no_network
    assert not any(core._RECEIPT_SINK_FALLBACK in c for c in no_network)


def test_fallback_url_is_never_contacted_when_unset(monkeypatch, fresh_counter, no_network):
    monkeypatch.delenv("SZL_RECEIPT_SINK", raising=False)
    _emit()
    assert not any(core._RECEIPT_SINK_FALLBACK in c for c in no_network)
