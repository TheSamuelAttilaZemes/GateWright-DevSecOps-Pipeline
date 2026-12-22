# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


def _job_python(exe: str) -> str:
    """The interpreter path as tests write it into job commands.

    Job commands are embedded in YAML (where `\\U` in a double-quoted string is an escape)
    and run through Git Bash on Windows (which strips unquoted backslashes and splits on
    spaces). On Windows use forward slashes and, if the path has spaces, its 8.3 short form.
    """
    if os.name != "nt":
        return exe
    if " " in exe:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(exe, buf, len(buf)) and " " not in buf.value:
            exe = buf.value
    return exe.replace("\\", "/")


PY = _job_python(sys.executable)

# Many tests write job commands in POSIX shell syntax (sleep, cat, test -f, $VAR, `;`).
# On Windows Gatewright runs those through Git Bash when it is installed; without it they
# would fail for reasons that have nothing to do with Gatewright: the message says to install it.
from gatewright.runner import _windows_bash  # noqa: E402

HAS_POSIX_SHELL = os.name != "nt" or bool(_windows_bash())
needs_posix_shell = pytest.mark.skipif(
    not HAS_POSIX_SHELL, reason="needs a POSIX shell for job commands: install Git for Windows (Git Bash)")


# ---------------------------------------------------------------- no test is skipped (docs/testing.md)
def pytest_collection_modifyitems(config, items):
    """A test of the Windows API can't exist on Linux, so it isn't collected there; Windows runs it."""
    if os.environ.get("GATEWRIGHT_NO_CONTAINERS"):
        items[:] = [i for i in items if i.path.name != "test_docker.py"]
    if os.name != "nt":
        items[:] = [i for i in items if not i.get_closest_marker("windows_api")]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """A skipped test proves nothing, so it is a failure that says what is missing."""
    report = yield
    if report.skipped and not hasattr(report, "wasxfail"):
        why = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        report.outcome = "failed"
        report.longrepr = f"{item.nodeid}\nNo test may be skipped ({why}). Install what is missing, see docs/testing.md."
    return report


def program(folder: Path, name: str, code: str) -> None:
    """A real program written in Python. On Windows it is an .exe, because subprocess doesn't find anything else."""
    if os.name == "nt":
        from pip._vendor.distlib.scripts import ScriptMaker
        source = folder / "source"
        source.mkdir()
        (source / f"{name}.py").write_text("#!python\n" + code, encoding="utf-8")
        maker = ScriptMaker(str(source), str(folder), add_launchers=True)
        maker.executable, maker.variants = sys.executable, {""}
        maker.make(f"{name}.py")
        assert (folder / f"{name}.exe").exists(), list(folder.iterdir())
    else:
        (folder / name).write_text(f"#!{sys.executable}\n{code}", encoding="utf-8")
        (folder / name).chmod(0o755)


def link_to(link: Path, target: Path) -> Path:
    """A link in the project to `target` somewhere else, as a user or an attacker can make one. Returns the path that
    reaches the target. Windows only lets administrators make links to files, but anybody can make one to a folder."""
    if os.name != "nt":
        link.symlink_to(target)
        return link
    import _winapi
    _winapi.CreateJunction(str(target.parent), str(link))
    return link / target.name


def make_project(root: Path, pipeline: str, jobs: str, files: dict[str, str] | None = None,
                 git: bool = False) -> Path:
    (root / ".gatewright" / "jobs").mkdir(parents=True, exist_ok=True)
    # Gatewright reads its files as UTF-8; write them that way, not in the Windows code page
    (root / ".gatewright" / "pipeline.yml").write_text(textwrap.dedent(pipeline), encoding="utf-8")
    (root / ".gatewright" / "jobs" / "jobs.yml").write_text(textwrap.dedent(jobs).replace("{PY}", PY),
                                                              encoding="utf-8")
    for name, content in (files or {}).items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content), encoding="utf-8")
    if git:
        (root / ".gitignore").write_text(".gatewright/runs/\n.gatewright/cache/\n.gatewright/gatewright.db\n")
        for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                    ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
            subprocess.run(cmd, cwd=root, check=True)
    return root


@pytest.fixture(autouse=True, scope="session")
def _git_stays_in_tmp(tmp_path_factory):
    """Never let git walk up out of the test folders into a repository that encloses them
    (e.g. a home folder under version control): tests would then read, or install hooks
    into, that repository instead of failing as "not a git repository"."""
    base = str(tmp_path_factory.getbasetemp())
    old = os.environ.get("GIT_CEILING_DIRECTORIES")
    os.environ["GIT_CEILING_DIRECTORIES"] = base
    yield
    if old is None:
        os.environ.pop("GIT_CEILING_DIRECTORIES", None)
    else:
        os.environ["GIT_CEILING_DIRECTORIES"] = old


@pytest.fixture(autouse=True)
def _no_retry_waits(monkeypatch):
    """Failed notifications are retried; tests don't need to wait for that."""
    from gatewright import notify
    monkeypatch.setattr(notify, "RETRY_WAITS", [0, 0])


@pytest.fixture
def project(tmp_path):
    def _make(pipeline, jobs, files=None, git=False):
        return make_project(tmp_path, pipeline, jobs, files, git)
    return _make


BASIC_PIPELINE = """\
version: 1
name: t
profile: server
gates:
  - id: commit
    mode: enforced
  - id: test
    mode: enforced
"""
