"""Checks of .github/workflows/purchased_mbo_paper.yml: its text only, no network, nothing started."""

from pathlib import Path

import pytest
import yaml

_FILE = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "purchased_mbo_paper.yml"


@pytest.fixture(scope="module")
def workflow():
    return yaml.safe_load(_FILE.read_text(encoding="utf8"))


def steps(workflow):
    return workflow["jobs"]["paper"]["steps"]


def step(workflow, start):
    found = [s for s in steps(workflow) if s.get("name", "").startswith(start)]
    assert len(found) == 1, (start, [s.get("name") for s in steps(workflow)])
    return found[0]


def test_the_workflow_parses_and_names_its_inputs(workflow):
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert {"go_file", "data_ref", "graph_follower", "markets_ref", "graph_ref", "follower_wait_minutes"} <= set(inputs)
    assert inputs["go_file"]["required"] is True
    assert inputs["graph_follower"]["default"] is False and inputs["graph_follower"]["type"] == "boolean"


def test_the_run_step_passes_the_go_and_the_follower_options(workflow):
    run = step(workflow, "Replay the selected stored tape")["run"]
    assert '--go "$GITHUB_WORKSPACE/purchased-inputs/$GO_FILE"' in run
    assert "--graph-follower" in run and "--graph-data" in run
    assert "GRAPH_FOLLOWER" in run


def test_the_go_is_checked_first_and_again_once_the_checkout_holds_it(workflow):
    names = [s.get("name", "") for s in steps(workflow)]
    first = step(workflow, "Check the go file input")
    assert names.index(first["name"]) == 0 and "go_file" in str(first["env"])
    assert "exit 1" in first["run"]
    second = step(workflow, "Check the go file is in the checkout")
    assert names.index(second["name"]) < names.index("Select the replay instructions")
    assert "! -f" in second["run"]


def test_with_graph_follower_false_every_follower_step_is_skipped_by_its_condition(workflow):
    follower = [s for s in steps(workflow) if s.get("name", "").startswith("Follower:")]
    assert len(follower) >= 4
    for s in follower:
        assert "inputs.graph_follower" in str(s.get("if")), s["name"]
    after = step(workflow, "Follower: wait, keep what it wrote")
    assert "always()" in after["if"]
    assert "always()" in step(workflow, "Follower: upload the log")["if"]


def test_the_graph_push_goes_to_graph_follow_run_id_and_never_to_graph_ref(workflow):
    run = step(workflow, "Follower: wait, keep what it wrote")["run"]
    pushes = [line for line in run.splitlines() if " push " in line or line.strip().startswith("push ")]
    assert pushes and all("refs/heads/graph-follow/$RUN_ID" in line for line in pushes)
    assert not any("GRAPH_REF" in line or "graph_ref" in line for line in pushes)
    assert not any("--force" in line or " -f " in line or "+HEAD" in line for line in pushes)


def test_the_follower_is_refused_for_a_receipt_replay(workflow):
    select = step(workflow, "Select the replay instructions")
    assert "GRAPH_FOLLOWER" in select["env"] and "original_run" in str(select["env"])
    assert "GRAPH_FOLLOWER" in select["run"]


def follower_steps(workflow):
    return [s for s in steps(workflow) if s.get("name", "").startswith("Follower:") and "run" in s]


def test_the_follower_steps_use_no_token_and_no_extraheader(workflow):
    for s in follower_steps(workflow):
        text = str(s.get("env", "")) + s["run"]
        assert "MARKETS_DATA_TOKEN" not in text and "extraheader" not in text and "auth=" not in text, s["name"]


def test_the_markets_fetch_is_a_plain_https_fetch(workflow):
    run = step(workflow, "Follower: check out Markets")["run"]
    assert "https://github.com/DavisAI1974/Markets.git" in run
    assert " fetch --depth=1 --no-tags origin " in run and "python -c \"import tools.kgraph.live\"" in run


def test_the_graph_push_goes_over_ssh_with_the_jobs_agent_and_a_missing_agent_is_seen(workflow):
    run = step(workflow, "Follower: wait, keep what it wrote")["run"]
    push = [line for line in run.splitlines() if " push " in line]
    assert len(push) == 1 and "git@github.com:DavisAI1974/markets-data.git" in push[0]
    assert "https://" not in push[0]
    guard = run.index('-z "${SSH_AUTH_SOCK:-}"')
    assert guard < run.index(push[0]) and "exit 1" in run[guard:run.index(push[0])]
