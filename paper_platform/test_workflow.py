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
    assert {"go_file", "data_ref"} <= set(inputs)
    assert inputs["go_file"]["required"] is True


def test_the_run_step_passes_the_go_and_the_follower_options(workflow):
    run = step(workflow, "Replay the selected stored tape")["run"]
    assert '--go "$GITHUB_WORKSPACE/purchased-inputs/$GO_FILE"' in run


def test_the_go_is_checked_first_and_again_once_the_checkout_holds_it(workflow):
    names = [s.get("name", "") for s in steps(workflow)]
    first = step(workflow, "Check the go file input")
    assert names.index(first["name"]) == 0 and "go_file" in str(first["env"])
    assert "exit 1" in first["run"]
    second = step(workflow, "Check the go file is in the checkout")
    assert names.index(second["name"]) < names.index("Select the replay instructions")
    assert "! -f" in second["run"]
