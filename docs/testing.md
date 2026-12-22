# Testing Gatewright

```bash
pip install -e ".[dev,tools,packs,pdf]"
pytest                      # everything
pytest -k install           # just the installer tests
pytest tests/test_tui.py    # the terminal UI, driven headlessly
```

## No test is skipped

A skipped test proves nothing, so here **a skip is a failure** (`pytest_runtest_makereport` in `tests/conftest.py`). The message says
what is missing:

| Needed | For |
|---|---|
| `pip install -e ".[dev,tools,packs]"` | the test library, ShellCheck, the JSON-Schema comparison |
| `git`, `ssh-keygen` (OpenSSH 8.2+) | git, signing |
| Docker with `python:3.12-alpine`, running | [container jobs](#docker-tests) |
| Linux: `busybox` | the installer in a second shell |
| Windows: Git for Windows | job commands and the installer in Git Bash |

Some things exist on one system only. Their tests are not collected elsewhere, and CI runs them where they exist:

| Only on | What |
|---|---|
| Windows | tests of the Windows API, marked `windows_api` |
| Linux | the installer in `busybox sh` |
| computers that can run Linux containers | `test_docker.py`. GitHub's Windows and macOS machines can't, so CI sets `GATEWRIGHT_NO_CONTAINERS=1` there. Never set it on your own computer. |

So nothing is missed as long as both systems run. Before a merge to `main`, run the container tests on Windows by hand, because no CI does it:

```bash
pytest -v tests/test_docker.py         # Windows with Docker Desktop, and Linux
pytest -v -m windows_api               # Windows only
pytest -v -k busybox                   # Linux only
```

For 0.7.5 (2026-12-22): 10 container tests passed on Windows 11 and on Ubuntu, 11 tests on Windows only, 1 on Linux only; the
other 1088 tests are the same on both systems.

Faster, on several processes (pytest-xdist; use about half of your CPUs, some tests measure time):

```bash
pytest -n 6 --dist worksteal
```

## 100% coverage: lines and branches

Gatewright's own tests cover **every line and every branch** of the `gatewright` package. This is
enforced, not just measured:

```bash
python -m coverage run -m pytest      # settings in pyproject.toml: branch = true, fail_under = 100
python -m coverage combine
python -m coverage report             # exits 2 and lists the missing lines if anything is untested
```

The same rule is enforced in three places:

1. **The self-pipeline** (`gatewright run` in this repo, also in CI): `unit-tests` runs the suite once under coverage,
   `coverage` fails below 100%, and the test gate's `coverage: 100` setting blocks the gate.
   The `tests-ran` policy makes sure an empty test run can't pass.
2. **CI** on Linux / Python 3.12 (`.github/workflows/tests.yml`).
3. **`coverage report`** on your machine (the settings live in `pyproject.toml`).

Linux is the reference platform. Windows and macOS take other OS branches, so coverage is measured
there but not enforced.

The 100% holds with or without Docker, WeasyPrint, a colour terminal, a venv or root rights: code that
depends on the machine is tested with fakes too (a fake `docker` program, a fake `weasyprint` module,
both values of `NO_COLOR`, both uid 0 and a normal uid). If you add code like that, test both sides.
Check it like this: `GATEWRIGHT_TEST_IMAGE=none:0 python -m coverage run -m pytest` as a normal user
in a venv must still report 100%.

## Dependencies

`pyproject.toml` says which packages Gatewright needs. Two files pin exact versions with their checksums, for every OS and
Python 3.11+:

| File | What | Install |
|---|---|---|
| `requirements.txt` | what Gatewright needs to run | `pip install -r requirements.txt` |
| `requirements-dev.txt` | that, plus the tools for tests and checks | `pip install -r requirements-dev.txt` |

They make a setup repeatable, and the job `deps-pins` checks them for known vulnerabilities. After a change of the
dependencies in `pyproject.toml`, or to update the versions (add `--upgrade`), make them again with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes -o requirements.txt
uv pip compile pyproject.toml --extra dev --extra tools --extra packs -c requirements.txt --universal --python-version 3.11 --generate-hashes -o requirements-dev.txt
```

`tests/test_requirements.py` fails if they don't fit `pyproject.toml`.

## The tools of the test library

`pip install -e ".[packs]"` installs them. Without a tool, its contract test in `test_packs.py` fails. Four tests need the internet or npm packages and are tried by hand
before a release: `types-tsc`, `node-unused`, `package-check`, `build-twice`.

## Type checking

```bash
python -m mypy          # settings in pyproject.toml ([tool.mypy]); must report no issues
```

mypy checks every module of `gatewright/`, also the bodies of functions without annotations
(`check_untyped_defs`). Like coverage, it checks for **Linux**, the reference platform: Windows-only calls are
marked `# type: ignore[...]` with the reason next to them. It runs in the self-pipeline (job `types` in the
commit gate), in CI, and before every pull request. Stricter rules (`--strict`) are added module by module.

### Pragmas: only for code the test OS can't run

`# pragma: no cover` and `# pragma: no branch` are allowed only for code the test OS (Linux) can't run.
Every exclusion has a reason on the same line. The complete list:

| Where | Why it can't run in the Linux test suite |
|---|---|
| `runner.py` `execute`: `else:` → `creationflags` | Windows only: new process group instead of `start_new_session` |
| `runner.py` `tool_available`: `if shell == "bash" and os.name == "nt":` | Windows only: tools that Git Bash brings |
| `runner.py` `execute`: `if os.name == "nt" and nice:` | Windows only: below-normal priority (POSIX uses `os.nice`) |
| `secrets.py` `if sys.platform == "win32":` | Windows only: an access list instead of mode bits |
| `local.py` `state_dir` | Windows only: `%LOCALAPPDATA%` |
| `locks.py` `if sys.platform == "win32":` | Windows only: `msvcrt` locks (POSIX uses `fcntl`) |
| `winsupport.py` `long_path`, `long_paths_enabled`, `file_sddl` | Windows only: calls into the Windows API |
| `signing.py` `if os.name == "posix":` (`no branch`) | the "not POSIX" side is Windows: the key inherits the profile folder's ACL |
| `models.py` `fmt_bytes`: final `raise` | unreachable by construction (the loop always returns at TB) |
| `if __name__ == "__main__":` (pyproject `exclude_also`) | only runs as a script, not under the test runner |

A new pragma needs a reason in the code and a row here, and a reviewer should ask whether a test
(with a fake, if needed) would be better.

## The test files

| File | What it covers |
|---|---|
| `test_packs.py` | The test library: every test catches a project that is wrong on purpose and passes a right one; `--test`, `--pack`, presets, `tests add`; library tests prove nothing for `requires` |
| `test_tui_tests.py` | The `t` window by keyboard in an 80x24 terminal |
| `test_yaml_loader.py` | Hostile YAML (bombs, loops, double keys), line numbers, ids that break files; random text and random pipelines (hypothesis): never a traceback |
| `test_pipeline_files.py` | `-f`, `$GATEWRIGHT_PIPELINE`, named pipelines, `include:` and what it refuses, files outside the project, rerun, local builds, TUI |
| `test_bug_hunt.py` | The bug hunt of 0.7.5 through the whole source: every test failed before its fix |
| `test_gate_proof.py` | What a run proves: partial gates, other commits, cached files in the artifact, separate cache for untrusted commits, automatic rollback |
| `test_closed_pipe.py` | `gatewright ... \| head`: the command finishes with its real exit code; asserts in test files |
| `test_requirements.py` | The pinned requirements fit `pyproject.toml`; the audit of new projects; secret scans without installed packages |
| `test_config.py` | Config loading, every validation message, templates, built-in validator vs. jsonschema (random configs) |
| `test_engine.py` | Real runs end to end: gates, enforced/advisory, dependencies, timeouts, missing tools, retries, secrets masking, cache, rerun-failed, baseline + policy, history/diff, gate `requires` (with git), selection, dry run, scheduler limits, memory watchdog, cancel, manifest |
| `test_parsers.py` | Every parser with sample output, infra classification, fingerprints, SARIF/JUnit/Markdown/HTML exports |
| `test_portability.py` | Windows behaviour simulated on Linux (shells, paths, process trees, encodings), project venv / PATH order |
| `test_local.py` | Local builds: paths, hostile and fuzzed archives, isolation, dialogs, CLI, the `o` window, hostile output |
| `test_known_issues.py` | One or more regression tests per fixed entry of known-issues.md |
| `test_winsupport.py` | Long paths, path case, file permissions, stopping jobs, python wrappers, `install.ps1`: decisions everywhere, real behaviour on Windows |
| `test_install.py` | `install.sh` dry runs against real `os-release` files of 23 distributions, shell compatibility, ShellCheck, Python/shell table sync |
| `test_docker.py` | Container jobs against a **real** Docker daemon |
| `test_tui.py` | The Textual app: dry run, run, auto-selected errors, mode toggle, re-run failed, Queue tab approve/reject |
| `test_watch.py` | The watcher end to end against GitHub, Gitea and GitLab APIs: statuses per gate, ETags, trust modes, malicious fork PR, SHA pinning, superseding, bad token, webhooks, CLI |
| `test_vcs.py` | Each host adapter: webhook signatures and payloads, clone URLs, PR refs, error messages |
| `test_hooks.py` | Pre-push hook install/backup/uninstall, and a real `git push` blocked by a failing gate |
| `test_signing.py` | Real `ssh-keygen`: sign, verify, edited file, rewritten checksums, untrusted signer, edited signer name, missing key |
| `test_deploy.py` | Promote through environments, `after`/`requires`/approval rules, tampered artifacts, verify + auto-rollback, manual rollback, CLI |
| `test_release_notify.py` | Release notes from real git history; ntfy/webhook/Matrix/e-mail delivered to local servers; failures as warnings |
| `test_cli.py` | Every `gatewright` command in-process: exit codes, messages, refusing to run outside a project |
| `test_doctor.py` | Each doctor check with the machine's answers faked (no Docker, no daemon, unknown OS, Windows, OpenSSH versions) |
| `test_units.py` | Small modules directly: artifacts, baseline, cache, secrets, graph, policy, history |
| `test_runner_edges.py` | Runner bugs found in review: stale reports, cancel during retry wait, capture limit, secret masking in report files, container names |
| `test_errors_edges.py` | Parsers on messy output: invalid XML/JSON, Windows paths, missing severities |
| `test_watch_edges.py` | Watcher, deploy and signing failure paths; cancelled gates never shown as passed |
| `test_vcs_notify_edges.py` | Host adapters and notification channels; invalid commit ids are rejected |
| `test_platform_hw.py` | OS and hardware detection on machines the CI doesn't have (macOS, Windows, FreeBSD, GPUs, batteries) |
| `test_tui_edges.py` | TUI: reopening, history, cancel, quitting during a run, teardown races |
| `test_misc_edges.py`, `test_final_edges.py`, `test_branches.py` | The remaining branches: config errors, scheduler admission, templates, render, reports, environment-independent paths |

## The fake git host

`tests/fakehost.py` is a small HTTP server that implements the parts of the GitHub, Gitea/Forgejo and
GitLab REST APIs Gatewright uses, following each host's documentation. It is backed by a **real bare git
repository**, so branches, PR refs, fetches and checkouts are real git. It records every status,
comment and request, so tests can assert on exactly what Gatewright sent.
It is not the real service: see [known-issues.md](known-issues.md) for what has not been tried against
real hosts yet.

## Docker tests

They need a running daemon and an image that has `python` and `sh`:

```bash
docker pull python:3.12-alpine                 # the default image
pytest tests/test_docker.py
GATEWRIGHT_TEST_IMAGE=my-registry/python:3.12 pytest tests/test_docker.py   # or your own image
```

They fail when Docker or the image isn't available ([no test is skipped](#no-test-is-skipped)).

## Testing the installer on a real distribution

```bash
docker run --rm -it -v "$PWD":/src:ro fedora:41 sh -c '
  cp -r /src /tmp/gatewright && cd /tmp/gatewright && sh install.sh --yes &&
  ~/.local/bin/gatewright --version && ~/.local/bin/gatewright doctor'
```

Swap `fedora:41` for `archlinux`, `opensuse/tumbleweed`, `alpine`, `kalilinux/kali-rolling`, etc.
Mention the result in your pull request: these real-distribution runs are the gaps listed in
[known-issues.md](known-issues.md).

## Gatewright tests itself

The repository has its own `.gatewright/` pipeline: `gatewright run` in the repo lints, type-checks, security-scans
and tests Gatewright with Gatewright, and enforces 100% coverage (see above). CI runs it too, on Linux. A run that drops a single
line of coverage fails the `test` gate and prints the missing lines in the `coverage` job log.

## CI

`.github/workflows/tests.yml` runs the suite on Linux (Python 3.11, 3.12, 3.13, 3.14, 3.15) and Windows, for every
pull request and for `main` and `development`. On Linux with Python 3.12 it also runs mypy, and **Gatewright runs its own
pipeline** (`gatewright run`): lint, types, SAST, dependency audit and the tests with the 100% rule. GitHub's own runners are free for public repositories. If you don't use
GitHub, delete the folder and run the same commands from any CI, or from Gatewright itself.

## Writing tests

- Build a throwaway project with the `project` fixture (`tests/conftest.py`): it takes `pipeline.yml`
  text, job YAML (`{PY}` becomes the current Python) and extra files.
- Job commands in POSIX syntax need `@needs_posix_shell`. Tests of the Windows API are marked
  `windows_api`. `program()` in `conftest.py` makes a real program for a test on every system, `link_to()` a link.
- Prefer real runs over mocks. Gatewright is mostly about processes, files and tools behaving for real.
- For a new parser, use **captured real output** of the tool.
- Every bug fix gets a regression test, with `Regression:` in its docstring or comment saying what broke.
- Code that depends on the machine (Docker, a library, the OS, root) needs tests for both sides, with a
  fake where needed, so coverage stays 100% everywhere.
