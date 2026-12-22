# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The `t` window of the terminal UI: pick tests from the library (packs.py), or a preset of the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Select, SelectionList, Static
from textual.widgets.selection_list import Selection as Item

from . import packs
from .config import job_from_dict
from .models import Pipeline
from .runner import tool_available


@dataclass
class Choice:
    """What the window closes with."""
    tests: list[str] = field(default_factory=list)
    preset: str = ""
    add: bool = False              # write the tests into the project instead of only running them


class ChooseTests(ModalScreen):
    """Closes with a Choice, or None (cancelled)."""
    CSS = """
    ChooseTests { align: center middle; }
    #tests-box { width: 95%; max-width: 120; height: 95%; border: thick $primary; background: $surface; padding: 0 1; }
    #tests-list { height: 1fr; border: round $primary-background; }
    #tests-about { height: auto; min-height: 3; max-height: 6; color: $text-muted; }
    #tests-buttons { height: auto; }
    #tests-buttons Button { margin-right: 1; }
    """
    BINDINGS = [Binding("escape", "close", "Cancel")]

    def __init__(self, pipeline: Pipeline, chosen: list[str], can_add: bool):
        super().__init__()
        self.p, self.chosen, self.can_add = pipeline, chosen, can_add

    def _item(self, t: packs.LibraryTest) -> Item:
        note, style = "", ""
        if packs.own_job(self.p, t.id):
            note, style = "in the project", "green"
        elif not packs.fits(t, self.p.root):
            note, style = "nothing to test here", "dim"
        elif not tool_available(job_from_dict(packs.definition(t, self.p), ""), self.p.root):
            note, style = "tool missing", "yellow"
        elif t.slow:
            note, style = "slow", "yellow"
        return Item(Text.assemble((f"{t.pack} > {t.area:<13}", "dim"), f"{t.id:<18}", (note, style)), t.id, t.id in self.chosen)

    def compose(self) -> ComposeResult:
        with Vertical(id="tests-box"):
            yield Label("Tests from the library (space to tick)")
            if self.p.presets:
                yield Select([(name, name) for name in self.p.presets], prompt="or choose a preset", id="tests-preset")
            yield SelectionList[str](*[self._item(t) for t in packs.tests().values()], id="tests-list")
            yield Static(id="tests-about", markup=False)
            with Horizontal(id="tests-buttons"):
                yield Button("Use", id="tests-use", variant="primary")
                yield Button("Add to project", id="tests-add", disabled=not self.can_add)
                yield Button("Clear", id="tests-clear")
                yield Button("Cancel (esc)", id="tests-cancel")

    def on_mount(self) -> None:
        self.query_one("#tests-list", SelectionList).focus()

    @on(SelectionList.SelectionHighlighted)
    def _about(self, ev: SelectionList.SelectionHighlighted) -> None:
        t = packs.tests()[ev.selection.value]
        self.query_one("#tests-about", Static).update(f"{t.job['name']}: {t.about}")

    @on(Select.Changed)
    def _preset(self, ev: Select.Changed) -> None:
        if isinstance(ev.value, str):
            self.dismiss(Choice(preset=ev.value))

    @on(Button.Pressed)
    def _button(self, ev: Button.Pressed) -> None:
        ticked = list(self.query_one("#tests-list", SelectionList).selected)
        if ev.button.id == "tests-clear":
            self.dismiss(Choice())
        elif ev.button.id == "tests-cancel":
            self.action_close()
        else:
            self.dismiss(Choice(ticked, add=ev.button.id == "tests-add"))

    def action_close(self) -> None:
        self.dismiss(None)
