"""Unit tests for Benjamini-Hochberg FDR multiple-testing correction (#6)."""

from __future__ import annotations

import math
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from api.utils.multiple_testing import (  # noqa: E402
    apply_fdr_to_sqlite_scores,
    benjamini_hochberg_adjust,
)


def test_bh_empty_and_single():
    assert benjamini_hochberg_adjust([]) == []
    assert benjamini_hochberg_adjust([0.03]) == [pytest.approx(0.03)]
    assert benjamini_hochberg_adjust([None]) == [None]


def test_bh_step_up_adjustment_and_order_preservation():
    # Unsorted p-values: sorted are [0.001, 0.02, 0.04, 0.5] with m=4
    # raw m*p/rank: [0.004, 0.04, 0.053333..., 0.5]
    pvals = [0.04, 0.001, 0.5, 0.02]
    qvals = benjamini_hochberg_adjust(pvals)
    assert qvals[1] == pytest.approx(0.004)
    assert qvals[3] == pytest.approx(0.04)
    assert qvals[0] == pytest.approx(4 * 0.04 / 3)
    assert qvals[2] == pytest.approx(0.5)


def test_bh_enforces_monotonic_cumulative_min_from_right():
    # sorted: [0.01, 0.04, 0.041] m=3 -> raw [0.03, 0.06, 0.041]
    # BH adjusts 0.04 down to 0.041
    qvals = benjamini_hochberg_adjust([0.01, 0.04, 0.041])
    assert qvals == [
        pytest.approx(0.03),
        pytest.approx(0.041),
        pytest.approx(0.041),
    ]


def test_bh_excludes_none_and_nan_from_m():
    qvals = benjamini_hochberg_adjust([None, 0.02, math.nan, 0.04])
    assert qvals[0] is None
    assert qvals[2] is None
    # m = 2 valid tests -> [0.04, 0.04]
    assert qvals[1] == pytest.approx(0.04)
    assert qvals[3] == pytest.approx(0.04)


def test_bh_rejects_out_of_range_pvalues():
    with pytest.raises(ValueError, match=r"\[0, 1\]"):
        benjamini_hochberg_adjust([-0.01, 0.2])
    with pytest.raises(ValueError, match=r"\[0, 1\]"):
        benjamini_hochberg_adjust([0.1, 1.05])


def test_apply_fdr_to_sqlite_scores_migrates_legacy_table_and_groups_families(tmp_path):
    db_file = tmp_path / "scores.db"
    with sqlite3.connect(db_file) as conn:
        # Legacy schema without fdr_qvalue / fdr_pass
        conn.execute(
            """
            CREATE TABLE cointegration_scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset1_symbol TEXT NOT NULL,
                asset2_symbol TEXT NOT NULL,
                test_date TEXT NOT NULL,
                granularity TEXT NOT NULL,
                overall_score REAL,
                eg_is_cointegrated INTEGER,
                eg_pvalue REAL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO cointegration_scores
                (asset1_symbol, asset2_symbol, test_date, granularity, overall_score, eg_is_cointegrated, eg_pvalue)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                # Family 1: 2026-12-24 / daily (m=3)
                ("AAA", "BBB", "2026-12-24", "daily", 90.0, 1, 0.005),
                ("CCC", "DDD", "2026-12-24", "daily", 80.0, 1, 0.04),
                ("EEE", "FFF", "2026-12-24", "daily", 65.0, 0, 0.40),
                # Family 2: 2026-12-24 / hourly (m=1)
                ("AAA", "BBB", "2026-12-24", "hourly", 75.0, 1, 0.04),
            ],
        )
        conn.commit()

    updated = apply_fdr_to_sqlite_scores(str(db_file), alpha=0.05)
    assert updated == 4

    with sqlite3.connect(db_file) as conn:
        rows = {
            (r[0], r[1]): (r[2], r[3])
            for r in conn.execute(
                "SELECT asset1_symbol, granularity, fdr_qvalue, fdr_pass FROM cointegration_scores"
            ).fetchall()
        }

    # Family 1: AAA q=0.015 (pass), CCC q=0.06 (fail FDR despite raw p=0.04 < 0.05!), EEE q=0.40 (fail)
    assert rows[("AAA", "daily")][0] == pytest.approx(0.015)
    assert rows[("AAA", "daily")][1] == 1
    assert rows[("CCC", "daily")][0] == pytest.approx(0.06)
    assert rows[("CCC", "daily")][1] == 0
    assert rows[("EEE", "daily")][0] == pytest.approx(0.40)
    assert rows[("EEE", "daily")][1] == 0

    # Family 2 (isolated hourly family, m=1): q=0.04 (pass)
    assert rows[("AAA", "hourly")][0] == pytest.approx(0.04)
    assert rows[("AAA", "hourly")][1] == 1
