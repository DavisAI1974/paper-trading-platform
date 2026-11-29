"""One HTML template for every market and transport. Only the server formats trade events."""

from datetime import datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from root.calendar import label as calendar_label

from .market import markets
from .rulebook import catalogue


def e(value):
    return escape(str(value), quote=True)


def price(value, profile):
    return "unavailable" if value is None else format(Decimal(str(value)) / profile["price_scale"], "f")


def prices(row, profile):
    return (f"bid {price(row.get('bid'), profile)} · ask {price(row.get('ask'), profile)} "
            f"{e(profile['price_unit'])}")


def eastern_time(received):
    """A tape time on the Eastern clock. Never a bare date: the trade day (6 pm Eastern the evening before
    to 5 pm Eastern) or the 5 pm to 6 pm stretch is named first, from the tape receive time given."""
    received = int(received)
    seconds, nanos = divmod(received, 1_000_000_000)
    moment = datetime.fromtimestamp(seconds, ZoneInfo("America/New_York"))
    try:
        name, named = calendar_label(received)
        day = f"trade day {named:%Y-%m-%d}" if named else name
    except ValueError:
        day = "no trade day"
    return f"{day} · {moment:%H:%M:%S}.{nanos:09d} {moment:%Z} (Eastern clock date {moment:%Y-%m-%d})"


def result_line(trade, profile):
    """One trade's own P/L from its own paper fills, gross. Empty until the trade holds no contract."""
    result = trade.get("result")
    if not result:
        return ""
    points = Decimal(result["price_sum"]) / profile["price_scale"]
    contracts = result["contracts"]
    over = f"{points:+f} {e(profile['price_unit'])} over {contracts} contract{'s' if contracts != 1 else ''}"
    size = profile.get("contract_size")
    if size:
        dollars = points * size
        amount = f"{'-' if dollars < 0 else '+'}${abs(dollars):,.2f}"
        over = f"{amount} · {over} of {size:,} {e(profile['contract_unit'])}"
    stop = (" · closed by the run's own stop: an administrative close, not trade data"
            if result["administrative"] else "")
    return (f"<span class='trade-end'><b>P/L · paper fills, no trade cost</b> · {over}{stop}</span>")


def decider_line(d, trade_id=None):
    """"second decider: take|skip|none" with the lines it rested on, as the journal's companion row holds them."""
    own = trade_id is None or trade_id == trade_id.split("/")[0]
    words = f"second decider: {e(d['action'])}" + ("" if own else " (on the signal that opened this trade's parent)")
    if d.get("timer_signal"):
        words += " · a timer signal: it was handed the last row before the signal and could not read it" if d["action"] != "take" \
            else " · a timer signal"
    if d.get("rests_on"):
        words += " · rested on " + ", ".join(e(i) for i in d["rests_on"])
    if d.get("why"):
        words += f" · {e(d['why'])}"
    return f"<small>{words}</small>"


def decider_skip_card(answer, signal, profile):
    """The card of a signal the second decider skipped: the rule, the side, the time to the nanosecond, the bid and ask, and its
    reason word for word. A timer signal it could not read says so."""
    d = answer
    timer = (" · timer signal: handed the last row before it; the program could not read it" if d.get("timer_signal") else "")
    return ("<article>" + f"<strong>{e(signal.get('rule'))} · second decider: skip</strong>"
            f"<p>{e(d.get('why') or '')}</p>"
            f"<small>{e(signal.get('rule'))} · {e(signal.get('side'))} · signal {e(signal.get('received'))} ns · "
            f"{eastern_time(signal['received'])} · {prices(signal, profile)}{timer}</small>"
            + (f"<small>Rested on {', '.join(e(i) for i in d['rests_on'])}</small>" if d.get("rests_on") else "")
            + "</article>")


def open_line(trade, profile):
    """An OPEN trade's figures, from the journal's newest `open trade` row: its open P/L against the price its exit reads (a long the
    best bid, a short the best offer), gross, and its highest open profit so far. Empty when the trade is flat or the run has none."""
    o = trade.get("open")
    if not o:
        return ""

    def money(units):
        points = Decimal(int(units)) / profile["price_scale"]
        size = profile.get("contract_size")
        dollars = f"{'-' if points < 0 else '+'}${abs(points * size):,.2f} · " if size else ""
        return f"{dollars}{points:+f} {e(profile['price_unit'])}"
    held = int(o["held"])
    side = "best bid" if o["quote_side"] == "bid" else "best offer"
    return (f"<span class='trade-end'><b>open P/L, paper, no trade cost</b> · {money(o['open_profit'])} · "
            f"{abs(held)} contract{'s' if abs(held) != 1 else ''} {'long' if held > 0 else 'short'} against the {side} "
            f"{price(o['quote'], profile)} · {eastern_time(o['received'])}</span>"
            f"<span class='trade-end'><b>highest open profit</b> · {money(o['highest_open_profit'])}</span>")


def trade_card(trade, profile):
    def time_at(event):
        return eastern_time(event.get("fill_received_ns", event["received"]))

    def leg(label, order):
        at = time_at(order)
        detail = ""
        if order.get("placement"):
            limit = (" @ " + price(order["limit_price"], profile)) if order.get("limit_price") is not None else ""
            detail = (f"<small>{e(order['order_side'])} {e(order['quantity'])} · "
                      f"{e(order['placement'])}{limit}</small>")
        state = trade["order_states"].get(order.get("order_id"))
        if state and order.get("submitted") is not False:
            status = state.get("order_status", state.get("execution_event", ""))
            remaining = state.get("remaining_quantity")
            detail += f"<small>{e(status)}" + (f" · {e(remaining)} remaining" if remaining is not None else "") + "</small>"
            explanation = state.get("reason")
            if explanation and explanation not in (state.get("execution_event"), order.get("reason")):
                detail += f"<small>{e(explanation)}</small>"
        reason = order.get("decision_reason", order.get("reason"))
        if order.get("submitted") is False:
            outcome = order.get("execution_event") or order.get("reason")
            if outcome and outcome != reason:
                detail += f"<small>{e(outcome)}</small>"
        return (f"<p><b>{label}</b> · {e(order['rule'])} · {at}</p>{detail}"
                f"<small>{prices(order, profile)}</small><p>{e(reason or 'Reason unavailable')}</p>")

    entry = trade["entry"] or trade["entry_signal"]
    exit_event = trade["exit"] or trade["exit_signal"]
    first = entry or exit_event or (trade["unsubmitted"] or trade["fills"])[0]
    rule, key = trade["rule"], trade["trade_id"]
    side = first.get("side") or first.get("order_side", "")
    timing = trade["timing"]

    def endpoint(label, point, pending, instruction):
        if point:
            role = f" · {e(point['rule'])}" if point["rule"] != rule else ""
            admin = " · Administrative close" if point.get("trade_data") is False else ""
            seen = point.get("quote_received")
            # A close made by a timer has the timer's instant and the quotes of the last message before it.
            earlier = (f" · quotes seen {time_at(dict(received=seen))}"
                       if seen not in (None, point["received"]) else "")
            return (f"<span class='trade-end'><b>{label}{role}{admin}</b> · {time_at(point)}"
                    f"<small>{prices(point, profile)}{earlier}</small>"
                    f"<span>{e(point.get('reason') or 'Reason unavailable')}</span></span>")
        detail = ""
        if instruction:
            reason = instruction.get("decision_reason") or instruction.get("reason")
            if reason:
                kind = "Administrative instruction" if instruction.get("trade_data") is False else "Instruction"
                detail = f"<small>{kind} · {e(reason)}</small>"
        return f"<span class='trade-end'><b>{label}</b> · {pending}{detail}</span>"

    if timing["basis"] == "fill":
        enter_label, exit_label = "Time in · First fill", "Time out · Final close fill"
        no_entry, no_exit = "No entry fill recorded", "No exit fill recorded"
        held = timing["open_contracts"]
        if held:
            no_exit = f"{held} contract{'s' if held != 1 else ''} still open"
    else:
        enter_label, exit_label = "Entry decision", "Exit decision"
        no_entry, no_exit = "Entry unavailable", "No exit decision recorded"
    attempts = trade["unsubmitted"]
    entry_intent = entry or next((attempt for attempt in attempts if attempt["action"] == "open"), None)
    exit_intent = max((event for event in [trade["exit"], trade["exit_signal"], *attempts]
                       if event and event["action"] in ("close", "exit")),
                      key=lambda event: event["sequence"], default=None)
    fields = [f'<details id="trade-{e(rule)}-{e(key)}" class="trade-row"><summary><b>{e(rule)} · {e(side)}</b>',
              endpoint(enter_label, timing["time_in"], no_entry, entry_intent),
              endpoint(exit_label, timing["time_out"], no_exit, exit_intent),
              result_line(trade, profile) + open_line(trade, profile),
              f'</summary><small>Trade · {e(key)}</small>']
    if trade.get("decider"):
        fields.append(decider_line(trade["decider"], trade_id=key))
    if entry and (entry["rule"] != rule or entry["kind"] == "signal"):
        label = "Parent entry" if entry["rule"] != rule else "Entry"
        fields.append(leg(label + (" order" if entry["kind"] == "paper order" else " signal"), entry))
    if not entry:
        fields.append("<p>Entry record unavailable</p>")
    if entry and entry.get("entry_rule"):
        fields.append(f"<small>Entry signal from {e(entry['entry_rule'])} · "
                      f"{e(entry.get('source_trade_id', ''))}</small>")
    for order in trade["orders"]:
        if order["action"] == "open":
            label = "Entry order"
        elif order.get("trade_data") is False:
            label = "Administrative close · excluded from trade data"
        else:
            if not order.get("management_only"):
                label = "Exit order"
            else:
                label = "Manager exit" if order.get("signal_action") == "exit" else "Manager close after parent close"
        fields.append(leg(label, order))
    for attempt in attempts:
        if attempt["action"] == "open":
            label = "Entry instruction"
        else:
            label = "Administrative close instruction" if attempt.get("trade_data") is False else "Exit instruction"
        fields.append(leg(label + " · No order sent", attempt))
    if trade["observation"]:
        observation = trade["observation"]
        fields.append(f"<p>{e(observation['reason'])} · {time_at(observation)}</p>"
                      f"<small>Source record · {e(observation.get('reference'))}</small>")
    exposure = trade.get("interruption_exposure")
    if exposure:
        fields.append(f"<p>At observation stop · {time_at(exposure)} · "
                      f"Net contracts {e(exposure['remaining_contracts'])}</p>")
        for order_id in exposure["working_order_ids"]:
            fields.append(f"<small>Working order at that time · {e(order_id)}</small>")
    if trade["exit"] is None:
        if trade["exit_signal"]:
            fields.append(leg("Exit signal", trade["exit_signal"]))
        fields.append("<p>No exit order recorded</p>")
    if trade["fills"] or any(order.get("pricing") == "native L3" for order in trade["orders"]):
        fields.append("<p><b>Paper fills</b></p>")
        if not trade["fills"]:
            fields.append("<small>No execution recorded</small>")
        for fill in trade["fills"]:
            fields.append(f"<small>{e(fill['action'])} · {e(fill['side'])} {e(fill['quantity'])} @ "
                          f"{price(fill['fill_price'], profile)} {e(profile['price_unit'])} · "
                          f"{e(fill['liquidity'])} · {time_at(fill)} · {prices(fill, profile)}"
                          f" · Order {e(fill['order_id'])}"
                          f"{' · Administrative close, excluded from trade data' if fill.get('trade_data') is False else ''}"
                          "</small>")
    return "".join(fields) + "</details>"


def card(event, profile, decider=None):
    """`decider`: for an answer row the second decider skipped, dict(answer=<decider_rows entry>, signal=<the signal's row>)."""
    if decider is not None and event.get("kind") == "answer" and event.get("action") == "skip":
        return decider_skip_card(decider["answer"], decider["signal"], profile)
    fields = [
        f"<strong>{e(' · '.join(str(event[k]) for k in ('rule', 'kind', 'action') if event.get(k)))}</strong>",
        f"<p>{e(event.get('reason', ''))}</p>",
    ]
    if event.get("kind") == "fill":
        fields.append(f"<small>{e(event['side'])} {e(event['quantity'])} @ "
                      f"{price(event['fill_price'], profile)} {e(profile['price_unit'])} · {e(event['liquidity'])}</small>")
        fields.append(f"<small>Order {e(event['order_id'])} · Fill {e(event['fill_id'])}</small>")
    if event["kind"] == "paper order" and event.get("placement"):
        detail = f"{e(event['order_side'])} {e(event['quantity'])} · {e(event['placement'])}"
        if event.get("limit_price") is not None:
            detail += f" · Limit {price(event['limit_price'], profile)} {e(profile['price_unit'])}"
        fields.append(f"<small>{detail}</small>")
    if event.get("order_id") and event["kind"] != "fill":
        fields.append(f"<small>Order {e(event['order_id'])}</small>")
    if event.get("order_status"):
        fields.append(f"<small>Order status · {e(event['order_status'])}</small>")
    elif event.get("execution_event") and event["execution_event"] != event.get("reason"):
        fields.append(f"<small>{e(event['execution_event'])}</small>")
    for key, label in (("remaining_quantity", "Order contracts remaining"),
                       ("remaining_contracts", "Trade inventory remaining")):
        if event.get(key) is not None:
            fields.append(f"<small>{label} · {e(event[key])}</small>")
    if event.get("administrative_reason"):
        fields.append(f"<small>{e(event['administrative_reason'])}</small>")
    if event.get("recorded_ns") is not None:
        seconds, nanos = divmod(int(event["recorded_ns"]), 1_000_000_000)
        recorded = datetime.fromtimestamp(seconds, ZoneInfo("America/New_York"))
        fields.append(f"<small>Journal, runner's clock · {recorded:%Y-%m-%d %H:%M:%S}.{nanos:09d} {recorded:%Z}</small>")
    if event.get("entry"):
        fields.append(f"<small>Entry · {prices(event['entry'], profile)} · {e(event['entry']['received'])} ns</small>")
    if "bid" in event or "ask" in event:
        label = "At fill" if event["kind"] == "fill" else "At decision"
        fields.append(f"<small>{label} · {prices(event, profile)}</small>")
    if event.get("print_price") is not None:
        fields.append(
            f"<small>Print {price(event['print_price'], profile)} · Reference print {price(event.get('reference_price'), profile)}"
            f" {e(profile['price_unit'])}</small>"
        )
    is_clock_event = event.get("expiry_references") and event.get("exchange") is None
    time_label = "Window expiry (ns)" if is_clock_event else "Tape receive time (ns)"
    for field, label in [
        ("price_response", "Print response"),
        ("entry_rule", "Opened by"),
        ("trade_id", "Trade"),
        ("received", time_label),
    ]:
        if event.get(field) is not None:
            fields.append(f"<small>{label} · {e(event[field])}</small>")
    if event.get("received") is not None:
        # The same tape time on the Eastern clock, with its trade day named.
        fields.append(f"<small>{time_label.removesuffix(' (ns)')} · {eastern_time(event['received'])}</small>")
    return "<article>" + "".join(fields) + "</article>"


def stop_details(state, rule=""):
    if state.get("status") == "active":
        return ""
    fields = []
    source = state.get("last_source") or {}
    end = state.get("capture_end") or {}
    if end:
        fields.append(f"<p>Recorder · {e(end.get('status', 'unknown'))}</p>")
    for label, value in (("Capture connection", end.get("connection_id")),
                         ("Last recorded MBO position", end.get("last_mbo_position")),
                         ("Last processed tape position", source.get("cursor")),
                         ("Last recorder receive time (ns)", end.get("last_received_ns"))):
        if value is not None:
            fields.append(f"<small>{label} · {e(value)}</small>")
    shutdown = state.get("shutdown") or {}
    for owner, trades in shutdown.get("remaining_working_orders", {}).items():
        if rule and rule != owner:
            continue
        for trade_id, tags in trades.items():
            for tag in tags:
                fields.append(f"<p>{e(owner)} · Working order {e(tag)}</p><small>Trade · {e(trade_id)}</small>")
    for issue in shutdown.get("errors", ()):
        if not rule or issue.get("rule") in (None, rule):
            fields.append(f"<p>Shutdown error · {e(issue['stage'])} · {e(issue['error'])}</p>")
            if issue.get("order_id"):
                fields.append(f"<small>{e(issue['rule'])} · Order {e(issue['order_id'])}</small>")
    for owner, positions in (state.get("paper_inventory") or {}).items():
        if rule and rule != owner:
            continue
        for trade_id, qty in positions.items():
            fields.append(f"<p>{e(owner)} · {e(qty)} contracts remaining</p><small>Trade · {e(trade_id)}</small>")
    return "".join(fields)


def run_history(market, rule, runs):
    return '<details><summary>Recent runs</summary><ul>' + "".join(
        '<li><a href="/?' + e(urlencode(dict(market=market, rule=rule, run=identifier))) + '">'
        + (e("trade day " + str(day)) + " · " if day else "") + e(identifier) + "</a> · " + e(status) + "</li>"
        for identifier, day, status in runs
    ) + "</ul></details>" if runs else ""


def older_events_link(market, rule, run, before):
    if before is None:
        return ""
    query = e(urlencode(dict(market=market, rule=rule, run=run, before=before)))
    return (f'<div><a href="/?{query}" hx-get="/event-history?{query}" '
            'hx-target="closest div" hx-swap="outerHTML">Earlier events</a></div>')


def page(market, rule, state, history=(), *, live=True, run="", trades=(), runs=(), earlier=None, archived_page=False, journal_cursor=None,
         skips=None):
    profiles = markets()
    profile = profiles[market]
    rules = catalogue()
    if rule and rule not in profile["rules"]:
        raise ValueError("unknown strategy for this market")

    def options(items, selected):
        return "".join(
            f'<option value="{e(k)}"' + (" selected" if k == selected else "") + f">{e(v)}</option>"
            for k, v in items
        )

    definition = (
        (
            '<details><summary>Rule definition</summary><p class="spec">'
            + e(rules[rule]["specification"])
            + "</p></details>"
        )
        if rule
        else ""
    )
    if not live and not rule:
        definition = "".join(
            "<details><summary>"
            + e(key)
            + '</summary><p class="spec">'
            + e(rules[key]["specification"])
            + "</p></details>"
            for key in profile["rules"]
        )
    history = list(history)
    displayed = state.get("run", "")
    if journal_cursor is None:
        journal_cursor = history[-1]["sequence"] if history else -1
    stream_params = dict(market=market, rule=rule or "", after=journal_cursor)
    if run:
        stream_params["run"] = run
    else:
        stream_params.update(latest=1, displayed=displayed)
    query = urlencode(stream_params)
    latest_url = "/?" + urlencode(dict(market=market, rule=rule))
    chart_params = dict(market=market, rule=rule or "")
    if run:
        chart_params["run"] = run
    chart = "/api/chart?" + urlencode(chart_params) if live and not archived_page else ""
    return Template(Path(__file__).with_name("monitor.html").read_text(encoding="utf8")).substitute(
        title=e(profile["name"]),
        asset=e(profile["asset"]),
        venue=e(profile["venue"]),
        status=e(state["status"]),
        stop_details=stop_details(state, rule),
        markets=options([(k, v["name"]) for k, v in profiles.items()], market),
        rules=options([("", "All strategies")] + [(k, k) for k in profile["rules"]], rule or ""),
        run=e(run),
        displayed_run=e(displayed or run),
        run_url=e("/?" + urlencode(dict(market=market, rule=rule, run=displayed or run))),
        hide_run="" if displayed or run else "hidden",
        earlier=older_events_link(market, rule, displayed, earlier),
        trade_day=e(f"trade day {state['trade_day']}" if state.get("trade_day") else ""),
        latest_link=f'<a href="{e(latest_url)}">Follow latest run</a>' if run and live else "",
        run_history=run_history(market, rule, runs) if live else "",
        hide_filters="" if live else 'style="display:none"',
        definition=definition,
        trade_section=(
            '<section aria-labelledby="trades-title"><h2 id="trades-title">Trades</h2><div id="trades">'
            + "".join(trade_card(trade, profile) for trade in trades)
            + '</div><p class="empty-trades">No trades recorded.</p></section>'
            '<h2>Events</h2>' if live or rule else ""
        ),
        cards="".join(card(row, profile, (skips or {}).get(row.get("sequence"))) for row in reversed(history)),
        stream=e("/stream?" + query) if live and not archived_page else "",
        chart=e(chart),
        hide_chart="" if chart else "hidden",
    )
