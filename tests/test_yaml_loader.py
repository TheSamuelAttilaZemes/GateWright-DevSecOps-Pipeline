# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Safe YAML loading (yaml_loader.py): size, aliases, loops, double keys, line numbers, and random input."""

import time

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from gatewright import yaml_loader
from gatewright.config import ConfigError, load_pipeline
from gatewright.schema_check import iter_errors
from gatewright.yaml_loader import line_of, load_yaml_nodes, load_yaml_text

from .conftest import BASIC_PIPELINE

BOMB = "a: &a [x, x, x, x, x, x, x, x, x, x]\n" + "".join(
    f"{chr(98 + i)}: &{chr(98 + i)} [{', '.join(['*' + chr(97 + i)] * 10)}]\n" for i in range(9))


@pytest.mark.parametrize("text, expected", [
    (BOMB, "too large"),
    ("a: &a [1, *a]\n", "contains itself"),
    ("a: &a {b: *a}\n", "contains itself"),
    ("[" * 5000 + "]" * 5000, "nested too deeply"),
    ("gates: [a]\nname: x\ngates: [b]\n", "'gates' is written twice (first on line 1)"),
    ("day: 2026-13-45\n", "can't be read"),
    ("x" * 200, "larger than"),
])
def test_hostile_files_are_an_error_not_a_crash(text, expected):
    """Regression: nesting without end and impossible dates ended in a traceback, and of a key written twice only the
    last one counted, without a word."""
    start = time.monotonic()
    with pytest.raises(yaml.YAMLError) as ei:
        load_yaml_text(text, 100 if text.startswith("xx") else yaml_loader.MAX_TEXT)
    assert expected in str(ei.value)
    assert time.monotonic() - start < 60      # a bomb would take hours; a busy computer takes some seconds


def test_normal_aliases_and_merge_keys_work():
    text = "base: &b {cpu: 1, mem: 2}\na: {<<: *b, mem: 3}\nb: [*b, *b]\n? [k]\n: v\n"
    with pytest.raises(yaml.YAMLError):          # a list as a key: YAML allows it, Python doesn't
        load_yaml_text(text)
    data = load_yaml_text(text.split("?")[0])
    assert data["a"] == {"cpu": 1, "mem": 3} and data["b"] == [{"cpu": 1, "mem": 2}] * 2
    assert load_yaml_text("") is None and load_yaml_text("# only a comment\n") is None


def test_line_of():
    _, node = load_yaml_nodes("gates:\n  - id: a\n  - id: b\n    mode: x\nplain: 1\nm: {<<: {z: 1}}\n")
    assert line_of(node, ["gates", 1, "mode"]) == 4
    assert line_of(node, ["gates", 1]) == 3
    assert line_of(node, ["gates", 9]) == 1             # the closest part that exists
    assert line_of(node, ["plain", "deeper"]) == 5
    assert line_of(node, ["m", "z"]) == 6
    assert line_of(node, ["m", "nope"]) == 6            # no such key: the line of the mapping
    assert line_of(None, ["x"]) == 0


def test_config_errors_say_the_line(project):
    root = project(BASIC_PIPELINE + "limits:\n  max_cpu: 3\n", """\
        jobs:
          - {id: a, gate: commit, run: "true"}
          - id: b
            gate: nowhere
            run: "true"
    """)
    with pytest.raises(ConfigError, match=r"unknown key \('max_cpu' was unexpected\) \(line 10\)"):
        load_pipeline(root)
    (root / ".gatewright" / "pipeline.yml").write_text(BASIC_PIPELINE)
    with pytest.raises(ConfigError, match=r"unknown gate 'nowhere'.*\(line 3\)"):
        load_pipeline(root)


@pytest.mark.parametrize("jobs, expected", [
    ('jobs: [{id: "..", gate: commit, run: x}]', "does not match"),
    ('jobs: [{id: ".", gate: commit, run: x}]', "does not match"),
    ('jobs: [{id: "a\\n", gate: commit, run: x}]', "does not match"),
    ("jobs: [{id: Lint, gate: commit, run: x}, {id: lint, gate: commit, run: x}]", "differ only in upper and lower case"),
    ('jobs: [{id: a, gate: commit, run: x, env: {"A=B": c}}]', "can't be the name of an environment variable"),
])
def test_ids_and_variable_names_that_break_files(project, jobs, expected):
    """Regression: a job named `..` wrote into the run's own folder, and `Lint` and `lint` shared one log on Windows."""
    with pytest.raises(ConfigError) as ei:
        load_pipeline(project(BASIC_PIPELINE, jobs))
    assert expected in str(ei.value)


def test_a_number_as_variable_name(project):
    """Regression: `env: {1: x}` failed the job with an "internal error"."""
    p = load_pipeline(project(BASIC_PIPELINE, "jobs: [{id: a, gate: commit, run: x, env: {1: b}}]"))
    assert p.job("a").env == {"1": "b"}


def test_not_a_number_is_no_limit(project):
    """Regression: `.nan` passed every minimum and maximum, and `kill_mem_percent: .nan` switched the watchdog off."""
    assert list(iter_errors(float("nan"), {"type": "number", "minimum": 1}))
    with pytest.raises(ConfigError, match="kill_mem_percent"):
        load_pipeline(project(BASIC_PIPELINE + "limits: {kill_mem_percent: .nan}\n", "jobs: []\n"))


def test_files_that_cannot_be_config_files(project):
    root = project(BASIC_PIPELINE, "jobs: []\n")
    (root / ".gatewright" / "jobs" / "folder.yml").mkdir()
    (root / ".gatewright" / "jobs" / "huge.yml").write_text("#" * (4 * yaml_loader.MAX_TEXT + 1))
    with pytest.raises(ConfigError) as ei:
        load_pipeline(root)
    assert "folder.yml: is not a regular file" in str(ei.value) and "huge.yml: is larger than 1024 KB" in str(ei.value)


values = st.recursive(st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=8),
                      lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=8), c, max_size=4), max_leaves=12)
KEYS = ["gates", "jobs", "include", "categories", "limits", "policy", "coverage", "vcs", "environments", "notify", "name", "x"]


@settings(max_examples=150, deadline=None)
@given(st.text(max_size=200))
def test_any_text_loads_or_is_a_yaml_error(text):
    try:
        load_yaml_text(text)
    except yaml.YAMLError:
        pass


@settings(max_examples=150, deadline=None)
@given(st.dictionaries(st.sampled_from(KEYS), values, max_size=5))
def test_any_pipeline_loads_or_is_a_config_error(tmp_path_factory, data):
    """Whatever a pipeline file contains: a list of problems, never a traceback."""
    root = tmp_path_factory.mktemp("fuzz")
    (root / ".gatewright").mkdir()
    (root / ".gatewright" / "pipeline.yml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    try:
        load_pipeline(root)
    except ConfigError as e:
        assert e.problems
