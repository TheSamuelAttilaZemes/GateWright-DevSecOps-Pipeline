# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Job result caching: skip a job when its definition, tool version and input
files are identical to a previous passing run.

The cache key is a SHA-256 over: the job definition (every field), the tool's
`--version` output, and the content of every project file matching the job's
`inputs:` globs (default: all files, minus IGNORED_DIRS; a pattern that names such a folder
looks into it), and the accepted findings in baseline.yml. Only PASSED/WARN
results are stored (.gatewright/cache/<job>.json); failures always re-run.
Container jobs (`image:`) are never cached, because the image can change
without its name changing. A hit also needs the files of the run it comes from
(artifacts.restore). Untrusted commits have a cache of their own (cache/untrusted): a
pull request must not be able to leave results that your own commits then use.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
from pathlib import Path

from .models import Job, JobResult

IGNORED_DIRS = {".git", ".gatewright", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache",
                ".pytest_cache", ".ruff_cache", "dist", "build", ".tox"}


FORMAT = b"2"       # change it when older results must not be used any more (2: 0.7.5, some of them were wrong)


def project_files(root: str, include: frozenset[str] = frozenset()) -> list[str]:
    """All project files (sorted, '/'-separated), skipping IGNORED_DIRS except those in `include`."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d in include or d not in IGNORED_DIRS and not d.endswith(".egg-info"))
        for f in sorted(filenames):
            out.append(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/"))
    return out


@functools.lru_cache(maxsize=512)
def _pattern(pattern: str) -> tuple[re.Pattern[str], frozenset[str]]:
    """(what matches an `inputs:` pattern, the ignored folders it names). `*` also matches `/`, `**/` any number of
    folders or none, and a folder stands for everything in it."""
    text = pattern.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    out, i = "", 0
    while i < len(text):
        if text.startswith("**/", i) and (i == 0 or text[i - 1] == "/"):
            out, i = out + "(?:.*/)?", i + 3
        elif text[i] == "[" and (end := text.find("]", i + 2)) > 0:
            chars = text[i + 1:end].replace("\\", r"\\").replace("[", r"\[")
            out, i = out + f"[{'^' + chars[1:] if chars[0] == '!' else chars}]", end + 1
        else:
            out, i = out + {"*": ".*", "?": "."}.get(text[i], re.escape(text[i])), i + 1
    named = {d for d in text.split("/") if d in IGNORED_DIRS or d.endswith(".egg-info")} - {".git", ".gatewright"}
    return re.compile(rf"(?s:{out})(?:/.*)?\Z", 0 if os.name != "nt" else re.IGNORECASE), frozenset(named)


class Cache:
    """Per-project job result cache in .gatewright/cache/."""
    def __init__(self, root: str, cache_dir: Path | None = None):
        self.root = root
        self.dir = Path(cache_dir) if cache_dir else Path(root) / ".gatewright" / "cache"
        self._files: dict[frozenset[str], list[str]] = {}
        self._hashes: dict[str, str] = {}

    def _matching(self, pattern: str) -> set[str]:
        rx, named = _pattern(pattern)
        if named not in self._files:
            self._files[named] = project_files(self.root, named)
        return {f for f in self._files[named] if rx.match(f)}

    def _file_hash(self, rel: str) -> str:
        if rel not in self._hashes:
            h = hashlib.sha256()
            try:
                with open(os.path.join(self.root, rel), "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 16), b""):
                        h.update(chunk)
            except OSError:
                h.update(b"<unreadable>")
            self._hashes[rel] = h.hexdigest()
        return self._hashes[rel]

    def key(self, job: Job, tool_version: str, extra: str = "") -> str:
        """Cache key for a job (see module docstring for what goes in)."""
        patterns = job.inputs or ["**"]
        files = sorted(set().union(*(self._matching(p) for p in patterns)))
        h = hashlib.sha256(FORMAT)
        h.update(job.definition_hash().encode())
        h.update(tool_version.encode())
        h.update(extra.encode())
        for f in files:
            h.update(f.encode())
            h.update(self._file_hash(f).encode())
        return h.hexdigest()

    def get(self, job: Job, key: str) -> JobResult | None:
        """Cached result if the key matches, else None."""
        path = self.dir / f"{job.id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("key") != key:
                return None
            return JobResult.from_dict(data["result"])
        except (OSError, ValueError, KeyError, TypeError):  # corrupt/foreign cache file = cache miss
            return None

    def put(self, job: Job, key: str, result: JobResult) -> None:
        """Store a result (only passed/warn results are cached)."""
        if result.status not in ("passed", "warn"):
            return  # never cache skipped/failed results
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{job.id}.json").write_text(json.dumps({"key": key, "result": result.to_dict()}), encoding="utf-8")

    def clear(self) -> int:
        """Delete all cached results; returns how many were removed."""
        n = 0
        if self.dir.exists():
            for f in self.dir.rglob("*.json"):
                f.unlink()
                n += 1
        return n
