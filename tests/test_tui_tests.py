# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The `t` window: tests from the library and presets in the terminal UI, in a small terminal and by keyboard."""

import asyncio

import pytest
from textual.widgets import Button, Select, SelectionList

from gatewright import packs
from gatewright.config import load_pipeline
from gatewright.tui import GatewrightApp
from gatewright.tui_tests import ChooseTests

from .conftest import BASIC_PIPELINE

JOBS = "jobs:\n  - {id: a, gate: commit, run: 'echo a'}\n"


def drive(app, scenario):
    async def go():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await scenario(pilot)
    asyncio.run(go())


async def open_window(app, pilot):
    await pilot.press("t")
    await pilot.pause()
    assert isinstance(app.screen, ChooseTests)


def test_pick_tests_with_the_keyboard(project):
    app = GatewrightApp(load_pipeline(project(BASIC_PIPELINE, JOBS, {"app.py": "x = 1\n"})))

    async def scenario(pilot):
        await open_window(app, pilot)
        first = packs.tests()[next(iter(packs.tests()))]
        assert first.about[:20] in str(app.screen.query_one("#tests-about").render())
        await pilot.press("space", "tab", "enter")                 # tick the first, then the button `Use`
        await pilot.pause()
        assert app.tests == [first.id] and "+ 1 test(s)" in str(app.query_one("#status").render())
        sel = app._selection()
        assert sel.tests == [first.id] and sel.gates == ["commit", "test"]
        app.query_one("#gates", SelectionList).deselect_all()
        app.query_one("#cats", SelectionList).deselect("ops")
        await pilot.pause()
        assert app._selection().only_tests
        await open_window(app, pilot)
        assert app.screen.query_one("#tests-list", SelectionList).selected == [first.id]
        await pilot.press("escape")
        await pilot.pause()
        assert app.tests == [first.id]
        await open_window(app, pilot)
        app.screen.query_one("#tests-cancel", Button).press()
        await pilot.pause()
        await open_window(app, pilot)
        app.screen.query_one("#tests-clear", Button).press()
        await pilot.pause()
        assert app.tests == [] and not app._selection().tests
        await pilot.press("r")                                     # no gate, no test: nothing to run
        assert not app.running
    drive(app, scenario)


def test_states_in_the_list(project, monkeypatch):
    from gatewright import tui_tests
    root = project(BASIC_PIPELINE, JOBS, {"app.py": "x = 1\n", "tests/test_a.py": "", "pyproject.toml": ""})
    packs.add(load_pipeline(root), ["dead-code"])
    monkeypatch.setattr(tui_tests, "tool_available", lambda job, root: job.id != "spelling")
    window = ChooseTests(load_pipeline(root), [], True)
    text = {t: str(window._item(packs.tests()[t]).prompt) for t in packs.tests()}
    assert "in the project" in text["dead-code"] and "tool missing" in text["spelling"]
    assert "nothing to test here" in text["types-tsc"] and "slow" in text["flaky-tests"]
    window._preset(Select.Changed(Select([]), None))               # back to "choose a preset": the window stays open


def test_add_to_the_project(project):
    root = project(BASIC_PIPELINE, JOBS)
    app = GatewrightApp(load_pipeline(root))

    async def scenario(pilot):
        for again in (False, True):                                # the second time there is nothing new
            await open_window(app, pilot)
            app.screen.query_one("#tests-list", SelectionList).select("spelling")
            app.screen.query_one("#tests-add", Button).press()
            await pilot.pause()
            assert app.p.job("spelling") and app.project is app.p and app.tests == []
        (root / ".gatewright" / "jobs" / "complexity.yml").write_text("")
        await open_window(app, pilot)
        app.screen.query_one("#tests-list", SelectionList).select("complexity")
        app.screen.query_one("#tests-add", Button).press()
        await pilot.pause()
        assert app.p.job("complexity") is None                     # the file is in the way: reported, not overwritten
    drive(app, scenario)


def test_presets_and_boxes(project):
    root = project(BASIC_PIPELINE + "presets:\n  quick: {jobs: [a]}\n", JOBS)
    app = GatewrightApp(load_pipeline(root))

    async def scenario(pilot):
        await open_window(app, pilot)
        app.screen.query_one("#tests-preset", Select).value = "quick"
        await pilot.pause()
        await pilot.pause()
        assert app.preset == "quick" and app._selection().jobs == ["a"]
        assert "preset quick" in str(app.query_one("#status").render())
        app.query_one("#gates", SelectionList).toggle("test")      # a tick means: my own selection again
        await pilot.pause()
        assert app.preset == "" and app._selection().gates == ["commit"]
    drive(app, scenario)


@pytest.mark.parametrize("state", ["running", "nothing open"])
def test_not_now(project, state):
    app = GatewrightApp(load_pipeline(project(BASIC_PIPELINE, JOBS)) if state == "running" else None)
    app.running = state == "running"

    async def scenario(pilot):
        await pilot.press("t")
        await pilot.pause()
        assert not isinstance(app.screen, ChooseTests)
        app.running = False
    drive(app, scenario)
