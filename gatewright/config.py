# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Loading and validating pipeline configuration.

Layout inside a project:
    .gatewright/pipeline.yml     gates, profile, limits, policy
    .gatewright/pipelines/*.yml  more pipelines, chosen with -f (see pipeline_files.py)
    .gatewright/jobs/*.yml       job definitions (one job, or a `jobs:` list per file)
    .gatewright/baseline.yml     accepted findings (optional)
    .gatewright/secrets.env      local secrets, never committed (optional)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import DEFAULT_CATEGORIES, Category, CoverageRule, Gate, Job, Pipeline, PolicyRule, parse_mem, plain
from .pipeline_files import GATEWRIGHT_DIR, default_file, included, inside, is_project, label, named
from .schema_check import iter_errors
from .yaml_loader import MAX_TEXT, line_of, load_yaml_nodes, load_yaml_text  # noqa: F401 - load_yaml_text: for others

MEM_PATTERN = r"^\s*\d+(\.\d+)?\s*(K|KB|M|MB|G|GB)?\s*$"
ID_PATTERN = r"^(?!\.\.?\Z)[A-Za-z0-9_.-]+\Z"   # ids name files and folders: never `.` or `..`, no line end

JOB_SCHEMA = {
    "type": "object",
    "required": ["id", "gate", "run"],
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "pattern": ID_PATTERN},
        "name": {"type": "string"},
        "gate": {"type": "string"},
        "category": {"type": "string", "pattern": ID_PATTERN},
        "run": {"type": "string", "minLength": 1},
        "needs": {"type": "array", "items": {"type": "string"}},
        "parser": {
            "oneOf": [
                {"type": "string"},
                {"type": "object", "required": ["type"],
                 "properties": {"type": {"type": "string"}, "file": {"type": "string"}},
                 "additionalProperties": False},
            ]
        },
        "resources": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "cpu": {"type": "number", "exclusiveMinimum": 0},
                "mem": {"oneOf": [{"type": "number"}, {"type": "string", "pattern": MEM_PATTERN}]},
            },
        },
        "timeout": {"type": "integer", "minimum": 1},
        "retries": {"type": "integer", "minimum": 0, "maximum": 10},
        "optional": {"type": "boolean"},
        "fail_on": {"enum": ["critical", "high", "medium", "low", "info"]},
        "image": {"type": ["string", "null"]},
        "network": {"type": "boolean"},
        "container_user": {"enum": ["host", "image"]},
        "tool": {"type": "string"},
        "inputs": {"type": "array", "items": {"type": "string"}},
        "outputs": {"type": "array", "items": {"type": "string"}},
        "secrets": {"type": "array", "items": {"type": "string"}},
        "env": {"type": "object", "additionalProperties": {"type": ["string", "number", "boolean"]}},
        "cache": {"type": "boolean"},
        "shell": {"enum": ["auto", "sh", "bash", "cmd", "powershell"]},
        "when_exists": {"type": "array", "items": {"type": "string"}},
    },
}

_STR_LIST = {"type": "array", "items": {"type": "string"}}
NOTIFY_EVENTS = ["run_passed", "run_warn", "run_failed", "run_cancelled", "run_skipped", "gate_failed", "approval_needed",
                 "deployed", "deploy_failed", "rolled_back"]

VCS_SCHEMA = {
    "type": "object", "required": ["provider", "repo"], "additionalProperties": False,
    "properties": {
        "provider": {"enum": ["github", "gitea", "forgejo", "gitlab"]},
        "repo": {"type": "string", "pattern": r"^[^/\s]+(/[^/\s]+)+$"},
        "api_url": {"type": "string"},
        "clone_url": {"type": "string"},
        "token_secret": {"type": "string"},
        "branches": _STR_LIST,
        "pull_requests": {"type": "boolean"},
        "mode": {"enum": ["manual", "auto-trusted", "auto"]},
        "trusted": _STR_LIST,
        "gates": _STR_LIST,
        "poll_interval": {"type": "integer", "minimum": 10},
        "untrusted": {"enum": ["run", "containers", "refuse"]},
        "parallel": {"type": "integer", "minimum": 1, "maximum": 16},
        "fetch_depth": {"type": "integer", "minimum": 0},
        "submodules": {"type": "boolean"},
        "lfs": {"type": "boolean"},
        "webhook": {
            "type": "object", "additionalProperties": False,
            "properties": {"host": {"type": "string"}, "port": {"type": "integer", "minimum": 1, "maximum": 65535},
                           "path": {"type": "string"}, "secret": {"type": "string"}},
        },
        "report_url": {"type": "string"},
        "comment": {"type": "boolean"},
        "status_prefix": {"type": "string", "pattern": r"^[A-Za-z0-9_./-]+$"},
    },
}

SIGNING_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "key": {"type": "string"},
        "identity": {"type": "string"},
        "allowed_signers": {"type": "string"},
        "auto": {"type": "boolean"},
        "required": {"type": "boolean"},
    },
}

ENVIRONMENT_SCHEMA = {
    "type": "object", "required": ["deploy"], "additionalProperties": False,
    "properties": {
        "deploy": {"type": "string", "minLength": 1},
        "verify": {"type": "string"},
        "requires": _STR_LIST,
        "after": _STR_LIST,
        "require_signature": {"type": "boolean"},
        "auto_rollback": {"type": "boolean"},
        "approval": {"type": "boolean"},
        "timeout": {"type": "integer", "minimum": 1},
        "secrets": _STR_LIST,
        "env": {"type": "object", "additionalProperties": {"type": ["string", "number", "boolean"]}},
        "release_notes": {"type": "boolean"},
        "shell": {"enum": ["auto", "sh", "bash", "cmd", "powershell"]},
    },
}

CHANNEL_SCHEMA = {
    "type": "object", "required": ["type"], "additionalProperties": False,
    "properties": {
        "type": {"enum": ["ntfy", "webhook", "email", "matrix"]},
        "on": {"type": "array", "items": {"enum": NOTIFY_EVENTS}},
        "url": {"type": "string"},
        "token_secret": {"type": "string"},
        "secret": {"type": "string"},
        "smtp": {"type": "string"},
        "from": {"type": "string"},
        "to": _STR_LIST,
        "username_secret": {"type": "string"},
        "password_secret": {"type": "string"},
        "starttls": {"type": "boolean"},
        "homeserver": {"type": "string"},
        "room": {"type": "string"},
    },
}

NOTIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "on": {"type": "array", "items": {"enum": NOTIFY_EVENTS}},
        "channels": {"type": "array", "items": CHANNEL_SCHEMA},
    },
}

# `coverage: 80` or `coverage: {min: 80, missing: fail|ignore}` - on a gate, or top level for the run.
# Checked by _check_coverage() (a schema `oneOf` would only say "not valid under any of the given schemas").
COVERAGE_SCHEMA: dict = {}
COVERAGE_HELP = "use a number from 0 to 100 (e.g. `coverage: 80`) or `{min: 80, missing: fail}` (missing: fail | ignore)"


def _coverage_problem(v) -> str:
    """Why a `coverage:` value is invalid, or '' if it is fine."""
    def pct_problem(x, what):
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return f"{what} must be a number, not {x!r}"
        if not 0 <= x <= 100:
            return f"{what} must be between 0 and 100, not {x:g}"
        return ""
    if isinstance(v, dict):
        extra = sorted(set(v) - {"min", "missing"})
        if extra:
            return f"unknown key(s) {', '.join(map(str, extra))}"
        if "min" not in v:
            return "missing `min:`"
        if v.get("missing", "fail") not in ("fail", "ignore"):
            return f"`missing:` must be fail or ignore, not {v['missing']!r}"
        return pct_problem(v["min"], "`min:`")
    return pct_problem(v, "the value")


def _check_coverage(pdata: dict, rel: str, ctx) -> None:
    """Report bad `coverage:` values in plain words and drop them, so loading can continue."""
    places = [(pdata, "coverage")]
    gates = pdata.get("gates")
    if isinstance(gates, list):   # anything else is already reported by the schema check
        places += [(g, f"gates[{i}].coverage") for i, g in enumerate(gates) if isinstance(g, dict)]
    for holder, where in places:
        if holder.get("coverage") is not None:   # `coverage:` left empty = not set
            why = _coverage_problem(holder["coverage"])
            if why:
                ctx.add(f"{rel}: {where}: {why}; {COVERAGE_HELP}")
                holder["coverage"] = None


# a saved selection; the keys mean the same as the options of `gatewright run`
PRESET_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"description": {"type": "string"}, "gates": _STR_LIST, "categories": _STR_LIST, "jobs": _STR_LIST,
                   "packs": _STR_LIST, "tests": _STR_LIST},
}

PIPELINE_SCHEMA = {
    "type": "object",
    "required": ["gates"],
    "additionalProperties": False,
    "properties": {
        "version": {"type": "integer"},
        "name": {"type": "string"},
        "profile": {"enum": ["auto", "laptop", "server"]},
        "shell": {"enum": ["auto", "sh", "bash", "cmd", "powershell"]},
        "limits": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "max_cpu_percent": {"type": "number", "minimum": 10, "maximum": 100},
                "max_mem_percent": {"type": "number", "minimum": 10, "maximum": 100},
                "kill_mem_percent": {"type": "number", "minimum": 10, "maximum": 100},
                "max_parallel": {"type": "integer", "minimum": 1},
            },
        },
        "categories": {
            "type": "array", "minItems": 1,
            "items": {
                "type": "object", "required": ["id"], "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "pattern": ID_PATTERN},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "colour": {"type": "string"},
                },
            },
        },
        "gates": {
            "type": "array", "minItems": 1,
            "items": {
                "type": "object", "required": ["id"], "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "pattern": ID_PATTERN},
                    "mode": {"enum": ["enforced", "advisory"]},
                    "enabled": {"type": "boolean"},
                    "description": {"type": "string"},
                    "requires": {"type": "array", "items": {"type": "string"}},
                    "coverage": COVERAGE_SCHEMA,
                },
            },
        },
        "coverage": COVERAGE_SCHEMA,
        "keep_runs": {"type": "integer", "minimum": 1},
        "policy": {
            "type": "array",
            "items": {
                "type": "object", "required": ["id", "metric", "op", "value"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "metric": {"type": "string"},
                    "op": {"enum": ["==", "!=", "<", "<=", ">", ">="]},
                    "value": {"type": "number"},
                    "description": {"type": "string"},
                    "gates": {"type": "array", "items": {"type": "string"}},
                    "severity": {"enum": ["critical", "high", "medium", "low", "info"]},
                },
            },
        },
        "notify": NOTIFY_SCHEMA,
        "vcs": VCS_SCHEMA,
        "signing": SIGNING_SCHEMA,
        "environments": {"type": "object", "additionalProperties": ENVIRONMENT_SCHEMA},
        "jobs": {"type": "array", "items": JOB_SCHEMA},
        "include": _STR_LIST,
        "presets": {"type": "object", "additionalProperties": PRESET_SCHEMA},
    },
}


class ConfigError(Exception):
    """Raised with a list of human-readable problems."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass
class _Ctx:
    problems: list[str] = field(default_factory=list)
    lines: dict[str, int] = field(default_factory=dict)     # where a job comes from -> its line

    def job(self, source: str, msg: str) -> None:
        """A problem of one job, with the line the job starts on."""
        line = self.lines.get(source)
        self.add(f"{source}: {msg}" + (f" (line {line})" if line else ""))

    def add(self, msg: str) -> None:
        self.problems.append(msg)


def _path_str(path) -> str:
    out = ""
    for p in path:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out or "(top level)"


def _validate(data, schema, source: str, ctx: _Ctx, node=None, base=()) -> None:
    for err in sorted(iter_errors(data, schema), key=lambda e: [str(p) for p in e.absolute_path]):
        where = _path_str(err.absolute_path)
        msg = err.message
        if err.validator == "additionalProperties":
            msg = f"unknown key ({msg.split('(')[-1].rstrip(')')})"
        elif err.validator == "enum":
            msg = f"must be one of {err.validator_value}, got {err.instance!r}"
        elif err.validator == "required":
            msg = f"missing required key: {msg.split(' ')[0]}"
        line = line_of(node, [*base, *err.absolute_path, *err.extra[:1]])
        ctx.add(f"{source}: {where}: {msg}" + (f" (line {line})" if line else ""))


def _load_yaml(path: Path, ctx: _Ctx):
    """(data, nodes) of a config file; (None, None) after reporting why it can't be read."""
    try:
        if path.exists() and not path.is_file():       # a folder, a pipe or a device would never end
            ctx.add(f"{path}: is not a regular file")
            return None, None
        if path.stat().st_size > 4 * MAX_TEXT:         # before reading it; the exact limit is in characters
            ctx.add(f"{path}: is larger than {MAX_TEXT // 1024} KB")
            return None, None
        data, node = load_yaml_nodes(path.read_text(encoding="utf-8"))
        return ({} if data is None else data), node
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        ctx.add(f"{path}:{where} invalid YAML: {getattr(e, 'problem', e)}")
    except UnicodeDecodeError:
        ctx.add(f"{path}: is not UTF-8 text; save it as UTF-8")
    except OSError as e:
        ctx.add(f"{path}: cannot read file: {e}")
    return None, None


def job_from_dict(d: dict, source: str, default_shell: str = "auto", default_category: str = "dev") -> Job:
    res = d.get("resources", {}) or {}
    parser = d.get("parser", "generic")
    if isinstance(parser, str):
        parser = {"type": parser}
    return Job(
        id=d["id"], gate=d["gate"], run=d["run"], name=plain(d.get("name", "")),
        category=d.get("category", default_category), needs=list(d.get("needs", [])), parser=parser,
        cpu=float(res.get("cpu", 1)), mem=parse_mem(res.get("mem", "256MB")),
        timeout=int(d.get("timeout", 600)), retries=int(d.get("retries", 0)),
        optional=bool(d.get("optional", False)), fail_on=d.get("fail_on", "low"),
        image=d.get("image"), network=bool(d.get("network", True)),
        container_user=d.get("container_user", "host"), tool=d.get("tool"),
        inputs=list(d.get("inputs", [])), outputs=list(d.get("outputs", [])),
        secrets=list(d.get("secrets", [])), env={str(k): str(v) for k, v in (d.get("env") or {}).items()},
        cache=bool(d.get("cache", True)), shell=d.get("shell", default_shell), source=source,
        when_exists=list(d.get("when_exists", [])),  # nosec B604 - `shell` is a config string, not subprocess
    )


def coverage_rule(v) -> CoverageRule | None:
    """`coverage:` value (already schema-checked) -> CoverageRule, or None if not set."""
    if v is None:
        return None
    if isinstance(v, dict):
        return CoverageRule(float(v["min"]), v.get("missing", "fail"))
    return CoverageRule(float(v))


def find_root(start: str | os.PathLike = ".") -> Path:
    """The nearest directory (this one or a parent) with a pipeline in .gatewright/."""
    p = Path(start).resolve()
    for cand in [p, *p.parents]:
        if is_project(cand):
            return cand
    return p


def _read_jobs(data, node, rel: str, ctx: _Ctx) -> list[tuple[dict, str]]:
    """The jobs of a job file (one job, or a `jobs:` list), checked, each with the place it comes from."""
    listed = isinstance(data, dict) and "jobs" in data
    items = data["jobs"] if listed else [data]
    if not isinstance(items, list):
        ctx.add(f"{rel}: `jobs` must be a list")
        return []
    out = []
    for i, item in enumerate(items):
        src = rel if len(items) == 1 else f"{rel}:jobs[{i}]"
        if not isinstance(item, dict):
            ctx.add(f"{src}: a job must be a mapping")
            continue
        base = ["jobs", i] if listed else []
        ctx.lines[src] = line_of(node, base)
        _validate(item, JOB_SCHEMA, src, ctx, node, base)
        out.append((item, src))
    return out


def job_files(root: Path, pfile: Path, pdata: dict) -> tuple[list[Path], list[str]]:
    """The files whose jobs belong to the pipeline file `pfile` (with the content `pdata`), and the problems."""
    files: dict[Path, Path] = {}
    if pfile.resolve() == default_file(root).resolve():
        jdir = root / GATEWRIGHT_DIR / "jobs"
        files = {f.resolve(): f for f in sorted([*jdir.glob("*.yml"), *jdir.glob("*.yaml")])}
    include = pdata.get("include") or []
    if not isinstance(include, list) or not all(isinstance(i, str) for i in include):
        return list(files.values()), []       # reported by the schema check
    more, problems = included(root, pfile, include)
    for f in more:
        files.setdefault(f, f)
    return list(files.values()), problems


def read_pipeline(pfile: Path):
    """The content of a pipeline file, not checked yet. Raises ConfigError if it can't be read."""
    ctx = _Ctx()
    data, _ = _load_yaml(pfile, ctx)
    if ctx.problems:
        raise ConfigError(ctx.problems)
    return data


def _shown(path: Path, root: Path) -> str:
    return str(path.relative_to(root)) if inside(path, root) else str(path)


def load_pipeline(root: str | os.PathLike = ".", file: str | os.PathLike | None = None) -> Pipeline:
    """Load and validate a project's pipeline: .gatewright/pipeline.yml, or `file` (a full path, or one from the
    project's folder). Raises ConfigError with a list of human-readable problems (file, location, what is wrong) -
    all at once, not just the first.
    """
    root = find_root(root)
    ctx = _Ctx()
    pfile = root / file if file else default_file(root)
    if not pfile.exists():
        others = ", ".join(named(root))
        raise ConfigError([f"No pipeline found: {pfile} does not exist. " +
                           (f"This project has: {others} (use -f NAME)." if others and not file else
                            "Run `gatewright init` to create one." if not file else "Was it moved or deleted?")])
    if file:
        pfile = pfile.resolve()
        if not is_project(root):
            raise ConfigError([f"No Gatewright project here ({root}), so there is no place for the results. Run "
                               "`gatewright init` first, or name the project with -C."])
    origin = label(root, pfile)
    rel = _shown(pfile, root)

    pdata, node = _load_yaml(pfile, ctx)
    if ctx.problems:
        raise ConfigError(ctx.problems)
    if not isinstance(pdata, dict):
        raise ConfigError([f"{rel}: must be a mapping with `gates:` (and optionally `policy:`, "
                           f"`vcs:` ...), not a {type(pdata).__name__}"])
    _validate(pdata, PIPELINE_SCHEMA, rel, ctx, node)
    _check_coverage(pdata, rel, ctx)

    raw_jobs: list[tuple[dict, str]] = []
    inline = pdata.get("jobs")
    for i, j in enumerate(inline if isinstance(inline, list) else []):
        raw_jobs.append((j, f"{rel}:jobs[{i}]"))
        ctx.lines[f"{rel}:jobs[{i}]"] = line_of(node, ["jobs", i])

    files, problems = job_files(root, pfile, pdata)
    for problem in problems:
        ctx.add(f"{rel}: {problem}")
    for jf in files:
        jrel = _shown(jf, root)
        data, jnode = _load_yaml(jf, ctx)
        if data is None or data == {}:   # unreadable (already reported) or empty file
            continue
        if isinstance(data, dict) and "gates" in data:
            ctx.add(f"{jrel}: is a pipeline (it has `gates:`), not a job file; include the files with its jobs")
            continue
        raw_jobs += _read_jobs(data, jnode, jrel, ctx)

    if ctx.problems:
        raise ConfigError(ctx.problems)

    gates = [Gate(id=g["id"], mode=g.get("mode", "enforced"), enabled=g.get("enabled", True),
                  description=plain(g.get("description", "")), requires=list(g.get("requires", [])),
                  coverage=coverage_rule(g.get("coverage")))
             for g in pdata["gates"]]
    categories = [Category(id=c["id"], title=plain(c.get("title", "")), description=plain(c.get("description", "")),
                           colour=c.get("colour", "")) for c in pdata.get("categories") or []] \
        or list(DEFAULT_CATEGORIES)
    jobs = [job_from_dict(d, s, pdata.get("shell", "auto"), categories[0].id) for d, s in raw_jobs]
    policy = [PolicyRule(id=p["id"], metric=p["metric"], op=p["op"], value=float(p["value"]),
                         description=p.get("description", ""), gates=list(p.get("gates", [])),
                         severity=p.get("severity", "high"))
              for p in pdata.get("policy", []) or []]

    pipe = Pipeline(name=plain(pdata.get("name", pfile.stem if origin else root.name)), root=str(root), gates=gates, jobs=jobs,
                    profile=pdata.get("profile", "auto"), shell=pdata.get("shell", "auto"), limits=pdata.get("limits", {}) or {},  # nosec B604 - `shell` is a config string, not subprocess
                    policy=policy, notify=pdata.get("notify", {}) or {},
                    vcs=pdata.get("vcs") or {}, signing=pdata.get("signing") or {},
                    environments=pdata.get("environments") or {}, coverage=coverage_rule(pdata.get("coverage")),
                    keep_runs=pdata.get("keep_runs") or 0, categories=categories, file=origin,
                    warnings=_file_warnings(origin, pfile, root, pdata), presets=pdata.get("presets") or {})
    _semantic_checks(pipe, ctx)
    if ctx.problems:
        raise ConfigError(ctx.problems)
    return pipe


def _file_warnings(origin: str, pfile: Path, root: Path, pdata: dict) -> list[str]:
    """What the user should know about a pipeline file chosen with -f."""
    out = []
    if origin and not inside(pfile, root.resolve()):
        out.append(f"the pipeline file {plain(str(pfile))} is outside the project: its commands run here with your rights, "
                   "and it is not part of the commit that is tested")
    unused = [k for k in ("vcs", "environments") if origin and pdata.get(k)]
    if unused:
        out.append(f"{', '.join(f'`{k}:`' for k in unused)} has no effect in {plain(origin)}: `gatewright watch` and "
                   "`gatewright promote` use the project's pipeline.yml")
    return out


def _is_colour(text: str) -> bool:
    from rich.color import Color, ColorParseError
    try:
        Color.parse(text)
    except ColorParseError:
        return False
    return True


def _check_presets(p: Pipeline, pf: str, ctx: _Ctx) -> None:
    from .packs import resolve
    for name, preset in p.presets.items():
        where = f"{pf}: preset '{name}'"
        if not any(preset.get(k) for k in ("gates", "categories", "jobs", "packs", "tests")):
            ctx.add(f"{where} selects nothing; give it gates, categories, jobs, packs or tests")
        for key, what, find in (("gates", "gate", p.gate), ("categories", "category", p.category), ("jobs", "job", p.job)):
            for item in preset.get(key, []):
                if not find(item):
                    ctx.add(f"{where} uses unknown {what} '{item}'")
        try:
            resolve(preset.get("packs"), preset.get("tests"))
        except ValueError as e:
            ctx.add(f"{where}: {e}")


def _semantic_checks(p: Pipeline, ctx: _Ctx) -> None:
    from .graph import CycleError, toposort

    pf = p.file or "pipeline.yml"
    gate_ids = [g.id for g in p.gates]
    gate_order = {g: i for i, g in enumerate(gate_ids)}
    if len(set(gate_ids)) != len(gate_ids):
        ctx.add(f"{pf}: duplicate gate ids")
    for g in p.gates:
        for r in g.requires:
            if r not in gate_order:
                ctx.add(f"{pf}: gate '{g.id}' requires unknown gate '{r}'")
            elif gate_order[r] >= gate_order[g.id]:
                ctx.add(f"{pf}: gate '{g.id}' can only require gates listed before it ('{r}' is not)")

    cat_ids = [c.id for c in p.categories]
    if len(set(cat_ids)) != len(cat_ids):
        dupes = sorted({c for c in cat_ids if cat_ids.count(c) > 1})
        ctx.add(f"{pf}: duplicate category id(s): {', '.join(dupes)}")
    for c in p.categories:
        if c.colour and not _is_colour(c.colour):
            ctx.add(f"{pf}: category '{c.id}': colour '{c.colour}' is not a colour; use a name such as "
                    "green or bright_blue, or #rrggbb")

    seen: dict[str, str] = {}
    lower: dict[str, str] = {}
    for j in p.jobs:
        if j.category not in cat_ids:
            ctx.job(j.source, f"job '{j.id}' uses unknown category '{j.category}'. "
                    f"Known categories: {', '.join(cat_ids)} (add it to `categories:` in {pf})")
        if j.id in seen:
            ctx.job(j.source, f"duplicate job id '{j.id}' (also defined in {seen[j.id]})")
        elif j.id.lower() in lower:      # logs/<id>.log is one file on Windows and macOS
            ctx.job(j.source, f"job ids '{lower[j.id.lower()]}' and '{j.id}' differ only in upper and lower case")
        seen[j.id] = j.source
        lower.setdefault(j.id.lower(), j.id)
        bad = [k for k in j.env if not k or "=" in k or "\0" in k]
        if bad:
            ctx.job(j.source, f"job '{j.id}': {bad[0]!r} can't be the name of an environment variable")
        if j.gate not in gate_order:
            ctx.job(j.source, f"job '{j.id}' uses unknown gate '{j.gate}'. Known gates: {', '.join(gate_ids)}")
    by_id = {j.id: j for j in p.jobs}
    for j in p.jobs:
        for n in j.needs:
            if n not in by_id:
                ctx.job(j.source, f"job '{j.id}' needs unknown job '{n}'")
            elif j.gate in gate_order and by_id[n].gate in gate_order and \
                    gate_order[by_id[n].gate] > gate_order[j.gate]:
                ctx.job(j.source, f"job '{j.id}' (gate {j.gate}) cannot need '{n}' from a later gate ({by_id[n].gate})")
    for rule in p.policy:
        for gid in rule.gates:
            if gid not in gate_order:
                ctx.add(f"{pf}: policy '{rule.id}' references unknown gate '{gid}'")
    for g in p.gates:
        # a gate without jobs never runs, so its minimum would never be checked: say so now
        if g.coverage and g.coverage.missing == "fail" and not p.jobs_in(g.id):
            ctx.add(f"{pf}: gate '{g.id}' sets `coverage: {g.coverage.min:g}` but has no jobs; add a job with "
                    "`parser: coverage` to it, or remove the minimum (or set `missing: ignore`)")
    vcs = p.vcs or {}
    for g in vcs.get("gates", []):
        if g not in gate_order:
            ctx.add(f"{pf}: vcs.gates lists unknown gate '{g}'")
    if vcs.get("provider") in ("gitea", "forgejo") and not vcs.get("api_url"):
        ctx.add(f"{pf}: vcs.api_url is required for Gitea/Forgejo, e.g. https://codeberg.org/api/v1")
    _check_presets(p, pf, ctx)
    envs = p.environments or {}
    for name, env in envs.items():
        for g in env.get("requires", []):
            if g not in gate_order:
                ctx.add(f"{pf}: environment '{name}' requires unknown gate '{g}'")
        for other in env.get("after", []):
            if other == name:
                ctx.add(f"{pf}: environment '{name}' cannot come after itself")
            elif other not in envs:
                ctx.add(f"{pf}: environment '{name}' comes after unknown environment '{other}'")
    if not ctx.problems:
        try:
            toposort(p.jobs)
        except CycleError as e:
            ctx.add(f"jobs: dependency cycle detected: {' -> '.join(e.cycle)}")
