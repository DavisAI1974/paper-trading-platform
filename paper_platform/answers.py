"""Answers taken in during a run: the one place a run takes in an answer from outside.

An answer is one JSON object on one line:

  {"id": "<unique>", "action": "rule_off" | "rule_on" | "close", "rule": "<rule id>", "trade_id": "<for close>",
   "by": "<who answered, e.g. run:0081>", "packet": {"sha256": "...", "tokens": int} or null,
   "asked_at_sequence": <journal sequence of the signal it answers> or null}

`rule` is required for rule_off and rule_on, `trade_id` for close. `packet` and `asked_at_sequence` may be left out
(they then read null). A line may also carry `not_before_tape_ns`, which only a trial's file needs (see
`TimedAnswers`). Nothing else is accepted.

A source has `take(tape_ns=None)`, which returns the answers that have arrived since the last call, in the order
they arrived, and never blocks. `tape_ns` is the receive time of the tape message the session is about to apply;
a source that is not paced by the tape ignores it. A line that cannot be read is returned as
`{"_malformed": "<reason>", "line": "<text>"}` and never raises. The wall clock decides nothing here: when an
answer is applied is set by the session, on the tape's own time.
"""

import hashlib
import json
import os
import time
from pathlib import Path

ACTIONS = ("rule_off", "rule_on", "close", "take", "skip")
KEYS = {"id", "action", "rule", "trade_id", "by", "packet", "asked_at_sequence", "not_before_tape_ns", "why"}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _whole(value):
    return type(value) is int


def validate(answer):
    """The reason an answer is malformed, or None."""
    if not isinstance(answer, dict):
        return "an answer is one JSON object"
    if "_malformed" in answer:
        # The key itself marks the answer: whatever its value, null included, the answer is malformed.
        value = answer["_malformed"]
        text = "" if value is None else str(value)
        return text if text.strip() else "malformed"
    if answer.keys() - KEYS:
        return "unknown field: " + ", ".join(sorted(answer.keys() - KEYS))
    decision = answer.get("action") in ("take", "skip")
    if not decision and not _text(answer.get("id")):
        return "id is missing or empty"
    if decision and "id" in answer and not _text(answer["id"]):
        return "id is empty"
    if answer.get("action") not in ACTIONS:
        return "action is not one of " + ", ".join(ACTIONS)
    if not _text(answer.get("by")):
        return "by is missing or empty"
    if decision:
        if not _whole(answer.get("asked_at_sequence")):
            return answer["action"] + " names the signal it answers in asked_at_sequence"
    elif answer["action"] == "close":
        if not _text(answer.get("trade_id")):
            return "a close names its trade_id"
        if "rule" in answer and not _text(answer["rule"]):
            return "rule is empty"
    elif not _text(answer.get("rule")):
        return answer["action"] + " names its rule"
    packet = answer.get("packet")
    if packet is not None and not (isinstance(packet, dict) and _text(packet.get("sha256")) and _whole(packet.get("tokens"))):
        return "packet is null or {sha256, tokens}"
    if answer.get("asked_at_sequence") is not None and not _whole(answer["asked_at_sequence"]):
        return "asked_at_sequence is null or a whole number"
    if "why" in answer and not isinstance(answer["why"], str):
        return "why is one sentence of text"
    if "not_before_tape_ns" in answer and not _whole(answer["not_before_tape_ns"]):
        return "not_before_tape_ns is a whole number of nanoseconds"
    return None


def validate_decision(answer, sequence):
    """The reason a decider's answer to the question about signal `sequence` is not a take or a skip, or None."""
    if not isinstance(answer, dict):
        return "the decider returned something that is not one answer"
    if answer.get("action") == "none":
        return answer.get("reason") if isinstance(answer.get("reason"), str) else "the decider gave no answer"
    reason = validate(answer)
    if reason is not None:
        return "malformed: " + reason
    if answer["action"] not in ("take", "skip"):
        return "a decider answers take or skip"
    if answer["asked_at_sequence"] != sequence:
        return f"the answer names signal {answer['asked_at_sequence']}, the question was about {sequence}"
    return None


def no_answer(sequence, reason):
    return {"action": "none", "asked_at_sequence": sequence, "by": "mailbox", "reason": reason}


class MailboxDecider:
    """A decider through a folder. The other side reads the question and writes the answer.

    `ask(question)` writes `<folder>/q-<sequence>/question.json` (the question, which names the path of the run's
    journal file so the other side can read the run's own rows up to that sequence), then waits for
    `<folder>/q-<sequence>/answer.json`, checks it and returns it. After `timeout_s` it returns a "none" answer
    with the reason. It builds no packet and no brief.
    """

    def __init__(self, folder, timeout_s, poll_s=0.5, *, clock=time.monotonic, sleep=time.sleep, wall=time.time_ns):
        self.wall = wall
        self.folder = Path(folder)
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self.clock = clock
        self.sleep = sleep

    def ask(self, question):
        sequence = question["sequence"]
        box = self.folder / f"q-{sequence}"
        box.mkdir(parents=True, exist_ok=False)
        temporary = box / "question.json.part"
        with temporary.open("w", encoding="utf8") as out:  # straight to the file: the text is never built twice
            json.dump(question, out, sort_keys=True, indent=2)
        os.replace(temporary, box / "question.json")
        answer_file = box / "answer.json"
        deadline = self.clock() + self.timeout_s
        unreadable = None
        while True:
            if answer_file.exists():
                try:
                    answer = json.loads(answer_file.read_text(encoding="utf8"))
                except (ValueError, OSError) as error:
                    unreadable = f"answer.json is not readable: {type(error).__name__}"  # maybe half written
                else:
                    reason = validate_decision(answer, sequence)
                    return answer if reason is None else dict(
                        no_answer(sequence, reason), received=answer if isinstance(answer, dict) else None)
            if self.clock() >= deadline:
                reason = unreadable or f"no answer within {self.timeout_s} seconds"
                # The question is closed: a small file says so, with the wall time, so an answer that comes later is told apart
                # (the carrier lists it apart; nothing here reads it). Written whole, moved into place.
                closed = box / "closed.json.part"
                try:
                    closed.write_text(json.dumps(dict(closed_at_wall_ns=self.wall(), waited_s=self.timeout_s, reason=reason),
                                                 sort_keys=True), encoding="utf8")
                    os.replace(closed, box / "closed.json")
                except OSError as error:
                    # the answer is still "none", and the journal line says in its own words that the marker was not written
                    reason = f"{reason}; closed.json could not be written: {type(error).__name__}: {error}"
                    try:
                        closed.unlink()
                    except OSError:
                        pass
                return no_answer(sequence, reason)
            self.sleep(self.poll_s)


class NoAnswers:
    """A source that never has an answer."""

    def take(self, tape_ns=None):
        return []

    def waiting(self):
        return 0


class FileAnswers:
    """Complete new lines appended to a JSON-lines file. A partly written last line waits for the next call.

    When the file has not grown the cost of a call is one `os.stat`. The file may not exist yet.
    """

    def __init__(self, path):
        self.path = os.fspath(path)
        self.offset = 0
        self.lines = 0
        self.unreadable = False
        self.read_error = None

    def take(self, tape_ns=None):
        if self.unreadable:
            return []
        try:
            return self._take()
        except OSError as error:
            # Reported once, as a row the session journals; after that this source hands over nothing.
            self.unreadable = True
            self.read_error = f"unreadable: {type(error).__name__}: {error}"
            return [{"_malformed": self.read_error, "line": ""}]

    def _take(self):
        try:
            size = os.stat(self.path).st_size
        except FileNotFoundError:
            return []
        if size == self.offset:
            return []
        if size < self.offset:
            self.offset = size
            return [{"_malformed": "the answers file is shorter than what was already taken", "line": ""}]
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read(size - self.offset)
        end = data.rfind(b"\n") + 1
        if not end:
            return []
        self.offset += end
        taken = []
        for raw in data[:end].split(b"\n")[:-1]:
            self.lines += 1
            if not raw.strip():
                # A blank line is an answer-sized gap in the file: it is handed over marked, never skipped.
                taken.append({"_malformed": f"line {self.lines} is blank", "line": raw.decode("utf8", "replace")})
                continue
            try:
                taken.append(self._parse(raw))
            except Exception as error:
                # Whatever one line raises (a RecursionError on a deeply nested one, say) costs only that line.
                taken.append({"_malformed": f"line {self.lines} could not be read: {type(error).__name__}",
                              "line": raw.decode("utf8", "replace")})
        return taken

    def _parse(self, raw):
        try:
            text = raw.decode("utf8")
        except UnicodeDecodeError:
            return {"_malformed": f"line {self.lines} is not UTF-8", "line": raw.decode("utf8", "replace")}
        try:
            answer = json.loads(text)
        except ValueError as error:
            return {"_malformed": f"line {self.lines} is not JSON: {error}", "line": text}
        if not isinstance(answer, dict):
            return {"_malformed": f"line {self.lines} is not one JSON object", "line": text}
        return answer

    def _rest(self):
        """The bytes after the offset, b"" when there are none or no file, None when they cannot be read."""
        try:
            size = os.stat(self.path).st_size
            if size <= self.offset:
                return b""
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                return f.read(size - self.offset)
        except FileNotFoundError:
            return b""
        except OSError:
            return None

    def _bytes_after_offset(self):
        try:
            return max(os.stat(self.path).st_size - self.offset, 0)
        except OSError:
            return 0

    def waiting(self):
        """Lines in the file not yet taken: the complete ones and a last line with no newline (counted as one).

        When the file cannot be read the lines cannot be counted: 1 if there are bytes past the offset, else 0;
        `left_behind()` says so.
        """
        rest = self._rest()
        if rest is None:
            return 1 if self._bytes_after_offset() else 0
        return rest.count(b"\n") + (1 if rest[rest.rfind(b"\n") + 1:] else 0)

    def left_behind(self):
        """What this source has not handed over, for the receipt when the run stops. Reads only."""
        out = dict(bytes_after_offset=self._bytes_after_offset())
        rest = self._rest()
        if rest is None:
            out.update(complete_lines_not_taken=None, unfinished_last_line=None,
                       lines_not_counted="the file cannot be read")
        else:
            out.update(complete_lines_not_taken=rest.count(b"\n"),
                       unfinished_last_line=1 if rest[rest.rfind(b"\n") + 1:] else 0)
            if out["unfinished_last_line"]:
                out["unfinished_reason"] = "the last line has no newline when the run stopped: it was never taken"
        if self.unreadable:
            out["after_read_error"] = self.read_error
        return out


class TimedAnswers:
    """For a trial: a file written before the trial, whose every answer carries `not_before_tape_ns`.

    An answer is handed over at the first step whose message is at or after that time, and never before an
    answer that stands above it in the file: the answers leave in the order of the file.
    """

    def __init__(self, path):
        self.source = FileAnswers(path)
        self.held = []

    @staticmethod
    def check(path):
        """The reason a trial's file is refused, or None. Every line must be one readable answer with its time."""
        source = FileAnswers(path)
        for answer in source.take():
            reason = validate(answer)
            if reason is not None:
                return reason
            if "not_before_tape_ns" not in answer:
                return f"answer {answer.get('id')!r} has no not_before_tape_ns, which a trial needs"
        return None

    def take(self, tape_ns=None):
        self.held.extend(self.source.take())
        out = []
        while self.held:
            head = self.held[0]
            if isinstance(head, dict) and "_malformed" not in head and "not_before_tape_ns" not in head:
                # Appended during the trial without its time: handed over to be journaled, never applied.
                out.append({"_malformed": "no not_before_tape_ns", "line": json.dumps(head, sort_keys=True)})
                self.held.pop(0)
                continue
            when = head.get("not_before_tape_ns")
            if tape_ns is None or (_whole(when) and when > tape_ns):
                break
            out.append(self.held.pop(0))
        return out

    def waiting(self):
        return len(self.held) + self.source.waiting()

    def left_behind(self):
        return dict(held_not_yet_due=len(self.held), source=self.source.left_behind())


# ---- the go: no tape goes through the engine without one on record (Greg: "ask me before anything puts the tape
# through the engine"). Code can check that a go file is named and says what the entry was given; it cannot check
# that Greg gave it.

class GoRefused(Exception):
    """The reason an entry that reads a tape or a feed into a session is not started."""


_NEEDED = "no tape goes through the engine without a go from Greg on record: "
_GO_FIELDS = ("go_id", "given_by", "his_words", "given_at", "allows")
_ALLOWS_FIELDS = ("program", "trade_day", "stretch", "answers")


def read_go(path, program, arguments):
    """The go file at `path`, checked against what the entry `program` was given; no tape or feed is opened.

    `arguments` is `dict(trade_day=<ISO date>, stretch=<dict: the entry's own arguments that name the tape>,
    answers=<True when answers or a decider mailbox are taken>)`. Returns `dict(go_id, sha256, file)`. Raises
    GoRefused, naming each difference at once, when the file is missing, is not a go, or its `allows` is not what
    the entry was given. `allows.answers` is a permission: a run that takes none is not refused by a go that allows them.
    """
    if path is None:
        raise GoRefused(_NEEDED + "give --go <file>; only the main session writes one, on Greg's word")
    try:
        raw = Path(path).read_bytes()
        go = json.loads(raw)
    except (OSError, ValueError) as error:
        raise GoRefused(_NEEDED + f"the go file {path} cannot be read ({type(error).__name__})") from None
    if not isinstance(go, dict):
        raise GoRefused(_NEEDED + f"the go file {path} is not one JSON object")
    missing = [k for k in _GO_FIELDS if k not in go or (k != "allows" and not _text(go[k]))]
    if missing or not isinstance(go["allows"], dict):
        raise GoRefused(_NEEDED + f"the go file {path} lacks or empties: " + ", ".join(missing or ["allows"]))
    allows, differences = go["allows"], []
    absent = [k for k in _ALLOWS_FIELDS if k not in allows]
    if absent:
        differences.append("allows lacks " + ", ".join(absent))
    if "program" in allows and allows["program"] != program:
        differences.append(f"program: the go is for {allows['program']!r}, this entry is {program!r}")
    if "trade_day" in allows and allows["trade_day"] != arguments["trade_day"]:
        differences.append(f"trade_day: the go names {allows['trade_day']!r}, the arguments {arguments['trade_day']!r}")
    if "stretch" in allows:
        named = allows["stretch"] if isinstance(allows["stretch"], dict) else {}
        given = arguments["stretch"]
        if not isinstance(allows["stretch"], dict):
            differences.append("stretch: the go's stretch is not an object")
        for key in sorted(set(named) | set(given)):
            if key not in named or key not in given or named[key] != given[key]:
                differences.append(f"stretch.{key}: the go names {named.get(key, '(nothing)')!r}, "
                                   f"the arguments {given.get(key, '(nothing)')!r}")
    if "answers" in allows and arguments["answers"] and allows["answers"] is not True:
        differences.append("answers: answers or a decider mailbox are taken, the go does not allow them")
    if differences:
        raise GoRefused(_NEEDED + f"the go {go['go_id']!r} is not for this run. " + "; ".join(differences))
    return dict(go_id=go["go_id"], sha256=hashlib.sha256(raw).hexdigest(), file=str(path))
