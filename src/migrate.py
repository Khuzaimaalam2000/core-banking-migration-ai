"""Run the migration SQL: legacy_bank.duckdb -> migrated.duckdb.

Each target table has one SELECT in data/migration_sql/<table>.sql. Tables load in
dependency order (customer, account, loan, transaction) into a database created from
the target schema, so NOT NULL and primary-key constraints are enforced on load.
After each load, schema-based quality checks run (allowed values, code formats,
foreign keys).

Run from the project root:
    python -m src.migrate
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import duckdb

from src.generate_legacy import target_ddl

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "target_schema.json"
LEGACY_DB = ROOT / "data" / "legacy_bank.duckdb"
MIGRATED_DB = ROOT / "data" / "migrated.duckdb"
SQL_DIR = ROOT / "data" / "migration_sql"

# target columns that must hold standard codes
CODE_FORMATS = {
    "nationality": r"^[A-Z]{2}$", "residence_country": r"^[A-Z]{2}$", "currency": r"^[A-Z]{3}$",
    "branch_code": r"^BR[0-9]{3}$", "phone": r"^\+[0-9]{11}$",
}


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text())


def connect_target(path: Path | None = None, legacy: Path = LEGACY_DB):
    """A fresh target database (on disk, or in memory if path is None) with legacy attached read-only."""
    if path:
        path.unlink(missing_ok=True)
    con = duckdb.connect(str(path) if path else ":memory:")
    con.execute(target_ddl(include_issues=False))
    con.execute(f"ATTACH '{legacy}' AS legacy (READ_ONLY)")
    return con


def clean_sql(sql: str) -> str:
    sql = re.sub(r"^\s*--.*$", "", sql, flags=re.MULTILINE).strip()
    return sql.rstrip(";").strip()


def load_table(con, table: str, sql: str, schema: dict) -> int:
    """Insert the SELECT's rows into the target table. Raises with a clear message on any problem."""
    sql = clean_sql(sql)
    expected = [c["name"] for c in schema["tables"][table]["columns"]]
    got = [d[0] for d in con.execute(f"SELECT * FROM ({sql}) LIMIT 0").description]
    missing, extra = [c for c in expected if c not in got], [c for c in got if c not in expected]
    if missing or extra:
        raise ValueError(f"Output columns don't match the target table. Missing: {missing}. Unexpected: {extra}.")
    before = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    con.execute(f'INSERT INTO "{table}" BY NAME SELECT * FROM ({sql})')
    return con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] - before


def quality_checks(con, table: str, schema: dict) -> list[str]:
    """Checks that use only the target schema (never the answer key)."""
    problems = []
    for c in schema["tables"][table]["columns"]:
        col = c["name"]
        if "allowed_values" in c:
            allowed = ", ".join(f"'{v}'" for v in c["allowed_values"])
            bad = con.execute(
                f'SELECT "{col}", COUNT(*) FROM "{table}" WHERE "{col}" NOT IN ({allowed}) GROUP BY 1 ORDER BY 2 DESC LIMIT 5'
            ).fetchall()
            if bad:
                problems.append(f"{table}.{col}: values outside allowed set {c['allowed_values']}: {bad}")
        if col in CODE_FORMATS:
            bad = con.execute(
                f'SELECT "{col}", COUNT(*) FROM "{table}" WHERE "{col}" IS NOT NULL '
                f"AND NOT regexp_full_match(\"{col}\", '{CODE_FORMATS[col]}') GROUP BY 1 ORDER BY 2 DESC LIMIT 5"
            ).fetchall()
            if bad:
                problems.append(f"{table}.{col}: values not matching format {CODE_FORMATS[col]}: {bad}")
        if "references" in c:
            ptable, pcol = c["references"].split(".")
            orphans, example = con.execute(
                f'SELECT COUNT(*), ANY_VALUE("{col}") FROM "{table}" '
                f'WHERE "{col}" NOT IN (SELECT "{pcol}" FROM "{ptable}")'
            ).fetchone()
            if orphans:
                problems.append(f"{table}.{col}: {orphans} rows reference a {ptable} that doesn't exist "
                                f"(e.g. {example!r}). Check the key format matches {ptable}.{pcol}.")
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sql-dir", type=Path, default=SQL_DIR)
    parser.add_argument("--out", type=Path, default=MIGRATED_DB)
    args = parser.parse_args()

    schema = load_schema()
    con = connect_target(args.out)
    all_problems = []
    for table in schema["tables"]:
        sql_file = args.sql_dir / f"{table}.sql"
        if not sql_file.exists():
            raise SystemExit(f"Missing {sql_file}. Run `python -m src.sqlgen` first.")
        loaded = load_table(con, table, sql_file.read_text(), schema)
        problems = quality_checks(con, table, schema)
        all_problems += problems
        print(f"{table:<12} {loaded:>7,} rows loaded" + ("" if problems else "   checks passed"))
        for p in problems:
            print(f"   ! {p}")
    con.close()
    print(f"\nMigrated database: {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}")
    print("Quality checks: " + ("all passed" if not all_problems else f"{len(all_problems)} problem(s)"))
    print("Next: python -m src.reconcile")


if __name__ == "__main__":
    main()
