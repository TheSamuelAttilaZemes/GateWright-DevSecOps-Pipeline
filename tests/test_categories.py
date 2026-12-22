# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""User-defined categories (0.7.3): `categories:` in pipeline.yml replaces the fixed dev/sec/ops."""

import asyncio

import pytest
from textual.widgets import SelectionList

from gatewright import cli
from gatewright.config import ConfigError, load_pipeline
from gatewright.engine import Engine, Selection
from gatewright.models import DEFAULT_CATEGORIES
from gatewright.tui import GatewrightApp

from .conftest import BASIC_PIPELINE, make_project

CUSTOM = """\
version: 1
name: shop-uat
profile: server
categories:
  - {id: uat, title: User acceptance, description: Checks a person would do by hand, colour: bright_magenta}
  - {id: perf, title: Performance, colour: "#ff8800"}
gates:
  - id: acceptance
    mode: enforced
"""

CUSTOM_JOBS = """\
jobs:
  - {id: login, gate: acceptance, run: "{PY} -c \\"print('login ok')\\""}
  - {id: checkout, gate: acceptance, run: "{PY} -c \\"print('checkout ok')\\"", needs: [login]}
  - {id: load, gate: acceptance, category: perf, run: "{PY} -c \\"print('fast')\\""}
"""


def _problems(project, pipeline, jobs="jobs: []\n"):
    root = project(pipeline, jobs)
    with pytest.raises(ConfigError) as ei:
        load_pipeline(root)
    return ei.value.problems


def test_without_categories_the_defaults_stay(project):
    p = load_pipeline(project(BASIC_PIPELINE, 'jobs:\n  - {id: a, gate: commit, run: "true"}\n'))
    assert [c.id for c in p.categories] == ["dev", "sec", "ops"]
    assert p.job("a").category == "dev"
    assert p.category("sec").title == "Sec" and p.category("qa") is None


def test_custom_categories_load_and_the_first_is_the_default(project):
    p = load_pipeline(project(CUSTOM, CUSTOM_JOBS))
    assert [(c.id, c.label, c.colour) for c in p.categories] == [
        ("uat", "User acceptance", "bright_magenta"), ("perf", "Performance", "#ff8800")]
    assert p.category("uat").description == "Checks a person would do by hand"
    assert {j.id: j.category for j in p.jobs} == {"login": "uat", "checkout": "uat", "load": "perf"}


def test_a_category_without_title_shows_its_id(project):
    p = load_pipeline(project(BASIC_PIPELINE.replace("gates:", "categories:\n  - id: qa\ngates:"),
                              'jobs:\n  - {id: a, gate: commit, run: "true"}\n'))
    assert p.categories[0].label == "qa" and p.job("a").category == "qa"


def test_the_list_replaces_the_defaults(project):
    problems = _problems(project, CUSTOM, 'jobs:\n  - {id: lint, gate: acceptance, category: dev, run: "true"}\n')
    assert any("job 'lint' uses unknown category 'dev'. Known categories: uat, perf" in p for p in problems), problems


@pytest.mark.parametrize("pipeline, expected", [
    (CUSTOM.replace("id: perf", "id: uat"), "duplicate category id(s): uat"),
    (CUSTOM.replace('"#ff8800"', "not-a-colour"), "colour 'not-a-colour' is not a colour"),
    (CUSTOM.replace("id: perf", "id: 'per f'"), "does not match"),
    (CUSTOM.replace("colour: bright_magenta", "color: red"), "unknown key"),
    (BASIC_PIPELINE.replace("gates:", "categories: []\ngates:"), "categories"),
])
def test_bad_categories_are_named(project, pipeline, expected):
    problems = _problems(project, pipeline)
    assert any(expected in p for p in problems), problems


def test_run_one_custom_category_with_its_dependencies(project):
    root = project(CUSTOM, CUSTOM_JOBS)
    run = Engine(load_pipeline(root)).run(Selection(categories=["perf"], reports=[]))
    assert run.status == "passed"
    assert [j.job_id for g in run.gates for j in g.jobs] == ["load"]


def test_unknown_category_is_refused(project, capsys):
    root = project(CUSTOM, CUSTOM_JOBS)
    with pytest.raises(ValueError, match=r"Unknown category: dev\. Available: uat, perf"):
        Engine(load_pipeline(root)).plan(Selection(categories=["dev"]))
    with pytest.raises(ValueError, match=r"Unknown categories: dev, sec"):
        Engine(load_pipeline(root)).plan(Selection(categories=["dev", "sec", "uat"]))
    assert cli.main(["-C", str(root), "run", "-c", "dev"]) == 2
    assert "Unknown category: dev" in capsys.readouterr().err
    assert not (root / ".gatewright" / "runs").exists() or not any((root / ".gatewright" / "runs").iterdir())


def test_tui_lists_the_pipelines_categories(project):
    root = project(CUSTOM, CUSTOM_JOBS)

    async def scenario():
        app = GatewrightApp(load_pipeline(root))
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.2)
            cats = app.query_one("#cats", SelectionList)
            values = [cats.get_option_at_index(i).value for i in range(cats.option_count)]
            prompts = [str(cats.get_option_at_index(i).prompt) for i in range(cats.option_count)]
            every = app._selection().categories
            cats.deselect("uat")
            only_perf = app._selection().categories
            cats.deselect("perf")
            nothing_ticked = app._selection().categories
            return values, prompts, every, only_perf, nothing_ticked

    values, prompts, every, only_perf, nothing_ticked = asyncio.run(scenario())
    assert values == ["uat", "perf"]
    assert prompts == ["User acceptance", "Performance"]
    assert every is None                  # all ticked: no filter
    assert only_perf == ["perf"]
    assert not nothing_ticked             # none ticked: the engine runs everything, as before


def test_tui_shows_the_new_pipelines_categories_after_opening_another(project, tmp_path):
    first = project(BASIC_PIPELINE, 'jobs:\n  - {id: a, gate: commit, run: "true"}\n')
    other = load_pipeline(make_project(tmp_path / "other", CUSTOM, CUSTOM_JOBS))

    async def scenario():
        app = GatewrightApp(load_pipeline(first))
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.2)
            cats = app.query_one("#cats", SelectionList)
            before = [cats.get_option_at_index(i).value for i in range(cats.option_count)]

            class Choice:
                pipeline, note, data_root, trusted = other, "another project", None, True
            app._opened(Choice())
            await pilot.pause(0.2)
            after = [cats.get_option_at_index(i).value for i in range(cats.option_count)]
            return before, after

    before, after = asyncio.run(scenario())
    assert before == [c.id for c in DEFAULT_CATEGORIES]
    assert after == ["uat", "perf"]


def test_documented_uat_example_is_valid(project):
    """The UAT-only example in docs/configuration.md loads as written."""
    from pathlib import Path
    doc = (Path(__file__).parents[1] / "docs" / "configuration.md").read_text(encoding="utf-8")
    block = doc.split("**Example: a pipeline with only user acceptance tests**")[1].split("```yaml\n")[1].split("```")[0]
    p = load_pipeline(project(block, "jobs: []\n"))
    assert [c.id for c in p.categories] == ["uat"]
    assert {j.category for j in p.jobs} == {"uat"} and len(p.jobs) == 2
