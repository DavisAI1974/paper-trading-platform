"""THE FACTS A CL RULE STANDS ON (ticket 50, run 464, P5a). Greg, 2026-11-30: "17 CL rules keep their logic in the engine rather
than in their rule files, can't we pull that logic out ? We made the engine, it's our decision".

A FACT is one thing that is so at a tick, given what has been seen up to that tick and nothing later. Each is named in the words
the old code's own reasons and the rule's specification use, says what it reads, and is worked out here from the tick's fields
and the running state alone. `claude_rules.py` and `unsided_print_rules.py` are the reference and are NOT changed; this module
works out the same things, one named function each, and `cl_rules_from_files.py` joins them as each rule file says.

Three kinds:
  ARMING facts (`FACTS`): seen at a tick, they arm the rules whose file names them (`arms_on`);
  STANDING facts (`STANDING`): so or not so for an armed signal's conditions at the end of an exchange event, and after it;
  CLOSING facts (`CLOSING`): the rule's own ways of ending, each returning its reason or None, tried in the file's order.
"""

from collections import deque

from databento_dbn import F_LAST
from root.calcs.quote_runs import FACT_NAMES, STEP_BACK, QuoteRuns


def sign(value):
    return 0 if value is None else (value > 0) - (value < 0)


# -------------------------------------------------------------------------------------------------- the names
# name -> what it reads (the tick's fields and the running state), in words
FACTS = {
    "reload_of_a_resting_order_same_size_or_larger": "the book change of this message (old, new, filled in event) of the order that "
        "filled at the standing first level; running: the first level's start, the reloads already seen",
    "only_fills_at_the_standing_best": "running: the first level of a quote (start, hit, disturbed); the quote at this tick",
    "hump_began_on_a_trade_on_the_prior_dipole_side": "exhaustion, exhaustion_prior_read, dipole_before, trade, aggressor; running: the hump",
    "first_print_step_with_quote_change_and_same_side_exhaustion": "leg, bid, ask, price, exhaustion; running: the leg, the quotes at the last print step",
    "first_step_of_a_run_by_removal_of_a_filled_order": "quote_facts (step 1), the book change of this message",
    "first_step_of_a_run_by_cancellation_without_a_trade": "quote_facts (step 1), the book change of this message",
    "second_step_of_a_run_after_every_initial_order_at_the_first_level_left_by_fill": "quote_facts (step 2); running: the first level's cohort and departures",
    "second_step_of_a_run_after_every_initial_order_at_the_first_level_was_pulled": "quote_facts (step 2); running: the first level's cohort, departures and hits",
    "second_step_of_a_quote_run_against_the_dipole": "quote_facts (step 2), dipole",
    "return_after_one_step_back": "quote_facts (step 1); running: the last two ended runs of the quote",
    "later_quote_step_confirms_a_trade_born_opposing_hump": "quote_facts, event; running: the hump",
    "both_quotes_stepped_the_same_way": "quote_facts, ask, bid; running: the steps of the two quotes since they last differed",
    "first_opposing_print_at_the_latest_step_of_a_run": "trade, aggressor, price, the quote; running: the quote's latest run",
    "one_aggressor_side_filled_multiple_levels_in_the_exchange_event": "the event's aggressor sides and fill prices (known at the event's last message)",
    "unsided_print_showed_a_quote_step_of_a_new_run": "the print with no side; the quote's own run facts at the print",
    "first_unsided_print_at_the_quote_since_its_last_step": "the print with no side, its price, the quote; running: the quote's last step",
}
STANDING = {
    "not_in_settlement": "the tick's settlement flag",
    "run_stands": "running: the quote's run (its start and the steps it has made)",
    "leg_stands": "running: the trade leg",
    "hump_stands": "running: the hump",
    "level_undisturbed": "running: the first level of the quote (its start, disturbed)",
    "order_not_gone": "running: the orders seen to leave the book",
    "pair_stands": "running: the start of the pair of quote steps",
    "no_trade_in_the_exchange_event": "running: the aggressor sides of the event so far",
    "aggressor_of_the_facts_side_in_the_exchange_event": "running: the aggressor sides of the event so far",
}
CLOSING = {
    "standing_facts_lost": "the standing facts of the signal's conditions (run, leg, hump, level, order, pair) no longer all so",
    "first_step_back_of_the_run": "quote_facts; the signal's third-step record",
    "standing_level_gave": "running: the first level of the quote and its runs",
    "reloaded_order_left_the_book": "the book change of this message",
    "quote_stepped_away_from_the_reload": "quote_facts",
    "quote_stepped_through_the_reloaded_level": "the quote at this tick",
    "swept_quote_stepped_back": "quote_facts",
    "first_step_back_of_the_quote_after_the_unsided_step": "the unsided module's quote facts",
    "hump_ended_as_prints_left_its_span": "TIMER: the exhaustion line when its oldest trade leaves its span, between two messages",
}


class ClFacts:
    """The running state of `claude_rules.ClaudeRules` (same names) and its arming facts, one named fact for each `arm` call."""

    def __init__(self):
        self.runs = {}
        self.ended = {"bid": deque(maxlen=2), "ask": deque(maxlen=2)}
        self.levels = {}
        self.hump = None
        self.together = {}
        self.pair_start = None
        self.leg = None
        self.stretch = None
        self.reload_seen = set()
        self.gone = set()
        self.trades = set()
        self.fill_prices = set()
        self.previous_quotes = {}
        self.last_print = None

    # ---- standing facts: each answers for a signal's conditions `c`; a key the conditions do not hold is not asked
    def run_stands(self, c, t=None):
        run = self.runs.get(c.get("quote"))
        return not ("run" in c and (not run or run["start"] != c["run"] or run["moves"] > c.get("max_steps", float("inf"))))

    def leg_stands(self, c, t=None):
        return not ("leg" in c and c["leg"] != self.leg)

    def hump_stands(self, c, t=None):
        return not ("hump" in c and (self.hump is None or self.hump["start"] != c["hump"]))

    def level_undisturbed(self, c, t=None):
        name = c.get("quote")
        return not ("level" in c and (name not in self.levels or self.levels[name]["start"] != c["level"] or self.levels[name]["disturbed"]))

    def order_not_gone(self, c, t=None):
        return not ("order" in c and c["order"] in self.gone)

    def pair_stands(self, c, t=None):
        return not ("pair" in c and c["pair"] != self.pair_start)

    def not_in_settlement(self, c, t):
        return not t["settlement"]

    def no_trade_in_the_exchange_event(self, c, t=None):
        return not (c.get("no_trade") and self.trades)

    def aggressor_of_the_facts_side_in_the_exchange_event(self, c, t=None):
        return not ("require_side" in c and ("B" if c["require_side"] == 1 else "A") not in self.trades)

    def standing(self, name, c, t):
        return getattr(self, name)(c, t)

    # ---- the facts of one message
    def observe(self, m, t, pending):
        """Update the running state with this message and return its arming facts, in the order the reference arms them:
        [dict(fact, direction, identity, side?, values)]. `pending` is the reader's list of armed signals (the book-order
        bookkeeping of `gone` reads it, as the reference does). At the event's last message the event's own fact is added."""
        out = []

        def fact(name, direction, identity, **values):
            out.append(dict(fact=name, direction=direction, identity=identity, values=values))

        raw = m["raw"]
        action, pos, event = raw["action"], t["position"], t["event"]
        if t["trade"]:
            self.trades.add(t["aggressor"])
        if action == "F":
            self.fill_prices.add(raw["price"])
        old, new, filled = (m["order_change"][k] for k in ("old", "new", "filled_in_event"))
        oid = raw["order_id"]
        self.gone = {key for key in self.gone if any(p["conditions"].get("order") == key for p in pending)}
        if old and new is None:
            self.gone.add((oid, old[3]))
        previous_cohorts = {}
        for name, tag, direction in [("bid", "B", -1), ("ask", "A", 1)]:
            previous = self.previous_quotes.get(name)
            level = self.levels.get(name)
            if level and old and old[2] == tag and old[0] == previous:
                if action == "F":
                    level["hit"] = True
                    if oid in level["cohort"]:
                        level["cohort_hit"] = True
                if action in ("M", "C"):
                    if new is None or new[0] != old[0]:
                        if oid in level["cohort"]:
                            level["cohort"].remove(oid)
                            level["departures"].add("fill" if filled and new is None else "pull")
                    if (new and (new[0] != old[0] or new[1] > old[1]) or not filled and (not new or new[1] != old[1])):
                        level["disturbed"] = True
                    if filled and new and new[0] == old[0] and new[1] >= old[1]:
                        key = (oid, old[3])
                        if key not in self.reload_seen:
                            self.reload_seen.add(key)
                            fact("reload_of_a_resting_order_same_size_or_larger", direction, (pos, oid),
                                 order=key, quote=name, price=old[0])
            if (level and action in ("A", "M") and new and new[2] == tag and new[0] == previous and (not old or old[0] != new[0])):
                level["disturbed"] = True
            if level and level["hit"] and not level["disturbed"] and t[name] == previous:
                key = (name, level["start"])
                if not level["armed"]:
                    fact("only_fills_at_the_standing_best", direction, key, quote=name, level=level["start"])
                    level["armed"] = True
            if t[name] != previous:
                previous_cohorts[name] = level
                visible = m["entered_levels"].get(tag)
                self.levels[name] = dict(start=pos, cohort=set(visible or ()), known=bool(visible), hit=False, cohort_hit=False,
                                         disturbed=False, armed=False, departures=set())

        after = sign(t["exhaustion"])
        if not self.hump or self.hump["direction"] != after:
            self.hump = None
            if after and after != sign(t["exhaustion_prior_read"]) and t["trade"] and t["aggressor"]:
                self.hump = dict(start=pos, direction=after, event=event, opposite=sign(t["dipole_before"]) == -after)
                if sign(t["dipole_before"]) == after:
                    fact("hump_began_on_a_trade_on_the_prior_dipole_side", after, pos, hump=pos)
        if t["trade"]:
            price = t["price"]
            leg = t["leg"][0]
            if leg != self.leg and leg is not None and self.stretch:
                direction = 1 if t["leg"][1] == "up" else -1
                if after == direction and self.stretch != (t["bid"], t["ask"]):
                    fact("first_print_step_with_quote_change_and_same_side_exhaustion", direction, leg, leg=leg)
            self.leg = leg
            if price != self.last_print:
                self.stretch = (t["bid"], t["ask"])
                self.last_print = price

        for qf in t["quote_facts"]:
            name = qf["quote"].split()[-1]
            direction = 1 if qf["direction"] == "up" else -1
            moves, start = qf["moves"], qf["run_start_position"]
            if qf["fact"] == STEP_BACK:
                self.ended[name].append((direction, moves))
                continue
            self.runs[name] = dict(start=start, moves=moves, direction=direction, last=pos, tested=False)
            identity = (name, start)
            outward = (name == "ask") == (direction > 0)
            if moves == 1 and outward and old and old[0] == qf["price_before_tick"] and new is None:
                if filled:
                    fact("first_step_of_a_run_by_removal_of_a_filled_order", direction, identity, quote=name, run=start)
                elif action == "C":
                    fact("first_step_of_a_run_by_cancellation_without_a_trade", direction, identity, quote=name, run=start)
            if moves == 2:
                cohort = previous_cohorts.get(name)
                if outward and cohort and cohort["known"] and not cohort["cohort"]:
                    if cohort["departures"] == {"fill"}:
                        fact("second_step_of_a_run_after_every_initial_order_at_the_first_level_left_by_fill", direction, identity,
                             quote=name, run=start)
                    if cohort["departures"] == {"pull"} and not cohort["cohort_hit"]:
                        fact("second_step_of_a_run_after_every_initial_order_at_the_first_level_was_pulled", direction, identity,
                             quote=name, run=start)
                if sign(t["dipole"]) == -direction:
                    fact("second_step_of_a_quote_run_against_the_dipole", direction, identity, quote=name, run=start)
            if moves == 1 and list(self.ended[name]) and len(self.ended[name]) == 2:
                first, back = self.ended[name]
                if first[0] == direction and first[1] >= 2 and back == (-direction, 1):
                    fact("return_after_one_step_back", direction, identity, quote=name, run=start)
            if (self.hump and self.hump["opposite"] and outward and self.hump["direction"] == direction
                    and event != self.hump["event"]):
                fact("later_quote_step_confirms_a_trade_born_opposing_hump", direction, self.hump["start"], hump=self.hump["start"],
                     quote=name, run=start)
            if any(v != direction for v in self.together.values()):
                self.together.clear()
                self.pair_start = None
            self.together[name] = direction
            if len(self.together) == 2 and self.pair_start is None and t["ask"] > t["bid"]:
                self.pair_start = pos
                fact("both_quotes_stepped_the_same_way", direction, pos, pair=pos)

        if t["trade"]:
            for name, side, direction in [("bid", "A", 1), ("ask", "B", -1)]:
                run = self.runs.get(name)
                if run and run["direction"] == direction and not run["tested"] and t["aggressor"] == side:
                    run["tested"] = True
                    if t["price"] == t[name]:
                        fact("first_opposing_print_at_the_latest_step_of_a_run", direction, (name, run["last"]), quote=name,
                             run=run["start"], run_steps=run["moves"])
        self.previous_quotes = {"bid": t["bid"], "ask": t["ask"]}
        if raw["flags"] & F_LAST:
            if len(self.fill_prices) > 1 and self.trades in ({"B"}, {"A"}):
                direction = 1 if self.trades == {"B"} else -1
                fact("one_aggressor_side_filled_multiple_levels_in_the_exchange_event", direction, event,
                     quote="ask" if direction > 0 else "bid")
        return out

    def end_of_event(self):
        self.trades.clear()
        self.fill_prices.clear()

    # ---- the rules' own ways of ending (each: the reason, or None)
    def close_standing_facts_lost(self, rule, idea, m, t):
        c = idea["conditions"]
        lost = not all(getattr(self, n)(c, t) for n in ("run_stands", "leg_stands", "hump_stands", "level_undisturbed",
                                                       "order_not_gone", "pair_stands"))
        return "written close condition reached: " + rule if lost else None

    def close_first_step_back_of_the_run(self, rule, idea, m, t):
        c = idea["conditions"]
        name = c.get("quote")
        for qf in t["quote_facts"]:
            if qf["quote"] != "best " + name or qf["run_start_position"] != c["run"]:
                continue
            if qf["fact"] == STEP_BACK:
                if "third_step_reference" in idea:
                    return "first step back after a third step in a later exchange event"
                return "first step back without a third step in a later exchange event"
            if qf["moves"] == 3 and t["event"] != idea["q"]["event"]:
                idea["third_step_reference"] = t["reference"]
        return None

    def close_standing_level_gave(self, rule, idea, m, t):
        c = idea["conditions"]
        name = c.get("quote")
        if "run" in c:
            return None if self.run_stands({"quote": name, "run": c["run"]}) else "first step back after level gave"
        level = self.levels.get(name)
        if level and level["start"] == c["level"]:
            return "standing level disturbed" if level["disturbed"] else None
        run = self.runs.get(name)
        if run and run["direction"] == (1 if name == "ask" else -1):
            c["run"] = run["start"]
            return None
        return "better quote stepped in front"

    def close_reloaded_order_left_the_book(self, rule, idea, m, t):
        c = idea["conditions"]
        change = m["order_change"]
        old = change["old"]
        if old and (m["raw"]["order_id"], old[3]) == c["order"] and not change["new"]:
            return "reloaded order left by fill" if change["filled_in_event"] else "reloaded order cancelled"
        return None

    def close_quote_stepped_away_from_the_reload(self, rule, idea, m, t):
        name = idea["conditions"].get("quote")
        for qf in t["quote_facts"]:
            if qf["fact"] != STEP_BACK and qf["direction"] == ("down" if name == "ask" else "up"):
                return "quote stepped away from reload"
        return None

    def close_quote_stepped_through_the_reloaded_level(self, rule, idea, m, t):
        c = idea["conditions"]
        name = c.get("quote")
        if t[name] is not None and (t[name] - c["price"]) * (1 if name == "ask" else -1) > 0:
            return "quote stepped through reloaded level"
        return None

    def close_swept_quote_stepped_back(self, rule, idea, m, t):
        name = idea["conditions"].get("quote")
        for f in t["quote_facts"]:
            if f["quote"] == "best " + name and f["fact"] != STEP_BACK and f["direction"] == ("down" if name == "ask" else "up"):
                return "swept quote stepped back"
        return None


class UnsidedFacts:
    """The running state of `unsided_print_rules.UnsidedPrintRules` (same names) and its two arming facts, and its one way of ending."""

    def __init__(self):
        self.quotes = QuoteRuns()
        self.facts = []
        self.first_run = {}
        self.last_step = {"bid": None, "ask": None}
        self.entered_run = {}
        self.taken_level = {}
        self.after_gap = False

    def observe(self, tick):
        self.facts = []
        out = []
        if not tick["trade"]:
            return out
        if tick["bid"] is None or tick["ask"] is None:
            self.quotes = QuoteRuns()
            self.first_run.clear()
            self.entered_run.clear()
            self.taken_level.clear()
            self.last_step = {"bid": None, "ask": None}
            self.after_gap = True
            return out
        position = tick["position"]
        _, rows = self.quotes.tick(position, tick["received"], tick["bid"], tick["ask"])
        eligible = tick["aggressor"] is None and not tick["settlement"]
        for row in rows:
            qf = dict(zip(FACT_NAMES, row))
            quote = qf["quote"].split()[-1]
            direction = qf["direction"]
            start = qf["run_start_position"]
            self.facts.append((quote, direction, start, qf["fact"]))
            if qf["fact"] == STEP_BACK:
                continue
            self.last_step[quote] = position
            first = self.first_run.setdefault(quote, start)
            if eligible and start != first and self.entered_run.get(quote) != start:
                self.entered_run[quote] = start
                out.append(dict(fact="unsided_print_showed_a_quote_step_of_a_new_run", direction=1 if direction == "up" else -1,
                                identity=(quote, start), side="buy" if direction == "up" else "sell",
                                values=dict(quote=quote, run=start, direction_word=direction)))
        if eligible and tick["bid"] != tick["ask"]:
            for quote, side in (("ask", "buy"), ("bid", "sell")):
                if tick["price"] != tick[quote]:
                    continue
                step = self.last_step[quote]
                if self.after_gap and step is None:
                    continue
                if quote in self.taken_level and self.taken_level[quote] == step:
                    continue
                self.taken_level[quote] = step
                out.append(dict(fact="first_unsided_print_at_the_quote_since_its_last_step", direction=1 if side == "buy" else -1,
                                identity=(quote, step), side=side, values=dict(quote=quote)))
        return out

    def close_first_step_back_of_the_quote_after_the_unsided_step(self, rule, idea):
        from root.calcs.quote_runs import STEP_BACK as SB
        tracked = idea["conditions"]
        away = "up" if idea["side"] == "buy" else "down"
        for quote, direction, start, kind in self.facts:
            if tracked["quote"] != quote:
                continue
            if rule == "CL16":
                if start != tracked["run"]:
                    continue
                step_back = kind == SB
            else:
                if kind == SB:
                    continue
                step_back = direction != away
            if step_back:
                prior = "after a further step" if idea.get("stepped_further") else "before a further step"
                return f"first {quote} step back {prior}"
            idea["stepped_further"] = True
        return None


def expire_hump(inputs, facts, until_ns):
    """The hump's own timer (engine.advance_clock, minus its events): while the exhaustion line's oldest trade leaves its span at or
    before `until_ns`, take it out; where the line is then off the hump's side the hump ends. Returns [(expiry_ns, hump_start)].
    Reads only trades received before `until_ns`."""
    ended = []
    while facts.hump is not None:
        expiry = inputs.exhaustion.next_expiry_ns
        if expiry is None or expiry >= inputs.end_of_day or expiry > until_ns:
            break
        flow = inputs.exhaustion
        flow.expire(expiry)
        hump = facts.hump
        if sign(flow.value) == hump["direction"]:
            continue
        facts.hump = None
        ended.append((expiry, hump["start"]))
    return ended
