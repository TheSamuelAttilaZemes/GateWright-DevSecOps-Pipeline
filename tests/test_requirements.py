# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Dependencies: Gatewright's own pinned files, the audit of new projects, and scans that skip installed packages."""

import json
import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from gatewright.config import load_pipeline
from gatewright.engine import Engine, Selection
from gatewright.errors import parse_output
from gatewright.local import prepare
from gatewright.models import Job
from gatewright.templates import init

from .conftest import BASIC_PIPELINE

ROOT = Path(__file__).parents[1]


def pinned(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    blocks = re.findall(r"^([A-Za-z0-9][^\n]*==[^\n]*)((?:\n +--hash=[^\n]*)*)", text, re.M)
    assert blocks and all("--hash=sha256:" in hashes for _, hashes in blocks)
    return [Requirement(line.rstrip("\\ ")) for line, _ in blocks]


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


@pytest.mark.parametrize("name, extras", [("requirements.txt", []), ("requirements-dev.txt", ["dev", "tools", "packs"])])
def test_pinned_files_fit_pyproject(name, extras):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pins = pinned(name)
    for text in project["dependencies"] + [d for e in extras for d in project["optional-dependencies"][e]]:
        want = Requirement(text)
        have = [p for p in pins if norm(p.name) == norm(want.name)]
        assert have, f"{want.name} is missing in {name}: make it again (docs/testing.md, Dependencies)"
        for p in have:
            assert want.specifier.contains(next(iter(p.specifier)).version), (name, str(p), text)


def test_both_files_pin_the_same_versions():
    dev = {(norm(p.name), str(p.specifier)) for p in pinned("requirements-dev.txt")}
    assert {(norm(p.name), str(p.specifier)) for p in pinned("requirements.txt")} <= dev


# ---------------------------------------------------------------- the audit of new projects
PROJECT = '[project]\nname = "x"\nversion = "1"\ndependencies = ["click"]\n'
FROM_FILE, FROM_PYPROJECT = "pip-audit -r requirements.txt -f json", "pip-audit . -f json"


@pytest.mark.parametrize("files, command, created", [
    ({"app.py": ""}, FROM_FILE, True),
    ({"pyproject.toml": "[tool.ruff]\nline-length = 100\n"}, FROM_FILE, True),
    ({"requirements.txt": "click\n", "pyproject.toml": PROJECT}, FROM_FILE, False),
    ({"pyproject.toml": PROJECT}, FROM_PYPROJECT, False),
    ({"pyproject.toml": '[project]\nname = "x"\ndynamic = ["dependencies"]\n'}, FROM_FILE, False),
    ({"pyproject.toml": "[tool.poetry]\nname = 'x'\n"}, FROM_FILE, False),
    ({"pyproject.toml": "broken ["}, FROM_FILE, False),
    ({"setup.py": ""}, FROM_FILE, False),
    ({"requirements-dev.txt": "pytest\n"}, FROM_FILE, False),
])
def test_init_audits_the_dependencies_where_they_are(tmp_path, files, command, created):
    """Regression: with the dependencies in pyproject.toml, the audit was skipped."""
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    before = (tmp_path / "requirements.txt").exists()
    _, written = init(tmp_path, "python")
    audit = load_pipeline(tmp_path).job("deps-audit")
    assert audit.run == command
    assert audit.when_exists == ["pyproject.toml" if command == FROM_PYPROJECT else "requirements.txt"]
    assert ("requirements.txt" in written) is created
    assert (tmp_path / "requirements.txt").exists() is (created or before)


def test_other_templates_get_no_requirements(tmp_path):
    assert "requirements.txt" not in init(tmp_path, "node")[1] and not (tmp_path / "requirements.txt").exists()


def test_a_local_build_is_read_but_not_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    build = tmp_path / "build"
    build.mkdir()
    (build / "pyproject.toml").write_text(PROJECT)
    assert prepare(build.resolve()).pipeline.job("deps-audit").run == FROM_PYPROJECT
    assert [f.name for f in build.iterdir()] == ["pyproject.toml"]


# ---------------------------------------------------------------- secrets and skipped checks
def test_secrets_in_installed_packages_are_not_yours(tmp_path):
    """Regression: a virtual environment in the project gave hundreds of critical "secrets"."""
    (tmp_path / "env-3.13" / "Lib").mkdir(parents=True)
    (tmp_path / "env-3.13" / "pyvenv.cfg").write_text("")
    found = ["env-3.13/Lib/x.json", "web/node_modules/a/b.js", "src/app.py", "env-3.13.py"]
    data = [{"RuleID": "k", "Description": "key", "File": f, "StartLine": 1} for f in found]
    job = Job(id="s", gate="g", run="gitleaks", parser={"type": "gitleaks"})
    errs, metrics, problem = parse_output(job, "", "", 0, str(tmp_path), json.dumps(data))
    assert [e.file for e in errs] == ["src/app.py", "env-3.13.py"] and metrics["findings.ignored"] == 2 and not problem


def test_a_skipped_check_is_named(project):
    root = project(BASIC_PIPELINE, """\
        jobs:
          - {id: scan, gate: commit, run: no-such-tool-xyz, optional: true}
          - {id: other, gate: commit, run: echo x, when_exists: [nothing.here]}
    """)
    run = Engine(load_pipeline(root)).run(Selection(reports=["md"]))
    named = [w for w in run.warnings if "was not checked" in w]
    assert len(named) == 1 and "`scan`" in named[0] and "`no-such-tool-xyz` is not installed" in named[0]
