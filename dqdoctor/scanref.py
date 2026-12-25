"""Use a bound LIMIT for first-N samples on every backend.

There is no ORDER BY, so the selected rows can vary. Samples are for
exploration only. Contract verification always uses the full scan.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ScanRef:
    """A FROM-clause fragment plus its bind parameters."""

    fragment: str
    params: list | None


def full_scan(qt: str) -> ScanRef:
    return ScanRef(fragment=qt, params=None)


def sampled_scan(con, qt: str, limit: int) -> ScanRef:
    if con.backend == "duckdb":
        fragment = "(SELECT * FROM " + qt + " LIMIT ?)"
    else:
        fragment = "(SELECT * FROM " + qt + " LIMIT :n) AS dq_sample"
    return ScanRef(fragment=fragment, params=[int(limit)])


def bind_one(con, scan: ScanRef):
    """Parameter container for a scan fragment on this backend."""
    if scan.params is None:
        return None
    if con.backend == "duckdb":
        return scan.params
    return {"n": scan.params[0]}
