# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Your own pipeline files (0.7.4): `-f/--file`, .gatewright/pipelines/, `include:`, $GATEWRIGHT_PIPELINE."""

import asyncio
import os
import sqlite3
from pathlib import Path

import pytest

from gatewright import cli, local, pipeline_files
from gatewright.config import ConfigError, load_pipeline
from gatewright.deploy import DeployError, Deployer
from gatewright.engine import Engine, Selection
from gatewright.history import History
from gatewright.models import Job
from gatewright.pipeline_files import PipelineFileError, find, named
from gatewright.runner import job_environ
from gatewright.tui import GatewrightApp

from .conftest import BASIC_PIPELINE, link_to

UAT = """\
name: uat
gates: [{id: test}]
include: [../shared/*.yml]
jobs:
  - {id: login, gate: test, run: echo login}
"""


@pytest.fixture(autouse=True)
def _own_state(tmp_path_factory, monkeypatch):
    monkeypatch.delenv("GATEWRIGHT_PIPELINE", raising=False)
    state = str(tmp_path_factory.mktemp("state"))
    monkeypatch.setenv("LOCALAPPDATA", state)
    monkeypatch.setenv("XDG_STATE_HOME", state)


@pytest.fixture
def shop(project):
    """A project with its own pipeline, a pipeline `uat`, and a shared job file."""
    root = project(BASIC_PIPELINE, 'jobs:\n  - {id: unit, gate: test, run: echo unit}\n', git=True)
    write(root, ".gatewright/pipelines/uat.yml", UAT)
    write(root, ".gatewright/shared/common.yml", "jobs:\n  - {id: common, gate: test, run: echo common}\n")
    return root


def write(root: Path, name: str, text: str) -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def run(root, *args):
    return cli.main(["-C", str(root), *args])


def ids(pipeline):
    return [j.id for j in pipeline.jobs]


# ---------------------------------------------------------------- finding the file
def test_names_and_paths(shop, tmp_path_factory, monkeypatch):
    uat = (shop / ".gatewright/pipelines/uat.yml").resolve()
    assert find(shop, " uat ") == find(shop, str(uat)) == find(shop, "uat.yml") == uat
    assert find(shop, "pipeline") == (shop / ".gatewright/pipeline.yml").resolve()
    assert find(shop, ".gatewright/pipelines/uat.yml") == uat               # from the project's folder
    elsewhere = tmp_path_factory.mktemp("cwd")
    write(elsewhere, "ci/uat.yml", UAT)
    monkeypatch.chdir(elsewhere)
    assert find(shop, "ci/uat.yml") == (elsewhere / "ci/uat.yml").resolve()  # the current folder comes first
    write(shop, ".gatewright/pipelines/uat.yaml", UAT)
    assert named(shop) == {"uat": shop / ".gatewright/pipelines/uat.yml"}


@pytest.mark.parametrize("text, expected", [
    ("", "Give -f"), ("nope", "There is no pipeline `nope`"), ("nope", "Available: uat"),
    ("a b", "neither a pipeline name nor a .yml file"), ("no/such.yml", "looked in"),
])
def test_a_file_that_is_not_there(shop, text, expected):
    with pytest.raises(PipelineFileError) as ei:
        find(shop, text)
    assert expected in str(ei.value)


def test_a_full_path_that_is_not_there(shop):
    with pytest.raises(PipelineFileError, match=r"does not exist\.$"):
        find(shop, str(shop / "gone.yml"))


# ---------------------------------------------------------------- loading
def test_a_named_pipeline_has_only_its_own_jobs(shop):
    p = load_pipeline(shop, ".gatewright/pipelines/uat.yml")
    assert (p.name, p.file, ids(p), p.warnings) == ("uat", ".gatewright/pipelines/uat.yml", ["login", "common"], [])
    own = load_pipeline(shop)
    assert (own.file, ids(own)) == ("", ["unit"])
    assert load_pipeline(shop, shop / ".gatewright" / "pipeline.yml").file == ""       # the same file, named


def test_the_projects_pipeline_can_include_too(shop):
    write(shop, ".gatewright/pipeline.yml", BASIC_PIPELINE + "include: [shared/*.yml, jobs/jobs.yml, shared/common.yml]\n")
    assert ids(load_pipeline(shop)) == ["unit", "common"]      # every file once


def test_a_file_outside_the_project(shop, tmp_path_factory):
    out = tmp_path_factory.mktemp("team")
    f = write(out, "team.yml", "gates: [{id: test}]\ninclude: ['*.yml']\nenvironments: {prod: {deploy: x}}\n")
    write(out, "jobs.yml", "id: team\ngate: test\nrun: echo team\n")
    p = load_pipeline(shop, f)
    assert (p.name, p.file, ids(p), p.root) == ("team", str(f.resolve()), ["team"], str(shop.resolve()))
    assert "outside the project" in p.warnings[0] and "`environments:` has no effect" in p.warnings[1]
    result = Engine(p).run(Selection(reports=["md", "html"]))
    assert result.status == "passed" and p.warnings[0] in result.warnings
    assert str(f.resolve()) in (Path(result.artifact_dir) / "report.md").read_text(encoding="utf-8")
    assert "Pipeline file" in (Path(result.artifact_dir) / "report.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("include, expected", [
    ("[/etc/*.yml]", "relative to this file"), ("['C:/x.yml']", "relative to this file"), ("['~/x.yml']", "relative"),
    ("['']", "relative to this file"), ("['*/../x.yml']", "before the first wildcard"),
    ("['../../../*.yml']", "leads out of the project"), ("['../../../other/x.yml']", "leads out of the project"),
    ("[nothing.yml]", "no .yml file matches"), ("[../secrets.env]", "no .yml file matches"),
    ("[other.yml]", "is a pipeline"), ("uat", "is not of type 'array'"), ("[1]", "is not of type 'string'"),
])
def test_include_refuses(shop, include, expected):
    write(shop, ".gatewright/secrets.env", "A=b\n")
    write(shop, ".gatewright/pipelines/other.yml", "gates: [{id: x}]\n")
    write(shop, ".gatewright/pipelines/uat.yml", f"gates: [{{id: test}}]\ninclude: {include}\n")
    with pytest.raises(ConfigError) as ei:
        load_pipeline(shop, ".gatewright/pipelines/uat.yml")
    assert expected in str(ei.value), ei.value.problems


def test_include_has_a_limit(shop, monkeypatch):
    monkeypatch.setattr(pipeline_files, "MAX_INCLUDED", 0)
    with pytest.raises(ConfigError, match="1 files match, more than 0"):
        load_pipeline(shop, ".gatewright/pipelines/uat.yml")


def test_include_does_not_follow_a_link_out(shop, tmp_path_factory):
    secret = write(tmp_path_factory.mktemp("private"), "x.yml", "id: x\ngate: test\nrun: echo x\n")
    if os.name == "nt":                 # a link to the folder, see conftest.link_to
        link_to(shop / ".gatewright/shared/linked", secret)
        uat = shop / ".gatewright/pipelines/uat.yml"
        uat.write_text(uat.read_text(encoding="utf-8").replace("../shared/*.yml", "../shared/**/*.yml"), encoding="utf-8")
    else:
        link_to(shop / ".gatewright/shared/x.yml", secret)
    with pytest.raises(ConfigError, match="x.yml is a link out of the project"):
        load_pipeline(shop, ".gatewright/pipelines/uat.yml")


def test_a_project_with_named_pipelines_only(shop, tmp_path, capsys):
    (shop / ".gatewright/pipeline.yml").unlink()
    with pytest.raises(ConfigError, match=r"This project has: uat \(use -f NAME\)"):
        load_pipeline(shop)
    assert run(shop, "run", "-f", "uat", "-q") == 0 and run(shop, "history") == 0
    with pytest.raises(ConfigError, match="moved or deleted"):
        load_pipeline(shop, "gone.yml")


def test_outside_a_project_there_is_no_place_for_results(tmp_path_factory):
    folder = tmp_path_factory.mktemp("empty")
    f = write(folder, "x.yml", UAT)
    with pytest.raises(ConfigError, match="No Gatewright project here"):
        load_pipeline(folder, f)
    assert not (folder / ".gatewright").exists()


# ---------------------------------------------------------------- the command line
def test_validate_plan_and_run(shop, capsys, monkeypatch):
    monkeypatch.setattr(cli.console, "_width", 200)
    assert run(shop, "validate", "-f", "uat") == 0
    assert "(.gatewright/pipelines/uat.yml) is valid: 1 gates, 2 jobs" in " ".join(capsys.readouterr().out.split())
    assert run(shop, "plan", "-f", "uat") == 0
    assert "Pipeline file: .gatewright/pipelines/uat.yml" in capsys.readouterr().out
    assert run(shop, "run", "-f", "uat") == 0
    assert "pipeline file .gatewright/pipelines/uat.yml" in capsys.readouterr().out
    assert run(shop, "history") == 0
    assert "Pipeline" in capsys.readouterr().out
    assert run(shop, "verify") == 0
    with pytest.raises(SystemExit) as ei:
        run(shop, "run", "-f", "nope")
    assert ei.value.code == 2 and "Available: uat" in capsys.readouterr().err


def test_validate_shows_warnings(shop, tmp_path_factory, capsys):
    f = write(tmp_path_factory.mktemp("team"), "t.yml", "gates: [{id: a}]\n")
    assert run(shop, "validate", "-f", str(f)) == 0
    assert "outside the project" in " ".join(capsys.readouterr().out.split())


def test_the_environment_variable(shop, monkeypatch, capsys):
    monkeypatch.setenv("GATEWRIGHT_PIPELINE", "uat")
    assert run(shop, "validate") == 0
    assert "uat.yml" in capsys.readouterr().out
    assert run(shop, "validate", "-f", "pipeline") == 0           # -f wins
    assert "uat.yml" not in capsys.readouterr().out
    monkeypatch.setenv("GATEWRIGHT_PIPELINE", " ")                # empty: not set
    assert run(shop, "validate") == 0
    assert "GATEWRIGHT_PIPELINE" not in job_environ(Job("a", "b", "c"), True)
    from gatewright.hooks import script
    assert "unset GATEWRIGHT_PIPELINE" in script(["commit"])


def test_rerun_failed_uses_the_pipeline_of_that_run(shop, capsys):
    f = write(shop, ".gatewright/pipelines/uat.yml", UAT.replace("echo login", "exit 1"))
    assert run(shop, "run", "-f", "uat", "-q") == 1
    write(shop, ".gatewright/pipelines/uat.yml", UAT)
    assert run(shop, "rerun-failed") == 0
    last = History(str(shop)).load("last")
    assert last.pipeline_file == ".gatewright/pipelines/uat.yml"
    assert {j.job_id: j.status for j in last.all_jobs()} == {"login": "passed", "common": "reused"}
    with pytest.raises(ValueError, match="results can't be mixed"):
        Engine(load_pipeline(shop)).rerun_failed()
    f.unlink()
    with pytest.raises(SystemExit):
        run(shop, "rerun-failed")
    assert "moved or deleted" in " ".join(capsys.readouterr().err.split())


def test_another_build_with_a_chosen_pipeline(shop, tmp_path_factory, capsys):
    build = tmp_path_factory.mktemp("build")
    write(build, "a.txt", "x")
    assert run(shop, "run", "--local", str(build), "--pipeline", "project", "-f", "uat", "-q") == 0
    last = History(str(local.store_for(build.resolve()))).load("last")
    assert [j.job_id for j in last.all_jobs()] == ["login", "common"]        # include: went along
    with pytest.raises(SystemExit):
        run(shop, "run", "--local", str(build), "-f", "uat")
    assert "--pipeline project" in capsys.readouterr().err


def test_a_local_build_cannot_include_your_files(tmp_path_factory):
    """The pipeline of somebody else's archive must not reach out of it."""
    build = tmp_path_factory.mktemp("theirs")
    write(build, ".gatewright/pipeline.yml", "gates: [{id: a}]\ninclude: [../../*.yml]\n")
    with pytest.raises(ConfigError, match="leads out of the project"):
        local.prepare(build.resolve())
    write(build, ".gatewright/pipeline.yml", "gates: [a\n")
    with pytest.raises(ConfigError, match="invalid YAML"):       # Regression: this was a traceback
        local.prepare(build.resolve())


# ---------------------------------------------------------------- another pipeline proves nothing here
def test_another_pipelines_gate_does_not_count(shop):
    """A gate `test` in uat.yml is not the gate `test` of pipeline.yml, for `requires`, promote and the diff."""
    write(shop, ".gatewright/pipeline.yml", BASIC_PIPELINE + "  - {id: staging, requires: [test]}\n"
          "environments: {prod: {deploy: echo go}}\n")
    write(shop, ".gatewright/jobs/jobs.yml", 'jobs:\n  - {id: unit, gate: test, run: exit 1}\n'
                                             '  - {id: ship, gate: staging, run: echo ship}\n')
    own = load_pipeline(shop)
    first = Engine(own).run(Selection(reports=["md"]))
    uat = Engine(load_pipeline(shop, ".gatewright/pipelines/uat.yml")).run(Selection(reports=["md"]))
    assert uat.status == "passed" and "fixed" not in (Path(uat.artifact_dir) / "report.md").read_text(encoding="utf-8").lower()
    assert Engine(own).run(Selection(gates=["staging"], reports=["md"])).gates[0].status == "blocked"
    with pytest.raises(DeployError, match="only runs of the project's own"):
        Deployer(own).promote(uat.run_id, "prod")
    h = History(str(shop))
    assert h.load("previous", uat.pipeline_file) is None and h.load("last", uat.pipeline_file).run_id == uat.run_id
    assert h.load("previous", "").run_id == first.run_id
    assert run(shop, "diff") == 0


def test_a_history_from_an_older_version_still_works(shop):
    Engine(load_pipeline(shop)).run(Selection(reports=["md"]))
    db = shop / ".gatewright" / "gatewright.db"
    c = sqlite3.connect(db)
    c.execute("DROP TABLE run_files")
    c.commit()
    c.close()
    h = History(str(shop))
    assert h.list()[0]["pipeline_file"] == "" and h.load("last", "") is not None


def test_the_tui_shows_the_file_and_its_own_last_run(shop):
    Engine(load_pipeline(shop)).run(Selection(reports=["md"]))
    app = GatewrightApp(load_pipeline(shop, ".gatewright/pipelines/uat.yml"))

    async def scenario():
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause(0.2)
            return app.sub_title, app.last_run

    title, last = asyncio.run(scenario())
    assert "(.gatewright/pipelines/uat.yml)" in title and last is None


def test_documented_example_is_valid(shop):
    doc = (Path(__file__).parents[1] / "docs" / "configuration.md").read_text(encoding="utf-8")
    block = doc.split("`.gatewright/pipelines/nightly.yml`:")[1].split("```yaml\n")[1].split("```")[0]
    write(shop, ".gatewright/pipelines/nightly.yml", block)
    write(shop, ".gatewright/jobs/test.yml", "jobs:\n  - {id: e2e, gate: test, run: echo e2e}\n")
    assert ids(load_pipeline(shop, ".gatewright/pipelines/nightly.yml")) == ["load", "e2e"]
