# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""What a run proves (0.7.4 bug hunt): a gate counts only if all of its jobs passed for this commit, and an artifact
holds every file it lists."""

import json
import subprocess
from pathlib import Path

import pytest

from gatewright import artifacts
from gatewright import engine as engine_module
from gatewright.cache import Cache
from gatewright.config import load_pipeline
from gatewright.deploy import Deployer, DeployError
from gatewright.engine import Engine, Selection, git_info
from gatewright.history import History, diff

from .conftest import needs_posix_shell

STAGES = """\
version: 1
name: t
profile: server
gates: [{id: test}, {id: staging, requires: [test]}]
environments:
  prod: {deploy: echo go, requires: [test]}
  "eu/prod": {deploy: echo go}
"""
JOBS = """\
jobs:
  - {id: easy, gate: test, run: echo ok}
  - {id: hard, gate: test, category: sec, run: echo ok}
  - {id: ship, gate: staging, run: echo ship}
"""


def sel(**k):
    return Selection(reports=["md"], **k)


def commit(root, name="x.txt"):
    (root / name).write_text(name)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name], cwd=root, check=True)


def test_a_failed_gate_in_the_same_run_does_not_satisfy_requires(project):
    """Regression: with an advisory gate `test` that failed, `staging` (requires: [test]) ran anyway."""
    root = project(STAGES.replace("{id: test}", "{id: test, mode: advisory}", 1),
                   JOBS.replace("category: sec, run: echo ok", "category: sec, run: exit 1"), git=True)
    run = Engine(load_pipeline(root)).run(sel())
    assert [(g.gate, g.status) for g in run.gates] == [("test", "failed"), ("staging", "blocked")]
    assert "requires gate(s) test" in run.gates[1].note


@pytest.mark.parametrize("part", [{"jobs": ["easy"]}, {"categories": ["dev"]}])
def test_part_of_a_gate_is_no_proof(project, part):
    """Regression: `run -j easy` made the whole gate count as passed, for `requires` and for `promote`."""
    root = project(STAGES, JOBS, git=True)
    p = load_pipeline(root)
    run = Engine(p).run(sel(gates=["test"], **part))
    assert run.gates[0].status == "passed" and run.gates[0].partial == "only 1 of its 2 jobs were selected"
    assert Engine(p).plan(sel(gates=["staging"])).gates[0].blocked_reason
    assert Engine(p).plan(sel(categories=["dev"])).gates[1].blocked_reason       # also within one run
    with pytest.raises(DeployError, match="only 1 of its 2 jobs were selected"):
        Deployer(p).promote(run.run_id, "prod")
    full = Engine(p).run(sel(gates=["test"]))
    assert not full.gates[0].partial and not Engine(p).plan(sel(gates=["staging"])).gates[0].blocked_reason
    assert Deployer(p).promote(full.run_id, "prod").status == "succeeded"
    assert Deployer(p).promote(full.run_id, "eu/prod").log_dir.endswith("-eu_prod")   # a name isn't a path


def test_results_of_another_commit_are_no_proof(project):
    """Regression: `rerun-failed` after a new commit recorded the old results as passed for the new commit."""
    root = project(STAGES, JOBS, git=True)
    p = load_pipeline(root)
    Engine(p).run(sel(gates=["test"]))
    same = Engine(p).rerun_failed()
    assert same.gates[0].partial == ""
    commit(root)
    moved = Engine(p).rerun_failed()
    again = Engine(p).rerun_failed()            # reusing the reused results doesn't launder them
    for run in (moved, again):
        assert run.gates[0].partial.startswith("it reuses results from commit")
    assert any("don't count for `requires`" in w for w in moved.warnings)
    assert Engine(p).plan(sel(gates=["staging"])).gates[0].blocked_reason


BUILD = """\
jobs:
  - id: pkg
    gate: test
    inputs: [src.txt]
    outputs: ["out2/*"]
    run: mkdir -p out2 && cp src.txt out2/app.whl && echo extra > "$GATEWRIGHT_OUT/extra.txt"
"""


def held(run):
    folder = Path(run.artifact_dir)
    return (run.all_jobs()[0].status, (folder / "out/pkg/out2/app.whl").is_file(),
            (folder / "out/pkg/extra.txt").is_file(), (folder / "logs/pkg.log").is_file(), artifacts.verify(folder))


@needs_posix_shell
def test_cached_and_reused_jobs_bring_their_files(project):
    """Regression: a cached or reused job listed its `outputs:`, but the files weren't in the artifact: `promote`
    deployed a run without the application."""
    root = project(STAGES, BUILD, {"src.txt": "v1"}, git=True)
    p = load_pipeline(root)
    first = Engine(p).run(sel())
    assert held(first) == ("passed", True, True, True, [])
    cached = Engine(p).run(sel())
    assert held(cached) == ("cached", True, True, True, [])
    assert held(Engine(p).rerun_failed()) == ("reused", True, True, True, [])
    import shutil
    shutil.rmtree(first.artifact_dir)                                  # `gatewright clean`
    assert held(Engine(p).run(sel())) == ("cached", True, True, True, [])


@needs_posix_shell
def test_changed_or_missing_files_are_never_reused(project):
    root = project(STAGES, BUILD, {"src.txt": "v1"}, git=True)
    p = load_pipeline(root)
    first = Engine(p).run(sel())
    (Path(first.artifact_dir) / "out/pkg/out2/app.whl").write_text("evil")
    assert held(Engine(p).run(sel()))[0] == "passed"                  # not cached: it ran again
    last = Engine(p).run(sel())
    (Path(last.artifact_dir) / "checksums.sha256").write_text("0" * 64 + "  out/pkg/../../../x\n")
    assert held(Engine(p).rerun_failed()) == ("passed", True, True, True, [])


def test_an_edited_job_is_not_reused(project):
    """Regression: `rerun-failed` reused the old result of a job whose `run:` was changed since."""
    root = project(STAGES, JOBS, git=True)
    Engine(load_pipeline(root)).run(sel(gates=["test"], use_cache=False))
    f = root / ".gatewright/jobs/jobs.yml"
    f.write_text(f.read_text().replace("category: sec, run: echo ok", "category: sec, run: exit 1"))
    run = Engine(load_pipeline(root)).rerun_failed()
    assert {j.job_id: j.status for j in run.all_jobs()} == {"easy": "reused", "hard": "failed"}


def test_untrusted_results_stay_out_of_your_cache(project):
    """Regression: a pull request's results went into the same cache as your own commits' results."""
    root = project(STAGES, JOBS, git=True)
    p = load_pipeline(root)
    Engine(p, trusted=False).run(sel(gates=["test"]))
    assert {j.status for j in Engine(p).run(sel(gates=["test"])).all_jobs()} == {"passed"}
    assert {j.status for j in Engine(p, trusted=False).run(sel(gates=["test"])).all_jobs()} == {"cached"}
    assert Cache(str(root)).clear() == 4


def test_fixed_means_looked_again_and_gone(project):
    """Regression: findings counted as fixed when their job wasn't selected, or when they were only accepted."""
    root = project(STAGES, JOBS.replace("category: sec, run: echo ok", "category: sec, run: exit 1"), git=True)
    p = load_pipeline(root)
    full = Engine(p).run(sel(gates=["test"]))
    assert diff(full, Engine(p).run(sel(jobs=["easy"])))["fixed"] == []
    accepted = Engine(p).run(sel(gates=["test"]))
    for e in accepted.all_errors():
        e.suppressed = True
    assert diff(full, accepted)["fixed"] == []
    accepted.gates[0].jobs[1].errors = []
    assert len(diff(full, accepted)["fixed"]) == 1


def test_run_ids_are_not_patterns(project):
    """Regression: `promote "$RUN"` with an empty variable, or `%`, meant the newest run."""
    root = project(STAGES, JOBS, git=True)
    run = Engine(load_pipeline(root)).run(sel())
    h = History(str(root))
    assert h.load("") is None and h.load("%") is None and h.load("2_2") is None and h.load("\\") is None
    assert h.load(run.run_id[:10]).run_id == run.run_id


def test_a_slow_git_status_is_not_a_clean_tree(project, monkeypatch):
    """Regression: when `git status` took too long, the run said there were no uncommitted changes."""
    root = project(STAGES, JOBS, git=True)
    assert git_info(str(root))[2] is False
    real = subprocess.run

    def slow(args, **k):
        if args[1] == "status":
            raise subprocess.TimeoutExpired(args, 10)
        return real(args, **k)
    monkeypatch.setattr(engine_module.subprocess, "run", slow)
    assert git_info(str(root))[2] is True


# ---------------------------------------------------------------- automatic rollback
@pytest.fixture
def live(project):
    """A project where `good` is live in prod, and the next deployment fails its verify."""
    root = project("""\
        gates: [{id: test}]
        environments:
          prod: {deploy: python deploy.py, verify: python check.py, auto_rollback: true}
        """, "jobs: [{id: a, gate: test, run: echo a}]\n", {
        "deploy.py": "import os, sys\nsys.exit(os.path.exists('BROKEN') and os.environ['GATEWRIGHT_DEPLOY_RUN_ID'] == open('GOOD').read())\n",
        "check.py": "import os, sys\nsys.exit(os.environ['GATEWRIGHT_DEPLOY_RUN_ID'] != open('GOOD').read())\n"}, git=True)
    p = load_pipeline(root)
    good, new = Engine(p).run(sel()), Engine(p).run(sel())
    (root / "GOOD").write_text(good.run_id)
    told = []
    notifier = type("N", (), {"deployment": lambda self, kind, env, run, text: told.append((kind, text))})()
    d = Deployer(p, notifier=notifier)
    assert d.promote(good.run_id, "prod").status == "succeeded"
    told.clear()
    return root, d, good, new, told


def test_auto_rollback_puts_the_old_version_back(live):
    root, d, good, new, told = live
    assert d.promote(new.run_id, "prod").status == "rolled_back" and d.current("prod").run_id == good.run_id
    assert told[-1][0] == "rolled_back"


def test_auto_rollback_never_deploys_a_changed_artifact(live):
    """Regression: an automatic rollback skipped the checksum and signature checks of a rollback by hand."""
    root, d, good, new, told = live
    (Path(good.artifact_dir) / "manifest.json").write_text("{}")
    dep = d.promote(new.run_id, "prod")
    assert dep.status == "verify_failed" and "NOT rolled back" in dep.note and "modified" in dep.note
    assert told[-1][0] == "deploy_failed" and "NOT rolled back" in told[-1][1]


def test_a_rollback_that_fails_is_not_called_rolled_back(live):
    """Regression: the deployment was recorded as `rolled_back` before the rollback ran, also when that failed."""
    root, d, good, new, told = live
    (root / "BROKEN").write_text("")
    dep = d.promote(new.run_id, "prod")
    assert dep.status == "verify_failed" and "the rollback failed too" in dep.note


def test_auto_rollback_without_the_old_run(live, monkeypatch):
    root, d, good, new, told = live
    real = d.history.load
    monkeypatch.setattr(d.history, "load", lambda rid=None, *a: None if rid == good.run_id else real(rid, *a))
    assert "is not in the history" in d.promote(new.run_id, "prod").note


def test_manifest_records_the_new_fields(project):
    root = project(STAGES, JOBS, git=True)
    run = Engine(load_pipeline(root)).run(sel(jobs=["easy"]))
    data = json.loads((Path(run.artifact_dir) / "manifest.json").read_text(encoding="utf-8"))
    assert data["pipeline_file"] == "" and data["gates"][0]["partial"] and data["gates"][0]["jobs"][0]["definition"]
