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
