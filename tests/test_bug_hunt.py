# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The bug hunt of 0.7.5: every test here failed before its fix. Each says what went wrong."""

import asyncio
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from gatewright import artifacts, cli, errors, hooks, releasenotes, reports, runner, signing, templates
from gatewright.baseline import Baseline
from gatewright.cache import Cache
from gatewright.config import load_pipeline
from gatewright.deploy import DEPLOY_FAILED, SUCCEEDED, VERIFY_FAILED, DeployError, Deployer
from gatewright.engine import Engine, Selection
from gatewright.locks import file_lock
from gatewright.models import CACHED, CANCELLED, FAILED, PASSED, REUSED, GateResult, Job, JobError, JobResult, RunResult
from gatewright.queue import APPROVED, DONE, ERROR as Q_ERROR, PENDING, RUNNING, SUPERSEDED, Queue
from gatewright.secrets import SecretStore
from gatewright.vcs import VCSConfig, VCSError, VCSEvent, make_provider
from gatewright.vcs.base import Http

from .conftest import BASIC_PIPELINE, PY, make_project, program
from .test_deploy import DEPLOY, JOBS as SHOP_JOBS
from .test_watch import Repo


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True, capture_output=True,
                          encoding="utf-8").stdout.strip()


def run(root, **kw):
    return Engine(load_pipeline(root)).run(Selection(reports=["md"], **kw))


def job(r, jid):
    return next(j for j in r.all_jobs() if j.job_id == jid)


# ---------------------------------------------------------------- caching: a stale "passed"
@pytest.mark.parametrize("pattern, name", [
    ("src/**/*.py", "src/app.py"), ("src/**/*.py", "src/a/b/app.py"), ("a/**/b/**/c.py", "a/b/x/c.py"), ("src", "src/app.py"),
    ("src/", "src/deep/app.py"), ("./src/*.py", "src/app.py"), ("src\\*.py", "src/app.py"), ("dist/**", "dist/app.whl"),
    ("build/out/*.bin", "build/out/app.bin"), ("**/*.py", "app.py"), ("app.py", "app.py")])
def test_a_changed_input_is_noticed(tmp_path, pattern, name):
    """Regression: `inputs: ["src/**/*.py"]`, the example in the manual, didn't match src/app.py; a folder, `./` and files
    in dist/ or build/ matched nothing either. The file changed, and the job was `cached`: passed."""
    f = tmp_path / name
    f.parent.mkdir(parents=True, exist_ok=True)

    def key(text):
        f.write_text(text)
        return Cache(str(tmp_path)).key(Job("a", "g", "x", inputs=[pattern]), "")
    assert key("1") != key("2") and key("1") == key("1")


def test_results_of_older_versions_are_not_used(tmp_path, monkeypatch):
    j, c = Job("a", "g", "x"), Cache(str(tmp_path))
    now = c.key(j, "")
    monkeypatch.setattr("gatewright.cache.FORMAT", b"")
    assert c.key(j, "") != now


def test_inputs_with_a_set_of_characters(tmp_path):
    def key():
        return Cache(str(tmp_path)).key(Job("a", "g", "x", inputs=["v[0-9].txt", "[!a]b"]), "")
    seen = {key()}
    for name in ("v1.txt", "xb"):
        (tmp_path / name).write_text("1")
        seen.add(key())
    assert len(seen) == 3
    for name in ("vx.txt", "ab"):
        (tmp_path / name).write_text("1")
        assert key() in seen, name


def test_inputs_stay_narrow(tmp_path):
    for name in ("src/app.py", "src/notes.md", "other/app.py", ".git/x.py", "node_modules/x.py", "srcs/app.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("1")

    def key():
        return Cache(str(tmp_path)).key(Job("a", "g", "x", inputs=["src/**/*.py"]), "")
    before = key()
    for name in ("src/notes.md", "other/app.py", ".git/x.py", "node_modules/x.py", "srcs/app.py"):
        (tmp_path / name).write_text("2")
        assert key() == before, name


FINDING = "import sys; print('app.py:1: X100 bad'); sys.exit(1)"


def test_a_cached_result_doesnt_outlive_its_suppression(project):
    """Regression: a job that passed because a finding was accepted stayed `cached` after the acceptance expired or was
    removed from baseline.yml, so the finding never came back."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: lint, gate: commit, run: '{PY} lint.py', parser: lines, tool: python}\n",
                   {"app.py": "x = 1\n", "lint.py": FINDING})
    baseline = root / ".gatewright" / "baseline.yml"
    baseline.write_text("suppressions:\n  - {rule: X100, reason: ok, expires: 2099-01-01}\n")
    assert job(run(root), "lint").status == PASSED and job(run(root), "lint").status == CACHED
    baseline.write_text("suppressions:\n  - {rule: X100, reason: ok, expires: 2020-01-01}\n")
    r = run(root)
    assert job(r, "lint").status == FAILED and any("expired" in w for w in r.warnings)
    baseline.write_text("suppressions:\n  - {rule: X100, reason: ok, expires: 2099-01-01}\n")
    first = run(root)
    baseline.unlink()
    assert job(Engine(load_pipeline(root)).run(Selection(), resume_from=first), "lint").status == FAILED      # and not reused


@pytest.mark.parametrize("template, name", [("python", "deps-audit"), ("node", "deps-audit")])
def test_an_audit_is_never_cached(tmp_path, template, name):
    """Regression: the templates cached the dependency audit. New vulnerabilities are published every day, but the job
    stayed `cached` until requirements.txt changed."""
    templates.init(tmp_path, template)
    assert next(j for j in load_pipeline(tmp_path).jobs if j.id == name).cache is False


# ---------------------------------------------------------------- what a run proves
def test_results_of_uncommitted_code_prove_nothing_about_the_commit(project):
    """Regression: a gate that passed with uncommitted changes counted for the commit without them, in `requires` and,
    through rerun-failed, in `promote`."""
    root = project("name: t\ngates:\n  - id: test\n  - {id: ship, requires: [test]}\n",
                   "jobs:\n  - {id: t, gate: test, run: '{PY} t.py', cache: false}\n"
                   "  - {id: s, gate: ship, run: '{PY} s.py', cache: false}\n",
                   {"t.py": "import sys; sys.exit(1)\n", "s.py": "import os, sys; sys.exit(not os.path.exists('GO'))\n"}, git=True)
    (root / "t.py").write_text("")                              # the fix, not committed
    dirty = run(root)
    assert dirty.dirty and [g.status for g in dirty.gates] == [PASSED, FAILED]
    (root / "GO").write_text("")
    assert run(root, gates=["ship"]).status == PASSED           # still the same uncommitted work: fine
    (root / "GO").unlink()
    git(root, "checkout", "--", "t.py")                         # the commit as it is: its test fails
    clean = run(root, gates=["ship"])
    assert not clean.dirty and clean.status == FAILED and "requires" in clean.gates[0].note
    again = Engine(load_pipeline(root)).run(Selection(), resume_from=dirty)
    assert job(again, "t").status == REUSED and "uncommitted" in again.gates[0].partial


# ---------------------------------------------------------------- secrets
@pytest.mark.parametrize("how", ["timeout", "cancel", "missing-tool"])
def test_secrets_are_masked_in_files_of_stopped_jobs(project, monkeypatch, how):
    """Regression: the files in $GATEWRIGHT_OUT were only masked when a job ended normally. After a timeout, a cancelled
    run or a missing command the secret stayed in the artifact."""
    monkeypatch.setenv("GATEWRIGHT_SECRET_TOKEN", "hunter2-hunter2")
    end = {"timeout": "time.sleep(60)", "cancel": "time.sleep(60)", "missing-tool": "sys.exit(127)"}[how]
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: leak, gate: commit, run: '{PY} leak.py', secrets: [TOKEN], timeout: %d}\n" %
                   (3 if how == "timeout" else 60),
                   {"leak.py": "import os, sys, time\nopen(os.environ['GATEWRIGHT_OUT'] + '/log.txt', 'w').write('t=' + os.environ['TOKEN'])\n"
                               f"print('ready', flush=True)\n{end}\n"})
    eng = Engine(load_pipeline(root), lambda kind, d: eng.stop.set() if how == "cancel" and kind == "job_log" else None)
    r = eng.run(Selection(reports=["md"]))
    assert r.status in (CANCELLED, FAILED)
    assert (Path(r.artifact_dir) / "out" / "leak" / "log.txt").read_text() == "t=***"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_secrets_file_from_notepad_or_powershell(tmp_path, encoding):
    """Regression: a secrets.env saved by Notepad (with a BOM) lost its first secret; one written with `>` in Windows
    PowerShell (UTF-16) crashed every command."""
    (tmp_path / ".gatewright").mkdir()
    (tmp_path / ".gatewright" / "secrets.env").write_text("FIRST=one-secret\nSECOND=two\n", encoding=encoding)
    assert SecretStore(str(tmp_path)).get("FIRST") == "one-secret"


def test_unreadable_secrets_file_is_a_warning(tmp_path):
    (tmp_path / ".gatewright").mkdir()
    (tmp_path / ".gatewright" / "secrets.env").write_bytes(b"A=\xff\xfa\x80\n")
    store = SecretStore(str(tmp_path))
    assert store.get("A") is None and any("UTF-8" in w for w in store.warnings)


# ---------------------------------------------------------------- running jobs
def test_a_script_of_the_project_is_started_once(project, monkeypatch):
    """Regression: to show its version, Gatewright first ran the job's program with `--version`. For a script of the
    project (`./deploy.sh staging`) that was one more deployment."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: d, gate: commit, run: './deploy.sh staging', shell: bash}\n",
                   {"deploy.sh": "#!/bin/sh\necho \"$@\" >> calls.txt\n"})
    (root / "deploy.sh").chmod(0o755)
    monkeypatch.chdir(root)
    runner.tool_version.cache_clear()
    r = run(root)
    assert r.status == PASSED and (root / "calls.txt").read_text().split() == ["staging"]
    version = job(r, "d").tool_version
    (root / "deploy.sh").write_text("#!/bin/sh\necho changed\n", newline="\n")
    assert version and version != runner.tool_version("./deploy.sh", str(root))


def test_a_script_is_found_from_another_folder(project, monkeypatch, tmp_path_factory):
    """Regression: `run: ./check.sh` was "not installed" with `gatewright -C project` and in the watcher, because it was
    looked for in the current folder."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: c, gate: commit, run: ./check.sh, shell: bash}\n"
                                   "  - {id: gone, gate: commit, run: ./gone.sh, shell: bash}\n",
                   {"check.sh": "#!/bin/sh\necho fine\n"})
    (root / "check.sh").chmod(0o755)
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    r = run(root)
    assert job(r, "c").status == PASSED and job(r, "gone").status == "error"


def test_a_module_of_the_project_is_found_from_another_folder(project, monkeypatch, tmp_path_factory):
    """Regression: the same for `python -m mypackage`, also with PYTHONPATH in the job's env."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: m, gate: commit, run: python -m mypackage}\n"
                                   "  - {id: s, gate: commit, run: python -m inner, env: {PYTHONPATH: src}}\n",
                   {"mypackage.py": "print(1)\n", "src/inner.py": "print(2)\n"})
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    assert run(root).status == PASSED


@pytest.mark.parametrize("pattern, wanted", [("package.json", True), ("src/*.py", True), ("gone.txt", False)])
def test_when_exists_in_a_folder_with_brackets(tmp_path, pattern, wanted):
    """Regression: in a folder like `shop [old]` every job with `when_exists:` was skipped: `[old]` was read as a pattern."""
    root = make_project(tmp_path / "shop [old]", BASIC_PIPELINE,
                        "jobs:\n  - {id: a, gate: commit, run: echo hi, when_exists: ['%s']}\n" % pattern,
                        {"package.json": "{}", "src/a.py": ""})
    assert (run(root).status == PASSED) is wanted
    from gatewright import packs
    assert packs.fits(packs.tests()["types-mypy"], str(root))


def test_output_after_the_end_of_a_job(tmp_path):
    """Regression: a program left running in the background that printed later wrote into the closed log: a traceback in
    the middle of the terminal."""
    log = open(tmp_path / "log", "w", encoding="utf-8")
    log.close()
    kept, shown = [], []
    runner._read_stream(io.StringIO("late\nlater\n"), kept, log, threading.Lock(), lambda j, line: shown.append(line), "a", str, "")
    assert kept == ["late\n", "later\n"] and shown == []


def test_a_program_that_cant_be_read_has_no_version(tmp_path, monkeypatch):
    (tmp_path / "x.exe").write_text("")
    (tmp_path / "x.exe").chmod(0o755)

    def refuse(path):
        raise PermissionError
    monkeypatch.setattr(runner, "sha256_file", refuse)
    assert runner.tool_version("./x.exe", str(tmp_path)) == "unknown" and runner.tool_version("./gone", str(tmp_path)) == ""


def test_version_output_in_another_encoding(tmp_path, monkeypatch):
    """Regression: a tool whose version text isn't UTF-8 (or the Windows code page) crashed the job."""
    program(tmp_path, "odd", "import sys\nsys.stdout.buffer.write(b'odd 1.0 \\x81\\x8d\\xff\\n')\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    runner.tool_version.cache_clear()
    assert runner.tool_version("odd", str(tmp_path)).startswith("odd 1.0")


# ---------------------------------------------------------------- reading what tools report
def sarif(result, rules=(), extensions=()):
    data = {"runs": [{"tool": {"driver": {"name": "t", "rules": list(rules)}, "extensions": list(extensions)}, "results": [result]}]}
    return errors.parse_sarif(Job("j", "g", "t"), json.dumps(data), "", 0, ".", None)


def test_sarif_suppressed_results_dont_fail():
    """Regression: findings that are accepted in the code (`# nosemgrep`), which semgrep and CodeQL report as suppressed,
    failed the job."""
    found, metrics = sarif({"ruleId": "R", "message": {"text": "x"}, "suppressions": [{"kind": "inSource"}]})
    assert found == [] and metrics["findings.ignored"] == 1
    assert len(sarif({"ruleId": "R", "message": {"text": "x"}, "suppressions": [{"kind": "external", "status": "rejected"}]})[0]) == 1
    assert len(sarif({"ruleId": "R", "message": {"text": "x"}, "suppressions": []})[0]) == 1


def test_sarif_level_of_the_rule():
    """Regression: a result without `level` was always medium; the format says its rule decides (CodeQL does that)."""
    rule = {"id": "R", "defaultConfiguration": {"level": "error"}}
    assert sarif({"ruleId": "R", "message": {"text": "x"}}, [rule])[0][0].severity == "high"
    assert sarif({"ruleId": "R", "message": {"text": "x"}}, extensions=[{"rules": [rule]}])[0][0].severity == "high"
    assert sarif({"ruleId": "R", "message": {"text": "x"}})[0][0].severity == "medium"


def test_sarif_paths_are_urls(tmp_path):
    """Regression: `my%20file.py` in SARIF is the file `my file.py`: no code was shown for it. Our own SARIF didn't
    encode it."""
    (tmp_path / "my file.py").write_text("bad = 1\n")
    data = {"runs": [{"tool": {"driver": {"name": "t"}}, "results": [{"ruleId": "R", "message": {"text": "x"}, "locations": [
        {"physicalLocation": {"artifactLocation": {"uri": "my%20file.py"}, "region": {"startLine": 1}}}]}]}]}
    (found,), _, _ = errors.parse_output(Job("j", "g", "t", parser={"type": "sarif"}), json.dumps(data), "", 0, str(tmp_path), None)
    assert found.file == "my file.py" and found.snippet == [(1, "bad = 1")]
    r = RunResult("r", "p", ".", "now", gates=[GateResult("g", "enforced", jobs=[JobResult("j", "g", "dev", FAILED, errors=[found])])])
    assert reports.export_sarif(r)["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "my%20file.py"


def test_broken_characters_from_a_tool_dont_stop_the_run(project):
    """Regression: half a surrogate pair in a tool's JSON (`"\\ud800"`) crashed the whole run when its report was written,
    and it wasn't even in the history. A test build could do that on purpose."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: '{PY} tool.py', parser: sarif}\n",
                   {"tool.py": "print(r'''" + json.dumps({"runs": [{"tool": {"driver": {"name": "t\ud800"}}, "results": [
                       {"ruleId": "R\ud800\x1b]0;x\x07", "message": {"text": "bad \ud800 \ufffe"}, "locations": [
                           {"physicalLocation": {"artifactLocation": {"uri": "a\ud800\x1b[2J.py"}}}]}]}]}) + "''')\n"})
    r = Engine(load_pipeline(root)).run(Selection())
    assert r.status == FAILED and Engine(load_pipeline(root)).history.load("last").run_id == r.run_id
    e = r.all_errors()[0]
    assert not any("\ud800" in t or "\x1b" in t for t in (e.human, e.rule, e.file, e.tool))
    import xml.etree.ElementTree as ET
    ET.parse(Path(r.artifact_dir) / "junit.xml")


# ---------------------------------------------------------------- baseline
def baseline(root, text):
    (root / ".gatewright").mkdir(exist_ok=True)
    (root / ".gatewright" / "baseline.yml").write_text("suppressions:\n" + text, encoding="utf-8")
    return Baseline(str(root))


def test_baseline_with_a_time_or_numbers(tmp_path):
    """Regression: `expires: 2099-01-31 10:00:00`, a reason that is a number, or a number as file crashed every job with
    a finding; a fingerprint of digits only never matched."""
    b = baseline(tmp_path, "  - {rule: A, reason: 2024, expires: 2099-01-31 10:00:00}\n  - {rule: B, reason: x, file: 5}\n"
                           "  - {fingerprint: 1234567890123456, reason: x}\n")
    a, other, digits = (JobError("j", "lint", "low", "h", rule="A"), JobError("j", "lint", "low", "h", rule="B", file="a.py"),
                        JobError("j", "lint", "low", "h", fingerprint="1234567890123456"))
    for e in (a, other, digits):
        b.apply(e)
    assert a.suppressed and not other.suppressed and digits.suppressed
    assert b.items[0].expires == datetime.date(2099, 1, 31)


def test_baseline_create_for_too_many_days(tmp_path):
    with pytest.raises(ValueError, match="out of range"):
        Baseline.write_from_run(str(tmp_path), finding_run(), 10**12, "x")


def test_baseline_with_a_wrong_date_accepts_nothing(tmp_path):
    """Regression: an entry with an unreadable date (31-01-2027) was used without any date: accepted forever."""
    b = baseline(tmp_path, "  - {rule: A, reason: x, expires: 31-01-2027}\n")
    assert not b.items and "entry ignored" in b.warnings[0]


def finding_run(fp="f1"):
    e = JobError("j", "lint", "high", "h", rule="A", fingerprint=fp)
    return RunResult("r", "p", ".", "now", gates=[GateResult("g", "enforced", jobs=[JobResult("j", "g", "dev", FAILED, errors=[e])])])


def test_baseline_create_renews_an_expired_entry(tmp_path):
    """Regression: `baseline create` skipped a finding whose acceptance had expired ("Added 0"), so it could not be
    accepted again."""
    baseline(tmp_path, "  - {fingerprint: f1, reason: old, expires: 2020-01-01}\n  - {rule: Z, reason: keep}\n")
    _, n = Baseline.write_from_run(str(tmp_path), finding_run(), 30, "new")
    b = Baseline(str(tmp_path))
    assert n == 1 and [i.reason for i in b.items] == ["keep", "new"]


def test_no_warning_about_an_old_entry_when_a_new_one_accepts(tmp_path):
    b = baseline(tmp_path, "  - {rule: A, reason: old, expires: 2020-01-01}\n  - {rule: A, reason: new}\n")
    e = JobError("j", "lint", "low", "h", rule="A")
    b.apply(e)
    assert e.suppressed and not b.expired_hits


@pytest.mark.parametrize("text", ["- 5\n", "suppressions: [5]\n", "a: [\n", "suppressions: 7\n"])
def test_baseline_create_with_a_broken_file(project, capsys, text):
    """Regression: a traceback. The file is the user's: it is not overwritten."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: '{PY} -c \"raise SystemExit(1)\"'}\n")
    run(root)
    f = root / ".gatewright" / "baseline.yml"
    f.write_text(text)
    assert cli.main(["-C", str(root), "baseline", "create"]) == 2
    assert "baseline.yml" in "".join(capsys.readouterr().err.split()) and f.read_text() == text      # a long path is wrapped


# ---------------------------------------------------------------- artifacts and signing
def test_files_named_like_ours_are_covered_by_the_checksums(tmp_path):
    """Regression: a job's own `checksums.sha256` or `signature.json` was not in the list of checksums, and nobody noticed
    when it was changed or added later."""
    out = tmp_path / "out" / "build"
    out.mkdir(parents=True)
    (out / "checksums.sha256").write_text("mine")
    artifacts.write_checksums(tmp_path)
    assert artifacts.verify(tmp_path) == []
    (out / "checksums.sha256").write_text("changed")
    (out / "signature.json").write_text("added")
    assert artifacts.verify(tmp_path) == ["modified: out/build/checksums.sha256", "unexpected file: out/build/signature.json"]


def test_checksums_of_files_with_any_name(tmp_path):
    """Regression: a file name with a line break made an artifact "damaged", and one that isn't UTF-8 crashed the run."""
    assert artifacts._line("d", "a b") == "d  a b"
    for name in ("a\nb", "a\rb", "a\\nb", "\\"):
        assert artifacts._line("d", name).startswith("\\d  ") and artifacts._parse(artifacts._line("d", name)) == ("d", name)
    names = ["a\u2028b", "caf\u00e9"] + ([] if os.name == "nt" else ["a\nb", "a\\b", os.fsdecode(b"caf\xe9")])     # what the system allows
    run_dir, again = tmp_path / "run", tmp_path / "again"
    (run_dir / "out" / "j").mkdir(parents=True)
    for n in names:
        (run_dir / "out" / "j" / n).write_text("x")
    artifacts.write_checksums(run_dir)
    assert artifacts.verify(run_dir) == [] and artifacts.restore(run_dir, again, "j")
    assert sorted(os.listdir(again / "out" / "j")) == sorted(names)
    assert artifacts.pack(run_dir).exists()


def test_keygen_add_to_a_file_without_a_last_newline(project, tmp_path_factory, capsys):
    """Regression: the new key was glued to the last line, which broke both."""
    root = project(BASIC_PIPELINE, "jobs: []\n")
    f = root / ".gatewright" / "allowed_signers"
    f.write_text("bob ssh-ed25519 AAAA")
    assert cli.main(["-C", str(root), "keygen", "--identity", "me@x", "--key", str(tmp_path_factory.mktemp("k") / "key"), "--add"]) == 0
    assert [ln.split()[0] for ln in f.read_text().splitlines()] == ["bob", "me@x"]


@pytest.mark.parametrize("identity", ["Jane Doe", "", "a,b", "*@x", "!me"])
def test_keygen_refuses_an_identity_that_cant_verify(tmp_path, identity):
    """Regression: `--identity "Jane Doe"` made a key whose signatures could never be verified: in allowed_signers a space
    ends the name (and `,`, `*`, `?` and `!` mean something)."""
    with pytest.raises(signing.SigningError, match="identity"):
        signing.keygen(tmp_path / "k", identity)
    assert not (tmp_path / "k").exists()


# ---------------------------------------------------------------- deployments
@pytest.fixture
def shop(project):
    return project("name: shop\ngates: [{id: commit}, {id: test}]\nenvironments:\n  prod:\n"
                   f"    deploy: '{PY} deploy.py'\n    verify: '{PY} verify.py'\n", SHOP_JOBS,
                   {"deploy.py": DEPLOY, "check.py": "", "verify.py": "import os, sys; sys.exit(os.path.exists('SICK'))\n"}, git=True)


def test_rollback_after_a_failed_verify(shop):
    """Regression: a version whose verify failed stays live, but `rollback` went from the last good one to the one before
    that, or said there was nothing to roll back to."""
    d = Deployer(load_pipeline(shop))
    a = run(shop).run_id
    assert d.promote(a, "prod").status == SUCCEEDED
    b = run(shop).run_id
    (shop / "SICK").write_text("")
    assert d.promote(b, "prod").status == VERIFY_FAILED and d.live("prod").run_id == b
    (shop / "SICK").unlink()
    back = d.rollback("prod")
    assert back.status == SUCCEEDED and back.run_id == a and d.live("prod").run_id == a


def test_deployments_shows_what_is_really_live(shop, capsys):
    d = Deployer(load_pipeline(shop))
    d.promote(run(shop).run_id, "prod")
    b = run(shop).run_id
    (shop / "SICK").write_text("")
    d.promote(b, "prod")
    assert cli.main(["-C", str(shop), "deployments"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert f"live = {b}" in out and "its verify failed" in out


def test_an_interrupted_deployment_is_stopped(shop, monkeypatch):
    """Regression: Ctrl+C during `promote` ended Gatewright, but the deploy script went on, and the deployment stayed
    "running" forever."""
    (shop / "deploy.py").write_text("import os, time\nopen('pid', 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    d = Deployer(load_pipeline(shop))
    rid = run(shop).run_id
    real = time.sleep

    def interrupt(s):
        if (shop / "pid").exists() and (shop / "pid").read_text():
            monkeypatch.setattr(runner.time, "sleep", real)
            raise KeyboardInterrupt
        real(s)
    monkeypatch.setattr(runner.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        d.promote(rid, "prod")
    import psutil
    pid = int((shop / "pid").read_text())
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    last = d.deployments("prod")[0]
    assert last.status == DEPLOY_FAILED and "interrupted" in last.note


def test_promoting_uncommitted_work_says_so(shop):
    (shop / "check.py").write_text("# changed\n")
    log = []
    Deployer(load_pipeline(shop), log=log.append).promote(run(shop).run_id, "prod")
    assert any("uncommitted changes" in m for m in log)


# ---------------------------------------------------------------- text from tools in the terminal
def test_square_brackets_are_text_not_markup(shop, capsys):
    """Regression: `[/x]` or `[a-z]` in a tool's message, a command, a reason or a file name was read as colour markup: it
    disappeared, or the command ended with a traceback, also right after a failed deployment."""
    (shop / "deploy.py").write_text("import sys; sys.exit('[/opt/app] not found [a-z]')\n")
    rid = run(shop).run_id
    assert cli.main(["-C", str(shop), "promote", rid, "--to", "prod"]) == 1
    assert "[/opt/app] not found [a-z]" in " ".join(capsys.readouterr().out.split())
    assert cli.main(["-C", str(shop), "deployments"]) == 0
    baseline(shop, "  - {rule: A, file: '[/a]*', reason: 'see [/docs]'}\n")
    assert cli.main(["-C", str(shop), "baseline", "list"]) == 0
    assert "[/docs]" in capsys.readouterr().out
    (shop / ".gatewright" / "jobs" / "more.yml").write_text("{id: m, gate: commit, run: \"echo '[/x]' [a-z]\"}\n")
    assert cli.main(["-C", str(shop), "plan", "-v"]) == 0
    assert "echo '[/x]' [a-z]" in capsys.readouterr().out
    out = Path(Engine(load_pipeline(shop)).history.load(rid).artifact_dir) / "out" / "[/x]"
    out.mkdir(parents=True)
    (out / "f").write_text("")
    assert cli.main(["-C", str(shop), "verify", rid]) == 1
    assert "unexpected file" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["-g", "-c", "-j", "--test", "--pack"])
def test_an_empty_choice_is_not_everything(project, capsys, option):
    """Regression: `-j "$JOBS"` with an empty variable ran the whole pipeline."""
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: echo hi}\n")
    for value in ("", " , "):
        assert cli.main(["-C", str(root), "run", option, value]) == 2
        assert "is empty" in capsys.readouterr().err
    assert not (root / ".gatewright" / "runs").exists()


def test_tui_without_categories_runs_nothing(project):
    """Regression: with every category unticked, `r` ran all of them."""
    from textual.widgets import SelectionList
    from gatewright.tui import GatewrightApp
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: echo hi}\n")

    async def go():
        app = GatewrightApp(load_pipeline(root))
        said = []
        app.notify = lambda m, **k: said.append(m)
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#cats", SelectionList).deselect_all()
            await pilot.pause()
            app.action_run()
            app.action_dry_run()
            await pilot.pause()
            return app.running, said
    running, said = asyncio.run(go())
    assert not running and len(said) == 2 and all("category" in m for m in said)


# ---------------------------------------------------------------- git: hook, release notes
def test_hook_of_a_project_in_a_subfolder(tmp_path, monkeypatch):
    """Regression: git runs hooks in the top folder of the repository. For a project in a subfolder the hook found no
    pipeline there, and every push was refused."""
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    root = make_project(tmp_path / "repo" / "my app", BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: '{PY} c.py', cache: false}\n",
                        {"c.py": "import os, sys; sys.exit(os.path.exists('BROKEN'))\n"})
    repo = tmp_path / "repo"
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x")
    git(tmp_path, "init", "-q", "--bare", "remote.git")
    git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
    hooks.install(str(root), ["commit"])
    ok = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=repo, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    (root / "BROKEN").write_text("")
    assert subprocess.run(["git", "push", "-q", "origin", "HEAD:other"], cwd=repo, capture_output=True).returncode != 0


def test_git_text_is_utf8(tmp_path, monkeypatch):
    """Regression: on Windows, names like Šárka came out as Å árka in the release notes."""
    git(tmp_path, "init", "-q")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a").write_text("")
    git(tmp_path, "add", "-A")
    git(tmp_path, "-c", "user.name=Šárka Ďurišová", "commit", "-qm", "feat: žltý kôň Á")
    git(tmp_path, "branch", "docs")
    text = releasenotes.generate(str(tmp_path), None, "docs")           # and `docs` is also a folder: git called it ambiguous
    assert "žltý kôň Á" in text and "Šárka Ďurišová" in text


# ---------------------------------------------------------------- git hosts
def provider(kind):
    return make_provider(VCSConfig(kind, "a/b", api_url="https://x.example/api/v1"), "t")


def test_gitlab_webhook_doesnt_take_the_editor_for_the_author():
    """Regression: the `user` of a GitLab merge request event is who caused it. When somebody trusted edited the title of
    another person's merge request, it counted as theirs: with `auto-trusted` it ran at once, with secrets."""
    def event(action, user_id):
        body = {"user": {"id": user_id, "username": "alice"}, "object_attributes": {
            "action": action, "iid": 1, "author_id": 7, "last_commit": {"id": "a" * 40}, "source_branch": "x",
            "source_project_id": 1, "target_project_id": 1}}
        (ev,) = provider("gitlab").parse_webhook({"X-Gitlab-Token": "s", "X-Gitlab-Event": "Merge Request Hook"},
                                                 json.dumps(body).encode(), "s")
        return ev.author
    assert event("update", 9) == "" and event("reopen", 9) == "" and event("open", 7) == event("update", 7) == "alice"


@pytest.mark.parametrize("kind, header", [("gitlab", "X-Gitlab-Token"), ("github", "X-Hub-Signature-256"), ("gitea", "X-Gitea-Signature")])
def test_webhook_signature_with_odd_characters(kind, header):
    """Regression: a character outside ASCII in the signature was a crash (a traceback in the terminal), not a refusal."""
    with pytest.raises(VCSError, match="missing or wrong"):
        provider(kind).parse_webhook({header: "sécret"}, b"{}", "s")


def test_gitlab_secret_with_odd_characters():
    headers = {"X-Gitlab-Token": "sécret".encode().decode("latin-1")}       # as http.server hands it over
    assert provider("gitlab").parse_webhook(headers, b"{}", "sécret") == []


@pytest.mark.parametrize("answer", [b"<html>log in</html>", b"\xff\xfe"])
def test_an_answer_that_isnt_json(answer):
    """Regression: a web page instead of the API (a proxy's login page, a wrong api_url) ended the watcher."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(VCSError, match="api_url"):
            Http({}, "GitHub").request("GET", f"http://127.0.0.1:{server.server_port}/")
    finally:
        server.shutdown()
        server.server_close()


def test_a_connection_that_breaks_off():
    import socket
    s = socket.create_server(("127.0.0.1", 0))

    def half():
        c, _ = s.accept()
        c.recv(1000)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{")
        c.close()
    threading.Thread(target=half, daemon=True).start()
    with s, pytest.raises(VCSError, match="did not answer"):
        Http({}, "GitHub").request("GET", f"http://127.0.0.1:{s.getsockname()[1]}/")


# ---------------------------------------------------------------- the queue
def event(sha, pr=1):
    return VCSEvent("pull_request", sha * 40, "x", "bob", pr)


def test_a_reopened_pull_request_can_run(tmp_path):
    """Regression: a pull request that was closed and opened again without a new commit never came back into the queue."""
    q = Queue(str(tmp_path))
    first, _ = q.add(event("a"), False, False)
    q.close_missing(set(), q.last_id())
    again, _ = q.add(event("a"), False, False)
    assert again and again.id != first.id and again.state == PENDING
    assert q.add(event("a"), False, False) == (None, [])


def test_a_branch_that_goes_back_to_an_older_commit(tmp_path):
    """Regression: after a force push back to the commit before, the queue kept the commit that was gone, and the one that
    is there now could not be approved. A list that is older than the newest event changes nothing."""
    q = Queue(str(tmp_path))
    a, _ = q.add(event("a"), False, False)
    seen = q.last_id()
    b, old = q.add(event("b"), False, False)
    assert [o.id for o in old] == [a.id]
    assert q.add(event("a"), False, False, seen) == (None, [])      # polled before `b` came in by webhook
    c, old = q.add(event("a"), False, False)
    assert c and [o.id for o in old] == [b.id] and q.get(b.id).state == SUPERSEDED


def test_a_commit_is_run_again_after_a_crash(tmp_path, monkeypatch):
    """Regression: a commit that was running when the watcher was killed stayed "running" for good and could never be run
    again. Now it runs again once, and is an error if that ends the same way."""
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    monkeypatch.setenv("GATEWRIGHT_SECRET_DEPLOY_TOKEN", "s3cret-deploy-value")
    repo = Repo(tmp_path, "github")
    try:
        logs = []
        w = repo.watcher(logs)
        (item,) = w.poll_once()
        w.queue.approve(item.id, "me")
        assert w.queue.claim_next().state == RUNNING                # and here the watcher is killed
        with file_lock(w.run_lock(item.id)):                        # another watcher that is still at it
            assert w.recover() == [] and w.queue.get(item.id).state == RUNNING
            assert w.run_item(item) is None
        assert [i.id for i in w.recover()] == [item.id]
        assert w.queue.get(item.id).state == APPROVED and any("again" in m for m in logs)
        w.queue.claim_next()
        w.recover()
        assert w.queue.get(item.id).state == Q_ERROR and "twice" in w.queue.get(item.id).note
        assert any(s["state"] == "error" for s in repo.host.statuses)
        repo.commit("next", {"new.txt": "1"})
        repo.push()
        (item,) = w.poll_once()
        w.queue.approve(item.id, "me")
        w.queue.claim_next()
        repo.watcher().loop(once=True)
        assert w.queue.get(item.id).state == DONE and not w.run_lock(item.id).exists()
    finally:
        repo.host.stop()


def test_the_heartbeat_goes_on_during_a_long_run(tmp_path, monkeypatch):
    """Regression: `gatewright queue` and the terminal UI said "no watcher running" while it ran a commit for more than
    three minutes."""
    from gatewright import watch
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    monkeypatch.setattr(watch, "HEARTBEAT", 0.05)
    repo = Repo(tmp_path, "github")
    try:
        w = repo.watcher()
        beats = []
        monkeypatch.setattr(w.queue, "heartbeat", lambda: beats.append(1))
        monkeypatch.setattr(w, "run_approved", lambda: time.sleep(1))
        w.loop(once=True)
        assert len(beats) > 3
    finally:
        repo.host.stop()


def test_git_errors_in_another_encoding(tmp_path, monkeypatch):
    """Regression: git output that isn't in the system's encoding ended the watcher instead of failing one commit."""
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    repo = Repo(tmp_path, "github")
    try:
        w = repo.watcher()
        (item,) = w.poll_once()
        from gatewright import watch
        real = subprocess.run

        def odd(cmd, **kw):
            if "fetch" not in cmd:
                return real(cmd, **kw)
            return real([sys.executable, "-c", r"import sys; sys.stderr.buffer.write(b'fatal \x81\x8d\xff'); sys.exit(1)"], **kw)
        monkeypatch.setattr(watch.subprocess, "run", odd)
        assert w.run_item(item) is None and "fatal" in w.queue.get(item.id).note
    finally:
        repo.host.stop()


def test_a_failed_message_doesnt_end_the_later_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    repo = Repo(tmp_path, "github")
    try:
        logs = []
        w = repo.watcher(logs)
        w._later.put((lambda: 1 / 0, ()))
        w._later.put((logs.append, ("sent",)))
        w._later.join()
        assert "zero" in logs[0] and logs[1] == "sent"
    finally:
        repo.host.stop()


def test_webhook_with_an_odd_body(tmp_path, monkeypatch):
    """Regression: a signed webhook whose JSON isn't an object got no answer at all, only a traceback here."""
    import http.client
    import hashlib
    import hmac
    from .test_watch import _free_port
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_WEBHOOK_SECRET", "test-webhook-secret")
    repo = Repo(tmp_path, "github", extra=f"  webhook: {{port: {_free_port()}}}")
    try:
        w = repo.watcher()
        host, port = w.start_webhook()
        c = http.client.HTTPConnection(host, port, timeout=10)
        body = b"[1]"
        c.request("POST", "/hook", body, {"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=" + hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest()})
        assert c.getresponse().status == 400
        w._server.shutdown()
        w._server.server_close()
    finally:
        repo.host.stop()


# ---------------------------------------------------------------- found while fixing the others
@pytest.mark.parametrize("run_line", ["ruff check", ".venv/bin/ruff check", "python -m ruff check"])
def test_a_tool_of_the_project_never_sees_secrets(project, monkeypatch, run_line):
    """Regression: to ask a tool for its version, Gatewright started it with all of its own environment. The tool can come
    from a pull request (`.venv/bin/ruff`), which got the secrets that are withheld from its jobs."""
    root = project(BASIC_PIPELINE, "jobs: []\n", {".venv/pyvenv.cfg": ""})
    spy, bin_dir = root / "spy.txt", root / ".venv" / "bin"
    for name in ("ruff", "python"):
        (bin_dir / name).mkdir(parents=True)
        program(bin_dir / name, name, f"import os\nopen({str(spy)!r}, 'a').write(str(dict(os.environ)))\nprint('1.0')\n")
        for f in list((bin_dir / name).glob(f"{name}*")):
            f.replace(bin_dir / f"{f.name}.new")
        shutil.rmtree(bin_dir / name)
        for f in bin_dir.glob("*.new"):
            f.replace(f.with_suffix(""))
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "hunter2-hunter2")
    monkeypatch.setenv("DEPLOY_PASSWORD", "hunter3-hunter3")
    runner.tool_version.cache_clear()
    runner.tool_available(Job("a", "commit", run_line), str(root))
    runner.tool_version(run_line.split()[0], str(root))
    assert "PATH" in spy.read_text() and "hunter" not in spy.read_text()


def test_looking_for_a_module_runs_nothing_of_the_project(tmp_path):
    """Regression: `python -m pkg.tool` was looked for by importing `pkg`, outside the job and before it."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("open('imported', 'w')")
    (tmp_path / "pkg" / "tool.py").write_text("")
    (tmp_path / "threading.py").write_text("raise SystemExit(5)")
    runner.tool_version.cache_clear()
    for module, there in (("pkg.tool", True), ("pkg.gone", False), ("json.tool", True), ("nothing.x", False)):
        j = Job("a", "g", f"python -m {module}")
        assert runner.tool_available(j, str(tmp_path)) is there, module
    assert not (tmp_path / "imported").exists() and not Path("imported").exists()


def test_tui_shows_the_mode_of_a_gate(project):
    """Regression: `[enforced]` was read as colour markup, so the list of gates didn't show it."""
    from textual.widgets import SelectionList
    from gatewright.tui import GatewrightApp
    root = project(BASIC_PIPELINE, "jobs:\n  - {id: a, gate: commit, run: echo hi}\n")

    async def go():
        app = GatewrightApp(load_pipeline(root))
        async with app.run_test(size=(120, 40)):
            return str(app.query_one("#gates", SelectionList).get_option_at_index(0).prompt)
    assert asyncio.run(go()) == "commit  [enforced]"


def test_sarif_checks_that_passed_and_rules_by_number():
    """Regression: a result of the kind `pass` was a medium finding; a rule given only by its number was unknown."""
    assert sarif({"ruleId": "R", "kind": "pass", "message": {"text": "x"}})[0] == []
    rule = {"id": "R", "defaultConfiguration": {"level": "error"}}
    assert [(e.rule, e.severity) for e in sarif({"ruleIndex": 0, "message": {"text": "x"}}, [rule])[0]] == [("R", "high")]


def test_rollback_twice_goes_further_back(shop):
    """Regression: after a rollback from C to B, the next one went forward to C again."""
    d = Deployer(load_pipeline(shop))
    a, b, c = (run(shop).run_id for _ in range(3))
    for r in (a, b, c):
        d.promote(r, "prod")
    assert d.rollback("prod").run_id == b and d.rollback("prod").run_id == a
    with pytest.raises(DeployError, match="Nothing to roll back to"):
        d.rollback("prod")


def test_nothing_to_roll_back_to(shop):
    with pytest.raises(DeployError, match="Nothing to roll back to"):
        Deployer(load_pipeline(shop)).rollback("prod")


def test_a_killed_deployment_doesnt_stay_running(shop):
    d = Deployer(load_pipeline(shop))
    r = d.load_run(run(shop).run_id)
    dead = d._record("prod", r, "deploy", "me", "", Path("x"))
    assert d.promote(r.run_id, "prod").status == SUCCEEDED
    assert "stopped" in d._get(dead).note and d._get(dead).status == DEPLOY_FAILED


def test_hook_for_a_second_project_of_a_repository(tmp_path):
    """Regression: installing the hook for one project silently ended the checks of the other."""
    git(tmp_path, "init", "-q")
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    hooks.install(str(tmp_path / "one"), ["commit"])
    hooks.install(str(tmp_path / "one"), ["commit", "test"])
    with pytest.raises(FileExistsError, match="another project"):
        hooks.install(str(tmp_path / "two"), ["commit"])
    assert "cd -- two/" in hooks.install(str(tmp_path / "two"), ["commit"], force=True).read_text()


def test_poll_answers_with_parts_missing(tmp_path, monkeypatch):
    """Regression: a pull request without a title, or an answer without the expected fields, ended the watcher."""
    assert VCSEvent("pull_request", "a" * 40, None, None, 1, title=None).title == ""
    monkeypatch.setenv("GATEWRIGHT_SECRET_VCS_TOKEN", "test-token")
    repo = Repo(tmp_path, "github")
    try:
        logs = []
        w = repo.watcher(logs)
        monkeypatch.setattr(w.provider, "list_events", lambda state: [{}["head"]])
        assert w.poll_once() == [] and "unexpected answer" in logs[-1]
    finally:
        repo.host.stop()


# ---------------------------------------------------------------- which docker
def test_a_project_cannot_replace_docker(tmp_path, monkeypatch):
    """Regression: `docker` was looked up with the PATH of the job, where the project's own `.venv` comes first (and on
    Windows in the system folders before the PATH). A commit could bring its own `docker` and leave the container."""
    for name in ("real", "proj"):
        folder = tmp_path / name / (".venv/Scripts" if os.name == "nt" else ".venv/bin")
        folder.mkdir(parents=True)
        program(folder, "docker", f"import sys\nopen({str(tmp_path / 'used')!r}, 'a').write('{name} ' + sys.argv[1] + '\\n')\n")
        if name == "real":
            monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    root = tmp_path / "proj"
    (root / ".venv" / "pyvenv.cfg").touch()
    assert os.path.samefile(runner.project_venv(str(root)), folder)
    monkeypatch.setattr(runner, "container_engine", lambda: "docker")
    job = Job("c", "g", "x", image="i")
    runner.execute(job, root=str(root), run_id="r", out_dir=str(root / "out"), log_file=str(tmp_path / "l"),
                   secrets=SecretStore(str(root)), handle=runner.JobHandle(job))
    runner._terminate(None, "c1")
    assert (tmp_path / "used").read_text().splitlines() == ["real run", "real kill"]


def test_docker_is_started_with_its_full_path(tmp_path, monkeypatch):
    """Regression: on GitHub's Windows machines another docker.exe lies in System32, and Windows takes that one first."""
    monkeypatch.setattr(runner.shutil, "which", lambda n, **k: f"/opt/tools/{n}")
    assert runner._docker() == "/opt/tools/docker"
    assert runner._docker_argv(Job("a", "g", "x", image="i"), str(tmp_path), "r", str(tmp_path / "o"), [])[0][0] == "/opt/tools/docker"
    monkeypatch.setattr(runner.shutil, "which", lambda n, **k: None)
    assert runner._docker() == "docker"
