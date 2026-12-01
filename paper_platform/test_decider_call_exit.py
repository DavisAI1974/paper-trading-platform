"""Checks of the plan's third kind of exit, exit.decider_call (ticket 50, P1).

No tape and no engine run: the plan files are the real ones in execution_plans/, the rules the real catalogue, and the
signals handed to `instructions` are written here, each as only the keys that method reads (a research signal's
shape, not market data).
"""

import json
from pathlib import Path

import pytest

from paper_platform.paper_execution import PaperExecution
from paper_platform.rulebook import catalogue

_PLANS = Path(__file__).resolve().parent / "execution_plans"
_GIVEBACK = _PLANS / "ngx3-12be6ea6e40347def5f574b1c2f36093bba99200-giveback20.json"
_CALL = _PLANS / "ngx3-12be6ea6e40347def5f574b1c2f36093bba99200-decidercall.json"


def _make(path, run="r"):
    return PaperExecution(json.loads(path.read_text()), catalogue(), lambda *a, **k: None, run=run)


def _close(**more):
    return dict(dict(rule="CL01", action="close", side="buy", trade_id="t1", reason="the rule's own close"), **more)


def test_the_new_plan_is_the_giveback_plan_byte_for_byte_but_for_its_exit():
    old = b'  "exit": {\n    "give_back_fraction": "0.2"\n  },\n'
    new = b'  "exit": {\n    "decider_call": true\n  },\n'
    assert _GIVEBACK.read_bytes().count(old) == 1
    assert _GIVEBACK.read_bytes().replace(old, new) == _CALL.read_bytes()


def test_every_existing_plan_parses_and_the_new_exit_is_off_in_all_of_them():
    plans = sorted(_PLANS.glob("*.json"))
    assert _CALL in plans and len(plans) >= 6
    for path in plans:
        plan = json.loads(path.read_text())
        if "decider_call" in (plan.get("exit") or {}):
            continue
        ex = _make(path)
        assert ex.decider_call is False
        want = plan.get("exit", {}).get("give_back_fraction")
        assert (ex.give_back is None) == (want is None)
        assert ex.give_back is None or str(ex.give_back) == "1/5"


def test_the_new_plan_arms_no_giveback_and_asks_the_call():
    ex = _make(_CALL)
    assert ex.give_back is None and ex.decider_call is True
    assert getattr(ex, "also_before_profit", False) is False


@pytest.mark.parametrize("exit_policy", [
    dict(decider_call=False), dict(decider_call="yes"), dict(decider_call=True, give_back_fraction="0.2"),
    dict(decider_call=True, also_before_profit=True), dict(decider_call=True, extra=1)])
def test_a_malformed_decider_call_exit_is_refused(exit_policy):
    plan = json.loads(_CALL.read_text())
    plan["exit"] = exit_policy
    with pytest.raises(ValueError):
        PaperExecution(plan, catalogue(), lambda *a, **k: None, run="r")


def test_the_decider_call_exit_needs_the_runs_id():
    with pytest.raises(ValueError):
        _make(_CALL, run=None)


def test_under_the_decider_call_a_rules_own_close_sends_no_order_as_under_the_giveback():
    for path in (_CALL, _GIVEBACK):
        ex = _make(path)
        assert list(ex.instructions(_close())) == []
        assert list(ex.instructions(dict(_close(), action="exit"))) == []
        # the end of the stretch and every administrative close still close
        ended = _close(reason="trade day ended")
        assert list(ex.instructions(ended))[0] == ended
        admin = _close(trade_data=False)
        assert list(ex.instructions(admin))[0] == admin
        opening = dict(_close(), action="open")
        assert list(ex.instructions(opening))[0] == opening


def test_under_a_plan_with_no_such_exit_a_rules_close_sends_an_order_again():
    ex = _make(_PLANS / "ngx3-12be6ea6e40347def5f574b1c2f36093bba99200.json")
    got = list(ex.instructions(_close()))
    assert got[0] == _close() and len(got) > 1  # the rule's own order, then its followers' as before


# ---- P2: the hold call asked inside the step (paper_execution.ask_hold_calls).
# The tick's identity and its best bid and best offer are a real kept tick (signal 11 of paper run 036ed..., read by
# test_answers from markets-data at its named commit): _R, _BID, _ASK and the file reference _REF stay as stored.
from paper_platform.test_answers import _ASK, _BID, _R, _REF  # noqa: E402


# ------------------------------------------------------------------ SEPARATED SECTION: a real tick in a message wrapper
# The kept journal holds the tick's identity, its best bid and offer and the reference of the file it was read from, and holds NO
# message (no order change, no action, side, size, price, order id, flags). So every message below is a real tick's values in a
# wrapper this check builds, and each thing the stored record does not hold is named here:
# change: the wrapper's `period` ("trade day"); `cursor` and `record_index` (0, 1, 2 for the three messages in the order they are
# handed, where the stored tick's own index is _REF[1]); `raw.ts_event` (received - 1 ns); `raw.action`, `raw.side`, `raw.size`
# (5), `raw.price` (the real best offer for the offer, the real best bid for the bid), `raw.flags` (128), `raw.sequence`
# (the message's index), `raw.instrument_id` (150611, the plan's); `order_change` (the offer rests as the order 7 of side A, the
# bid as the order 8 of side B: two orders of two ids, and the third message repeats the bid's order 8 unchanged); the three
# received times (_R - 1, _R, _R + 1000 ns, or the one a check hands in). What is real in each: source_sha256 (_REF[0]),
# best_bid (_BID), best_ask (_ASK).
def _message(received, action, order_change, reference_index, side="B", price=_BID, order_id=8):
    return dict(period="trade day", cursor=reference_index, source_sha256=_REF[0], record_index=reference_index,
                best_bid=_BID, best_ask=_ASK, order_change=order_change,
                raw=dict(instrument_id=150611, ts_event=received - 1, ts_recv=received, action=action, side=side,
                         size=5, price=price, order_id=order_id, flags=128, sequence=reference_index))


# CHECK DEVICES, named as devices (they are not deciders and decide nothing about a market): they answer in the
# hold call's shape, one entry for every option the question offered.
def _options(says, picked=None, extra=()):
    rows = [dict(name=n, says=says.get(n, "no reading"), read=["col"], reason=f"device reason for {n}",
                 disposition="picked" if n == picked else "not picked: device, " + ("it says stay" if says.get(n) != "close"
                                                                                     else "another option was picked"))
            for n in ("rule_close", "give_back")]
    return rows + list(extra)


def always_stay(q):
    """DEVICE: stays at every call, every option recorded not picked."""
    return dict(action="stay", picked=None, options=_options({}))


def close_at_first_call(q):
    """DEVICE: closes at the first call it is asked, resting the close on the give-back option."""
    return dict(action="close", picked="give_back", options=_options({"give_back": "close"}, picked="give_back"))


def _held(plan=_CALL, hook=None, long=True):
    if _BID is None:
        pytest.skip("the kept tick is not in markets-data")
    rows = []
    ex = PaperExecution(json.loads(plan.read_text()), catalogue(), lambda kind, **f: rows.append((kind, f)), run="r")
    ex.hold_hook = hook
    # a resting offer of 5 on the real best offer and a resting bid of 5 on the real best bid (the matching engine
    # finds no market, and fills nothing, while either side of its book is empty), then the trade's position as its
    # fill left it (stand-in)
    ex.market(_message(_R - 1, "A", dict(old=None, new=(_ASK, 5, "A", 0)), 0, side="A", price=_ASK, order_id=7))
    ex.market(_message(_R, "A", dict(old=None, new=(_BID, 5, "B", 0)), 1))
    venue = ex.venues["CL01"]
    venue.inventory["t1"] = 1 if long else -1
    venue.cash["t1"] = -_ASK if long else _BID
    venue.holding.add("t1")
    return ex, venue, rows


def _next(ex, at=None):
    same = dict(old=(_BID, 5, "B", 0), new=(_BID, 5, "B", 0))
    ex.market(_message(_R + 1000 if at is None else at, "M", same, 2))


def test_no_hook_set_no_call_and_no_close():
    ex, venue, rows = _held(hook=None)
    n = len(rows)
    _next(ex)
    assert len(rows) == n and venue.inventory["t1"] == 1


def test_a_stay_answer_sends_no_order_and_the_question_holds_what_the_platform_knows():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or always_stay(q))
    n = len(rows)
    _next(ex)
    assert [k for k, f in rows[n:]] == ["hold call"] and venue.inventory["t1"] == 1
    assert asked == [dict(rule="CL01", trade_id="t1", side="long", contracts=1, received=_R + 1000,
                          reference=[_REF[0], 2], best_bid=_BID, best_offer=_ASK,
                          rule_close=dict(signalled=False, reason=None, received=None),
                          give_back=dict(fraction="1/5", open_profit=_BID - _ASK, highest_open_profit=_BID - _ASK,
                                         armed=_BID - _ASK > 0, would_close=False))]


def test_a_close_answer_crosses_for_the_contracts_held_at_that_messages_time_and_book():
    ex, venue, rows = _held(hook=close_at_first_call)
    n = len(rows)
    _next(ex)
    new = rows[n:]
    order = [f for k, f in new if k == "paper order"]
    assert len(order) == 1
    o = order[0]
    assert o["exit_policy"] == "decider call" and o["reason"] == "device reason for give_back" and o["hold_call_read"] == ["col"] and o["picked"] == "give_back"
    assert o["action"] == "close" and o["order_side"] == "sell" and o["quantity"] == 1 and o["placement"] == "cross"
    assert o["received"] == _R + 1000 and o["reference"] == (_REF[0], 2) and o["order_id"].startswith("r-holdcall-CL01-t1-")
    fills = [f for k, f in new if k == "fill"]
    assert len(fills) == 1 and fills[0]["fill_price"] == _BID and fills[0]["quantity"] == 1
    assert fills[0]["received"] == _R + 1000 and venue.inventory["t1"] == 0 and "t1" not in venue.holding


def test_a_short_is_asked_with_the_offer_side_and_a_trade_with_an_order_working_is_not_asked():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or always_stay(q), long=False)
    _next(ex)
    assert asked[0]["side"] == "short" and asked[0]["contracts"] == 1
    venue.active_orders["t1"] = {"working"}
    _next(ex)
    assert len(asked) == 1


def test_a_malformed_answer_is_refused_journaled_and_the_trade_stays():
    good = close_at_first_call({})
    bads = [None, dict(action="close"), dict(action="buy"), dict(action="close", reason="x"),
            dict(good, options=[e for e in good["options"] if e["name"] != "rule_close"]),  # an offered option missing
            dict(good, options=[dict(e, reason="") if e["name"] == "give_back" else e for e in good["options"]]),
            dict(good, picked="nothing"), dict(good, picked="rule_close"),
            dict(good, options=[dict(e, disposition="picked") for e in good["options"]]),
            dict(good, options=[dict(e, disposition="not picked: x") for e in good["options"]]),
            dict(good, options=[dict(e, disposition="not picked") for e in good["options"]]),
            dict(good, options=[dict(e, says="stay") if e["name"] == "give_back" else e for e in good["options"]]),
            dict(always_stay({}), picked="give_back")]
    for bad in bads:
        ex, venue, rows = _held(hook=lambda q, bad=bad: bad)
        n = len(rows)
        _next(ex)
        new = rows[n:]
        assert [k for k, f in new] == ["hold call"], bad
        assert new[0][1]["outcome"] == "refused" and new[0][1]["reason"], bad
        assert venue.inventory["t1"] == 1 and not venue.active_orders.get("t1")


def test_under_the_giveback_plan_the_hook_is_never_asked():
    asked = []
    ex, venue, rows = _held(plan=_GIVEBACK, hook=lambda q: asked.append(q) or dict(action="close", reason="x"))
    _next(ex)
    assert asked == []


def test_the_waiting_in_the_hook_is_counted_as_the_deciders_waiting_is():
    from paper_platform.session import Session
    s = object.__new__(Session)
    s.waited_ns = 0
    got = s._timed_hold_call(lambda q: dict(action="stay", q=q))({"a": 1})
    assert got == dict(action="stay", q={"a": 1}) and s.waited_ns > 0


# ---- the seam carries a set of options (ticket 50, P2 a to d)

def test_a_the_question_reads_the_rule_close_and_the_give_back_and_sends_nothing():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or always_stay(q))
    ex.instructions(_close(received=_R))  # a generator: nothing happens until it is walked
    assert list(ex.instructions(_close(received=_R + 5, reason="the rule's own close"))) == []
    _next(ex)
    q = asked[0]
    assert q["rule_close"] == dict(signalled=True, reason="the rule's own close", received=_R + 5)
    # the give-back's own arithmetic: cash paid at the offer, the contract valued at the bid, no mid
    assert q["give_back"]["open_profit"] == (-_ASK) + _BID and q["give_back"]["highest_open_profit"] == q["give_back"]["open_profit"]
    assert q["give_back"]["would_close"] is False
    assert venue.inventory["t1"] == 1 and not any(k in ("paper order", "fill") for k, f in rows)


def test_a_the_give_back_reading_follows_a_fall_from_the_highest_as_exit_on_give_back_does():
    # change: the position is bought at 0 cash paid (a stand-in) so that the open profit is the bid, then the bid falls
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or always_stay(q))
    venue.cash["t1"] = -(_BID - 1000)  # a stand-in cost, 1000 below the bid: highest open profit 1000 at this bid
    _next(ex)
    assert asked[-1]["give_back"]["highest_open_profit"] == 1000 and asked[-1]["give_back"]["would_close"] is False
    venue.peak["t1"] = 10000  # a stand-in highest: the open profit 1000 is far below it
    _next(ex)
    assert asked[-1]["give_back"]["would_close"] is True and asked[-1]["give_back"]["armed"] is True
    assert venue.inventory["t1"] == 1  # a reading sends no order


def test_b_the_answer_names_its_options_and_a_close_rests_on_a_picked_one():
    ex, venue, rows = _held(hook=close_at_first_call)
    n = len(rows)
    _next(ex)
    call = [f for k, f in rows[n:] if k == "hold call"]
    assert len(call) == 1 and call[0]["outcome"] == "close" and call[0]["picked"] == "give_back"
    assert [(e["name"], e["says"], e["disposition"][:10]) for e in call[0]["options"]] == [
        ("rule_close", "no reading", "not picked"), ("give_back", "close", "picked")]


def test_c_every_call_is_journaled_with_its_whole_options_list():
    # a stay
    ex, venue, rows = _held(hook=always_stay)
    n = len(rows)
    _next(ex)
    stay = [f for k, f in rows[n:] if k == "hold call"]
    assert len(stay) == 1 and stay[0]["outcome"] == "stay" and stay[0]["picked"] is None
    assert [e["name"] for e in stay[0]["options"]] == ["rule_close", "give_back"]
    assert all(e["disposition"].startswith("not picked: ") for e in stay[0]["options"])
    # a trade not asked because an order is working
    venue.active_orders["t1"] = {"working"}
    n = len(rows)
    _next(ex)
    skipped = [f for k, f in rows[n:] if k == "hold call"]
    assert len(skipped) == 1 and skipped[0]["outcome"] == "not asked" and "order is working" in skipped[0]["reason"]
    # a close journals the call and its order
    ex, venue, rows = _held(hook=close_at_first_call)
    n = len(rows)
    _next(ex)
    order = [f for k, f in rows[n:] if k == "paper order"][0]
    assert order["picked"] == "give_back" and [e["name"] for e in order["options"]] == ["rule_close", "give_back"]


def test_d_nothing_closes_under_the_decider_call_but_a_picked_option_the_end_and_the_administrative_closes():
    # a rule's own close and the give-back's would-close are readings: with the always-stay device no order goes
    ex, venue, rows = _held(hook=always_stay)
    list(ex.instructions(_close(received=_R)))
    venue.peak["t1"] = 10 ** 9  # a stand-in highest, so that the give-back would close
    _next(ex)
    assert not [k for k, f in rows if k in ("paper order", "fill")] and venue.inventory["t1"] == 1
    # the give-back plan arms the give-back as before and asks no hook; a plan with no exit sends a rule's own order
    ex, venue, rows = _held(plan=_GIVEBACK, hook=always_stay)
    assert ex.give_back is not None and ex.decider_call is False and ex.rule_closes == {}
    list(ex.instructions(_close()))
    assert ex.rule_closes == {}
    assert list(_make(_PLANS / "ngx3-12be6ea6e40347def5f574b1c2f36093bba99200.json").instructions(_close()))
    # the end of the stretch and an administrative close still close
    ex = _make(_CALL)
    assert list(ex.instructions(_close(reason="trade day ended")))
    assert list(ex.instructions(_close(trade_data=False)))


def test_c_the_journal_rows_of_fifty_messages_with_the_always_stay_device_are_one_per_trade_per_message():
    # STAND-IN, named: fifty messages on the kept tick's own book (one message wrapper, fifty reference indexes),
    # one trade held throughout. The count is the journal's size per held trade for 50 rows.
    ex, venue, rows = _held(hook=always_stay)
    n = len(rows)
    for i in range(50):
        same = dict(old=(_BID, 5, "B", 0), new=(_BID, 5, "B", 0))
        ex.market(_message(_R + 1000 + i, "M", same, 2 + i))
    assert [k for k, f in rows[n:]] == ["hold call"] * 50


# ---- P6 (run 464): the question carries every offered entry's reading (ticket 50)
# The tick is the same real kept tick as above. CHECK DEVICES, named as devices: a readings hook that offers two entries by name
# (it reads nothing of a market) and answers in the hold call's shape.
def _offered():
    return [dict(name=n, label=n.upper(), says="stay", reason=f"device reading of {n}", read=["col"], reading=dict(x=i))
            for i, n in enumerate(("extra_a", "extra_b"))]


def _answer_with(says_extra="stay", drop=None, picked=None):
    extra = [dict(e, disposition="not picked: device") for e in _offered() if e["name"] != drop]
    return dict(action="stay", picked=None, options=_options({}, extra=extra))


def test_p6_the_question_holds_every_offered_entrys_reading_and_the_row_records_it_with_the_answers_dispositions():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or _answer_with())
    ex.readings_hook = lambda q: _offered()
    n = len(rows)
    _next(ex)
    q = asked[0]
    assert q["offered"] == _offered() and "rule_close" in q and "give_back" in q
    call = [f for k, f in rows[n:] if k == "hold call"]
    assert len(call) == 1 and call[0]["outcome"] == "stay"
    assert call[0]["question"]["offered"] == _offered()
    assert [e["name"] for e in call[0]["options"]] == ["rule_close", "give_back", "extra_a", "extra_b"]
    assert all(e["disposition"].startswith("not picked: ") for e in call[0]["options"])


def test_p6_an_answer_missing_one_offered_entry_is_refused_and_the_trade_stays():
    ex, venue, rows = _held(hook=lambda q: _answer_with(drop="extra_b"))
    ex.readings_hook = lambda q: _offered()
    n = len(rows)
    _next(ex)
    new = rows[n:]
    assert [k for k, f in new] == ["hold call"] and new[0][1]["outcome"] == "refused" and "extra_b" in new[0][1]["reason"]
    assert venue.inventory["t1"] == 1


def test_p6_a_readings_hook_that_names_an_entry_twice_or_a_platform_entry_is_refused_not_asked():
    for bad in ([dict(_offered()[0]), dict(_offered()[0])], [dict(_offered()[0], name="give_back")], [{"label": "no name"}], "no"):
        asked = []
        ex, venue, rows = _held(hook=lambda q: asked.append(q) or _answer_with())
        ex.readings_hook = lambda q, bad=bad: bad
        n = len(rows)
        _next(ex)
        assert asked == [] and [k for k, f in rows[n:]] == ["hold call"] and rows[n][1]["outcome"] == "refused", bad
        assert venue.inventory["t1"] == 1


def test_p6_with_no_readings_hook_the_question_and_the_row_are_as_before():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or always_stay(q))
    n = len(rows)
    _next(ex)
    assert "offered" not in asked[0] and "offered" not in [f for k, f in rows[n:]][0]["question"]


def test_p6_a_session_with_a_readings_hook_needs_a_hold_call():
    from paper_platform.session import Session
    import inspect
    assert "hold_readings" in inspect.signature(Session.__init__).parameters
