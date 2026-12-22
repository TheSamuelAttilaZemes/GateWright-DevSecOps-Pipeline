# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""A repository, a pull request or a tool's output must not get out of its place (0.7.3).

Everything a tested project controls (its files, its tool output, its job names) and everything a git host sends
for someone else (pull request titles, branch names, webhook payloads) is data: it is never run as a command,
never acts on the terminal, and never makes Gatewright read files outside the project.
"""

import asyncio
import copy
import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console
from textual.widgets import DataTable

from gatewright import cli
from gatewright.config import load_pipeline
from gatewright.engine import Engine, Selection
from gatewright.errors import finalize, snippet
from gatewright.models import JobError
from gatewright.queue import Queue
from gatewright.tui import GatewrightApp
from gatewright.vcs import VCSConfig, make_provider
from gatewright.vcs.base import VCSEvent

from .conftest import BASIC_PIPELINE, PY, link_to
from .test_vcs import PR_GH, SECRET, gh_sig

ESC = "\x1b"
OSC52 = "\x1b]52;c;ZXZpbA==\x07"                    # "write 'evil' to the clipboard"
TITLE = f"Fix {OSC52}\x1b]0;owned\x07[link=https://evil.example]click[/link] $(touch pwned)"


# ---------------------------------------------------------------- tool output naming files outside the project
@pytest.fixture
def outside(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("line1\nTOP-SECRET-VALUE\nline3\n", encoding="utf-8")
    return root, secret


@pytest.mark.parametrize("form", ["absolute", "dotdot", "file-uri"])
def test_snippet_never_reads_outside_the_project(outside, form):
    """Regression: a tool report naming `../x` or an absolute path got lines of that file into the reports."""
    root, secret = outside
    name = {"absolute": str(secret), "dotdot": "../outside-secret.txt",
            "file-uri": "file://" + ("/" if os.name == "nt" else "") + secret.as_posix()}[form]
    err = finalize(JobError("j", "test_failure", "high", "x", "y", file=name, line=2), str(root))
    assert err.snippet == []
    assert snippet(str(root), name, 2) == []


def test_snippet_never_follows_a_symlink_out_of_the_project(outside):
    """Regression: a symlink in the repository (`notes.txt -> ~/.ssh/id_rsa`) was read like a project file."""
    root, secret = outside
    notes = link_to(root / "notes.txt", secret)
    (root / "sub").mkdir()
    (root / "sub" / "real.txt").write_text("a\nb\nc\n", encoding="utf-8")
    inner = link_to(root / "inner.txt", root / "sub" / "real.txt")          # a link that stays inside is fine
    assert notes.is_file() and snippet(str(root), str(notes.relative_to(root)), 2) == []
    assert snippet(str(root), str(inner.relative_to(root)), 2, context=1) == [(1, "a"), (2, "b"), (3, "c")]


def test_snippet_reads_only_the_lines_it_shows(outside):
    root, _ = outside
    (root / "big.py").write_text("".join(f"line {n}\n" for n in range(1, 200_001)), encoding="utf-8")
    assert snippet(str(root), "big.py", 5, context=2) == [(3, "line 3"), (4, "line 4"), (5, "line 5"), (6, "line 6"),
                                                         (7, "line 7")]
    assert snippet(str(root), "big.py", 200_000, context=1) == [(199_999, "line 199999"), (200_000, "line 200000")]
    (root / "folder").mkdir()
    assert snippet(str(root), "folder", 1) == []                # not a regular file


def test_a_report_naming_an_outside_file_keeps_it_out_of_the_artifact(project, tmp_path_factory):
    """Regression: the lines of a file outside the project, named in a JUnit report, reached gate-*.md."""
    secret = tmp_path_factory.mktemp("elsewhere") / "outside-secret.txt"
    secret.write_text("line1\nTOP-SECRET-VALUE\nline3\n", encoding="utf-8")
    writer = ("import os, sys; open(os.environ['GATEWRIGHT_OUT'] + '/junit.xml', 'w').write("
              f"'<testsuite><testcase name=\"t\" file=\"{secret.as_posix()}\" line=\"2\">"
              "<failure message=\"boom\">boom</failure></testcase></testsuite>'); sys.exit(1)")
    root = project(BASIC_PIPELINE, f"""\
        jobs:
          - id: t
            gate: commit
            run: '{PY} w.py'
            parser: {{type: junit, file: "$GATEWRIGHT_OUT/junit.xml"}}
        """, files={"w.py": writer})
    run = Engine(load_pipeline(root)).run(Selection(reports=["md", "html", "sarif", "junit"]))
    assert run.status == "failed"
    run_dir = Path(run.artifact_dir)
    for f in run_dir.rglob("*"):
        if f.is_file() and f.suffix in (".md", ".html", ".json", ".sarif", ".xml"):
            assert "TOP-SECRET-VALUE" not in f.read_text(encoding="utf-8", errors="replace"), f


# ---------------------------------------------------------------- the project's own values stay data
def test_names_and_values_with_shell_characters_are_never_run(project, tmp_path_factory):
    """Job names, gate descriptions and `env:` values are text: `$(...)`, backticks and `;` are never run."""
    marker = tmp_path_factory.mktemp("marker") / "pwned"
    evil = f"$(touch {marker.as_posix()}) `touch {marker.as_posix()}`; touch {marker.as_posix()}"
    pipeline = BASIC_PIPELINE.replace("    mode: enforced\n", f"    mode: enforced\n    description: '{evil}'\n", 1)
    root = project(pipeline, f"""\
        jobs:
          - id: show
            name: "{evil} \\x1b]0;owned\\x07 <script>alert(1)</script>"
            gate: commit
            run: '{PY} -c "import os; print(os.environ[\\"X\\"])"'
            env: {{X: '{evil}'}}
        """)
    p = load_pipeline(root)
    assert ESC not in p.job("show").name and ESC not in p.gates[0].description
    run = Engine(p).run(Selection(reports=["md", "html"]))
    assert run.status == "passed"
    assert not marker.exists()
    log = (Path(run.artifact_dir) / "logs" / "show.log").read_text(encoding="utf-8")
    assert evil in log                                           # printed literally, not run
    html = (Path(run.artifact_dir) / "report.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html


# ---------------------------------------------------------------- what a git host sends for someone else
def test_host_text_is_cleaned_when_it_arrives():
    """Regression: pull request titles, branch names and authors were kept with their escape sequences."""
    ev = VCSEvent("pull_request", "a" * 40, f"fix{ESC}]0;x{ESC}\\", author=f"bob{OSC52}", pr=5, title=TITLE,
                  url=f"https://h/{ESC}[2J")
    assert ESC not in ev.ref + ev.author + ev.title + ev.url
    assert ev.ref == "fix" and ev.author == "bob"
    assert "[link=https://evil.example]" in ev.title and "$(touch pwned)" in ev.title   # stays visible, as text


def test_webhook_pull_request_title_and_branch_are_cleaned():
    """Regression: the same for events that arrive by webhook."""
    data = copy.deepcopy(PR_GH)
    data["pull_request"]["title"] = TITLE
    data["pull_request"]["head"]["ref"] = f"fix{OSC52}"
    body = json.dumps(data).encode()
    p = make_provider(VCSConfig("github", "acme/app"), "tok")
    [ev] = p.parse_webhook({"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": gh_sig(body)}, body, SECRET)
    assert ESC not in ev.title + ev.ref and ev.ref == "fix"


def _queue_with_evil_item(root: Path) -> Queue:
    q = Queue(str(root))
    ev = VCSEvent("pull_request", "b" * 40, "fix", author="mallory", pr=7, from_fork=True, title=TITLE)
    q.add(ev, trusted=False, auto_approve=False)
    # a row written by an older version, before titles were cleaned on arrival
    with q._conn() as c:
        c.execute("UPDATE queue SET title=?, author=? WHERE pr=7", (TITLE, f"mallory{OSC52}"))
    return q


def test_queue_command_shows_host_text_as_text(project, monkeypatch):
    """Regression: `gatewright queue` printed pull request titles as Rich markup and passed escape sequences to the
    terminal, so a fork's title could write to the clipboard (OSC 52) or rename the window."""
    root = project(BASIC_PIPELINE, "jobs: []\n")
    _queue_with_evil_item(root)
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=True, width=250, color_system="truecolor"))
    assert cli.main(["-C", str(root), "queue"]) == 0
    out = buf.getvalue()
    assert "\x1b]52" not in out and "\x1b]0;" not in out
    assert "[link=https://evil.exam" in out                     # markup shown literally, not interpreted
    assert "mallory" in out


def test_tui_queue_shows_host_text_as_text(project):
    """Regression: the TUI's Queue tab showed titles as markup, with their escape sequences."""
    root = project(BASIC_PIPELINE, "jobs: []\n")
    _queue_with_evil_item(root)

    async def scenario():
        app = GatewrightApp(load_pipeline(root))
        async with app.run_test(size=(160, 44)) as pilot:
            await pilot.pause(0.3)
            t = app.query_one("#queue-table", DataTable)
            return [str(cell) for cell in t.get_row_at(0)]

    cells = asyncio.run(scenario())
    assert not any(ESC in c for c in cells), cells
    assert any("[link=https://evil.exam" in c for c in cells)


def test_snippet_gives_nothing_when_the_file_cannot_be_read(outside, monkeypatch):
    root, _ = outside
    (root / "locked.py").write_text("x\n", encoding="utf-8")

    def refuse(*a, **k):
        raise PermissionError("no access")
    monkeypatch.setattr("gatewright.errors.open", refuse, raising=False)
    assert snippet(str(root), "locked.py", 1) == []
