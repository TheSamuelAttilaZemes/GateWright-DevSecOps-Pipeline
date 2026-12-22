# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Run history in SQLite (.gatewright/gatewright.db): list runs, load them back, and diff
findings between runs.

Tables:
  runs          one row per run; `data` holds the full RunResult as JSON
  issues        every JobError of every run (for queries and trends)
  gate_results  gate status per run and commit (used by gate `requires`); `partial` instead of `passed` when the
                result proves nothing about the commit (GateResult.partial)
  run_files     the pipeline file of runs made with `-f` (no row: the project's own pipeline.yml)

Order is by SQLite rowid (insertion order), never by timestamp: two runs can
start in the same second. If you change the schema, add a migration step in
`History.__init__` - users keep their database across upgrades.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .models import CACHED, FAILED, PASSED, REUSED, WARN, JobError, RunResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, pipeline TEXT, started TEXT, finished TEXT, status TEXT,
    commit_sha TEXT, branch TEXT, dirty INTEGER, profile TEXT, gates TEXT,
    duration REAL, artifact_dir TEXT, resumed_from TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS issues (
    run_id TEXT, job_id TEXT, gate TEXT, fingerprint TEXT, severity TEXT, category TEXT,
    file TEXT, line INTEGER, rule TEXT, human TEXT, suppressed INTEGER
);
CREATE INDEX IF NOT EXISTS issues_run ON issues(run_id);
CREATE TABLE IF NOT EXISTS gate_results (
    run_id TEXT, gate TEXT, status TEXT, commit_sha TEXT
);
CREATE TABLE IF NOT EXISTS run_files (run_id TEXT PRIMARY KEY, file TEXT NOT NULL);
"""


class History:
    """SQLite run history for one project."""
    def __init__(self, root: str):
        self.path = Path(root) / ".gatewright" / "gatewright.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._conn()) as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def save(self, run: RunResult) -> None:
        """Insert or replace a run (and its issues and gate results)."""
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM runs WHERE id=?", (run.run_id,))
            c.execute("DELETE FROM issues WHERE run_id=?", (run.run_id,))
            c.execute("DELETE FROM gate_results WHERE run_id=?", (run.run_id,))
            c.execute("DELETE FROM run_files WHERE run_id=?", (run.run_id,))
            if run.pipeline_file:
                c.execute("INSERT INTO run_files VALUES (?,?)", (run.run_id, run.pipeline_file))
            c.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                run.run_id, run.pipeline, run.started, run.finished, run.status, run.commit, run.branch,
                int(run.dirty), run.profile, ",".join(g.gate for g in run.gates), run.duration,
                run.artifact_dir, run.resumed_from, json.dumps(run.to_dict())))
            for g in run.gates:
                c.execute("INSERT INTO gate_results VALUES (?,?,?,?)", (
                    run.run_id, g.gate, "partial" if g.partial and g.status in (PASSED, WARN) else g.status, run.commit))
                for j in g.jobs:
                    for e in j.errors:
                        c.execute("INSERT INTO issues VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                            run.run_id, j.job_id, g.gate, e.fingerprint, e.severity, e.category,
                            e.file, e.line, e.rule, e.human, int(e.suppressed)))

    def list(self, limit: int = 20) -> list[sqlite3.Row]:
        """Most recent runs first (summary columns only)."""
        with closing(self._conn()) as c:
            return c.execute("SELECT id, started, status, commit_sha, branch, gates, duration, resumed_from, "
                             "COALESCE(f.file,'') AS pipeline_file "
                             "FROM runs LEFT JOIN run_files f ON f.run_id=runs.id ORDER BY runs.rowid DESC LIMIT ?", (limit,)).fetchall()

    def load(self, run_id: str | None = None, file: str | None = None) -> RunResult | None:
        """Load a full RunResult by id, id prefix, 'last'/'latest' or 'previous'. `file`: only runs of this
        pipeline file ("": the project's own), so `last` isn't a run of something else."""
        if run_id == "":        # an empty shell variable must not mean "the newest run"
            return None
        newest = run_id in (None, "last", "latest", "previous")
        prefix = "" if newest else str(run_id).replace("\\", r"\\").replace("%", r"\%").replace("_", r"\_")
        with closing(self._conn()) as c:
            row = c.execute("SELECT data FROM runs LEFT JOIN run_files f ON f.run_id=runs.id "
                            "WHERE id LIKE ? ESCAPE '\\' AND (? IS NULL OR COALESCE(f.file,'')=?) "
                            "ORDER BY id=? DESC, runs.rowid DESC LIMIT 1 OFFSET ?",
                            (prefix + "%", file, file, run_id, int(run_id == "previous"))).fetchone()
        return RunResult.from_dict(json.loads(row["data"])) if row else None

    def gate_passed(self, gate: str, commit: str, file: str = "", dirty: bool = False) -> str | None:
        """Most recent run id where `gate` of this pipeline file passed for `commit`. `dirty`: also with changes that
        were not committed; they prove nothing about the commit itself."""
        with closing(self._conn()) as c:
            row = c.execute(
                "SELECT g.run_id FROM gate_results g JOIN runs r ON r.id=g.run_id "
                "LEFT JOIN run_files f ON f.run_id=r.id "
                "WHERE g.gate=? AND g.commit_sha=? AND g.status IN ('passed','warn') AND COALESCE(f.file,'')=? AND (? OR r.dirty=0) "
                "ORDER BY r.rowid DESC LIMIT 1", (gate, commit, file, dirty)).fetchone()
        return row["run_id"] if row else None


def diff(old: RunResult, new: RunResult) -> dict[str, list[JobError]]:
    """Compare active (unsuppressed) issues by fingerprint. An issue is only `fixed` if its job looked again and
    didn't find it: a job that wasn't selected, was blocked or crashed says nothing, and an accepted one is still there."""
    def active(run):
        return {e.fingerprint: e for e in run.all_errors() if not e.suppressed and not e.is_infra}
    a, b = active(old), active(new)
    looked = {j.job_id for j in new.all_jobs() if j.status in (PASSED, WARN, FAILED, CACHED, REUSED)}
    there = {e.fingerprint for e in new.all_errors()}
    return {
        "new": [b[k] for k in b if k not in a],
        "fixed": [a[k] for k in a if k not in there and a[k].job_id in looked],
        "unchanged": [b[k] for k in b if k in a],
    }
