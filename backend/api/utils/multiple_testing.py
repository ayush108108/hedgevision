"""Benjamini-Hochberg false-discovery-rate (FDR-BH) control for pair screening.

When screening many asset pairs simultaneously for cointegration, raw p-values
understate the false-positive rate. This module adjusts a family of Engle-Granger
p-values using the Benjamini-Hochberg step-up procedure and persists
``fdr_qvalue`` / ``fdr_pass`` back into the SQLite ``cointegration_scores`` table.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Iterable, List, Optional, Sequence


def benjamini_hochberg_adjust(pvalues: Sequence[Optional[float]]) -> List[Optional[float]]:
    """Return BH-adjusted q-values in input order.

    ``None`` and non-finite entries are preserved as ``None`` and excluded from
    the effective hypothesis count ``m``. Finite p-values must lie in ``[0, 1]``.
    """
    if not pvalues:
        return []

    indexed_valid: List[tuple[int, float]] = []
    for idx, value in enumerate(pvalues):
        if value is None:
            continue
        fval = float(value)
        if not math.isfinite(fval):
            continue
        if fval < 0.0 or fval > 1.0:
            raise ValueError(f"finite p-values must lie in [0, 1], got {fval!r}")
        indexed_valid.append((idx, fval))

    result: List[Optional[float]] = [None] * len(pvalues)
    m = len(indexed_valid)
    if m == 0:
        return result

    # Sort ascending by raw p-value (stable on ties via original index).
    indexed_valid.sort(key=lambda pair: (pair[1], pair[0]))

    raw = [m * pval / rank for rank, (_, pval) in enumerate(indexed_valid, start=1)]
    adjusted = [0.0] * m
    running_min = 1.0
    for pos in range(m - 1, -1, -1):
        running_min = min(running_min, raw[pos])
        adjusted[pos] = max(0.0, min(1.0, running_min))

    for pos, (orig_idx, _) in enumerate(indexed_valid):
        result[orig_idx] = adjusted[pos]

    return result


def ensure_fdr_columns(conn: sqlite3.Connection) -> None:
    """Add ``fdr_qvalue`` and ``fdr_pass`` columns to ``cointegration_scores`` if absent."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(cointegration_scores)").fetchall()}
    if not cols:
        return
    if "fdr_qvalue" not in cols:
        conn.execute("ALTER TABLE cointegration_scores ADD COLUMN fdr_qvalue REAL")
    if "fdr_pass" not in cols:
        conn.execute("ALTER TABLE cointegration_scores ADD COLUMN fdr_pass INTEGER")


def apply_fdr_to_sqlite_scores(
    db_path: str,
    *,
    test_date: Optional[str] = None,
    granularity: Optional[str] = None,
    alpha: float = 0.05,
) -> int:
    """Recompute BH-adjusted ``fdr_qvalue`` and ``fdr_pass`` for SQLite score families.

    Families are grouped by ``(test_date, granularity)``. If ``test_date`` and/or
    ``granularity`` are provided, only matching families are updated.

    Returns the number of rows updated.
    """
    if not 0.0 <= alpha <= 1.0:
        raise ValueError(f"alpha must lie in [0, 1], got {alpha!r}")

    with sqlite3.connect(db_path, timeout=5.0) as conn:
        ensure_fdr_columns(conn)

        clauses: List[str] = []
        params: List[str] = []
        if test_date is not None:
            clauses.append("test_date = ?")
            params.append(test_date)
        if granularity is not None:
            clauses.append("granularity = ?")
            params.append(granularity)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        families: Iterable[tuple[str, str]] = conn.execute(
            f"SELECT DISTINCT test_date, granularity FROM cointegration_scores {where_sql}",
            params,
        ).fetchall()

        updated = 0
        for fam_date, fam_gran in families:
            rows = conn.execute(
                """
                SELECT id, eg_pvalue
                FROM cointegration_scores
                WHERE test_date = ? AND granularity = ?
                ORDER BY id ASC
                """,
                (fam_date, fam_gran),
            ).fetchall()
            if not rows:
                continue

            row_ids = [r[0] for r in rows]
            pvalues = [r[1] for r in rows]
            qvalues = benjamini_hochberg_adjust(pvalues)

            updates = [
                (qval, (1 if qval <= alpha else 0) if qval is not None else None, rid)
                for rid, qval in zip(row_ids, qvalues)
            ]
            conn.executemany(
                "UPDATE cointegration_scores SET fdr_qvalue = ?, fdr_pass = ? WHERE id = ?",
                updates,
            )
            updated += len(updates)

        conn.commit()
        return updated
