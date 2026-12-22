# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The test library: ready-made jobs, grouped in packs (packs/*.yml), that a user picks from.

There are two ways to use a test (its id is also the job id):
    add it      `gatewright tests add dead-code` writes .gatewright/jobs/dead-code.yml. From then on it is a job of the
                project like any other, to be changed as needed
    run it once `gatewright run --test dead-code`, or `t` in the terminal UI: nothing is written. The engine puts such
                jobs in `Pipeline.extra`; they never make a gate count as passed (engine._left_out)

If the project already has a job with the id of a test, that job is used: it is the project's version of the test.
"""

from __future__ import annotations

import difflib
import functools
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .models import Job, Pipeline
from .pipeline_files import GATEWRIGHT_DIR, default_file
from .runner import any_exists

FOLDER = Path(__file__).parent / "packs"


@dataclass(frozen=True)
class LibraryTest:
    """One test of the library."""
    pack: str
    area: str
    about: str
    job: dict[str, Any]                    # as in a job file, without `category` and `optional`
    slow: bool = False                     # only when named: not part of `--pack`
    tools: list[str] = field(default_factory=list)      # what to install, if that isn't just the job's tool
    after: list[str] = field(default_factory=list)      # tests this one waits for, if they run in the same gate

    @property
    def id(self) -> str:
        return self.job["id"]


@dataclass(frozen=True)
class Pack:
    id: str
    title: str
    description: str
    tests: list[LibraryTest]


@functools.cache
def library() -> dict[str, Pack]:
    """Every pack that comes with Gatewright, by id."""
    out = {}
    for f in sorted(FOLDER.glob("*.yml")):
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        tests = [LibraryTest(f.stem, t["area"], t["about"], t["job"], t.get("slow", False), t.get("tools", []),
                             t.get("after", []))
                 for t in d["tests"]]
        out[f.stem] = Pack(f.stem, d["title"], d["description"], tests)
    return out


def tests() -> dict[str, LibraryTest]:
    """Every test, by id."""
    return {t.id: t for p in library().values() for t in p.tests}


def _known(kind: str, name: str, known) -> None:
    if name not in known:
        close = difflib.get_close_matches(name, known, 1)
        raise ValueError(f"The library has no {kind} `{name}`." + (f" Did you mean `{close[0]}`?" if close else "") +
                         " See: gatewright tests list")


def resolve(packs: list[str] | None, names: list[str] | None) -> list[str]:
    """The ids of these packs' tests (without the slow ones) and of the tests named, each once.
    Raises ValueError for a name that doesn't exist."""
    ids: dict[str, None] = {}
    for p in packs or []:
        _known("pack", p, library())
        ids |= {t.id: None for t in library()[p].tests if not t.slow}
    for n in names or []:
        _known("test", n, tests())
        ids[n] = None
    return list(ids)


def own_job(p: Pipeline, test_id: str) -> Job | None:
    """The project's own version of a test. Upper and lower case are the same: so are their log files on Windows."""
    return next((j for j in p.jobs if j.id.lower() == test_id.lower()), None)


def _gate(t: LibraryTest, p: Pipeline, gate: str | None) -> str:
    return gate or (t.job["gate"] if p.gate(t.job["gate"]) else p.gates[0].id)


def definition(t: LibraryTest, p: Pipeline, gate: str | None = None, among: list[str] | None = None) -> dict[str, Any]:
    """The test as a job of this pipeline, next to the tests `among`. A pipeline can have any gates and categories: without the ones the test is
    meant for, it goes into the first."""
    here = _gate(t, p, gate)
    category = t.pack if p.category(t.pack) else p.categories[0].id
    head: dict[str, Any] = {"id": t.id, "name": t.job["name"], "gate": here, "category": category}
    if p.shell != "auto":            # the commands are written for sh, whatever the project's own jobs use
        head["shell"] = "auto"
    needs = []
    for i in t.after:
        own = own_job(p, i)
        if i in (among or []) and (own.gate if own else _gate(tests()[i], p, gate)) == here:
            needs.append(own.id if own else i)
    if needs:
        head["needs"] = needs
    # optional: without its tool the test is skipped, and the run says so
    return {**head, **{k: v for k, v in t.job.items() if k not in head}, "optional": True}


def jobs_for(p: Pipeline, ids: list[str] | None) -> list[Job]:
    """The library's jobs for the tests in `ids` that the project doesn't have itself."""
    from .config import job_from_dict
    names = resolve(None, ids)
    return [job_from_dict(definition(tests()[i], p, among=names), f"library: {tests()[i].pack}", p.shell)
            for i in names if not own_job(p, i)]


def fits(t: LibraryTest, root: str) -> bool:
    """Is there anything in the project for this test to look at?"""
    wanted = t.job.get("when_exists")
    return not wanted or any_exists(root, wanted)


def as_yaml(t: LibraryTest, p: Pipeline | None = None, gate: str | None = None, among: list[str] | None = None) -> str:
    """The job file `tests add` writes."""
    job = definition(t, p, gate, among) if p else {**t.job, "optional": True}
    text = yaml.safe_dump(job, sort_keys=False, allow_unicode=True, width=110)
    return f"# {t.about}\n# From Gatewright's test library ({t.pack} pack). It is yours now: change it as you like.\n{text}"


def add(p: Pipeline, ids: list[str], gate: str | None = None) -> list[Path]:
    """Write a job file for each test into the project. All or none: raises ValueError if the pipeline would not be
    valid any more, or if a file is in the way."""
    from .config import ConfigError, load_pipeline
    root = Path(p.root)
    if p.file or not default_file(root).exists():
        raise ValueError("Tests are added to the project's pipeline.yml, which this is not. For another pipeline, add "
                         "them there and name the job files in its `include:`.")
    if gate and not p.gate(gate):
        raise ValueError(f"Unknown gate `{gate}`. Available: {', '.join(g.id for g in p.gates)}")
    files = {root / GATEWRIGHT_DIR / "jobs" / f"{i}.yml": tests()[i] for i in resolve(None, ids)}
    taken = [f.name for f in files if f.exists()]
    if taken:
        raise ValueError(f"{', '.join(taken)} already exists in {GATEWRIGHT_DIR}/jobs/")
    written: list[Path] = []
    try:
        for f, t in files.items():
            f.parent.mkdir(exist_ok=True)
            written.append(f)
            f.write_text(as_yaml(t, p, gate, [*ids, *(j.id for j in p.jobs)]), encoding="utf-8", newline="\n")
        load_pipeline(root)
    except (ConfigError, OSError) as e:
        for f in written:
            f.unlink(missing_ok=True)
        raise ValueError(f"Nothing was added: {e}") from None
    return written


def preset(p: Pipeline, name: str) -> dict[str, list[str] | None]:
    """A saved selection as fields of engine.Selection."""
    if name not in p.presets:
        raise ValueError(f"Unknown preset `{name}`. " + (f"Available: {', '.join(p.presets)}" if p.presets else
                                                         "The pipeline has no `presets:`."))
    d = p.presets[name]
    return {**{k: d.get(k) or None for k in ("gates", "categories", "jobs")},
            "tests": resolve(d.get("packs"), d.get("tests")) or None}


def with_tests(p: Pipeline, ids: list[str]) -> Pipeline:
    """The pipeline as `gatewright doctor` should check it: with these tests."""
    return replace(p, jobs=[*p.jobs, *jobs_for(p, ids)])
