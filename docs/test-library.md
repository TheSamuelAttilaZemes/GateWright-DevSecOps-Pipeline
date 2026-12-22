# The test library

Gatewright comes with tests you can pick from, so you don't have to write every job yourself. They are grouped in **packs**.

- [Look around](#look-around) · [Run a test once](#run-a-test-once) · [Add tests to the project](#add-tests-to-the-project) ·
  [Presets](#presets) · [The Dev pack](#the-dev-pack) · [Good to know](#good-to-know)

## Look around

```bash
gatewright tests list               # every test, and whether it fits this project
gatewright tests list dev           # one pack
gatewright tests show dead-code     # the job behind a test
gatewright doctor --pack dev        # which tools are missing, and how to install them
```

## Run a test once

```bash
gatewright run --test dead-code,spelling      # only these tests
gatewright run --pack dev                     # a whole pack, without its slow tests
gatewright run -g commit --test types-mypy    # a gate, and a test on top
```

In the terminal UI, press `t`, tick tests with `space` and choose **Use**. They then run together with the ticked gates, or
alone if no gate is ticked.

Nothing is written into the project. That is why such a run proves nothing about your pipeline: a gate that only ran tests from
the library does not count for `requires` or `promote`. A test that fails still fails its gate.

## Add tests to the project

```bash
gatewright tests add dead-code                # .gatewright/jobs/dead-code.yml
gatewright tests add dev                      # everything in the pack that fits this project, without the slow tests
gatewright tests add spelling --gate test     # in another gate
```

From then on it is a job like any other. **The file is yours:** change the command, the gate or `fail_on`. If you now run
`--test dead-code`, Gatewright uses your version. To remove a test, delete its file.

Tests go into the gate and category they are meant for. If your pipeline doesn't have those, they go into the first ones.

## Presets

A preset is a saved selection in `pipeline.yml`:

```yaml
presets:
  quick:
    description: Before every commit
    gates: [commit]
    tests: [dead-code]
  cleanup:
    packs: [dev]
```

```bash
gatewright run --preset quick
```

The keys are in [configuration.md](configuration.md#presets). In the terminal UI, presets are at the top of the `t` window.

## The Dev pack

| Test | Finds | Tool |
|---|---|---|
| `types-mypy` | Type errors in Python | mypy |
| `types-tsc` | Type errors in TypeScript | the project's own `typescript` |
| `complexity` | Python functions with more than 10 branches | ruff |
| `dead-code` | Python code that can't run, unused imports and variables | vulture |
| `spelling` | Common spelling mistakes | codespell |
| `deps-unused` | Python packages that are missing or not used | deptry |
| `node-unused` | Files, exports and packages nothing uses (Node) | the project's own `knip` |
| `licences` | Installed Python packages under the GPL or AGPL | pip-licenses |
| `integration-tests` | Failures in `tests/integration` | pytest |
| `flaky-tests` (slow) | Tests that pass only sometimes: runs them three times | pytest |
| `package-check` | A Python package that doesn't build, or that PyPI would refuse | build, twine |
| `build-twice` (slow) | A build that gives another wheel each time | build |
| `docs-build` | Broken links and warnings in MkDocs documentation | mkdocs |
| `shell-scripts` | Mistakes in shell scripts | shellcheck |
| `yaml-lint` | Broken YAML, keys written twice | yamllint |
| `workflow-lint` | Mistakes and script injection in GitHub workflows | actionlint |

Slow tests run only when you name them. All Python tools at once: `pip install "gatewright-pipeline[packs]"`.

## Good to know

- **A missing tool never fails a run.** The test is skipped, and the run warns that it was not checked.
- **A test with nothing to look at is skipped**, for example `types-tsc` without a `tsconfig.json`.
- `types-mypy` checks everything in the project. If your `pyproject.toml` already says what mypy checks, add the test and
  shorten its `run:` to `mypy`.
- `licences` reads the project's virtual environment, including development tools. Some of those are under the GPL (yamllint, for
  example), which matters only for what you ship: leave them out with `--ignore-packages`.
- `package-check` and `build-twice` download the build tools of your project from PyPI, and setuptools leaves an
  `*.egg-info` folder in the project.
- Want a test that isn't here? See [Add a test to the library](extending.md#add-a-test-to-the-library).
