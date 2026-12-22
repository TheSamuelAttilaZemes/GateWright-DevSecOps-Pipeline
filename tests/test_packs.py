# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The test library: the packs themselves, picking tests, adding them, presets, and what they prove (nothing)."""

import json
import shutil
import subprocess
import sys

import pytest

from gatewright import cli as cli_module, packs
from gatewright.cli import main
from gatewright.config import JOB_SCHEMA, ConfigError, load_pipeline
from gatewright.engine import Engine, Selection
from gatewright.errors import PARSERS, parse_output
from gatewright.models import Job
from gatewright.runner import tool_available
from gatewright.schema_check import iter_errors

from .conftest import BASIC_PIPELINE, PY, make_project, needs_posix_shell

ALL = list(packs.tests())
JOBS = "jobs:\n  - {id: a, gate: commit, run: 'echo a'}\n  - {id: b, gate: test, run: 'echo b'}\n"


# ---------------------------------------------------------------- the packs
@pytest.mark.parametrize("name", ALL)
def test_every_library_test_is_a_valid_job(name, project):
    t = packs.tests()[name]
    assert not list(iter_errors(t.job, JOB_SCHEMA))
    assert t.about.endswith(".") and t.area and not {"category", "optional"} & set(t.job)
    assert (t.job["parser"] if isinstance(t.job.get("parser", "generic"), dict) else {"type": t.job.get("parser", "generic")}
            )["type"] in PARSERS
    assert set(t.after) <= set(ALL) and "shell" not in t.job      # `sh` would be cmd.exe on Windows
    root = project(BASIC_PIPELINE, JOBS)
    packs.add(load_pipeline(root), [name])
    job = load_pipeline(root).job(name)
    assert job.optional and job.category == "dev" and job.gate in ("commit", "test")


def test_ids_are_unique_across_packs():
    ids = [t.id.lower() for p in packs.library().values() for t in p.tests]
    assert len(ids) == len(set(ids)) and not {p.lower() for p in packs.library()} & set(ids)


# Each test must catch a project that is wrong on purpose, and pass one that is right.
PYPROJECT = """\
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"
[project]
name = "x"
version = "1"
readme = "README.md"
description = "x"
[tool.setuptools]
py-modules = ["app"]
"""
GOOD = {"app.py": "def add(a: int, b: int) -> int:\n    return a + b\n", "pyproject.toml": PYPROJECT, "README.md": "# X\n"}
BRANCHES = "def f(a):\n" + "".join(f"    if a == {i}:\n        return {i}\n" for i in range(12)) + "    return a\n"
FLAKY = """\
import pathlib


def test_sometimes():
    f = pathlib.Path("count.txt")
    n = int(f.read_text()) + 1 if f.exists() else 1
    f.write_text(str(n))
    assert n != 2
"""
WORKFLOW = "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo %s\n"
CASES = {   # test: (files that are wrong, files that are right, text in the finding)
    "types-mypy": ({"app.py": "def f() -> int:\n    return 'x'\n"}, {}, "Incompatible return value"),
    "complexity": ({"app.py": BRANCHES}, {}, "too complex"),
    "dead-code": ({"app.py": "import os\n"}, {}, "unused import"),
    "spelling": ({"app.py": "# teh end\n"}, {}, "teh ==> the"),            # codespell:ignore
    "deps-unused": ({"pyproject.toml": PYPROJECT + '[project.optional-dependencies]\n', "app.py": "import requests\n"}, {},
                    "requests"),
    "integration-tests": ({"tests/integration/test_a.py": "def test_a():\n    assert 1 == 2\n"},
                          {"tests/integration/test_a.py": "def test_a():\n    assert True\n"}, "1 == 2"),
    "flaky-tests": ({"tests/test_a.py": FLAKY}, {"tests/test_a.py": "def test_a():\n    assert True\n"}, "test_sometimes"),
    "shell-scripts": ({"clean.sh": "#!/bin/sh\nrm -rf $1/tmp\n"}, {"clean.sh": "#!/bin/sh\nrm -rf \"$1/tmp\"\n"}, "quote"),
    "yaml-lint": ({"a.yml": "a: 1\na: 2\n"}, {"a.yml": "a: 1\n"}, "duplication"),
    "workflow-lint": ({".github/workflows/a.yml": WORKFLOW % "${{ github.event.issue.title }}"},
                      {".github/workflows/a.yml": WORKFLOW % "hi"}, "untrusted"),
    "docs-build": ({"mkdocs.yml": "site_name: x\n", "docs/index.md": "# A\n[gone](missing.md)\n"},
                   {"mkdocs.yml": "site_name: x\n", "docs/index.md": "# A\n"}, "missing.md"),
}
# need the internet (a build environment, npm packages): tried by hand, see docs/testing.md
BY_HAND = {"types-tsc", "node-unused", "package-check", "build-twice"}


def test_every_library_test_has_a_project_that_fails_on_purpose():
    assert set(CASES) | BY_HAND | {"licences"} == set(ALL) and not set(CASES) & BY_HAND


@needs_posix_shell
@pytest.mark.parametrize("name", CASES)
def test_library_test_catches_the_mistake(name, tmp_path):
    bad, good, text = CASES[name]
    for folder, files, status in (("good", good, "passed"), ("bad", bad, "failed")):
        root = tmp_path / folder
        root.mkdir()
        for name_, content in {**GOOD, **files}.items():
            (root / name_).parent.mkdir(parents=True, exist_ok=True)
            (root / name_).write_text(content, encoding="utf-8", newline="\n")
        make_project(root, BASIC_PIPELINE, "", git=True)
        p = load_pipeline(root)
        assert tool_available(packs.jobs_for(p, [name])[0], str(root)), f"the tool of {name} is missing: pip install -e .[packs]"
        result = Engine(p).run(Selection(tests=[name], reports=["md"])).all_jobs()[0]
        found = " ".join(e.human + e.raw for e in result.active_errors)
        assert result.status == status, (folder, result.note, found)
        assert (text in found) is (folder == "bad")


@needs_posix_shell
def test_licences_reads_the_projects_environment(tmp_path):
    """Regression: on Windows it read the packages next to pip-licenses instead of the project's."""
    root = make_project(tmp_path, BASIC_PIPELINE, "", {"app.py": ""})
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")], check=True)
    engine = Engine(load_pipeline(root))
    assert tool_available(packs.jobs_for(engine.p, ["licences"])[0], str(root)), "pip-licenses is missing: pip install -e .[packs]"
    sel = Selection(tests=["licences"], reports=["md"])
    assert engine.run(sel).status == "passed"       # Gatewright's own environment has GPL tools; the project has none
    site = next((root / ".venv").rglob("site-packages"))
    (site / "viral-1.0.dist-info").mkdir()
    (site / "viral-1.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: viral\nVersion: 1.0\nLicense: GPLv3\n")
    run = engine.run(sel)
    assert run.status == "failed" and "viral" in run.all_errors()[0].human + run.all_errors()[0].raw


# ---------------------------------------------------------------- running tests that aren't in the project
def fake_library(monkeypatch, tmp_path, **commands):
    """A library with one pack, `mini`: {test id: (gate, command)}."""
    folder = tmp_path / "packs"
    folder.mkdir()
    tests = [{"area": "A", "about": f"Finds {i}.", "slow": i.startswith("slow"), "after": ["one"] if i == "two" else [],
              "job": {"id": i, "name": i, "gate": g, "run": run}} for i, (g, run) in commands.items()]
    (folder / "mini.yml").write_text(json.dumps({"title": "Mini", "description": "m", "tests": tests}))
    monkeypatch.setattr(packs, "FOLDER", folder)
    packs.library.cache_clear()


@pytest.fixture
def mini(monkeypatch, tmp_path):
    fake_library(monkeypatch, tmp_path, one=("commit", "echo one"), two=("commit", "echo two"), bad=("commit", "exit 3"),
                 slow1=("test", "echo slow"), other=("nowhere", "echo other"))
    yield
    packs.library.cache_clear()


@pytest.fixture
def root(mini, tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return make_project(folder, BASIC_PIPELINE.replace("  - id: test\n", "  - id: test\n    requires: [commit]\n"), JOBS, git=True)


def ran(run):
    return {j.job_id: j.status for j in run.all_jobs()}


def test_tests_alone_run_nothing_else(root):
    run = Engine(load_pipeline(root)).run(Selection(tests=["one", "other"]))
    assert ran(run) == {"one": "passed", "other": "passed"} and run.status == "passed"
    assert run.all_jobs()[1].gate == "commit"       # it is meant for a gate this pipeline doesn't have
    assert not list((root / ".gatewright" / "jobs").glob("one*"))


def test_tests_run_with_a_gate(root):
    engine = Engine(load_pipeline(root))
    assert ran(engine.run(Selection(gates=["commit"], tests=["one"]))) == {"a": "passed", "one": "passed"}
    assert ran(engine.run(Selection(use_cache=False))) == {"a": "passed", "b": "passed"}       # the next run is not affected


def test_library_tests_prove_nothing_for_requires(root):
    """A gate that only ran library tests must not open the next one, and a failed one must close it."""
    engine = Engine(load_pipeline(root))
    alone = engine.run(Selection(tests=["one"]))
    assert "only 0 of its 1 jobs" in alone.gates[0].partial
    assert ran(engine.run(Selection(gates=["test"])))["b"] == "blocked"
    assert ran(engine.run(Selection(gates=["commit", "test"], tests=["bad"]))) == {"a": "passed", "bad": "failed", "b": "blocked"}
    assert engine.run(Selection(gates=["commit"], tests=["one"])).gates[0].partial == ""     # all of the gate's own jobs ran


def test_a_gate_without_jobs_of_its_own_is_never_complete(mini, tmp_path):
    folder = tmp_path / "empty"
    folder.mkdir()
    make_project(folder, BASIC_PIPELINE, "jobs:\n  - {id: b, gate: test, run: 'echo b'}\n", git=True)
    engine = Engine(load_pipeline(folder))
    run = engine.run(Selection(tests=["one"]))
    assert "not in the pipeline" in run.gates[0].partial
    assert not engine.history.gate_passed("commit", run.commit, "")


def test_the_projects_own_version_is_used(root):
    (root / ".gatewright" / "jobs" / "mine.yml").write_text("{id: One, gate: test, needs: [a], run: exit 0}")
    p = load_pipeline(root)
    assert packs.jobs_for(p, ["one", "two"])[0].id == "two" and len(packs.jobs_for(p, ["one", "two"])) == 1
    assert ran(Engine(p).run(Selection(tests=["one"]))) == {"a": "passed", "One": "passed"}


def test_the_projects_shell_is_not_for_library_tests(root):
    p = load_pipeline(root)
    assert "shell" not in packs.definition(packs.tests()["one"], p)
    p.shell = "powershell"
    assert packs.jobs_for(p, ["one"])[0].shell == "auto" and "shell: auto" in packs.as_yaml(packs.tests()["one"], p)


def test_after_only_matters_when_both_run_in_one_gate(root):
    p = load_pipeline(root)
    assert [j.needs for j in packs.jobs_for(p, ["one", "two"])] == [[], ["one"]]
    assert packs.jobs_for(p, ["two"])[0].needs == []
    packs.add(p, ["one"], "test")
    p = load_pipeline(root)
    assert packs.jobs_for(p, ["one", "two"])[0].needs == []          # the project runs `one` in a later gate
    packs.add(p, ["two"], "test")
    assert load_pipeline(root).job("two").needs == ["one"]


def test_rerun_failed_repeats_the_tests(root):
    Engine(load_pipeline(root)).run(Selection(tests=["one", "bad"]))
    run = Engine(load_pipeline(root)).rerun_failed()
    assert ran(run) == {"one": "reused", "bad": "failed"}


def test_unknown_names_get_a_suggestion(root):
    with pytest.raises(ValueError, match="no test `on`. Did you mean `one`"):
        packs.resolve(None, ["on"])
    with pytest.raises(ValueError, match="no pack `zzz`. See: gatewright tests list"):
        packs.resolve(["zzz"], None)
    assert packs.resolve(["mini"], ["slow1", "one"]) == ["one", "two", "bad", "other", "slow1"]


# ---------------------------------------------------------------- presets
def preset(root, text):
    f = root / ".gatewright" / "pipeline.yml"
    f.write_text(f.read_text() + "presets:\n" + text)


def test_presets(root, monkeypatch, capsys):
    preset(root, "  quick: {gates: [commit], tests: [one]}\n  lib: {packs: [mini], description: all}\n")
    monkeypatch.chdir(root)
    assert main(["run", "--preset", "quick", "-q"]) == 0
    assert ran(Engine(load_pipeline(root)).history.load("last")) == {"a": "passed", "one": "passed"}
    assert main(["run", "--preset", "lib", "-q"]) == 1
    for args, text in ((["--preset", "nope"], "Available: quick, lib"), (["--preset", "quick", "-j", "a"], "complete selection")):
        assert main(["plan", *args]) == 2
        assert text in " ".join(capsys.readouterr().err.split())
    with pytest.raises(ValueError, match="has no `presets:`"):
        packs.preset(load_pipeline(make_project(root.parent / "p2", BASIC_PIPELINE, JOBS)), "x")


def test_bad_presets_are_config_errors(root):
    preset(root, "  empty: {description: x}\n  odd: {gates: [g], categories: [c], jobs: [j], tests: [on]}\n")
    with pytest.raises(ConfigError) as e:
        load_pipeline(root)
    text = "\n".join(e.value.problems)
    for part in ("'empty' selects nothing", "unknown gate 'g'", "unknown category 'c'", "unknown job 'j'", "no test `on`"):
        assert part in text


# ---------------------------------------------------------------- commands
def test_tests_commands(root, monkeypatch, capsys):
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli_module.console, "_width", 200)

    def cli(*args):
        code = main(["tests", *args])
        out = capsys.readouterr()
        return code, out.out + out.err
    code, out = cli("list")
    assert code == 0 and "Finds one." in out and "ready" in out and "Slow" in out
    code, out = cli("show", "one", "--gate", "test")
    assert code == 0 and "id: one" in out and "gate: test" in out
    code, out = cli("add", "mini", "--gate", "test")
    assert code == 0 and "one: gate test, .gatewright/jobs/one.yml" in out and "slow1" not in out
    code, out = cli("add", "one")
    assert code == 0 and "already in the project" in out and "Next" not in out
    assert "in the project" in cli("list", "mini")[1]
    assert cli("add")[0] == cli("list", "zzz")[0] == cli("add", "slow1", "--gate", "zzz")[0] == 2
    assert "gate: test" in (root / ".gatewright" / "jobs" / "one.yml").read_text(encoding="utf-8")


def test_the_library_can_be_read_outside_a_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module.console, "_width", 200)
    assert main(["tests", "list", "dev"]) == 0 and "nothing to test here" in capsys.readouterr().out
    assert main(["tests", "show", "dead-code"]) == 0 and "vulture" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["tests", "add", "dead-code"])


def test_list_names_missing_tools_and_packs_only_add_what_fits(project, monkeypatch, capsys):
    root = project(BASIC_PIPELINE, JOBS, {"app.py": "x = 1\n"})
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli_module.console, "_width", 200)
    monkeypatch.setattr("gatewright.runner.tool_available", lambda job, root=None: False)
    main(["tests", "list"])
    assert "vulture missing" in capsys.readouterr().out
    assert main(["tests", "add", "dev", "types-tsc"]) == 0
    out = capsys.readouterr().out
    assert "docs-build: left out" in out and "types-tsc: gate commit" in out     # named, so it is added all the same


def test_several_packs(root, tmp_path, monkeypatch, capsys):
    shutil.copy(tmp_path / "packs" / "mini.yml", tmp_path / "packs" / "zwei.yml")
    packs.library.cache_clear()
    monkeypatch.chdir(root)
    main(["tests", "list", "zwei"])
    assert "(zwei)" in (out := capsys.readouterr().out) and "(mini)" not in out


def test_doctor_checks_the_tools_of_chosen_tests(project, monkeypatch, capsys):
    root = project(BASIC_PIPELINE, JOBS)
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli_module.console, "_width", 250)
    main(["doctor", "--test", "types-tsc"])
    assert "tsc (optional)" in (out := capsys.readouterr().out) and "npm install --save-dev typescript" in out
    assert main(["doctor", "--pack", "zzz"]) == 2
    (root / ".gatewright" / "pipeline.yml").write_text("gates: [")
    main(["doctor", "--pack", "dev"])
    assert "not loaded" in capsys.readouterr().err


def test_add_is_all_or_nothing(root):
    p = load_pipeline(root)
    jobs = root / ".gatewright" / "jobs"
    (jobs / "two.yml").write_text("")
    with pytest.raises(ValueError, match="two.yml already exists"):
        packs.add(p, ["one", "two"])
    (jobs / "two.yml").unlink()
    (jobs / "broken.yml").write_text("{id: x}")          # since the pipeline was loaded
    with pytest.raises(ValueError, match="Nothing was added"):
        packs.add(p, ["one", "two"])
    assert sorted(f.name for f in jobs.iterdir()) == ["broken.yml", "jobs.yml"]
    p.file = ".gatewright/pipelines/x.yml"
    with pytest.raises(ValueError, match="include"):
        packs.add(p, ["one"])


def test_npx_tools_are_found_in_the_project(tmp_path):
    job = Job(id="t", gate="g", run="npx --no-install no-such-tsc", tool="no-such-tsc")
    assert not tool_available(job, str(tmp_path))
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "no-such-tsc").write_text("")
    assert tool_available(job, str(tmp_path))
    assert not tool_available(Job(id="t", gate="g", run="no-such-tsc"), str(tmp_path))


# ---------------------------------------------------------------- the `lines` parser
def test_lines_parser(tmp_path):
    for name in ("app.py", "a.ts", "pyproject.toml", "x.sh", "b.yml"):
        (tmp_path / name).write_text("1\n2\n3\n")
    out = """\
app.py:3: unused import 'os' (90% confidence)
a.ts(1,7): error TS2322: Not a number.
pyproject.toml: DEP002 'requests' not used
x.sh:2:8: note: Double quote this. [SC2086]
./b.yml:2:1: [error] duplicate key (key-duplicates)
b.yml:1:1: [warning] odd (truthy)
12:30:45: this is a time
gone.py:1: no such file
Found 6 problems: see above
"""
    job = Job(id="l", gate="g", run="tool", parser={"type": "lines"})
    errs, metrics, problem = parse_output(job, out, "", 1, str(tmp_path), None)
    assert problem is None and metrics == {"lint.issues": 6}
    assert [(e.file, e.line, e.severity, e.rule) for e in errs] == [
        ("app.py", 3, "low", None), ("a.ts", 1, "medium", "TS2322"), ("pyproject.toml", None, "low", "DEP002"),
        ("x.sh", 2, "low", "SC2086"), ("b.yml", 2, "medium", "key-duplicates"), ("b.yml", 1, "low", "truthy")]
    assert errs[1].human == "Not a number (`a.ts` line 1)." and "TS2322" in errs[1].hint


def test_lines_parser_never_passes_a_failed_tool(project):
    root = project(BASIC_PIPELINE, f"""\
        jobs:
          - {{id: a, gate: commit, run: '{PY} -c "raise SystemExit(4)"', parser: lines}}
    """)
    run = Engine(load_pipeline(root)).run(Selection(reports=["md"]))
    assert run.status == "failed" and "exit code 4" in run.all_errors()[0].human


def test_packs_are_part_of_the_package():
    text = (packs.FOLDER.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'gatewright = ["packs/*.yml"]' in text
    code = "from gatewright import packs; print(len(packs.tests()))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=packs.FOLDER.parents[1])
    assert int(out.stdout) == len(ALL)
