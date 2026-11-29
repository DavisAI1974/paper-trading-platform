"""Read-only phone dashboard with an authenticated ingest route for the Actions runner."""

import asyncio
import base64
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time


from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .rulebook import catalogue
from .market import markets
from .trades import decider_rows, trade_rows
from .views import card, older_events_link, page, run_history, stop_details, trade_card


class Packet(BaseModel):
    event: dict
    status: dict


class PrintBatch(BaseModel):
    run: str = Field(min_length=1, max_length=64)
    samples: list[list[int]] = Field(min_length=1, max_length=2000)


class JournalBatch(BaseModel):
    packets: list[Packet] = Field(min_length=1, max_length=128)


def relay():
    reader = os.environ["PAPER_VIEW_PASSWORD"]
    writer = os.environ["PAPER_RELAY_TOKEN"]
    if not reader or not writer or reader == writer:
        raise ValueError("set separate dashboard and runner credentials")
    basic = "Basic " + base64.b64encode(("greg:" + reader).encode()).decode()
    dbfile = os.environ.get("PAPER_RELAY_DB", "/tmp/ng-paper-events.sqlite")

    def connect():
        return sqlite3.connect(dbfile, timeout=10)

    with connect() as db:
        # Write-ahead logging: a page reading for a phone does not hold up the runner's writes. In the
        # second run test one write waited longer than the runner's 8 seconds and the run ended on it.
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS events(run TEXT, sequence INTEGER, body TEXT NOT NULL,
                PRIMARY KEY(run,sequence));
            CREATE INDEX IF NOT EXISTS paper_order_trade ON events(
                run, json_extract(body,'$.trade_id'), json_extract(body,'$.action')
            ) WHERE json_extract(body,'$.kind')='paper order';
            CREATE INDEX IF NOT EXISTS trade_fills ON events(run, json_extract(body,'$.trade_id'), sequence)
                WHERE json_extract(body,'$.kind')='fill';
            CREATE INDEX IF NOT EXISTS order_lifecycle ON events(run, json_extract(body,'$.order_id'), sequence)
                WHERE json_extract(body,'$.kind') IN ('order status','fill');
            CREATE INDEX IF NOT EXISTS trade_interruption ON events(run, json_extract(body,'$.trade_id'), sequence)
                WHERE json_extract(body,'$.kind')='signal'
                  AND json_extract(body,'$.action') IN ('not scored','observation interrupted');
            CREATE INDEX IF NOT EXISTS paper_order_rule ON events(
                run, json_extract(body,'$.rule'), sequence
            ) WHERE json_extract(body,'$.kind')='paper order';
            CREATE INDEX IF NOT EXISTS strategy_trade_events ON events(
                run, json_extract(body,'$.rule'), json_extract(body,'$.trade_id'), sequence
            ) WHERE json_extract(body,'$.trade_id') IS NOT NULL;
            CREATE TABLE IF NOT EXISTS sessions(run TEXT PRIMARY KEY, body TEXT NOT NULL, first_ns TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tape_prints(run TEXT, position INTEGER, received INTEGER, price INTEGER,
                PRIMARY KEY(run, position));
        """)

    def viewer(authorization: str = Header(default="")):
        if not secrets.compare_digest(authorization.encode(), basic.encode()):
            raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="NG paper dashboard"'})

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    app.mount("/static", StaticFiles(directory=Path(__file__).with_name("static")), name="static")

    @app.get("/health")
    def health():
        return {"ready": True}

    def authorize_writer(authorization: str = Header(default="")):
        if not secrets.compare_digest(authorization.encode(), ("Bearer " + writer).encode()):
            raise HTTPException(403)

    def append_packet(db, packet):
        event, status = packet.event, packet.status
        run = event.get("run")
        seq = event.get("sequence")
        if (
            not isinstance(run, str)
            or not run
            or type(seq) is not int
            or seq < 0
            or status.get("run") != run
            or event.get("market") not in markets()
            or status.get("market") != event["market"]
            or type(event.get("recorded_ns")) not in (str, int)
        ):
            raise HTTPException(422, "invalid session or sequence")
        body = json.dumps(event, sort_keys=True, separators=(",", ":"))
        old = db.execute("SELECT body FROM events WHERE run=? AND sequence=?", (run, seq)).fetchone()
        if old:
            if old[0] != body:
                raise HTTPException(409, "sequence collision")
            return {"next": seq + 1}
        latest = db.execute("SELECT MAX(sequence) FROM events WHERE run=?", (run,)).fetchone()[0]
        expected = 0 if latest is None else latest + 1
        if expected != seq:
            raise HTTPException(409, detail={"next": expected})
        db.execute("INSERT INTO events VALUES(?,?,?)", (run, seq, body))
        db.execute(
            "INSERT INTO sessions VALUES(?,?,?) ON CONFLICT(run) DO UPDATE SET body=excluded.body",
            (run, json.dumps(status), str(event["recorded_ns"])),
        )
        return {"next": seq + 1}

    @app.post("/ingest", dependencies=[Depends(authorize_writer)])
    def ingest(packet: Packet):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return append_packet(db, packet)

    @app.post("/ingest/batch", dependencies=[Depends(authorize_writer)])
    def ingest_batch(batch: JournalBatch):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for packet in batch.packets:
                result = append_packet(db, packet)
            return result

    @app.post("/prints", dependencies=[Depends(authorize_writer)])
    def traded_prices(batch: PrintBatch):
        # For the price graph only: trades of the tape, each at its own time and its own price. Never a mid.
        if any(len(sample) != 3 for sample in batch.samples):
            raise HTTPException(422, "a sample is a place on the tape, its receive time and its traded price")
        with connect() as db:
            db.executemany("INSERT OR IGNORE INTO tape_prints VALUES(?,?,?,?)",
                           [(batch.run, *sample) for sample in batch.samples])
        return {"stored": len(batch.samples)}

    def session_state(db, run, market):
        if run:
            row = db.execute(
                "SELECT body FROM sessions WHERE run=? AND json_extract(body,'$.market')=?", (run, market)
            ).fetchone()
        else:
            row = db.execute(
                "SELECT body FROM sessions WHERE json_extract(body,'$.market')=? ORDER BY first_ns DESC LIMIT 1",
                (market,),
            ).fetchone()
        return json.loads(row[0]) if row else {"status": "Waiting for a session", "events": 0}

    @app.get("/api/session", dependencies=[Depends(viewer)])
    def status(run: str | None = None, market: str = "nymex-ng"):
        with connect() as db:
            return session_state(db, run, market)

    @app.get("/api/markets", dependencies=[Depends(viewer)])
    def market_list():
        return markets()

    @app.get("/api/rules", dependencies=[Depends(viewer)])
    def rules(market: str = "nymex-ng"):
        profiles = markets()
        if market not in profiles:
            raise HTTPException(404, "unknown market")
        all_rules = catalogue()
        return {k: all_rules[k] for k in profiles[market]["rules"]}

    @app.get("/api/trades", dependencies=[Depends(viewer)])
    def trades(rule: str = "", run: str | None = None, market: str = "nymex-ng"):
        profiles = markets()
        if market not in profiles or (rule and rule not in profiles[market]["rules"]):
            raise HTTPException(404, "unknown market or rule")
        with connect() as db:
            db.execute("BEGIN")
            state = session_state(db, run, market)
            return trade_rows(db, state.get("run"), rule)

    @app.get("/api/chart", dependencies=[Depends(viewer)])
    def chart(run: str | None = None, market: str = "nymex-ng", rule: str = "", known: str = "",
              after_print: int = -1, after_seq: int = -1, after_line: int = -1):
        """The price graph's points since the page last asked: the market's traded prices and this run's paper fills.
        Every trade of the tape is kept at its nanosecond time; the drawing gets milliseconds, which a browser
        holds exactly, and asks again from the last trade's place on the tape."""
        profiles = markets()
        if market not in profiles or (rule and rule not in profiles[market]["rules"]):
            raise HTTPException(404, "unknown market or rule")
        profile = profiles[market]
        with connect() as db:
            db.execute("BEGIN")
            state = session_state(db, run, market)
            current = state.get("run")
            if current != known:
                after_print, after_seq, after_line = -1, -1, -1  # another run than the page holds: from its beginning
            samples = fills = flow = []
            if current:
                samples = db.execute(
                    "SELECT position,received,price FROM tape_prints WHERE run=? AND position>? "
                    "ORDER BY position LIMIT 4000", (current, after_print)).fetchall()
                conditions, args = "", [current, after_seq]
                if rule:
                    conditions, args = " AND json_extract(body,'$.rule')=?", [current, after_seq, rule]
                fills = db.execute(
                    "SELECT sequence,body FROM events WHERE run=? AND sequence>? "
                    "AND json_extract(body,'$.kind')='fill'" + conditions + " ORDER BY sequence LIMIT 2000",
                    args).fetchall()
                # The run's stored dipole and exhaustion values, one journal row a tick, as written (none: a run without them).
                flow = db.execute(
                    "SELECT sequence,body FROM events WHERE run=? AND sequence>? "
                    "AND json_extract(body,'$.kind')='flow line' ORDER BY sequence LIMIT 4000", (current, after_line)).fetchall()
        lines = []
        for _, body in flow:
            row = json.loads(body)
            lines.append([int(row["received"]) // 1_000_000, row["dipole"], row["exhaustion"], row["position"], str(row["received"])])
        marks = []
        for _, body in fills:
            fill = json.loads(body)
            marks.append([int(fill.get("fill_received_ns", fill["received"])) // 1_000_000, int(fill["fill_price"]),
                          fill["side"], fill["action"], fill["rule"], fill.get("trade_data") is not False])
        return dict(run=current or "", status=state.get("status"), scale=profile["price_scale"],
                    unit=profile["price_unit"],
                    prints=[[received // 1_000_000, traded] for _, received, traded in samples],
                    next_print=samples[-1][0] if samples else after_print,
                    fills=marks, next_seq=fills[-1][0] if fills else after_seq,
                    lines=lines, next_line=flow[-1][0] if flow else after_line,
                    line_names=dict(dipole="dipole (60 s), natural gas, from the trade day's sheet",
                                    exhaustion="exhaustion (20 s), natural gas, from the trade day's sheet"))

    def skip_cards(db, run, events):
        """{answer sequence: dict(answer, signal)} for the answer rows of `events` that are second-decider skips."""
        out = {}
        wanted = [e for e in events if e.get("kind") == "answer" and e.get("action") == "skip"]
        if not wanted:
            return out
        known = decider_rows(db, run)
        for e in wanted:
            signal = db.execute("SELECT body FROM events WHERE run=? AND sequence=?", (run, e["asked_at_sequence"])).fetchone()
            question = db.execute("SELECT body FROM events WHERE run=? AND json_extract(body,'$.kind')='question' "
                                  "AND json_extract(body,'$.signal_sequence')=?", (run, e["asked_at_sequence"])).fetchone()
            if signal and question:
                d = known.get(json.loads(question[0])["trade_id"])
                if d:
                    out[e["sequence"]] = dict(answer=d, signal=json.loads(signal[0]))
        return out

    def recent_runs(db, market):
        return db.execute(
            "SELECT run, json_extract(body,'$.trade_day'), json_extract(body,'$.status') "
            "FROM sessions WHERE json_extract(body,'$.market')=? ORDER BY first_ns DESC LIMIT 50",
            (market,),
        ).fetchall()

    def stream_rows(after, rule, follow, run, market, html, *, latest=False):
        profiles = markets()
        if market not in profiles or rule and rule not in profiles[market]["rules"]:
            raise HTTPException(404, "unknown market or rule")
        profile = profiles[market]

        async def rows():
            cursor, current = after, run
            skips = {}
            terminal_sent = False
            heartbeat = time.monotonic()
            if html:
                yield ": connected\n\n"
            while True:
                with connect() as db:
                    # Keep terminal status and the event batch in the same SQLite snapshot.
                    db.execute("BEGIN")
                    state = session_state(db, None if latest else current, market)
                    changed_run = latest and "run" in state and state["run"] != current
                    if changed_run:
                        cursor = -1
                        terminal_sent = False
                    history_html = ""
                    ended = "run" in state and state["status"] != "active"
                    if html and (changed_run or (ended and not terminal_sent)):
                        history_html = run_history(market, rule, recent_runs(db, market))
                    batch = []
                    trade_updates = {}
                    if "run" in state:
                        current = state["run"]
                        batch = db.execute(
                            "SELECT sequence,body FROM events WHERE run=? AND sequence>? ORDER BY sequence LIMIT 256",
                            (current, cursor),
                        ).fetchall()
                        skips = skip_cards(db, current, [json.loads(b) for _, b in batch]) if html else {}
                        if html:
                            changed_trades = {}
                            for seq, body in batch:
                                event = json.loads(body)
                                if not event.get("trade_id") or (rule and event.get("rule") != rule):
                                    continue
                                order = event.get("kind") in ("paper order", "fill", "order status", "open trade")
                                signal = event["kind"] == "signal" and event.get("action") in (
                                    "open", "close", "exit", "not scored", "observation interrupted"
                                )
                                if order or signal:
                                    changed_trades[event["rule"], event["trade_id"]] = seq
                            # Every event still gets a card. Render the trade row once at
                            # its last change in this batch, including all partial fills.
                            for (owner, trade_id), seq in changed_trades.items():
                                match = trade_rows(db, current, owner, trade_id=trade_id, through=seq)
                                if match:
                                    trade_updates[seq] = match[0]
                if changed_run:
                    data = json.dumps(dict(run=current, trade_day=state.get("trade_day"), history_html=history_html))
                    yield f"id: {current}/-1\nevent: run_changed\ndata: {data}\n\n"
                last_sent = cursor
                for cursor, body in batch:
                    event = json.loads(body)
                    if html and event["kind"] in ("flow line", "open trade") and not (
                            event["kind"] == "open trade" and cursor in trade_updates):
                        continue    # drawn on the chart, one point a tick, or only a trade card's figure: not a card
                    if rule and event.get("rule") != rule and not (html and event["kind"] == "status"):
                        continue
                    last_sent = cursor
                    if html:
                        reason = event.get("reason") if event["kind"] == "status" else None
                        payload = dict(html="" if event["kind"] == "open trade" else card(event, profile, skips.get(event["sequence"])), status=reason if reason and reason != "started" else "active")
                        if cursor in trade_updates:
                            trade = trade_updates[cursor]
                            payload.update(trade_id=trade["trade_id"], trade_rule=trade["rule"],
                                           trade_html=trade_card(trade, profile))
                        data = json.dumps(payload)
                        yield f"id: {current}/{cursor}\nevent: message\ndata: {data}\n\n"
                    else:
                        yield body + "\n"
                if html and last_sent != cursor:
                    # A quiet strategy still advances its reconnect position over other rules.
                    yield f"id: {current}/{cursor}\nevent: cursor\ndata: {{}}\n\n"
                if len(batch) == 256:
                    continue
                if ended and html and not terminal_sent:
                    payload = dict(status=state["status"], stop_html=stop_details(state, rule), follow_latest=latest,
                                   history_html=history_html)
                    yield f"event: finished\ndata: {json.dumps(payload)}\n\n"
                    terminal_sent = True
                if not follow or (ended and not latest):
                    return
                if html and time.monotonic() - heartbeat >= 15:
                    yield ": keep-alive\n\n"
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.1)

        return StreamingResponse(
            rows(),
            media_type="text/event-stream" if html else "application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/events", dependencies=[Depends(viewer)])
    def events(
        after: int = -1,
        rule: str | None = None,
        follow: bool = False,
        run: str | None = None,
        market: str = "nymex-ng",
    ):
        return stream_rows(after, rule, follow, run, market, False)

    @app.get("/stream", dependencies=[Depends(viewer)])
    def stream(
        after: int = -1,
        rule: str = "",
        run: str = "",
        market: str = "nymex-ng",
        latest: bool = False,
        displayed: str = "",
        last_event_id: str | None = Header(default=None),
    ):
        if latest and run:
            raise HTTPException(400, "choose latest or a pinned run")
        current = displayed if latest else run
        if last_event_id:
            prior, _, seq = last_event_id.partition("/")
            if not prior or not (seq.isdigit() or (latest and seq == "-1")) or (run and run != prior):
                raise HTTPException(400, "invalid stream cursor")
            after = max(after, int(seq)) if current == prior else int(seq)
            current = prior
        return stream_rows(after, rule, True, current, market, True, latest=latest)

    def event_history(db, run, rule, before):
        conditions = ["run=?", "json_extract(body,'$.kind') NOT IN ('flow line','open trade')"]
        args = [run]
        if rule:
            conditions.append("(json_extract(body,'$.rule')=? OR json_extract(body,'$.kind')='status')")
            args.append(rule)
        if before is not None:
            conditions.append("sequence<?")
            args.append(before)
        rows = db.execute(
            f"SELECT body FROM events WHERE {' AND '.join(conditions)} ORDER BY sequence DESC LIMIT 101", args,
        ).fetchall()
        events = [json.loads(row[0]) for row in rows[:100]]
        return events, events[-1]["sequence"] if len(rows) > 100 else None

    @app.get("/event-history", response_class=HTMLResponse, dependencies=[Depends(viewer)])
    def earlier_events(run: str, before: int, market: str = "nymex-ng", rule: str = ""):
        profiles = markets()
        if market not in profiles or (rule and rule not in profiles[market]["rules"]):
            raise HTTPException(404, "unknown market or rule")
        with connect() as db:
            db.execute("BEGIN")
            state = session_state(db, run, market)
            if "run" not in state:
                raise HTTPException(404, "unknown run")
            events, earlier = event_history(db, run, rule, before)
            skips = skip_cards(db, run, events)
        return "".join(card(event, profiles[market], skips.get(event["sequence"])) for event in events) + older_events_link(market, rule, run, earlier)

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(viewer)])
    def dashboard(market: str = "nymex-ng", rule: str = "", run: str = "", before: int | None = None):
        if market not in markets():
            raise HTTPException(404, "unknown market")
        if rule not in markets()[market]["rules"]:
            rule = ""
        with connect() as db:
            db.execute("BEGIN")
            state = session_state(db, run, market)
            displayed_run = state.get("run")
            journal_cursor, = db.execute("SELECT coalesce(max(sequence),-1) FROM events WHERE run=?",
                                         (displayed_run,)).fetchone()
            recent, earlier = event_history(db, displayed_run, rule, before)
            skips = skip_cards(db, displayed_run, recent)
            trades = trade_rows(db, state.get("run"), rule)
            runs = recent_runs(db, market)
        return page(market, rule, state, reversed(recent), run=run, trades=trades, runs=runs,
                    earlier=earlier, archived_page=before is not None, journal_cursor=journal_cursor, skips=skips)

    return app
