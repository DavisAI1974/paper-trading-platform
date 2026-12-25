"""One authorized paper session. The raw DBN stays in the input archive, addressed by hash and record."""

import gzip
import hashlib
from importlib.metadata import version
import json
import sqlite3
import struct
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

from .answers import validate, validate_decision
from .causal_gate import PreflightDeadline, check_prefix
from .engine import Engine
from .feed import HistoricalFeed
from .rulebook import RULES, catalogue
from .market import replay_market
from .run_clock import CLOCK_STOP, LIMIT_SECONDS, clock_stop, run_start_ns


NS_PER_SECOND = 1_000_000_000  # the platform's own: nanoseconds in a second


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


_LEFT = object()


def _plain(value, name, left_out, depth=0):
    """`value` as plain JSON, or _LEFT after naming it in left_out with the reason. Reads only."""
    try:
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            if value != value or value in (float("inf"), float("-inf")):
                left_out.append(dict(name=name, reason="not a finite number"))
                return _LEFT
            return value
        if depth > 40:
            left_out.append(dict(name=name, reason="nested deeper than 40"))
            return _LEFT
        if type(value).__module__ == "numpy" and hasattr(value, "item") and getattr(value, "ndim", 0) == 0:
            return _plain(value.item(), name, left_out, depth + 1)
        if isinstance(value, dict):
            out = {}
            items = list(value.items())
            made = {}  # the string each key becomes -> the keys that become it
            for key, _ in items:
                made.setdefault(key if isinstance(key, str) else str(key), []).append(key)
            for key, item in items:
                text = key if isinstance(key, str) else str(key)
                if len(made[text]) > 1:
                    # Two keys that become one string: neither value is kept in the other's place; both are named.
                    left_out.append(dict(name=f"{name}[{key!r}]", reason=(
                        f"the key {key!r} ({type(key).__name__}) becomes the same string {text!r} as "
                        + ", ".join(f"{k!r} ({type(k).__name__})" for k in made[text] if k is not key)
                        + ": neither value is kept")))
                    continue
                got = _plain(item, f"{name}.{key}", left_out, depth + 1)
                if got is not _LEFT:
                    out[text] = got
            return out
        if isinstance(value, (list, tuple, set, frozenset)) or type(value).__name__ == "deque":
            items = list(value) if not isinstance(value, (set, frozenset)) else sorted(value, key=repr)
            out = []
            for i, item in enumerate(items):
                got = _plain(item, f"{name}[{i}]", left_out, depth + 1)
                if got is _LEFT:
                    out.append(None)  # keep the place; the entry is named in left_out
                else:
                    out.append(got)
            return out
        if isinstance(value, (bytes, bytearray)):
            left_out.append(dict(name=name, reason="bytes cannot be written as JSON"))
            return _LEFT
        if callable(value):
            left_out.append(dict(name=name, reason="a function or class, not a value"))
            return _LEFT
        if hasattr(value, "__dict__") or any(hasattr(c, "__slots__") for c in type(value).__mro__):
            return _plain_attrs(value, name, left_out, depth + 1)
        left_out.append(dict(name=name, reason=f"type {type(value).__name__} cannot be written as JSON"))
    except Exception as error:
        left_out.append(dict(name=name, reason=f"reading it raised {type(error).__name__}"))
    return _LEFT


def _own_names(obj):
    """Every attribute name `obj` holds itself: its __dict__ and its slots."""
    names = list(getattr(obj, "__dict__", {}))
    for cls in type(obj).__mro__:
        slots = getattr(cls, "__slots__", ())
        names.extend([slots] if isinstance(slots, str) else slots)
    return list(dict.fromkeys(names))


def _walk_rest(obj, handled, target, path, left_out, named=None):
    """Every attribute of `obj` not in `handled`, by its own name: written into `target`, or named in left_out.

    `named` maps an attribute to the reason it is left out without being read. An attribute added to the object
    later appears here with no change. A name that is already a key of `target` is written as `attribute:<name>`.
    """
    named = named or {}
    for attr in _own_names(obj):
        if attr in handled:
            continue
        where = f"{path}.{attr}"
        if attr in named:
            left_out.append(dict(name=where, reason=named[attr]))
            continue
        try:
            item = getattr(obj, attr)
        except Exception as error:
            left_out.append(dict(name=where, reason=f"reading it raised {type(error).__name__}"))
            continue
        got = _plain(item, where, left_out)
        if got is not _LEFT:
            target[attr if attr not in target else f"attribute:{attr}"] = got


# Wall-clock fields the replay stamps on a message: kept in the state, left out of its hash.
WALL_CLOCK_FIELDS = ("received_by_replay_ns", "received_by_capture_ns")


def _without_wall_clock(value):
    """A copy of `value` with every key named in WALL_CLOCK_FIELDS removed, at any depth."""
    if isinstance(value, dict):
        return {k: _without_wall_clock(v) for k, v in value.items() if k not in WALL_CLOCK_FIELDS}
    if isinstance(value, list):
        return [_without_wall_clock(v) for v in value]
    return value


def _plain_attrs(obj, name, left_out, depth=0):
    """Every attribute of `obj` by its own name (a dict's items by key), each as plain JSON."""
    if obj is None or isinstance(obj, dict):
        return _plain(obj, name, left_out, depth)
    out = {}
    for attr in _own_names(obj):
        try:
            item = getattr(obj, attr)
        except Exception as error:
            left_out.append(dict(name=f"{name}.{attr}", reason=f"reading it raised {type(error).__name__}"))
            continue
        got = _plain(item, f"{name}.{attr}", left_out, depth + 1)
        if got is not _LEFT:
            out[attr] = got
    return out


ORDER_PROVENANCE = ("entered_event", "entered_recv", "entered_pos", "placed_event", "placed_recv", "placed_pos",
                    "previous_pos", "steps", "carried_over_weekend", "entered_written")


def _book_depth(book, left_out):
    """Both sides of root.book.Book as it stands, best outward, level by level, with the orders in queue order.

    Prices and sizes as the book holds them (integers in the tape's price units). Reads only: nothing is applied.
    Each level: price, size (total), orders (number), queue ([order id, size] front first).
    """
    out = {}
    totals = {}
    for key, side, outward in (("bid", b"B", True), ("ask", b"A", False)):
        held = book.sides[side]
        prices = list(reversed(held.prices)) if outward else list(held.prices)
        levels = []
        for price in prices:
            line = held.lines[price]
            queue = [[order.id, order.size] for order in line.orders.values()]
            # Each order's own provenance, in the same queue order (ROOT's Order fields; null where a stand-in lacks one).
            provenance = [[getattr(order, field, None) for field in ORDER_PROVENANCE] for order in line.orders.values()]
            levels.append(dict(price=price, size=line.size, orders=len(queue), queue=queue, provenance=provenance))
        out[key] = levels
        totals[key] = dict(size=getattr(held, "size", None), orders=getattr(held, "orders", None), levels=len(levels))
    out["totals"] = totals
    out["provenance_fields"] = list(ORDER_PROVENANCE)
    for name in ("last_sequence", "filled_in_event", "irregular"):
        got = _plain(getattr(book, name, None), f"book.{name}", left_out)
        if got is not _LEFT:
            out[name] = got
    return out


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


CLOSE_NOT_BUILT = "closing by answer is not built"


class Session:
    # Only a session with a decider keeps the raw messages it has stepped through (see _decider_window_init).
    # These stay None otherwise and nothing touches them.
    _mbo = None
    _mbo_counts = None
    decider_mbo_window_s = None
    decider_mbo_window_ns = None
    # Rows of kind `answer` written for the answers file and for failures; touched only when answers are on.
    answer_rows_taken = 0
    answer_failure_rows = 0
    journal_path = None                # where the journal is written; None: the plain events.jsonl of the run's folder

    def __init__(
        self, data_root, trade_day, *, message_budget, output_budget, market_key="nymex-ng", on_event=None,
        started=None, execution_plan=None, captured=None, plan_source=None, capture_connection=None,
        replay_capture=False, capture_commit=None, replay_receipt=None, paced_from_ns=None,
        answers=None, answer_close=False, decider=None, decider_mbo_window_s=None, go=None,
        # gzip_journal: the journal is written gzip as it is made (events.jsonl.gz): the same rows, byte for byte once unpacked, and
        # the receipt's events.jsonl digest is of those bytes. Publication of such a journal is not built (refused). Off unless given.
        gzip_journal=False,
        # hold_call: a function the session's owner gives, asked inside the step under a plan whose exit is
        # decider_call (paper_execution.ask_hold_calls). None = no call is asked and no trade is closed by it.
        hold_call=None,
        # hold_readings: optional, with hold_call: asked with each question, it returns the readings of the further options the owner
        # offers (paper_execution.ask_hold_calls); they ride in the question and the answer must have an entry for each.
        hold_readings=None,
        # source: an object with `.messages()` (one message dict at a time, as HistoricalFeed makes them) and `.sources`
        # (the list the journal's start row names as the inputs). None = the tape's feed, as before.
        # no_clock_stop: True lifts the 5.75-hour wall-clock stop for a run whose tape is not on the wall clock.
        source=None, no_clock_stop=False,  # answer_close is accepted and ignored: closing by answer is not built
    ):
        # A decider (answers.py) is asked at each opening signal of a rule the plan trades; None = no gate.
        self.decider = decider
        self.decided = dict(asked=0, take=0, skip=0, none=0)
        self.waited_ns = 0  # wall time blocked in decider.ask; taken out of the run's clock
        self.decider_hash = hashlib.sha256()
        # Answers from outside (see answers.py): with none plugged in (answers=None) nothing below runs.
        self.answers = answers
        self.answers_off = set()
        self.answers_seen = set()
        self.answers_taken = self.answers_applied = 0
        self.answers_hash = hashlib.sha256()
        self.answers_unordered = set()
        # A start point inside the trade day, on the tape's own receive time (Greg, 2026-11-24: "Just do the
        # next 30 min"). Before it the book, the matcher and the rule inputs are warmed and nothing is
        # decided, journaled or ordered; the run starts new at that instant and carries no position into it.
        self.paced_from_ns = paced_from_ns
        self.started = run_start_ns() / 1_000_000_000 if started is None else started
        # A run that follows the live feed stops before 5 pm Eastern when its 5.75 hours would land in the
        # 5 pm to 6 pm hour (Greg, 2026-11-24). A replay keeps the 5.75 hours: its tape is not on the wall clock.
        follows_live = captured is not None and not replay_capture
        self.stop_seconds, self.clock_stop = clock_stop(self.started) if follows_live else (LIMIT_SECONDS, CLOCK_STOP)
        self.no_clock_stop = bool(no_clock_stop)
        self.deadline = float("inf") if self.no_clock_stop else self.started + self.stop_seconds
        if time.monotonic() >= self.deadline:
            raise PreflightDeadline("5.75-hour limit reached before paper startup" if self.clock_stop == CLOCK_STOP
                                    else "the stop before 5 pm Eastern was reached before paper startup")
        self.trade_day = trade_day.isoformat()
        self.market = replay_market(market_key)
        self.data_root = Path(data_root).resolve()
        origin = git(self.data_root, "remote", "get-url", "origin").lower().removesuffix(".git")
        if origin not in (
            "https://github.com/davisai1974/markets-data",
            "git@github.com:davisai1974/markets-data",
        ):
            raise ValueError("paper output must use a DavisAI1974/markets-data checkout")
        if min(message_budget, output_budget) <= 0:
            raise ValueError("set positive message and event budgets")
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.run = uuid4().hex
        self.on_event = on_event
        code = RULES.parents[1]
        self.revision = git(code, "rev-parse", "HEAD")
        if git(code, "status", "--porcelain", "--", "paper_platform", "root", "crypto_ng"):
            raise ValueError("the running rules and calculation code must be committed")
        if replay_receipt is not None and replay_receipt["code_commit"] != self.revision:
            raise ValueError("receipt replay must run at the original platform commit")
        catalogue_rules = catalogue()
        self.rules = {key: catalogue_rules[key] for key in self.market["rules"]}
        if hold_readings is not None and hold_call is None:
            raise ValueError("a readings hook needs a hold call")
        self.execution = None
        if execution_plan is not None:
            from .paper_execution import PaperExecution
            self.execution = PaperExecution(execution_plan, self.rules, self.write, run=self.run)
            if hold_call is not None:
                if not self.execution.decider_call:
                    raise ValueError("a hold call is asked only under a plan whose exit is decider_call")
                self.execution.hold_hook = self._timed_hold_call(hold_call)
                if hold_readings is not None:
                    self.execution.readings_hook = self._timed_hold_call(hold_readings)
        elif hold_call is not None:
            raise ValueError("a hold call needs an execution plan whose exit is decider_call")
        self.rule_commits = {
            key: git(code, "log", "-1", "--format=%H", self.revision, "--", f"paper_platform/rules/{key}.json")
            for key in self.rules
        }
        self.state = "active"
        self.cursor = -1
        self.weekly_book_boundaries = []
        self.events = 0
        self.last = None
        self.message_budget = message_budget
        self.output_budget = output_budget
        self.engine = Engine(trade_day, self.run, self.rules)
        if decider is not None:
            self._decider_window_init(decider_mbo_window_s)
        folder = self.data_root / self.market["archive"]
        self.capture_end = None
        self.liquidation_available = True
        self.shutdown_evidence = {}
        self.first_live_decision_cursor = None
        self.timers_after_input = []
        self.captured = captured is not None
        if self.captured:
            self.capture_frame_hash = hashlib.sha256()
            from .capture import CapturedFeed, capture_preflight
            path = Path(captured).resolve()
            relative = path.relative_to(self.data_root / "paper-trading" / "captures")
            if replay_receipt is not None:
                original = replay_receipt["inputs"][0]
                if (not replay_capture or original.get("mode") != "follow recorder"
                        or original.get("capture") != relative.as_posix()
                        or replay_receipt["trade_day"] != self.trade_day or replay_receipt["market"] != market_key
                        or "first_live_decision_cursor" not in replay_receipt):
                    raise ValueError("receipt lacks a matching live capture and recorded eligibility window")
            self.feed = CapturedFeed(path, trade_day, capture_connection)
            causal_check = capture_preflight(self.feed, self.rules, self.deadline, follow=not replay_capture)
            if replay_receipt is not None:
                self.stream = self.feed.recorded_run(replay_receipt)
            else:
                self.stream = self.feed.messages(follow=not replay_capture, poll=not replay_capture,
                                                 through_trade_day=replay_capture)
            from contextlib import closing
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.warm_through = -1 if replay_capture else db.execute("SELECT COALESCE(MAX(position),-1) FROM frames").fetchone()[0]
            sources = [dict(capture=relative.as_posix(), connection_id=self.feed.connection_id,
                            mode="stored replay" if replay_capture else "follow recorder",
                            original_run=replay_receipt["run"] if replay_receipt else None,
                            checkpoint_commit=capture_commit, warm_through=None if replay_capture else self.warm_through,
                            reference="frame SHA-256 and tape position")]
        elif source is not None:
            # A source of messages given by the caller takes the tape feed's place at this one seam. The prefix
            # check replays physically truncated tape arrays (`feed.week`), which a source need not have: it is
            # not run, and the journal's start row says so.
            self.feed = source
            causal_check = {"status": "not run: a source of messages was given"}
            self.stream = self.feed.messages()
            sources = self.feed.sources
        else:
            self.feed = HistoricalFeed(folder, trade_day, market_key)
            causal_check = check_prefix(self.feed, self.rules, self.deadline)
            self.stream = self.feed.messages()
            sources = self.feed.sources
        self.folder = self.data_root / "paper-trading" / self.run
        self.folder.mkdir(parents=True, exist_ok=False)
        self.journal_path = self.folder / ("events.jsonl.gz" if gzip_journal else "events.jsonl")
        self.journal = (gzip.open(self.journal_path, "xt", encoding="utf8", newline="\n") if gzip_journal
                        else self.journal_path.open("x", encoding="utf8", newline="\n"))
        self.receives = (self.folder / "receive-ns.u64le").open("xb")
        self.initial = dict(
            run=self.run,
            market=market_key,
            trade_day=trade_day.isoformat(),
            code_commit=self.revision,
            order_book={"engine": "NautilusTrader", "version": version("nautilus_trader"), "type": "L3_MBO"},
            inputs=sources,
            execution_plan=execution_plan,
            execution_plan_source=plan_source,
            execution_plan_sha256=hashlib.sha256(json.dumps(execution_plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest() if execution_plan is not None else None,
            manifest_sha256=None if self.captured or source is not None else digest(folder / "MANIFEST.json"),
            data_commit=git(self.data_root, "rev-parse", "HEAD"),
            calculation_files={path: digest(code / path) for path in (
                "paper_platform/inputs.py", "crypto_ng/tick.py", "root/calcs/quote_runs.py",
                "root/calcs/leg_peaks.py", "root/calendar.py", "root/book.py",
                # The code that decides for the rules: a CL rule's file holds its words, not its conditions.
                "paper_platform/claude_rules.py", "paper_platform/unsided_print_rules.py",
                "paper_platform/engine.py", "paper_platform/rulebook.py", "paper_platform/cx_observations.py")},
            rule_commits=self.rule_commits,
            rule_files={k: digest(RULES / (k + ".json")) for k in self.rules},
            causal_check=causal_check,
            constants=dict(
                dipole_seconds=self.engine.inputs.dipole.width / NS_PER_SECOND,
                exhaustion_seconds=self.engine.inputs.exhaustion.width / NS_PER_SECOND,
                stop_seconds=LIMIT_SECONDS,
                clock_stop_seconds=self.stop_seconds,
                clock_stop=self.clock_stop,
                message_budget=message_budget,
                event_budget=output_budget,
                paced_from_tape_ns=paced_from_ns,
            ),
        )
        if self.no_clock_stop:  # named only when set: a start row without it is the start row of before
            self.initial["constants"]["clock_stop_lifted"] = True
        if go is not None:
            self.initial["go"] = dict(go)  # go_id, sha256 of the go file, the file: in start.json and the receipt
        if self.execution is not None and self.execution.decider_call:
            # Named only under that exit: a start row of any other plan is the start row of before.
            self.initial["hold_call"] = dict(
                on=hold_call is not None,
                note=("the hold call is asked inside the step for each trade that holds a contract" if hold_call is not None
                      else "no hook was set: no call is asked and no trade is closed by one"))
        if answers is not None or decider is not None:
            self.initial["answers"] = dict(on=True, decider=decider is not None,
                                           decider_mbo_window_s=self.decider_mbo_window_s)
        (self.folder / "start.json").write_text(json.dumps(self.initial, indent=2), encoding="utf8")
        self.write("status", reason="started")

    def write(self, kind, **fields):
        event = dict(
            run=self.run,
            market=self.market["id"],
            sequence=self.events,
            kind=kind,
            recorded_ns=time.time_ns(),
            **fields,
        )
        name = event.get("rule")
        if name:
            event.update(rule_commit=self.rule_commits[name], finding=self.rules[name]["evidence"])
        self.journal.write(json.dumps(event, separators=(",", ":")) + "\n")
        self.journal.flush()
        self.events += 1
        if self.on_event is not None:
            self.on_event(event)
        return event

    def record(self, e):
        signal = self.write("signal", **e)
        if (self.execution and e.get("trade_data") is False and e.get("trade_id")
                and e["action"] in ("not scored", "observation interrupted") and not e.get("management_only")):
            self.execution.record_interruption(dict(e, signal_sequence=signal["sequence"]))
        if not self.liquidation_available or e["action"] not in ("open", "close", "exit"):
            return
        sequence = signal["sequence"]
        order_id = f"{self.run}-{sequence}"
        if self.answers_off and e["action"] == "open" and e["rule"] in self.answers_off:
            # An answer switched this rule's orders off: the signal is journaled above and sends no order.
            self.answers_unordered.add(e["trade_id"])
        elif self.decider is not None and e["action"] == "open" and self._orders_for(e["rule"]):
            # The gate: the signal is journaled above; its order goes only on a take.
            if not self._ask_decider(signal, e):
                self.answers_unordered.add(e["trade_id"])
        if self.execution is None:
            if self.answers_unordered and self._unordered(e.get("trade_id")):
                return
            self.write("paper order", **e, order_id=order_id, signal_sequence=sequence,
                       pricing="open", fill_price=None)
            return
        for instruction in self.execution.instructions(dict(e, signal_sequence=sequence)):
            if self.answers_off and instruction["action"] == "open" and (
                    instruction["rule"] in self.answers_off or instruction.get("entry_rule") in self.answers_off):
                continue
            if self.decider is not None and instruction["action"] == "open" and e["trade_id"] in self.answers_unordered:
                continue
            # Only the event budget cuts a decision's orders short. The clock is checked once the decision
            # is whole, so a live run and its replay send the same orders for the same message.
            if self.state == "active" and self.events >= self.output_budget:
                break
            tag = order_id if instruction["rule"] == e["rule"] else f"{order_id}-{instruction['rule']}"
            self.execution.submit(instruction, tag)

    def _timed_hold_call(self, hook):
        """The owner's hook, its wall time taken out of the run's clock as a decider's is (waited_ns)."""
        def asked(question):
            started = time.monotonic_ns()
            try:
                return hook(question)
            finally:
                self.waited_ns += time.monotonic_ns() - started
        return asked

    def _unordered(self, trade_id):
        # A trade the answers kept from ordering, or a manager's trade (<id>/<manager>) of one.
        return trade_id in self.answers_unordered or (
            isinstance(trade_id, str) and trade_id.partition("/")[0] in self.answers_unordered)

    def _late(self):
        # The time spent waiting for a decider is not the run's time. With no decider waited_ns is 0 and this is
        # the same comparison as before (x - 0.0 == x).
        return time.monotonic() - self.waited_ns / 1_000_000_000 >= self.deadline

    def due(self):
        if self._late():
            return self.clock_stop
        if self.cursor + 1 >= self.message_budget or self.events >= self.output_budget:
            return "budget reached"
        return None

    def _apply(self, decide, value, *, timer=False):
        before = self.engine.begin_decision_batch()
        decisions = decide(value)
        needed = sum(1 + (e["action"] in ("open", "close", "exit")) + 2 * self._gated(e) for e in decisions)
        if self._late():
            self.engine.rollback_decision_batch(before)
            self.stop(self.clock_stop)
            return False
        if self.events + needed > self.output_budget:
            self.engine.rollback_decision_batch(before)
            self.stop("budget reached")
            return False
        if timer:
            # The next source record may never be admitted if this timer stops the run.
            self.timers_after_input.append(value)
        for decision in decisions:
            if self.execution and self.events >= self.output_budget:
                self.stop("budget reached")
                return False
            self.record(decision)
        reason = self.due()
        if reason:
            self.stop(reason)
        return True

    def advance_clock(self, received_ns):
        """Record a due strategy timer without consuming a feed record or message budget."""
        with self.lock:
            if self.state != "active":
                return
            reason = self.due()
            if reason:
                self.stop(reason)
                return
            try:
                self._apply(self.engine.advance_clock, received_ns, timer=True)
            except Exception:
                self.stop("failure")
                raise

    def step(self, expected):
        with self.lock:
            if self.state != "active":
                return None
            if expected != self.cursor:
                raise ValueError("cursor changed; read the session before advancing")
            reason = self.due()
            if reason:
                self.stop(reason)
                return None
            try:
                message = next(self.stream, None)
                # A recorder failure still governs whether liquidation is executable.
                if message is not None and "capture_end" in message:
                    self.stop_capture(message["capture_end"])
                    return None
                if self._late():
                    self.stop(self.clock_stop)
                    return None
                if message is None:
                    self.stop("end of capture" if self.captured else "end of purchased input")
                    return None
                if "recorded_stop" in message:
                    for expiry in message["timers_after_input"]:
                        if self.engine.next_expiry_ns != expiry:
                            raise ValueError("recorded terminal timer differs from the next strategy expiry")
                        self.advance_clock(expiry)
                        if self.state != "active":
                            return None
                    if message["recorded_capture_end"] is not None:
                        self.stop_capture(message["recorded_capture_end"])
                    else:
                        self.stop(message["recorded_stop"])
                    return None
                if message.get("idle"):
                    return None
                warming = self.paced_from_ns is not None and message["raw"]["ts_recv"] < self.paced_from_ns
                if message["period"] != "vendor snapshot":
                    received = message["raw"]["ts_recv"]
                    while (expiry := self.engine.next_expiry_ns) is not None and expiry < received:
                        if warming:
                            # The windows expire as they would; before the start point nothing is recorded.
                            self.engine.advance_clock(expiry)
                            continue
                        self.advance_clock(expiry)
                        if self.state != "active":
                            return None
                if self._late():
                    self.stop(self.clock_stop)
                    return None
                self.timers_after_input.clear()
                self.cursor = message["cursor"]
                self.last = message
                if self.decider is not None:
                    self._decider_keep(message, warming)
                if "weekly_book_boundary" in message:
                    self.weekly_book_boundaries.append(message["weekly_book_boundary"])
                if self.captured:
                    self.capture_frame_hash.update(bytes.fromhex(message["source_sha256"]))
                self.receives.write(struct.pack("<Q", message["received_by_capture_ns" if self.captured else "received_by_replay_ns"]))
                if (self.answers is not None and message["period"] != "vendor snapshot" and not (
                        warming or self.captured and "live_eligible" in message and (
                            not message["live_eligible"] or self.cursor <= self.warm_through))):
                    # The same test as the warm-up branch below: nothing is answered while only warming.
                    self._take_answers(message["raw"]["ts_recv"])
                if self.execution:
                    self.execution.market(message)
                if self.execution and self.events >= self.output_budget:
                    self.stop("budget reached")
                    return None
                if warming or self.captured and "live_eligible" in message and (
                    not message["live_eligible"] or self.cursor <= self.warm_through
                ):
                    # Warm the rule inputs but carry no historical position across the manual start.
                    self.engine.tick(message)
                    self.engine.open.clear()
                    self.engine.unmonitored.clear()
                    self.engine.managers.clear()
                    self.engine.responses.pending.clear()
                    return message
                if message.get("live_eligible") and self.first_live_decision_cursor is None:
                    self.first_live_decision_cursor = self.cursor
                return message if self._apply(self.engine.tick, message) else None
            except Exception:
                self.stop("failure")
                raise

    def _take_answers(self, tape_ns):
        """Take the waiting answers, in the order they arrived, before this message is applied.

        Each is a journal row of kind `answer` at the message's receive time. It changes only what comes after
        its row. The wall clock is not read here. Nothing that goes wrong with an answer stops the run: it is
        journaled as an answer row with `applied: false` and the exception's text.
        """
        try:
            taken = self.answers.take(tape_ns)
        except Exception as error:
            self._answer_failed(None, tape_ns, "the answers source raised", error)
            return
        for answer in taken:
            written = False
            try:
                self.answers_taken += 1
                self.answers_hash.update(
                    json.dumps(answer, sort_keys=True, separators=(",", ":"), default=str).encode() + b"\n")
                reason = self._answer_refusal(answer)
                if isinstance(answer, dict) and isinstance(answer.get("id"), str):
                    self.answers_seen.add(answer["id"])
                row = dict(answer=answer, tape_received_ns=tape_ns, applied=reason is None)
                if reason is not None:
                    row["reason"] = reason
                written = self.write("answer", **row)
                if reason is None:
                    self.answers_applied += 1  # only now: the row says applied, and it is written
                self.answer_rows_taken += 1
                if reason is None:
                    self._apply_answer(answer, written)
            except Exception as error:
                if written and reason is None:
                    self.answers_applied -= 1  # the row above says applied; the next row says it failed
                self._answer_failed(answer, tape_ns, "applying the answer failed" if written else "the answer failed",
                                    error)

    def _answer_failed(self, answer, tape_ns, what, error):
        text = f"{what}: {type(error).__name__}: {error}"
        self.answer_failure_rows += 1  # one more row of kind answer, beyond the one a taken answer has
        try:
            self.write("answer", answer=answer if isinstance(answer, dict) else None, tape_received_ns=tape_ns,
                       applied=False, reason=text)
        except Exception:  # an answer the journal cannot hold (a TypeError, a RecursionError on deep nesting)
            self.write("answer", answer=None, tape_received_ns=tape_ns, applied=False, reason=text)

    def _ask_decider(self, signal, e):
        """Journal the question, block on the decider, journal its answer. True only on a take."""
        sequence = signal["sequence"]
        building = time.monotonic_ns()  # building the question is the decider's cost too: counted in waited_ns
        question = dict(sequence=sequence, rule=e["rule"], side=e.get("side"), trade_id=e["trade_id"],
                        tape_received_ns=e.get("received"), exchange_ns=e.get("exchange"),
                        journal=str(self.journal_path or self.folder / "events.jsonl"))
        extra = {}
        lines = self._lines_at(e)
        if lines is not None:
            question["lines"] = extra["lines"] = lines
        state, why = self._state_at(e)
        digest_ = None
        if state is not None:
            try:
                # The one serialization of the state: plain JSON (no NaN) or no state; the digest is of this text.
                json.dumps(state, allow_nan=False)  # the whole state must be plain JSON, wall-clock fields included
                digest_ = hashlib.sha256(json.dumps(_without_wall_clock(state), sort_keys=True, separators=(",", ":"),
                                                    allow_nan=False).encode()).hexdigest()
            except Exception as error:
                state, why = None, f"the state could not be written as JSON: {type(error).__name__}"
        if state is None:
            extra["state_left_out"] = why
        else:
            question["state"] = state
            book = state["book"]
            window = state.get("mbo_window")
            extra.update(
                state_sha256=digest_,
                book_levels_bid=None if book is None else len(book["bid"]),
                book_levels_ask=None if book is None else len(book["ask"]),
                inputs_named=sum(len(state["inputs"][k]) for k in ("strategy_inputs", "tick")),
                mbo_window_messages=None if window is None else window["count"],
                rules_named=len(state.get("rules") or ()), conditions_named=len(state.get("conditions") or ()))
        self.write("question", signal_sequence=sequence, rule=e["rule"], side=e.get("side"),
                   trade_id=e["trade_id"], received=e.get("received"), exchange=e.get("exchange"), **extra)
        self.decided["asked"] += 1
        started = time.monotonic_ns()
        self.waited_ns += started - building
        try:
            given = json.loads(json.dumps(self.decider.ask(question)))  # whatever it returns must be one JSON value
            failure = None
        except Exception as error:
            given, failure = None, f"the decider raised {type(error).__name__}"
        if failure is None:
            try:
                failure = validate_decision(given, sequence)
            except Exception as error:
                # Nothing the check raises leaves record: the answer is "none" and no order goes.
                failure = f"the decider's answer could not be checked: {type(error).__name__}"
        latency = time.monotonic_ns() - started  # wall time; recorded, and taken out of the run's clock (_late)
        self.waited_ns += latency
        if failure is not None:
            action = "none"
            fields = dict(answer=given if isinstance(given, dict) else None, reason=failure)
            if isinstance(given, dict) and given.get("action") == "none" and isinstance(given.get("reason"), str):
                fields["reason"] = given["reason"]
            for key in ("by", "packet", "why"):
                if isinstance(given, dict) and key in given:
                    fields[key] = given[key]
        else:
            action = given["action"]
            fields = dict(answer=given, **{k: given.get(k) for k in ("by", "packet", "why")})
        self.decided[action] += 1
        self.decider_hash.update(json.dumps(given, sort_keys=True, separators=(",", ":"), default=str).encode() + b"\n")
        self.write("answer", action=action, asked_at_sequence=sequence, applied=action in ("take", "skip"),
                   latency_ns=latency, tape_received_ns=e.get("received"), **fields)
        return action == "take"

    def _state_at(self, e):
        """(state, None) or (None, the reason it is left out). Decider path only; never raises, changes nothing.

        Everything the engine holds at the signal's own tick, read and not computed: the inputs object's every
        attribute (walked, so a value added later appears), `engine.last` (the tick dict), `engine.p`, and the
        order book's depth when the book can be reached. Same guard as `_lines_at`.
        """
        try:
            t = self.engine.last
            if t is None or t["position"] != e.get("position") or t["received"] != e.get("received"):
                return None, "the engine's last tick is not the signal's own tick"
            left_out = []
            inputs = dict(
                strategy_inputs=_plain_attrs(self.engine.inputs, "strategy_inputs", left_out),
                tick=_plain_attrs(t, "tick", left_out),
                previous_trade_tick=_plain_attrs(self.engine.p, "previous_trade_tick", left_out),
            )
            rules = self._rules_state(left_out)
            paper = self._paper_state(left_out)
            book = None
            source = getattr(getattr(self, "feed", None), "book", None)
            if source is None:
                left_out.append(dict(name="book", reason="the feed exposes no book (feed.book): a captured or live "
                                     "feed keeps it out"))
            else:
                try:
                    # messages() is a fresh reader each call, so feed.book may be another reader's book (the causal
                    # check opens its own). Each side's best price must equal the engine's for this tick, in the
                    # tape's integer price units; the engine's tick holds prices only, so no size is compared.
                    theirs = dict(bid=(source.sides[b"B"].prices or [None])[-1],
                                  ask=(source.sides[b"A"].prices or [None])[0])
                    ours = dict(bid=t.get("bid"), ask=t.get("ask"))
                    if all(theirs[k] is not None and theirs[k] == ours[k] for k in ("bid", "ask")):
                        refusal = self._book_is_not_at(source, t)
                        if refusal is None:
                            book = _book_depth(source, left_out)
                        else:
                            left_out.append(dict(name="book", reason="the feed's book is not the session's own reader's "
                                                 "book at the signal's message", **refusal))
                    else:
                        left_out.append(dict(name="book", reason="the feed's book is not at the signal's tick",
                                             feed_book_best=theirs, engine_tick_best=ours))
                except Exception as error:
                    left_out.append(dict(name="book", reason=f"reading it raised {type(error).__name__}"))
            left_out.append(dict(name="book.native", reason="the Nautilus OrderBook mirror (feed.book.native) is not read: "
                                 "its accessors are not confirmed read-only; the ROOT book above is the same book, "
                                 "checked against it at each file boundary (verify_queues)"))
            left_out.append(dict(name="paper.venues.*.engine", reason="each venue's native Nautilus matching-engine book "
                                 "and its queue positions are not read: the accessors are not confirmed read-only"))
            left_out.append(dict(name="paper.venues.*.engine.fill_model/fee_model", reason="paper_execution.py builds the "
                                 "matcher's FillModel() and MakerTakerFeeModel() itself, with defaults, from the "
                                 "instrument definition: not read, and the fee and margin terms are cut (no trade cost "
                                 "enters any output)"))
            mbo_window = self._mbo_window_state(t, left_out)
            conditions = self._conditions_state(t, left_out)
            state = dict(inputs=inputs, book=book, rules=rules, paper=paper, mbo_window=mbo_window,
                         conditions=conditions, known_at_tape_ns=t["received"],
                         hash_excludes=list(WALL_CLOCK_FIELDS), left_out=left_out)
            return state, None
        except Exception as error:
            return None, f"reading the state raised {type(error).__name__}"

    def _book_is_not_at(self, book, t):
        """None when `book` is the book of the session's own reader just after the signal's message, else why not.

        The session's last message (the one the engine's tick came from) must be the signal's own. Then the book's
        last applied exchange sequence must be that message's, and the book's entry for that message's order id must
        equal what that message's own order change says it became ((price, size, side, entered position), or none).
        A reader that is ahead (a timer fires after the next record was read) or another reader's book fails one of
        these. Reads only.
        """
        message = getattr(self, "last", None)
        if message is None:
            return dict(detail="the session has no last message")
        raw = message["raw"]
        if message.get("position_on_tape") != t["position"] or raw["ts_recv"] != t["received"]:
            return dict(detail="the session's last message is not the signal's own")
        # Sequence numbers repeat within one exchange event; the tape reference (file sha256, record index) is unique.
        if (message.get("source_sha256"), message.get("record_index")) != tuple(t.get("reference") or ()):
            return dict(detail="the session's last message has a different tape reference from the signal's own",
                        message_reference=[message.get("source_sha256"), message.get("record_index")],
                        signal_reference=t.get("reference"))
        if book.last_sequence != raw["sequence"]:
            return dict(detail="the book's last exchange sequence differs from the signal's message",
                        book_last_sequence=book.last_sequence, message_sequence=raw["sequence"])
        held = book.orders.get(raw["order_id"])
        now = None if held is None else (held.price, held.size, held.side.decode(), held.entered_pos)
        expected = message["order_change"]["new"]
        if (None if expected is None else tuple(expected)) != now:
            return dict(detail="the book's entry for the message's order differs from the message's own order change",
                        book_order=now, message_order=expected)
        return None

    def _conditions_state(self, t, left_out):
        """The market conditions the run can state at this tick, each as a named fact. No label, class or judgement.

        All times are UTC nanoseconds as the tape and root/calendar.py give them; the differences are signed and
        negative stays negative (before the open, before the settle window). Each item is read in its own try.
        """
        out = {}

        def take(name, read):
            try:
                got = _plain(read(), "conditions." + name, left_out)
            except Exception as error:
                left_out.append(dict(name="conditions." + name, reason=f"reading it raised {type(error).__name__}"))
                return
            if got is not _LEFT:
                out[name] = got

        def calendar():
            from datetime import date
            from root.calendar import eastern_text, trade_day_bounds
            day = date.fromisoformat(self.trade_day)
            opens, halts = trade_day_bounds(day)
            inputs = self.engine.inputs
            return dict(
                trade_day=self.trade_day, weekday=day.strftime("%A"),
                exchange_ns=t["exchange"], received_ns=t["received"],
                exchange_eastern=eastern_text(t["exchange"]), received_eastern=eastern_text(t["received"]),
                in_settlement_window=t["settlement"],
                open_ns=opens, halt_ns=halts, settle_start_ns=inputs.start, settle_end_ns=inputs.end,
                end_of_day_ns=inputs.end_of_day,
                since_open_ns=dict(exchange=t["exchange"] - opens, received=t["received"] - opens),
                until_settle_start_ns=dict(exchange=inputs.start - t["exchange"], received=inputs.start - t["received"]),
                until_settle_end_ns=dict(exchange=inputs.end - t["exchange"], received=inputs.end - t["received"]),
                until_halt_ns=dict(exchange=halts - t["exchange"], received=halts - t["received"]),
                since_paced_start_ns=None if self.paced_from_ns is None else dict(
                    received=t["received"] - self.paced_from_ns))

        take("calendar", calendar)
        take("counts", lambda: None if self._mbo_counts is None else dict(self._mbo_counts))

        def instrument():
            plan = self.initial["execution_plan"]
            if plan is None:
                left_out.append(dict(name="conditions.instrument", reason="the run has no execution plan"))
                return None
            from decimal import Decimal
            held = plan["instrument"]
            for stamp in ("ts_event", "ts_init"):
                when = held.get(stamp)
                if isinstance(when, int) and when > t["exchange"]:
                    left_out.append(dict(name="conditions.instrument", reason="the instrument definition is dated after "
                                         f"the tick ({stamp} {when} > the tick's exchange time {t['exchange']})"))
                    return None
            cost = ("maker_fee", "taker_fee", "margin_init", "margin_maint")
            left_out.append(dict(name="conditions.instrument." + "/".join(cost),
                                 reason="trade cost terms; no cost enters any output"))
            fields = {k: v for k, v in held.items() if k not in cost}
            fields["databento_instrument_id"] = plan["databento_instrument_id"]
            scale = self.market["price_scale"]
            fields["price_increment_in_tape_units"] = int(Decimal(held["price_increment"]) * scale)
            if held.get("expiration_ns") is not None:
                fields["until_expiration_ns"] = dict(
                    exchange=held["expiration_ns"] - t["exchange"], received=held["expiration_ns"] - t["received"])
            return fields

        take("instrument", instrument)
        take("units", lambda: dict(
            price="the tape's integer price units: price_scale of them make 1 " + self.market["price_unit"],
            price_scale=self.market["price_scale"], price_unit=self.market["price_unit"],
            size="contracts, as the tape's size field", contract_size=self.market["contract_size"],
            contract_unit=self.market["contract_unit"], time="UTC nanoseconds"))
        take("market", lambda: self.market)
        return out

    def _decider_window_init(self, seconds):
        """Decider only. The window of raw messages kept for the question, a declared input of the trial."""
        from collections import deque
        if seconds is None:
            seconds = self.engine.inputs.dipole.width // NS_PER_SECOND  # the dipole line's own width
        if not seconds > 0:
            raise ValueError("the decider's MBO window is a positive number of seconds")
        self.decider_mbo_window_s = seconds
        self.decider_mbo_window_ns = round(seconds * NS_PER_SECOND)
        self._mbo = deque()
        self._mbo_counts = dict(stepped=0, in_trade_day=0, prints_in_trade_day=0,
                                stepped_since_paced_start=0, prints_since_paced_start=0)

    def _decider_keep(self, message, warming):
        """Decider only. Keep a reference to the message just stepped; drop from the left what the window has passed.

        Nothing is copied or converted here (that is done at question time). Warm-up messages are kept too; only
        the counters tell warm-up apart. Vendor snapshot rows pass through and are in the window by receive time.
        """
        raw = message["raw"]
        self._mbo.append(message)
        bound = raw["ts_recv"] - self.decider_mbo_window_ns
        while self._mbo and self._mbo[0]["raw"]["ts_recv"] <= bound:
            self._mbo.popleft()
        c = self._mbo_counts
        print_ = raw["action"] == "T"
        c["stepped"] += 1
        if message["in_session"]:
            c["in_trade_day"] += 1
            c["prints_in_trade_day"] += print_
        if self.paced_from_ns is not None and not warming:
            c["stepped_since_paced_start"] += 1
            c["prints_since_paced_start"] += print_

    def _mbo_window_state(self, t, left_out):
        """The raw messages from the window, oldest first, the last the signal's own; or None, named in left_out.

        The window is receive times strictly after (signal receive time - window), the same edge the flows use
        (a print leaves a flow when its receive time + width <= now). Nothing after the signal's own message.
        """
        try:
            if self._mbo is None:
                left_out.append(dict(name="mbo_window", reason="this session keeps no window"))
                return None
            kept = list(self._mbo)
            own = next((i for i in range(len(kept) - 1, -1, -1)
                        if kept[i].get("position_on_tape") == t["position"]
                        and kept[i]["raw"]["ts_recv"] == t["received"]), None)
            if own is None:
                left_out.append(dict(name="mbo_window", reason="the signal's own message is not in the window"))
                return None
            bound = t["received"] - self.decider_mbo_window_ns
            kept = [m for m in kept[:own + 1] if m["raw"]["ts_recv"] > bound]
            messages = _plain(kept, "mbo_window.messages", left_out)
            return dict(window_s=self.decider_mbo_window_s, messages=[] if messages is _LEFT else messages,
                        count=len(kept))
        except Exception as error:
            left_out.append(dict(name="mbo_window", reason=f"reading it raised {type(error).__name__}"))
            return None

    def _rules_state(self, left_out):
        """The engine's own working state, every attribute by its own name (walked, so one added later appears).

        `inputs`, `last` and `p` are written under `inputs`; everything else the engine holds is written here or
        named in left_out with its path. Reads only.
        """
        out = {}
        try:
            _walk_rest(self.engine, ("inputs", "last", "p"), out, "rules", left_out)
        except Exception as error:
            left_out.append(dict(name="rules", reason=f"walking the engine raised {type(error).__name__}"))
        try:
            out["in_force"] = sorted(self.rules)
        except Exception as error:
            left_out.append(dict(name="rules.in_force", reason=f"reading it raised {type(error).__name__}"))
        return out

    def _order_row(self, order_id, entry, active, where, take):
        """One paper order as its venue holds it: the venue's own record of it, then the order's own fields. Reads only."""
        row = dict(order_id=order_id, active=active)
        here = f"{where}.orders.{order_id}"
        take(row, "key", here + ".key", lambda: entry[1])
        take(row, "action", here + ".action", lambda: entry[2])
        take(row, "administrative_reason", here + ".administrative_reason", lambda: entry[3])
        try:
            from nautilus_trader.model.enums import (order_side_to_str, order_status_to_str, order_type_to_str,
                                                     time_in_force_to_str)
            from .nautilus_book import DBN_TO_NATIVE
            order = entry[0]
        except Exception as error:
            take(row, "order", here, lambda: (_ for _ in ()).throw(error))
            return row
        take(row, "side", here + ".side", lambda: order_side_to_str(order.side))
        take(row, "order_type", here + ".order_type", lambda: order_type_to_str(order.order_type))
        take(row, "time_in_force", here + ".time_in_force", lambda: time_in_force_to_str(order.time_in_force))
        take(row, "quantity", here + ".quantity", lambda: int(order.quantity))
        take(row, "filled_quantity", here + ".filled_quantity", lambda: int(order.filled_qty))
        take(row, "remaining_quantity", here + ".remaining_quantity", lambda: int(order.leaves_qty))
        take(row, "price", here + ".price", lambda: order.price.raw // DBN_TO_NATIVE if order.has_price else None)
        take(row, "status", here + ".status", lambda: order_status_to_str(order.status))
        for stamp in ("ts_init", "ts_submitted", "ts_accepted", "ts_last", "ts_closed"):
            take(row, stamp, f"{here}.{stamp}", lambda stamp=stamp: int(getattr(order, stamp)))
        return row

    def _paper_state(self, left_out):
        """The paper side's state: every attribute of the execution and of each venue by its own name.

        Prices are the tape's integer units (a Nautilus price's raw value divided by DBN_TO_NATIVE, as the venue does).
        A market order has no price: null. Every attribute is read in its own try; what is not written is named in
        left_out. Reads only.
        """
        out = {}

        def take(target, name, path, read):
            try:
                got = _plain(read(), path, left_out)
            except Exception as error:
                left_out.append(dict(name=path, reason=f"reading it raised {type(error).__name__}"))
                return
            if got is not _LEFT:
                target[name] = got

        take(out, "answers_off", "paper.answers_off", lambda: sorted(self.answers_off))
        take(out, "answers_unordered", "paper.answers_unordered", lambda: sorted(self.answers_unordered, key=str))
        ex = self.execution
        if ex is None:
            out["execution"] = None
            return out
        take(out, "give_back_fraction", "paper.give_back_fraction",
             lambda: None if ex.give_back is None else str(ex.give_back))
        take(out, "also_before_profit", "paper.also_before_profit", lambda: getattr(ex, "also_before_profit", None))
        take(out, "decider_call", "paper.decider_call", lambda: getattr(ex, "decider_call", False))
        take(out, "hold_hook_set", "paper.hold_hook", lambda: getattr(ex, "hold_hook", None) is not None)
        venues = {}
        for rule, venue in list(ex.venues.items()):
            v = {}
            where = f"paper.venues.{rule}"
            take(v, "inventory", where + ".inventory", lambda: dict(venue.inventory))
            take(v, "cash", where + ".cash", lambda: dict(venue.cash))
            take(v, "peak", where + ".peak", lambda: dict(venue.peak))
            take(v, "exit_attempts", where + ".exit_attempts", lambda: dict(venue.exit_attempts))
            take(v, "holding", where + ".holding", lambda: sorted(venue.holding))
            for ids in ("trader", "strategy", "account"):  # plain identifiers: written as their text
                if hasattr(venue, ids):
                    take(v, ids, f"{where}.{ids}", lambda ids=ids: str(getattr(venue, ids)))
            orders, everything = {}, {}
            try:
                active = {order_id for ids in venue.active_orders.values() for order_id in ids}
                for key, ids in list(venue.active_orders.items()):
                    orders[str(key)] = [self._order_row(i, venue.orders[i], True, where, take) for i in sorted(ids)]
                for order_id, entry in list(venue.orders.items()):
                    everything[str(order_id)] = self._order_row(order_id, entry, order_id in active, where, take)
            except Exception as error:
                left_out.append(dict(name=where + ".orders", reason=f"reading it raised {type(error).__name__}"))
            v["active_orders"] = orders
            v["orders"] = everything  # every order the venue has held, the closed ones too
            self_named = dict(
                (name, "a Nautilus object whose accessors are not confirmed read-only")
                for name in ("clock", "bus", "cache", "engine"))
            self_named["instrument"] = ("the Nautilus instrument object, which holds the fee and margin terms (cut: no "
                                        "trade cost enters any output); the plan's definition is conditions.instrument")
            _walk_rest(venue, ("inventory", "cash", "peak", "exit_attempts", "holding", "active_orders", "orders",
                               "trader", "strategy", "account"), v, where, left_out, self_named)
            venues[rule] = v
        out["venues"] = venues
        _walk_rest(ex, ("venues", "give_back", "also_before_profit", "decider_call", "hold_hook"), out, "paper", left_out,
                   dict(instrument="the Nautilus instrument object, which holds the fee and margin terms (cut: no trade "
                                   "cost enters any output); the plan's definition is conditions.instrument"))
        return out

    def _lines_at(self, e):
        """The dipole line and the exhaustion line as the engine holds them at this signal, or None.

        Read from the tick the engine worked out for the signal's own message (`engine.last`, the dict
        StrategyInputs.at returned: its `dipole` and `exhaustion` are the flows' values after that message's own print),
        and the flows' widths from the inputs. Nothing is computed here; a line that is empty is null. Given only when
        that tick is the signal's own (same tape position and receive time); otherwise left out.
        """
        try:
            t = self.engine.last
            if t is None or t["position"] != e.get("position") or t["received"] != e.get("received"):
                return None
            inputs = self.engine.inputs
            return dict(
                dipole=dict(value=t["dipole"], width_s=inputs.dipole.width // NS_PER_SECOND),
                exhaustion=dict(value=t["exhaustion"], width_s=inputs.exhaustion.width // NS_PER_SECOND),
            )
        except Exception:
            return None

    def _gated(self, e):
        """True when `record` will ask the decider about this decision: it adds a question row and an answer row."""
        return (self.decider is not None and e["action"] == "open" and self.liquidation_available
                and e["rule"] not in self.answers_off and self._orders_for(e["rule"]))

    def _orders_for(self, rule):
        if self.execution is None:
            return True
        return rule in self.execution.policies or bool(self.execution.followers.get(rule))

    def _answer_refusal(self, answer):
        """The reason an answer is not applied, or None. Decided before its row is written."""
        reason = validate(answer)
        if reason is not None:
            return "malformed: " + reason
        if answer.get("id") in self.answers_seen:
            return "an answer with this id was already taken"
        if answer["action"] in ("take", "skip"):
            return "take and skip answer a question put to the decider; they are not taken from a file"
        if answer["action"] == "close":
            return CLOSE_NOT_BUILT
        rule = answer["rule"]
        if rule not in self.rules:
            return "unknown rule"
        if not self._orders_for(rule):
            return "the plan sends no orders for this rule"
        if (answer["action"] == "rule_off") == (rule in self.answers_off):
            return "the rule is already " + ("off" if rule in self.answers_off else "on")
        return None

    def _apply_answer(self, answer, row):
        if answer["action"] == "rule_off":
            self.answers_off.add(answer["rule"])
        elif answer["action"] == "rule_on":
            self.answers_off.discard(answer["rule"])

    def answers_receipt(self):
        if self.answers is None and self.decider is None:
            return {"on": False}
        return dict(on=True, source=self.answers is not None,
                    taken=self.answers_taken, applied=self.answers_applied,
                    not_applied=self.answers_taken - self.answers_applied,
                    # Rows of kind `answer` in the journal = rows_for_taken + failure_rows + decider asked. A failed
                    # answer can write a second row, so failure_rows is counted apart: the rows can exceed taken + asked.
                    rows_for_taken=self.answer_rows_taken, failure_rows=self.answer_failure_rows,
                    waiting_at_stop=self.answers.waiting() if self.answers is not None else 0,
                    left_behind=self.answers.left_behind() if hasattr(self.answers, "left_behind") else None,
                    sha256=self.answers_hash.hexdigest(),
                    decider=dict(on=self.decider is not None, **self.decided, waited_ns=self.waited_ns,
                                 sha256=self.decider_hash.hexdigest(), mbo_window_s=self.decider_mbo_window_s),
                    causal_check_covers="the rules' decisions without answers")

    def stop_capture(self, evidence):
        with self.lock:
            if self.state != "active":
                return False
            self.capture_end = evidence
            self.liquidation_available = evidence["status"] in (
                "closed", "end of purchased input", "message budget reached", "clock limit", "capture stopped"
            )
            reason = (CLOCK_STOP if evidence["status"] == "clock limit"
                      else "capture: " + evidence["status"])
            return self.stop(reason)

    def stop_notice(self):
        reason = "5.75-hour stop reached" if self.state == CLOCK_STOP else self.state
        if not self.capture_end:
            return reason
        last = self.capture_end.get("last_mbo_position")
        recorded = "unknown" if last is None else str(last)
        processed = "none" if self.cursor < 0 else str(self.cursor)
        return f"{reason}. Last recorded MBO {recorded}. Last processed {processed}."

    def last_source(self):
        if self.last is None:
            return None
        return dict(cursor=self.cursor, reference=[self.last["source_sha256"], self.last["record_index"]],
                    tape_received_ns=self.last["raw"]["ts_recv"],
                    host_received_ns=self.last.get("received_by_capture_ns", self.last.get("received_by_replay_ns")))

    def _record_stop_signals(self, reason, close_signals):
        for decision in self.engine.stop(reason):
            if self.execution is None:
                self.record(decision)
                continue
            signal = self.write("signal", **decision)
            if decision["action"] == "close":
                for instruction in self.execution.instructions(dict(decision, signal_sequence=signal["sequence"])):
                    close_signals[instruction["rule"], instruction["trade_id"]] = instruction

    def stop(self, reason):
        with self.lock:
            if self.state != "active":
                return
            self.shutdown_evidence = {"elapsed_ns_at_stop": time.monotonic_ns() - round(self.started * 1_000_000_000)}
            self.state = reason
            self.stopping.set()
            try:
                errors = []
                close_signals = {}
                try:
                    self._record_stop_signals(reason, close_signals)
                except Exception as error:
                    errors.append(dict(stage="close signals", error=type(error).__name__))
                if self.execution and self.last:
                    errors.extend(self.execution.flatten(self.last, reason, self.run,
                                                         executable=self.liquidation_available,
                                                         close_signals=close_signals))
                working = self.execution.working_orders() if self.execution else {}
                inventory = self._paper_inventory()
                native_flat = None
                if self.execution:
                    if working or inventory:
                        native_flat = False
                    elif not any(issue["stage"] == "liquidation" for issue in errors):
                        native_flat = True
                self.shutdown_evidence.update(remaining_working_orders=working, errors=errors, native_flat=native_flat)
                self.write("status", reason=reason, trade_data=False, last_source=self.last_source(),
                           capture_end=self.capture_end, remaining_paper_inventory=inventory, shutdown=self.shutdown_evidence)
            finally:
                self.receives.close()
                self.journal.close()
                files = {p.name: digest(p) for p in self.folder.iterdir() if p.is_file()}
                if self.journal_path is not None and self.journal_path.suffix == ".gz":      # the digest of the journal's own rows, unpacked, under its usual name
                    with gzip.open(self.journal_path, "rb") as unpacked:
                        files["events.jsonl"] = hashlib.file_digest(unpacked, "sha256").hexdigest()
                receipt = dict(
                    **self.initial, status=reason, delivered=self.cursor + 1, events=self.events, files=files,
                    first_live_decision_cursor=self.first_live_decision_cursor, shutdown=self.shutdown_evidence,
                    remaining_paper_inventory=self._paper_inventory(), last_source=self.last_source(),
                    capture_end=self.capture_end,
                    weekly_book_boundaries=self.weekly_book_boundaries,
                )
                receipt["answers"] = self.answers_receipt()
                if self.captured:
                    receipt["timers_after_last_input_ns"] = self.timers_after_input
                    receipt["capture_frame_hashes_sha256"] = self.capture_frame_hash.hexdigest()
                    try:
                        receipt["capture_receive_time_coverage"] = self.feed.receive_time_coverage(self.cursor)
                    except (OSError, sqlite3.Error) as error:
                        receipt["capture_receive_time_coverage_error"] = type(error).__name__
                (self.folder / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf8")

            return True

    def _paper_inventory(self):
        if self.execution is None:
            return {}
        return {rule: {key: qty for key, qty in venue.inventory.items() if qty}
                for rule, venue in self.execution.venues.items() if any(venue.inventory.values())}

    def status(self):
        with self.lock:
            return dict(
                run=self.run,
                market=self.market["id"],
                status=self.state,
                trade_day=self.trade_day,
                cursor=self.cursor,
                capture_end=self.capture_end,
                events=self.events,
                open_positions=self.engine.position_count,
                paper_inventory=self._paper_inventory(),
                code_commit=self.revision,
            )
