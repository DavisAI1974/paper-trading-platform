"""Tickets 40, 41, 05, P6 and P7: the page draws the stored dipole and exhaustion lines and shows the second decider's answers.

Real journals only: JOURNAL (env PAGE_JOURNAL) is the events.jsonl a first-50-rows chain of Markets wrote to its scratch folder;
KEPT is last time's kept journal (run ea4c1d2e). Both are posted to a relay on a scratch database (no network, no publication).
A check whose journal is not on this machine is a skip that says so."""
import json
import os
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from . import relay
from .api import wire

JOURNAL = Path(os.environ.get("PAGE_JOURNAL", "/nonexistent"))
KEPT = Path("/home/user/out/paper-run-ea4c1d2e/events.jsonl")
DIPOLE = "dipole (60 s), natural gas, from the trade day's sheet"
EXHAUSTION = "exhaustion (20 s), natural gas, from the trade day's sheet"


def _client(tmp_path, monkeypatch):
    view, ingest = secrets.token_urlsafe(), secrets.token_urlsafe()
    monkeypatch.setenv("PAPER_VIEW_PASSWORD", view)
    monkeypatch.setenv("PAPER_RELAY_TOKEN", ingest)
    monkeypatch.setenv("PAPER_RELAY_DB", str(tmp_path / "relay.sqlite"))
    return TestClient(relay.relay()), ("greg", view), {"Authorization": "Bearer " + ingest}


def _post(client, headers, path):
    rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    for r in rows:
        status = dict(run=r["run"], market=r["market"], events=r["sequence"] + 1, status="active")
        assert client.post("/ingest", json=dict(event=wire(r), status=status), headers=headers).status_code == 200
    return rows


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    if not JOURNAL.exists():
        pytest.skip("PAGE_JOURNAL is not set to the events.jsonl of a first-50-rows chain")
    client, auth, headers = _client(tmp_path, monkeypatch)
    return client, auth, _post(client, headers, JOURNAL)


@pytest.fixture
def kept(tmp_path, monkeypatch):
    if not KEPT.exists():
        pytest.skip(f"last time's kept journal {KEPT} is not on this machine")
    client, auth, headers = _client(tmp_path, monkeypatch)
    return client, auth, _post(client, headers, KEPT)


# ------------------------------------------------------------------------------------------------------------- P6
def test_the_chart_gives_one_point_a_tick_of_the_two_stored_lines_named_for_what_they_are(scratch):
    client, auth, rows = scratch
    flow = [r for r in rows if r["kind"] == "flow line"]
    assert len(flow) == 50
    data = client.get("/api/chart", params=dict(run=rows[0]["run"]), auth=auth).json()
    assert data["lines"] == [[int(r["received"]) // 1_000_000, r["dipole"], r["exhaustion"], r["position"], str(r["received"])]
                             for r in flow]
    assert data["line_names"] == dict(dipole=DIPOLE, exhaustion=EXHAUSTION) and data["next_line"] == flow[-1]["sequence"]
    later = client.get("/api/chart", params=dict(run=rows[0]["run"], known=rows[0]["run"], after_line=flow[9]["sequence"]),
                       auth=auth).json()
    assert [l[3] for l in later["lines"]] == [r["position"] for r in flow[10:]]


def test_a_flow_line_row_is_not_a_card_in_the_events_list(scratch):
    client, auth, rows = scratch
    html = client.get("/", auth=auth).text
    assert "flow line" not in html
    assert 'id="lines-canvas"' not in html and DIPOLE not in html      # the panel and the names come with the data, only for a run that has the rows

    assert "flow line" not in client.get("/event-history", params=dict(run=rows[0]["run"], before=10 ** 6), auth=auth).text


def test_a_run_with_no_such_rows_draws_as_it_does_today(kept):
    client, auth, rows = kept
    assert not [r for r in rows if r["kind"] == "flow line"]
    run = rows[0]["run"]
    data = client.get("/api/chart", params=dict(run=run), auth=auth).json()
    assert data["lines"] == [] and data["next_line"] == -1
    assert len(data["fills"]) == sum(1 for r in rows if r["kind"] == "fill" and r.get("kind") == "fill")
    page = client.get("/", params=dict(run=run), auth=auth).text
    assert DIPOLE not in page and EXHAUSTION not in page and 'id="lines-canvas"' not in page and "second decider" not in page.lower()
