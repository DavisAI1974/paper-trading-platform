"""Ticket 41: a session can be given its source of messages. No tape file is opened here; the messages are plumbing
(idle markers the session consumes and returns nothing for), not market data. The session's own checks of git state
are stood in for, as the check cannot commit the platform it runs from."""
import datetime as dt
import inspect
import subprocess

import pytest

from paper_platform import session as session_module
from paper_platform.session import Session


def _git(root, *args):
    if args[:2] == ("remote", "get-url"):
        return "https://github.com/DavisAI1974/markets-data"
    if args[0] == "rev-parse":
        return "0" * 40
    return ""


class Source:
    sources = [dict(rows="a stand-in source", reference="none")]

    def __init__(self):
        self.taken = 0

    def messages(self):
        while True:
            self.taken += 1
            yield dict(idle=True)


def make(tmp_path, monkeypatch, **extra):
    monkeypatch.setattr(session_module, "git", _git)
    return Session(tmp_path, dt.date(2023, 10, 2), message_budget=10, output_budget=10, **extra)


def test_a_session_given_a_source_takes_its_messages_from_it(tmp_path, monkeypatch):
    source = Source()
    s = make(tmp_path, monkeypatch, source=source)
    assert s.feed is source and source.taken == 0
    s.step(s.cursor)
    s.step(s.cursor)
    assert source.taken == 2
    assert s.initial["inputs"] == Source.sources and s.initial["manifest_sha256"] is None
    assert s.initial["causal_check"]["status"] == "not run: a source of messages was given"


def test_the_clock_stop_is_lifted_by_its_own_setting_and_stands_by_default(tmp_path, monkeypatch):
    lifted = make(tmp_path / "a", monkeypatch, source=Source(), no_clock_stop=True)
    assert lifted.deadline == float("inf") and lifted.initial["constants"]["clock_stop_lifted"] is True
    stands = make(tmp_path / "b", monkeypatch, source=Source())
    assert stands.deadline < float("inf") and "clock_stop_lifted" not in stands.initial["constants"]


def test_the_defaults_are_the_same_as_before():
    p = inspect.signature(Session.__init__).parameters
    assert p["source"].default is None and p["no_clock_stop"].default is False
