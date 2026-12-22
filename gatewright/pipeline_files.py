# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Which files a pipeline is made of (docs/configuration.md, "Your own pipeline files").

    .gatewright/pipeline.yml            the project's pipeline; also loads .gatewright/jobs/*.yml
    .gatewright/pipelines/<name>.yml    more pipelines: `gatewright run -f <name>`
    any other file                      `gatewright run -f path/to/file.yml`

`include:` in any of them adds job files. Its patterns are relative to the file they stand in, and only reach files in
the project or in that file's own folder, also through links: a pipeline from somewhere else can't read the rest of
your computer.
"""

from __future__ import annotations

import glob
import os
import re
from pathlib import Path

GATEWRIGHT_DIR = ".gatewright"
MAX_INCLUDED = 500                       # files per pipeline
ENV_VAR = "GATEWRIGHT_PIPELINE"          # the default for -f
_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_SUFFIXES = (".yml", ".yaml")
_WILDCARD = re.compile(r"[*?\[]")


class PipelineFileError(Exception):
    """The file can't be found or may not be used. The message says why, for humans."""


def default_file(root: Path) -> Path:
    return root / GATEWRIGHT_DIR / "pipeline.yml"


def named(root: Path) -> dict[str, Path]:
    """The pipelines in .gatewright/pipelines/, by name."""
    folder = root / GATEWRIGHT_DIR / "pipelines"
    found: dict[str, Path] = {}
    for suffix in _SUFFIXES:
        for f in sorted(folder.glob(f"*{suffix}")):
            found.setdefault(f.stem, f)
    return dict(sorted(found.items()))


def is_project(folder: Path) -> bool:
    return default_file(folder).exists() or bool(named(folder))


def find(root: Path, text: str) -> Path:
    """What the user typed after -f: a name in .gatewright/pipelines/, or a path (from the current folder, else from
    the project)."""
    text = text.strip()
    if not text:
        raise PipelineFileError(f"Give -f (or {ENV_VAR}) a file, or a name from {GATEWRIGHT_DIR}/pipelines/.")
    known = named(root)
    if "/" not in text and "\\" not in text and not text.lower().endswith(_SUFFIXES):
        if text in known:
            return known[text].resolve()
        if text == "pipeline" and default_file(root).is_file():
            return default_file(root).resolve()
        why = f"There is no pipeline `{text}` in {GATEWRIGHT_DIR}/pipelines/." if _NAME.fullmatch(text) else \
            f"`{text}` is neither a pipeline name nor a .yml file."
        raise PipelineFileError(f"{why} Available: {', '.join(known) or 'none yet'}. For any other file, give its path, "
                                "e.g. -f ./ci/uat.yml")
    path = Path(text).expanduser()
    for candidate in (Path.cwd() / path, root / path, root / GATEWRIGHT_DIR / "pipelines" / path):
        if candidate.is_file():
            return candidate.resolve()
    raise PipelineFileError(f"The pipeline file {text} does not exist"
                            f"{'' if path.is_absolute() else f' (looked in {Path.cwd()} and {root})'}.")


def inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def label(root: Path, file: Path) -> str:
    """How a run remembers its pipeline file: "" for the project's own pipeline.yml, a path from the project's folder
    (the same on every OS), or a full path for a file outside the project."""
    file, root = file.resolve(), root.resolve()
    if file == default_file(root).resolve():
        return ""
    return file.relative_to(root).as_posix() if inside(file, root) else str(file)


def included(root: Path, file: Path, patterns: list[str]) -> tuple[list[Path], list[str]]:
    """The job files `include:` names, each once, and the problems."""
    root, file = root.resolve(), file.resolve()
    base = file.parent
    files: dict[Path, None] = {}     # an ordered set
    problems: list[str] = []
    for pattern in patterns:
        text = pattern.replace("\\", "/")
        parts = text.split("/")
        wild = next((i for i, p in enumerate(parts) if _WILDCARD.search(p)), len(parts))
        if not text or text.startswith(("/", "~")) or ":" in parts[0]:
            problems.append(f"include '{pattern}': use a path relative to this file")
            continue
        if ".." in parts[wild:]:
            problems.append(f"include '{pattern}': `..` can only stand before the first wildcard")
            continue
        start = Path(os.path.normpath(base.joinpath(*parts[:wild])))     # don't search a folder it may not read
        if not (inside(start, root) or inside(start, base)):
            problems.append(f"include '{pattern}': leads out of the project; only files in the project or next to the "
                            "pipeline file can be included")
            continue
        hits = [base / m for m in sorted(glob.glob(text, root_dir=base, recursive=True))]
        hits = [h for h in hits if h.suffix.lower() in _SUFFIXES and h.is_file()]
        if not hits:
            problems.append(f"include '{pattern}': no .yml file matches")
        for hit in hits:
            real = hit.resolve()
            if not (inside(real, root) or inside(real, base)):
                problems.append(f"include '{pattern}': {hit.name} is a link out of the project")
            elif real != file:                         # `*.yml` next to the file finds the file itself
                files[real] = None
    if len(files) > MAX_INCLUDED:
        problems.append(f"include: {len(files)} files match, more than {MAX_INCLUDED}; use narrower patterns")
        return [], problems
    return list(files), problems
