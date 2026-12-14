"""Have Claude turn the approved mappings into DuckDB migration SQL, and test it.

For each target table (parents first), Claude gets the mapping rules, the target
definition, the full list of legacy code values for low-cardinality columns, and the
migration policy. It writes one SELECT. The SELECT is then actually run against the
legacy data and loaded into a scratch copy of the target schema. If it errors, breaks
a constraint, or fails a schema-based quality check, the error goes back to Claude
to fix (up to 4 attempts). The answer key is never used here.

Run from the project root:
    python -m src.sqlgen                    # all tables
    python -m src.sqlgen --tables loan      # regenerate one (its parents must exist)
Writes data/migration_sql/<table>.sql
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import duckdb
from dotenv import load_dotenv

from src.migrate import LEGACY_DB, SQL_DIR, connect_target, load_schema, load_table, quality_checks
from src.review import approved_tables, load_proposals, pending_reviews

ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = ROOT / "data" / "legacy_profile.json"
DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_ATTEMPTS = 4
INVENTORY_MAX_DISTINCT = 60

MIGRATION_POLICY = """\
- Customers: a duplicate is the same person re-keyed under another customer number:
  identical name, date of birth and email text after trimming and upper-casing
  (two NULLs count as equal). Migrate only the lowest CUST_NO in each group.
- Accounts and loans: migrate only rows whose customer exists in the target `customer` table.
- Transactions: migrate only rows whose account exists in the target `account` table.
- Do not drop rows for any other reason, and never invent rows."""

SYSTEM_PROMPT = f"""You are a data engineer writing DuckDB SQL for a core banking migration.

Write ONE SELECT statement that produces the target table from the legacy data.
- Legacy tables live in the schema `legacy`, e.g. legacy.CUSTMAST.
- Target tables already migrated (parents) can be referenced by name, e.g. customer, account.
- Output exactly the target columns, with exactly those names, cast to the target types.
- Implement the approved mapping rules faithfully. Where a rule lists code values,
  make the lookup complete using the value inventory: every value in the inventory
  must map to a valid target value.
- Apply the migration policy below.
- DuckDB dialect only, no user-defined functions. Useful functions: try_strptime(text,
  [list of formats]), regexp_replace, regexp_extract, string_split, list_transform,
  upper/lower/trim, lpad, date + INTERVAL (n) MONTH. DuckDB has no initcap().
- Return the query in a single ```sql code block, then at most three short lines of notes.

Migration policy:
{MIGRATION_POLICY}"""


def value_inventory(con, table_mappings: dict, profile: dict) -> str:
    """Every distinct value (with counts) of low-cardinality source columns used by this table."""
    distinct = {f'{t}.{c["column"]}': c["distinct_count"] for t, spec in profile.items() for c in spec["columns"]}
    lines = []
    sources = sorted({s.strip() for m in table_mappings["mappings"] for s in m["source_columns"]})
    for src in sources:
        if distinct.get(src, 10**9) > INVENTORY_MAX_DISTINCT:
            continue
        t, c = src.split(".")
        vals = con.execute(
            f'SELECT "{c}", COUNT(*) FROM legacy."{t}" GROUP BY 1 ORDER BY 2 DESC').fetchall()
        lines.append(f"{src}: " + ", ".join(f"{v!r}={n}" for v, n in vals))
    return "\n".join(lines) or "(no low-cardinality source columns)"


def parent_key_examples(con, schema: dict, table: str) -> str:
    lines = []
    for c in schema["tables"][table]["columns"]:
        if "references" in c:
            ptable, pcol = c["references"].split(".")
            vals = [r[0] for r in con.execute(f'SELECT "{pcol}" FROM "{ptable}" LIMIT 3').fetchall()]
            lines.append(f"- {table}.{c['name']} must match {c['references']}, whose values look like {vals}")
    return "\n".join(lines)


def build_prompt(table: str, schema: dict, table_mappings: dict, inventory: str, parents: str) -> str:
    mappings = [{k: m[k] for k in ("target_column", "source_columns", "transform_type", "rule", "risks")}
                | ({"note": "rule written by a human reviewer; follow it exactly"}
                   if m.get("review_status") == "edited" else {})
                for m in table_mappings["mappings"]]
    return (
        f"Write the migration SELECT for target table `{table}` "
        f"(primary source: legacy.{table_mappings['source_table']}).\n\n"
        f"## Target conventions\n{json.dumps(schema['conventions'], indent=2)}\n\n"
        f"## Target table definition\n{json.dumps(schema['tables'][table], indent=2)}\n\n"
        f"## Approved mapping rules\n{json.dumps(mappings, indent=2)}\n\n"
        f"## Value inventory (all distinct values with row counts)\n{inventory}\n\n"
        + (f"## Foreign keys\n{parents}\n\n" if parents else "")
    )


def extract_sql(text: str) -> str:
    blocks = re.findall(r"```sql\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if not blocks:
        raise ValueError("No ```sql code block found in the response.")
    return blocks[-1].strip()


def test_sql(schema: dict, table: str, sql: str, sql_dir: Path) -> tuple[int, list[str]]:
    """Load parents from their saved SQL, then this table, into an in-memory target. Returns (rows, problems)."""
    con = connect_target(None)
    try:
        for parent in schema["tables"]:
            if parent == table:
                break
            load_table(con, parent, (sql_dir / f"{parent}.sql").read_text(), schema)
        rows = load_table(con, table, sql, schema)
        return rows, quality_checks(con, table, schema)
    finally:
        con.close()


def generate_table(client, model: str, schema: dict, table: str, table_mappings: dict,
                   profile: dict, sql_dir: Path) -> dict:
    con = connect_target(None)
    for parent in schema["tables"]:  # parents loaded so the prompt can show real key examples
        if parent == table:
            break
        load_table(con, parent, (sql_dir / f"{parent}.sql").read_text(), schema)
    prompt = build_prompt(table, schema, table_mappings, value_inventory(con, table_mappings, profile),
                          parent_key_examples(con, schema, table))
    legacy_rows = con.execute(f'SELECT COUNT(*) FROM legacy."{table_mappings["source_table"]}"').fetchone()[0]
    con.close()

    messages = [{"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    history = []
    sql, rows, problems = "", 0, ["not attempted"]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        resp = client.messages.create(model=model, max_tokens=16000, system=SYSTEM_PROMPT, messages=messages)
        usage["input_tokens"] += resp.usage.input_tokens
        usage["output_tokens"] += resp.usage.output_tokens
        text = "".join(b.text for b in resp.content if b.type == "text")
        try:
            sql = extract_sql(text)
            rows, problems = test_sql(schema, table, sql, sql_dir)
        except Exception as e:  # SQL errors, constraint violations, wrong columns
            rows, problems = 0, [f"{type(e).__name__}: {str(e)[:1200]}"]
        history.append({"attempt": attempt, "problems": problems, "rows": rows})
        if not problems:
            print(f"  attempt {attempt}: OK, {rows:,} of {legacy_rows:,} legacy rows migrated")
            break
        print(f"  attempt {attempt}: {len(problems)} problem(s): {problems[0][:150]}")
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": "Running your query produced these problems:\n- "
                      + "\n- ".join(problems) + "\n\nFix them and return the full corrected query."}]

    header = (f"-- Target table: {table}\n-- Generated by {model} on "
              f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} after {len(history)} attempt(s)\n"
              f"-- Rows: {rows:,} migrated of {legacy_rows:,} legacy rows\n")
    if problems:
        header += "-- WARNING: failed validation: " + " | ".join(p[:200] for p in problems) + "\n"
    (sql_dir / f"{table}.sql").write_text(header + sql.strip() + "\n")
    return {"table": table, "attempts": history, "ok": not problems, "usage": usage}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tables", nargs="*", help="Target tables to generate (default: all)")
    parser.add_argument("--model", default=os.getenv("SQLGEN_MODEL", DEFAULT_MODEL))
    parser.add_argument("--sql-dir", type=Path, default=SQL_DIR)
    parser.add_argument("--allow-unreviewed", action="store_true",
                        help="Generate SQL even if flagged mappings have not been reviewed (not recommended)")
    args = parser.parse_args()

    if not load_proposals():
        raise SystemExit("No proposed mappings. Run `python -m src.mapper` first.")
    pending = pending_reviews()
    if pending and not args.allow_unreviewed:
        raise SystemExit(
            f"{len(pending)} mapping(s) need a reviewer decision before SQL can be generated:\n  "
            + "\n  ".join(pending)
            + "\nReview them in the app (streamlit run app.py), or pass --allow-unreviewed.")
    if pending:
        print(f"WARNING: generating SQL with {len(pending)} unreviewed mapping(s): {', '.join(pending)}")

    load_dotenv(ROOT / ".env")
    from anthropic import Anthropic
    client = Anthropic()

    schema = load_schema()
    mappings = approved_tables()
    profile = json.loads(PROFILE_PATH.read_text())
    args.sql_dir.mkdir(parents=True, exist_ok=True)

    log = []
    for table in schema["tables"]:
        if args.tables and table not in args.tables:
            continue
        print(f"Generating SQL for {table}...")
        log.append(generate_table(client, args.model, schema, table, mappings[table], profile, args.sql_dir))
        if not log[-1]["ok"]:
            print(f"  Could not produce valid SQL for {table}; stopping so child tables aren't built on it.")
            break

    (args.sql_dir / "generation_log.json").write_text(json.dumps(log, indent=2))
    tokens = {k: sum(r["usage"][k] for r in log) for k in ("input_tokens", "output_tokens")}
    print(f"\nTokens: {tokens['input_tokens']:,} in / {tokens['output_tokens']:,} out")
    print(f"SQL saved in {args.sql_dir.relative_to(ROOT)}. Next: python -m src.migrate")


if __name__ == "__main__":
    main()
