# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Baselines and suppressions: accept known findings with a reason and an
expiry date, so old issues don't block new work - but don't get forgotten.

.gatewright/baseline.yml:
    suppressions:
      - fingerprint: 3f2a9c...        # exact match (from `gatewright show`)
        reason: "Test fixture, not a real password"
        expires: 2027-01-31
        owner: alice
      - rule: B101                    # or match by rule (+ optional file glob)
        file: "tests/*"
        reason: "asserts are fine in tests"
        expires: 2027-06-30
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from .config import load_yaml_text
from .models import JobError, RunResult

MAX_BASELINE = 64 * 1024 * 1024     # characters: `baseline create` writes it, and a big project has many findings


@dataclass
class Suppression:
    """One accepted finding: matched by fingerprint, or by rule (+ file glob, + job)."""
    reason: str
    expires: date | None
    fingerprint: str | None = None
    rule: str | None = None
    file: str | None = None
    job: str | None = None
    owner: str = ""

    def expired(self, today: date | None = None) -> bool:
        """True once the expiry date has passed - the finding is active again."""
        return bool(self.expires and self.expires < (today or date.today()))

    def matches(self, e: JobError) -> bool:
        """Does this suppression cover the error?"""
        if self.fingerprint:
            return self.fingerprint == e.fingerprint
        if not self.rule or self.rule != e.rule:
            return False
        if self.file and not fnmatch.fnmatch(e.file or "", self.file):
            return False
        if self.job and self.job != e.job_id:
            return False
        return True


def _entry(s: Any) -> Suppression | str:
    """An entry of baseline.yml, or what is wrong with it. A wrong entry accepts nothing: it must not hide a finding for
    longer than somebody meant it to."""
    if not isinstance(s, dict):
        return "must be a mapping (key: value)"
    if not s.get("reason"):
        return "a `reason` is required"
    if not (s.get("fingerprint") or s.get("rule")):
        return "needs `fingerprint` or `rule`"
    exp = s.get("expires")
    try:
        day = exp if exp is None or type(exp) is date else date.fromisoformat(str(exp)[:10])      # a time is allowed after it
    except ValueError:
        return f"bad date {exp!r}, use YYYY-MM-DD"
    text = {k: str(s[k]) for k in ("fingerprint", "rule", "file", "job") if s.get(k)}             # YAML reads 123 as a number
    return Suppression(reason=str(s["reason"]), expires=day, owner=str(s.get("owner") or ""), **text)


class Baseline:
    """All suppressions from .gatewright/baseline.yml. Invalid entries are skipped with a warning."""
    def __init__(self, root: str):
        self.path = Path(root) / ".gatewright" / "baseline.yml"
        self.items: list[Suppression] = []
        self.warnings: list[str] = []
        self.expired_hits: list[tuple[Suppression, JobError]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = load_yaml_text(self.path.read_text(encoding="utf-8"), MAX_BASELINE) or {}
        except Exception as e:  # yaml.YAMLError and friends: a broken baseline must not stop the pipeline
            self.warnings.append(f"baseline.yml could not be read ({e}); no suppressions applied")
            return
        entries = data.get("suppressions", []) if isinstance(data, dict) else None
        if not isinstance(entries, list):
            if entries is not None or not isinstance(data, dict):
                self.warnings.append("baseline.yml: expected `suppressions:` with a list of entries; ignored")
            return
        for i, s in enumerate(entries):
            item = _entry(s)
            if isinstance(item, str):
                self.warnings.append(f"baseline.yml suppressions[{i}]: {item}; entry ignored")
            else:
                self.items.append(item)

    def active(self) -> str:
        """The suppressions that are valid now, as text: a cached result is only good for the same ones."""
        return "\n".join(repr(s) for s in self.items if not s.expired())

    def apply(self, e: JobError) -> None:
        """Mark the error suppressed if a valid suppression matches. Infra errors
        are never suppressed. Expired matches are recorded so the run can warn.
        """
        if e.is_infra:
            return  # never suppress infrastructure problems
        hits = [s for s in self.items if s.matches(e)]
        valid = next((s for s in hits if not s.expired()), None)
        if valid:
            e.suppressed = True
            e.suppression_reason = valid.reason + (f" (expires {valid.expires})" if valid.expires else "")
        elif hits:
            self.expired_hits.append((hits[-1], e))
            e.suppression_reason = f"suppression expired on {hits[-1].expires} ({hits[-1].reason})"

    @staticmethod
    def write_from_run(root: str, run: RunResult, days: int, reason: str) -> tuple[Path, int]:
        """Add every active finding of `run` to baseline.yml with an expiry date.
        Returns (path, number added). Existing entries are kept, except expired ones for the same finding.
        Raises ValueError if the file can't be read: it is not overwritten then.
        """
        path = Path(root) / ".gatewright" / "baseline.yml"
        try:
            data = load_yaml_text(path.read_text(encoding="utf-8"), MAX_BASELINE) if path.exists() else None
        except (yaml.YAMLError, OSError, UnicodeDecodeError) as bad:
            raise ValueError(f"{path} could not be read ({bad}); repair it first.") from None
        data = {} if data is None else data
        items = (data.get("suppressions") or []) if isinstance(data, dict) else None
        if not isinstance(items, list) or not all(isinstance(s, dict) for s in items):
            raise ValueError(f"{path} should have `suppressions:` with a list of entries; repair it first.")
        entries = [(s, _entry(s)) for s in items]
        known = {i.fingerprint for _, i in entries if isinstance(i, Suppression) and not i.expired()}
        try:
            expires = (date.today() + timedelta(days=days)).isoformat()
        except OverflowError:
            raise ValueError(f"--days {days} is out of range.") from None
        new: dict[str, dict] = {}
        for e in run.all_errors():
            if not (e.is_infra or e.suppressed or e.fingerprint in known):
                new[e.fingerprint] = {"fingerprint": e.fingerprint, "rule": e.rule, "file": e.file, "job": e.job_id,
                                      "reason": reason, "expires": expires, "note": e.human[:120]}
        data["suppressions"] = [s for s, _ in entries if str(s.get("fingerprint")) not in new] + [*new.values()]
        path.write_text("# Accepted findings. Each needs a reason and should expire.\n" +
                        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return path, len(new)
