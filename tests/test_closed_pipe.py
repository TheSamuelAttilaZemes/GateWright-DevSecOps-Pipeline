# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Output whose reader stops early (`gatewright ... | head -1`), and asserts in test files."""

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gatewright import cli
from gatewright.errors import parse_output
from gatewright.history import History
from gatewright.models import Job

from .conftest import BASIC_PIPELINE, PY


@pytest.mark.parametrize("last, code", [("raise SystemExit(0)", 0), ("raise SystemExit(3)", 1)])
def test_a_run_finishes_when_nobody_reads_its_output(project, last, code):
    """Regression: the run stopped with a traceback and exit code 120."""
    root = project(BASIC_PIPELINE, f"""\
        jobs:
          - {{id: a, gate: commit, run: "{PY} -c \\"import time; time.sleep(1)\\""}}
          - {{id: b, gate: commit, needs: [a], run: "{PY} -c \\"{last}\\""}}
    """)
    p = subprocess.Popen([sys.executable, "-m", "gatewright", "-C", str(root), "run"], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=Path(__file__).resolve().parents[1])
    p.stdout.close()                    # like `head`, once it has enough
    err = p.stderr.read().decode(errors="replace")
    p.stderr.close()
    assert p.wait(60) == code, err
    assert "Traceback" not in err and "Exception ignored" not in err
    run = History(root).load("last")
    assert [j.job_id for j in run.all_jobs()] == ["a", "b"] and run.status == ("failed" if code else "passed")


class Stream:
    encoding = "utf-8"

    def __init__(self, fd, error):
        self.fd, self.error = fd, error

    def fileno(self):
        return self.fd

    def write(self, text):
        raise self.error

    flush = lambda self: None  # noqa: E731


@pytest.mark.parametrize("platform, error", [("linux", BrokenPipeError(errno.EPIPE, "x")), ("win32", OSError(errno.EINVAL, "x"))])
def test_a_closed_pipe_goes_nowhere(monkeypatch, platform, error):
    monkeypatch.setattr(sys, "platform", platform)
    r, w = os.pipe()
    try:
        pipe = cli._Pipe(Stream(w, error))
        assert pipe.write("abc") == 3 and pipe.encoding == "utf-8"
        os.write(w, b"x")
        os.close(w)
        assert os.read(r, 9) == b""     # w was the null device by then
    finally:
        os.close(r)


@pytest.mark.parametrize("platform, code", [("linux", errno.EINVAL), ("win32", errno.ENOSPC)])
def test_other_output_errors_are_still_errors(monkeypatch, platform, code):
    monkeypatch.setattr(sys, "platform", platform)
    with pytest.raises(OSError):
        cli._Pipe(Stream(-1, OSError(code, "x"))).write("abc")


def test_only_pipes_are_wrapped_and_streams_come_back(monkeypatch, tmp_path):
    r, w = os.pipe()
    with open(r, encoding="utf-8") as reader, open(w, "w", encoding="utf-8") as out, \
            open(tmp_path / "log", "w", encoding="utf-8") as log:
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", log)
        with cli._closed_pipes_are_fine():
            assert isinstance(sys.stdout, cli._Pipe) and sys.stderr is log
            print("hello")
        assert sys.stdout is out and reader.readline() == "hello\n"
    assert not cli._is_pipe(None)


# ---------------------------------------------------------------- asserts in test files
def test_asserts_in_test_files_are_not_findings(tmp_path):
    """Regression: the Python template failed on every `test_app.py` in the project's folder."""
    tests = ["./test_app.py", "./app_test.py", ".\\conftest.py" if os.name == "nt" else "./conftest.py", "./pkg/tests/helper.py"]
    code = ["./app.py", "./contest.py", "./latest/app.py", "./test_data/app.py"]
    data = {"results": [{"test_id": rule, "filename": f, "line_number": 1, "issue_severity": "LOW", "issue_text": "t"}
                        for f in tests + code for rule in ("B101", "B602")]}
    job = Job(id="s", gate="g", run="bandit", parser={"type": "bandit"})
    errs, metrics, problem = parse_output(job, json.dumps(data), "", 1, str(tmp_path), None)
    asserts = [e.file for e in errs if e.rule == "B101"]
    assert asserts == [f[2:] for f in code] and metrics == {"findings.ignored": 4} and not problem
    assert len([e for e in errs if e.rule == "B602"]) == 8      # the rest is reported, in tests too
