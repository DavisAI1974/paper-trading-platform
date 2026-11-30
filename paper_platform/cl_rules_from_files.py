"""THE CL RULES WORKED FROM THEIR RULE FILES (ticket 50, run 464, P5c). Each CL rule file (`rules/CL*.json`) names, beside its
`specification`, what ARMS the rule (`arms_on`, a fact of cl_facts.FACTS), on which SIDE (`side`: with_the_fact, against_the_fact,
the_fact_side), its `identity`, `reason`, `conditions` (a `$name` is a field of the fact), what FIRES it (`fires_at`, and
`fires_when`: standing facts of cl_facts.STANDING, all so) and what CLOSES it (`closes_when`: closing facts of cl_facts.CLOSING,
tried in order, the first with a reason closes). This reader does what the file says and nothing else.

`claude_rules.ClaudeRules` and `unsided_print_rules.UnsidedPrintRules` stay in place, unchanged, as the reference: the same signals
at the same ticks are proved against them (Markets tests/agent_program/test_cl_rules_files.py).
"""

from databento_dbn import F_LAST

from .cl_facts import CLOSING, FACTS, STANDING, ClFacts, UnsidedFacts
from .rulebook import catalogue

FILE_KEYS = ("logic_version", "arms_on", "side", "identity", "reason", "conditions", "fires_at", "fires_when", "closes_when")


def _resolve(value, fact):
    if isinstance(value, str) and value.startswith("$"):
        name = value[1:]
        return fact[name] if name in ("direction", "identity") else fact["values"][name]
    return value


def check_file(rule_id, rule):
    """Why a CL rule file cannot be worked, or None: every key present and every named fact one the facts module has."""
    missing = [k for k in FILE_KEYS if k not in rule]
    if missing:
        return f"{rule_id}: the file lacks {missing}"
    if rule["arms_on"] not in FACTS:
        return f"{rule_id}: arms_on names {rule['arms_on']!r}, not a fact"
    if rule["side"] not in ("with_the_fact", "against_the_fact", "the_fact_side"):
        return f"{rule_id}: side {rule['side']!r}"
    if rule["fires_at"] not in ("end_of_exchange_event", "the_tick_of_the_fact"):
        return f"{rule_id}: fires_at {rule['fires_at']!r}"
    bad = [n for n in rule["fires_when"] if n not in STANDING] + [n for n in rule["closes_when"] if n not in CLOSING]
    return f"{rule_id}: names {bad}, not facts" if bad else None


class FileRules:
    def __init__(self, rules=None):
        rules = catalogue() if rules is None else rules
        self.rules = {k: r for k, r in rules.items() if r["family"] == "CL"}
        for k, r in self.rules.items():
            why = check_file(k, r)
            if why:
                raise ValueError(why)
        self.arming = {}
        for k in sorted(self.rules):
            self.arming.setdefault(self.rules[k]["arms_on"], []).append(k)
        self.facts, self.unsided = ClFacts(), UnsidedFacts()
        self.pending, self.emitted = [], set()
        self.last_facts, self.last_unsided_facts = [], []     # the arming facts of the last message (for the table of what each rule says)

    @property
    def hump(self):
        return self.facts.hump

    @hump.setter
    def hump(self, value):
        self.facts.hump = value

    def _signal(self, rule_id, fact):
        r = self.rules[rule_id]
        side = {"with_the_fact": fact["direction"] > 0, "against_the_fact": -fact["direction"] > 0,
                "the_fact_side": fact.get("side") == "buy"}[r["side"]]
        return dict(rule=rule_id, side="buy" if side else "sell", identity=_resolve(r["identity"], fact),
                    reason=r["reason"].format(**fact["values"]),
                    conditions={k: _resolve(v, fact) for k, v in r["conditions"].items()})

    def at(self, m, t):
        """The signals of CL01 to CL15 confirmed at this message (the end of an exchange event confirms)."""
        self.last_facts = self.facts.observe(m, t, self.pending)
        for fact in self.last_facts:
            for rule_id in self.arming.get(fact["fact"], ()):
                self.pending.append(self._signal(rule_id, fact))
        if not m["raw"]["flags"] & F_LAST:
            return []
        confirmed = []
        for item in self.pending:
            c, key = item["conditions"], (item["rule"], item["identity"])
            if key in self.emitted or not all(self.facts.standing(n, c, t) for n in self.rules[item["rule"]]["fires_when"]):
                continue
            self.emitted.add(key)
            confirmed.append(item)
        self.pending.clear()
        self.facts.end_of_event()
        return confirmed

    def unsided_at(self, t):
        """The signals of the rules that read the prints with no side (CL16, CL17), at the tick of the fact."""
        self.last_unsided_facts = self.unsided.observe(t)
        return [self._signal(rid, f) for f in self.last_unsided_facts for rid in self.arming.get(f["fact"], ())]

    def close(self, idea, m, t):
        """The reason a standing CL idea closes at this message, or None: the file's closing facts in its order. A TIMER fact
        (the hump's span) is not asked here: it is made between messages by cl_facts.expire_hump."""
        rule = self.rules[idea["rule"]]
        if rule.get("reads_unsided_prints"):
            return self.unsided.close_first_step_back_of_the_quote_after_the_unsided_step(idea["rule"], idea)
        for name in rule["closes_when"]:
            if name == "hump_ended_as_prints_left_its_span":
                continue
            reason = getattr(self.facts, "close_" + name)(idea["rule"], idea, m, t)
            if reason:
                return reason
        return None
