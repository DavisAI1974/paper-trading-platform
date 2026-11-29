"""Read each strategy trade from the run journal in sequence order."""

import json


def _parent_entry(db, run, exit_event):
    """Older manager exits refer to a parent entry instead of placing an entry order."""
    parent = exit_event.get("source_trade_id")
    if not parent:
        return None
    owner = exit_event.get("entry_rule")
    entries = db.execute(
        "SELECT body FROM events WHERE run=? AND sequence<=? "
        "AND json_extract(body,'$.trade_id')=? AND json_extract(body,'$.action')='open' "
        "AND json_extract(body,'$.kind') IN ('paper order','signal') "
        "AND (? IS NULL OR json_extract(body,'$.rule')=?) ORDER BY sequence",
        (run, exit_event["sequence"], parent, owner, owner),
    )
    selected = None
    for (body,) in entries:
        entry = json.loads(body)
        if selected is not None and selected["rule"] != entry["rule"]:
            return None
        if selected is None or selected["kind"] == "signal":
            selected = entry
    return selected


def decider_rows(db, run, through=None):
    """{base trade id: what the second decider answered about the signal that opened it}, from the journal's question, answer
    and companion `decider reading` rows. Empty for a run that has none (last time's runs)."""
    where, params = "run=?", [run]
    if through is not None:
        where += " AND sequence<=?"
        params.append(through)
    rows = db.execute(f"SELECT body FROM events WHERE {where} AND json_extract(body,'$.kind') IN "
                      "('question','answer','decider reading') ORDER BY sequence", params).fetchall()
    questions, answers, readings = {}, {}, {}
    for (body,) in rows:
        event = json.loads(body)
        if event["kind"] == "question":
            questions[event["signal_sequence"]] = event
        elif event["kind"] == "answer":
            answers[event["asked_at_sequence"]] = event
        else:
            readings[event["signal_sequence"]] = event
    out = {}
    for sequence, question in questions.items():
        answer = answers.get(sequence)
        if answer is None:
            continue
        reading = readings.get(sequence, {})
        out[question["trade_id"]] = dict(
            sequence=sequence, action=answer["action"], applied=answer.get("applied"), by=answer.get("by"),
            why=answer.get("why") or (answer.get("answer") or {}).get("why") or answer.get("reason"),
            rests_on=reading.get("rests_on"), timer_signal=bool(reading.get("timer_signal")),
            guard_problems=reading.get("guard_problems") or [])
    return out


def open_figures(db, run, through=None):
    """{trade id: the newest `open trade` row of the run's journal (at or before `through`)}: the open profit of a trade that holds a
    contract, written by the run program one a tick for open trades only. Empty for a run that has none (last time's runs)."""
    where, params = "run=?", [run]
    if through is not None:
        where += " AND sequence<=?"
        params.append(through)
    rows = db.execute(f"SELECT body, MAX(sequence) FROM events WHERE {where} AND json_extract(body,'$.kind')='open trade' "
                      "GROUP BY json_extract(body,'$.trade_id')", params).fetchall()
    return {json.loads(body)["trade_id"]: json.loads(body) for body, _ in rows}


def _endpoint(event, reason):
    if event is None:
        return None
    return dict(received=event.get("fill_received_ns", event["received"]), rule=event["rule"],
                bid=event.get("bid"), ask=event.get("ask"), reason=reason,
                order_id=event.get("order_id"), fill_id=event.get("fill_id"),
                quote_received=event.get("quote_received_ns"),
                quote_reference=event.get("quote_reference") if event["kind"] == "fill"
                else event.get("expiry_quote_reference", event.get("reference")),
                trade_data=event.get("trade_data", True))


def _timing(row):
    orders = {order["order_id"]: order for order in row["orders"] if order.get("order_id")}
    native = (row["fills"] or row["unsubmitted"] or any(order.get("pricing") == "native L3" for order in orders.values())
              or any(state["rule"] == row["rule"] for state in row["order_states"].values()))
    if not native:
        entry = row["entry_signal"] or row["entry"]
        exit_event = row["exit_signal"] or row["exit"]
        return dict(basis="decision", time_in=_endpoint(entry, entry.get("reason") if entry else None),
                    time_out=_endpoint(exit_event, exit_event.get("reason") if exit_event else None),
                    open_contracts=None)

    entered = exited = None
    held = 0
    for fill in row["fills"]:
        previous = held
        qty = int(fill["quantity"])
        held += qty if fill["side"] == "buy" else -qty
        order = orders.get(fill["order_id"], {})
        reason = order.get("reason", fill.get("administrative_reason"))
        if fill["action"] == "open" and entered is None:
            entered = _endpoint(fill, reason)
        if held:
            exited = None
        elif previous and entered is not None and fill["action"] in ("close", "exit"):
            exited = _endpoint(fill, reason)
    return dict(basis="fill", time_in=entered, time_out=exited,
                open_contracts=abs(held) if entered is not None or not row["fills"] else None)


def _result(row):
    """The trade's own paper fills, sold against bought, once it holds no contract. Gross: no fee, no
    slippage, nothing taken off (Greg, 2026-11-24: "p/l for each trade"). One trade, one figure: nothing
    here is summed, averaged or ranked across trades. `price_sum` is in the tape's price units, summed
    over the contracts of this trade."""
    held = price_sum = closed = 0
    administrative = False
    for fill in row["fills"]:
        qty, price = int(fill["quantity"]), int(fill["fill_price"])
        if fill["side"] == "buy":
            held += qty
            price_sum -= price * qty
        else:
            held -= qty
            price_sum += price * qty
        if fill["action"] != "open":
            closed += qty
            # A close made by the run's own stop is not trade data (item 20). The figure is shown with that said.
            administrative = administrative or fill.get("trade_data") is False
    if not closed or held:
        return None
    return dict(price_sum=price_sum, contracts=closed, administrative=administrative)


def trade_rows(db, run, rule=None, *, trade_id=None, through=None):
    where = ["run=?", "json_extract(body,'$.trade_id') IS NOT NULL"]
    params = [run]
    if rule:
        where.append("json_extract(body,'$.rule')=?")
        params.append(rule)
    if trade_id is not None:
        where.append("json_extract(body,'$.trade_id')=?")
        params.append(trade_id)
    if through is not None:
        where.append("sequence<=?")
        params.append(through)
    where.append("""(json_extract(body,'$.kind') IN ('paper order','order status','fill')
        OR (json_extract(body,'$.kind')='signal' AND json_extract(body,'$.action')
            IN ('open','close','exit','not scored','observation interrupted')))""")
    events = db.execute(f"SELECT body FROM events WHERE {' AND '.join(where)} ORDER BY sequence", params)
    rows = {}
    for (body,) in events:
        event = json.loads(body)
        kind, action = event["kind"], event.get("action")
        key = event["rule"], event["trade_id"]
        row = rows.get(key)
        if row is None:
            if action not in ("open", "close", "exit") or (kind == "order status" and event.get("submitted") is not False):
                continue
            row = rows[key] = dict(rule=key[0], trade_id=key[1], entry=None, exit=None,
                                   entry_signal=None, exit_signal=None, orders=[], fills=[],
                                   order_states={}, unsubmitted=[], observation=None, interruption_exposure=None)
        if kind == "paper order":
            row["orders"].append(event)
            if action == "open" and row["entry"] is None:
                row["entry"] = event
            elif action in ("close", "exit"):
                row["exit"] = event
        elif kind == "signal":
            if action == "open":
                row["entry_signal"] = event
            elif action in ("close", "exit"):
                row["exit_signal"] = event
            else:
                row["observation"] = event
        else:
            if kind == "fill":
                row["fills"].append(event)
            elif event.get("submitted") is False:
                row["unsubmitted"].append(event)
            elif event.get("execution_event") == "observation ended with paper exposure":
                row["interruption_exposure"] = event
            if event.get("order_id"):
                row["order_states"][event["order_id"]] = event

    for row in rows.values():
        exit_event = row["exit"] or row["exit_signal"]
        if row["entry"] or row["entry_signal"] or not exit_event or exit_event["action"] != "exit":
            continue
        parent = _parent_entry(db, run, exit_event)
        if parent:
            if parent["kind"] == "paper order":
                row["entry"] = parent
                last = db.execute(
                    "SELECT body FROM events WHERE run=? AND json_extract(body,'$.rule')=? "
                    "AND json_extract(body,'$.order_id')=? AND json_extract(body,'$.kind') IN ('order status','fill') "
                    "AND (? IS NULL OR sequence<=?) ORDER BY sequence DESC LIMIT 1",
                    (run, parent["rule"], parent["order_id"], through, through),
                ).fetchone()
                if last:
                    row["order_states"][parent["order_id"]] = json.loads(last[0])
            else:
                row["entry_signal"] = parent
    ordered = list(reversed(rows.values()))
    deciders = decider_rows(db, run, through) if ordered else {}
    figures = open_figures(db, run, through) if ordered else {}
    for row in ordered:
        row["decider"] = deciders.get(row["trade_id"].split("/")[0])
        row["open"] = figures.get(row["trade_id"]) if figures else None
        row["timing"] = _timing(row)
        row["result"] = _result(row)
        if row["result"] is not None:
            row["open"] = None          # flat: the figure is the closed one
    return ordered
