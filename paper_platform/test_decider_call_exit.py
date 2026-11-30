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
# test_answers from markets-data). STAND-IN, named: the message wrapper around them (the keys market() reads), the
# one resting bid that gives the cross something to take, and the trade's position (set as a fill would set it).
from paper_platform.test_answers import _ASK, _BID, _R, _REF  # noqa: E402


def _message(received, action, order_change, reference_index, side="B", price=_BID):
    return dict(period="trade day", cursor=reference_index, source_sha256=_REF[0], record_index=reference_index,
                best_bid=_BID, best_ask=_ASK, order_change=order_change,
                raw=dict(instrument_id=150611, ts_event=received - 1, ts_recv=received, action=action, side=side,
                         size=5, price=price, order_id=7, flags=128, sequence=reference_index))


def _held(plan=_CALL, hook=None, long=True):
    if _BID is None:
        pytest.skip("the kept tick is not in markets-data")
    rows = []
    ex = PaperExecution(json.loads(plan.read_text()), catalogue(), lambda kind, **f: rows.append((kind, f)), run="r")
    ex.hold_hook = hook
    # a resting offer of 5 on the real best offer and a resting bid of 5 on the real best bid (the matching engine
    # finds no market, and fills nothing, while either side of its book is empty), then the trade's position as its
    # fill left it (stand-in)
    ex.market(_message(_R - 1, "A", dict(old=None, new=(_ASK, 5, "A", 0)), 0, side="A", price=_ASK))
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


def test_a_stay_answer_sends_nothing_and_the_question_holds_only_what_the_platform_knows():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or dict(action="stay"))
    n = len(rows)
    _next(ex)
    assert len(rows) == n and venue.inventory["t1"] == 1
    assert asked == [dict(rule="CL01", trade_id="t1", side="long", contracts=1, received=_R + 1000,
                          reference=[_REF[0], 2], best_bid=_BID, best_offer=_ASK)]


def test_a_close_answer_crosses_for_the_contracts_held_at_that_messages_time_and_book():
    ex, venue, rows = _held(hook=lambda q: dict(action="close", reason="a stand-in reason", read=["col"]))
    n = len(rows)
    _next(ex)
    new = rows[n:]
    order = [f for k, f in new if k == "paper order"]
    assert len(order) == 1
    o = order[0]
    assert o["exit_policy"] == "decider call" and o["reason"] == "a stand-in reason" and o["hold_call_read"] == ["col"]
    assert o["action"] == "close" and o["order_side"] == "sell" and o["quantity"] == 1 and o["placement"] == "cross"
    assert o["received"] == _R + 1000 and o["reference"] == (_REF[0], 2) and o["order_id"].startswith("r-holdcall-CL01-t1-")
    fills = [f for k, f in new if k == "fill"]
    assert len(fills) == 1 and fills[0]["fill_price"] == _BID and fills[0]["quantity"] == 1
    assert fills[0]["received"] == _R + 1000 and venue.inventory["t1"] == 0 and "t1" not in venue.holding


def test_a_short_is_asked_with_the_offer_side_and_a_trade_with_an_order_working_is_not_asked():
    asked = []
    ex, venue, rows = _held(hook=lambda q: asked.append(q) or dict(action="stay"), long=False)
    _next(ex)
    assert asked[0]["side"] == "short" and asked[0]["contracts"] == 1
    venue.active_orders["t1"] = {"working"}
    _next(ex)
    assert len(asked) == 1


def test_a_malformed_answer_is_refused():
    for bad in (None, dict(action="close"), dict(action="buy"), dict(action="close", reason="")):
        ex, venue, rows = _held(hook=lambda q, bad=bad: bad)
        with pytest.raises(ValueError):
            _next(ex)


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
