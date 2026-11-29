"""Checks of the live graph follower's start at a run's first publication. No run, no tape and no real follower is
started: the process launcher is replaced by one that records what it was asked to start, and the git calls by one
that records the push. The run id is the real kept run's (paper run 036ed..., trade day 2023-10-02)."""

import json
from pathlib import Path
from types import SimpleNamespace

from paper_platform.journal_publication import GitJournal, follower_command

_RUN = "036ed57524584afdaeb0bc60be6aaa71"
_PLATFORM = Path(__file__).resolve().parent.parent


class Launcher:
    def __init__(self, error=None):
        self.asked, self.error = [], error

    def __call__(self, command, cwd, output):
        if self.error:
            raise self.error
        self.asked.append(dict(command=command, cwd=cwd, output=output))
        return SimpleNamespace(pid=4242)


def journal(tmp_path, *, options, launcher):
    data, markets = tmp_path / "data", tmp_path / "Markets"
    folder = data / "paper-trading" / _RUN
    folder.mkdir(parents=True)
    markets.mkdir()
    session = SimpleNamespace(run=_RUN, folder=folder, data_root=data, initial={})
    pushes = []
    publication = SimpleNamespace(command=lambda *a, **k: pushes.append(a), push_url="url", env={})
    follower = dict(markets=markets, data=data) if options else None
    j = GitJournal(session, publication, follower=follower, launcher=launcher)
    j.tree, j.commit = "tree", "commit"  # the state of a journal with its first commit made, before its first push
    return j, session, pushes, markets, folder


def test_first_push_starts_the_follower_with_the_exact_command(tmp_path):
    launcher = Launcher()
    j, session, pushes, markets, folder = journal(tmp_path, options=True, launcher=launcher)
    j._push_commit()
    assert len(pushes) == 1
    want = ["python3", "-m", "tools.kgraph.live", "follow", "--data", str(tmp_path / "data"), "--run", _RUN,
            "--watch", "--fetch", "--platform", str(_PLATFORM)]
    assert follower_command(tmp_path / "data", _RUN, _PLATFORM) == want
    assert launcher.asked == [dict(command=want, cwd=markets, output=folder.parent / f"{_RUN}.graph-follower.log")]
    record = session.initial["graph_follower"]
    assert record["started"] is True and record["command"] == want and record["pid"] == 4242
    assert record["output"] == str(folder.parent / f"{_RUN}.graph-follower.log") and record["time"]
    json.dumps(record)


def test_a_second_publication_starts_nothing_more(tmp_path):
    launcher = Launcher()
    j, session, pushes, *_ = journal(tmp_path, options=True, launcher=launcher)
    j._push_commit()
    j.commit = "commit-2"
    j._push_commit()
    assert len(pushes) == 2 and len(launcher.asked) == 1


def test_without_the_options_nothing_starts_and_the_record_says_why(tmp_path):
    launcher = Launcher()
    j, session, pushes, *_ = journal(tmp_path, options=False, launcher=launcher)
    j._push_commit()
    assert len(pushes) == 1 and launcher.asked == []
    record = session.initial["graph_follower"]
    assert record["started"] is False and "--graph-follower" in record["reason"]


def test_a_launcher_that_raises_is_recorded_and_does_not_stop_the_publication(tmp_path):
    j, session, pushes, *_ = journal(tmp_path, options=True, launcher=Launcher(error=OSError("no such folder")))
    j._push_commit()
    assert j.pushed == "commit" and len(pushes) == 1
    record = session.initial["graph_follower"]
    assert record["started"] is False and "OSError" in record["reason"] and "no such folder" in record["reason"]


def test_a_missing_markets_folder_is_recorded_and_the_run_goes_on(tmp_path):
    launcher = Launcher()
    j, session, pushes, markets, folder = journal(tmp_path, options=True, launcher=launcher)
    markets.rmdir()
    j._push_commit()
    assert j.pushed == "commit" and launcher.asked == []
    assert session.initial["graph_follower"]["started"] is False
    assert str(markets) in session.initial["graph_follower"]["reason"]


def test_the_log_is_outside_the_runs_folder_and_the_record_names_nothing_inside_it(tmp_path):
    launcher = Launcher()
    j, session, pushes, markets, folder = journal(tmp_path, options=True, launcher=launcher)
    j._push_commit()
    record = session.initial["graph_follower"]
    log = Path(record["output"])
    assert log.parent == folder.parent and folder not in log.parents
    assert not any(folder in Path(str(v)).parents or Path(str(v)) == folder
                   for k, v in record.items() if k in ("output", "command", "cwd") and not isinstance(v, list))
    assert not any(str(folder) in str(part) for part in record["command"])
