"""Profile every column of the legacy database.

The profile is what the LLM sees instead of raw data: data type, null rate,
distinct count, the most common values, a few samples, and value *patterns*
(digits -> 9, letters -> A/a), which make formats like dates easy to spot.

Run from the project root:
    python -m src.profiler
Writes data/legacy_profile.json and prints a summary.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
LEGACY_DB = ROOT / "data" / "legacy_bank.duckdb"
PROFILE_PATH = ROOT / "data" / "legacy_profile.json"


def value_pattern(value: str) -> str:
    """'14-DEC-2019' -> '99-AAA-9999', 'Smith, Jo' -> 'Aaaaa, Aa'."""
    p = re.sub(r"[0-9]", "9", value)
    p = re.sub(r"[A-Z]", "A", p)
    return re.sub(r"[a-z]", "a", p)


def collapse(pattern: str) -> str:
    """Shorten letter runs so name-like values share a pattern: 'Aaaaa Aaaa' -> 'Aa+ Aa+',
    'SMITH, JOHN' -> 'A+, A+'. Short uppercase runs (codes like 'US', 'USD') are kept."""
    pattern = re.sub(r"a{2,}", "a+", pattern)
    return re.sub(r"A{4,}", "A+", pattern)


def profile_column(con, table: str, column: str, dtype: str, row_count: int) -> dict:
    nulls, distinct = con.execute(
        f'SELECT COUNT(*) FILTER (WHERE "{column}" IS NULL), COUNT(DISTINCT "{column}") FROM "{table}"'
    ).fetchone()
    top = con.execute(
        f'SELECT CAST("{column}" AS VARCHAR) v, COUNT(*) n FROM "{table}" WHERE "{column}" IS NOT NULL '
        f'GROUP BY 1 ORDER BY n DESC, v LIMIT 8'
    ).fetchall()
    sample = [r[0] for r in con.execute(
        f'SELECT CAST("{column}" AS VARCHAR) FROM "{table}" WHERE "{column}" IS NOT NULL '
        f'USING SAMPLE 400 ROWS (reservoir, 7)'
    ).fetchall()]

    patterns = Counter(collapse(value_pattern(v)) for v in sample)
    info = {
        "table": table,
        "column": column,
        "data_type": dtype,
        "row_count": row_count,
        "null_pct": round(100 * nulls / row_count, 1) if row_count else 0.0,
        "distinct_count": distinct,
        "top_values": [{"value": v, "count": n} for v, n in top],
        "sample_values": sample[:6],
        "patterns": [{"pattern": p, "share_pct": round(100 * n / len(sample), 1)}
                     for p, n in patterns.most_common(5)] if sample else [],
    }
    if sample:
        lengths = [len(v) for v in sample]
        info["length_min"], info["length_max"] = min(lengths), max(lengths)
        info["has_padding"] = any(v != v.strip() for v in sample)
    if dtype.startswith(("BIGINT", "INTEGER", "DECIMAL", "DOUBLE")):
        lo, hi = con.execute(f'SELECT MIN("{column}"), MAX("{column}") FROM "{table}"').fetchone()
        info["min"], info["max"] = str(lo), str(hi)
    return info


def build_profile(db_path: Path = LEGACY_DB) -> dict:
    con = duckdb.connect(str(db_path), read_only=True)
    profile = {}
    for (table,) in con.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall():
        row_count = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = ? ORDER BY ordinal_position", [table]
        ).fetchall()
        profile[table] = {
            "row_count": row_count,
            "columns": [profile_column(con, table, c, t, row_count) for c, t in cols],
        }
    con.close()
    return profile


def main() -> None:
    profile = build_profile()
    PROFILE_PATH.write_text(json.dumps(profile, indent=2))
    for table, spec in profile.items():
        print(f"\n{table}  ({spec['row_count']:,} rows)")
        for c in spec["columns"]:
            top_pattern = c["patterns"][0]["pattern"] if c["patterns"] else "-"
            examples = ", ".join(c["sample_values"][:3])
            print(f"  {c['column']:<14} {c['data_type']:<14} nulls {c['null_pct']:>5}%  "
                  f"distinct {c['distinct_count']:>6}  pattern {top_pattern:<14} e.g. {examples[:48]}")
    print(f"\nSaved full profile to {PROFILE_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
