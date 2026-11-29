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


# ------------------------------------------------------------------------------------------------------------- P7
import html as htmltext


def _page_text(client, auth, run):
    page = client.get("/", params=dict(run=run), auth=auth).text
    return htmltext.unescape(page)


def test_the_earlier_events_list_carries_the_same_skip_card(scratch):
    client, auth, rows = scratch
    more = htmltext.unescape(client.get("/event-history", params=dict(run=rows[0]["run"], before=10 ** 6), auth=auth).text)
    skipped = [r for r in rows if r["kind"] == "answer" and r["action"] == "skip"]
    assert skipped and all(sum("second decider: skip" in c and a["why"] in c for c in more.split("<article>")) == 1 for a in skipped)


def test_each_trade_card_says_what_the_second_decider_answered_and_the_lines_it_rested_on(scratch):
    client, auth, rows = scratch
    text = _page_text(client, auth, rows[0]["run"])
    readings = [r for r in rows if r["kind"] == "decider reading"]
    answers = {r["asked_at_sequence"]: r for r in rows if r["kind"] == "answer"}
    takes = [r for r in readings if answers[r["signal_sequence"]]["action"] == "take"]
    assert takes
    for r in takes:
        card = next(c for c in text.split('<details id="trade-') if f"Trade · {r['trade_id']}</small>" in c)
        assert "second decider: take" in card
        for line in r["rests_on"]:
            assert line in card.split("</details>")[0]


def test_a_signal_the_decider_skipped_is_a_card_of_its_own_with_its_reason_word_for_word(scratch):
    client, auth, rows = scratch
    text = _page_text(client, auth, rows[0]["run"])
    answers = [r for r in rows if r["kind"] == "answer" and r["action"] == "skip"]
    assert answers
    for a in answers:
        sig = next(r for r in rows if r["sequence"] == a["asked_at_sequence"])
        cards = [c for c in text.split("<article>")[1:] if "second decider: skip" in c and a["why"] in c]
        assert len(cards) == 1, a["why"]
        card = cards[0]
        for need in (sig["rule"], sig["side"], str(sig["received"]), f"bid {sig['bid'] / 1e9:.3f} · ask {sig['ask'] / 1e9:.3f} USD/MMBtu"):
            assert need in card, need
        assert str(sig["bid"]) not in card and str(sig["ask"]) not in card      # a price, not the tape's whole units
        assert "timer signal" not in card


def test_nothing_known_only_afterwards_is_on_a_card(scratch):
    client, auth, rows = scratch
    text = _page_text(client, auth, rows[0]["run"])
    assert "WITH" not in text and "AGAINST" not in text and "steps_left" not in text and "with_or_against" not in text


def test_a_timer_signal_the_program_could_not_read_says_so(tmp_path, monkeypatch, scratch):
    # change: one real reading row of the scratch journal (the skipped signal's) has timer_signal true and `marked` set, as the
    # run writes it for a signal fired by a timer between two rows; nothing else of the journal is changed.
    client, auth, rows = scratch
    changed = []
    for r in rows:
        if r["kind"] == "decider reading" and r["answer"] == "skip":
            r = dict(r, timer_signal=True, marked="timer signal: the last row before it")
        changed.append(r)
    path = tmp_path / "changed.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in changed))
    other, auth2, headers = _client(tmp_path / "two", monkeypatch) if (tmp_path / "two").mkdir() is None else None
    _post(other, headers, path)
    text = _page_text(other, auth2, rows[0]["run"])
    assert any("timer signal" in c and "second decider: skip" in c for c in text.split("<article>")[1:])


# ------------------------------------------------------------------------------------------------------------- F4
def test_an_open_trades_card_shows_its_open_profit_and_its_highest_so_far_updated_as_rows_arrive(tmp_path, monkeypatch):
    if not JOURNAL.exists():
        pytest.skip("PAGE_JOURNAL is not set to the events.jsonl of a first-50-rows chain")
    from .market import markets
    profile = markets()["nymex-ng"]
    rows = [json.loads(l) for l in JOURNAL.read_text().splitlines() if l.strip()]
    opens = [r for r in rows if r["kind"] == "open trade"]
    trade = opens[0]["trade_id"]
    mine = [r for r in opens if r["trade_id"] == trade]
    assert len(mine) >= 2
    client, auth, headers = _client(tmp_path, monkeypatch)

    def money(units):
        dollars = int(units) / profile["price_scale"] * profile["contract_size"]
        return f"{'-' if dollars < 0 else '+'}${abs(dollars):,.2f}"

    def feed_until(sequence, start):
        for r in rows[start:]:
            if r["sequence"] > sequence:
                return r["sequence"]
            status = dict(run=r["run"], market=r["market"], events=r["sequence"] + 1, status="active")
            assert client.post("/ingest", json=dict(event=wire(r), status=status), headers=headers).status_code == 200
        return len(rows)

    start = 0
    for figure in (mine[0], mine[1]):
        feed_until(figure["sequence"], start)
        start = next(i for i, r in enumerate(rows) if r["sequence"] == figure["sequence"]) + 1
        text = htmltext.unescape(client.get("/", params=dict(run=rows[0]["run"]), auth=auth).text)
        card = next(c for c in text.split('<details id="trade-') if f"Trade · {trade}</small>" in c).split("</details>")[0]
        assert "open P/L, paper, no trade cost" in card and money(figure["open_profit"]) in card
        assert "highest open profit" in card and money(figure["highest_open_profit"]) in card
        assert f"{figure['quote'] / 1e9:.3f}" in card and ("best bid" if figure["quote_side"] == "bid" else "best offer") in card
        assert "open trade" not in text.replace("open trade holds", "")          # a figure, never a card of its own
    # flat at the end of the journal: the closed figure stands and no open figure is shown
    feed_until(10 ** 9, start)
    text = htmltext.unescape(client.get("/", params=dict(run=rows[0]["run"]), auth=auth).text)
    card = next(c for c in text.split('<details id="trade-') if f"Trade · {trade}</small>" in c).split("</details>")[0]
    assert "P/L · paper fills" in card and "open P/L" not in card
