"""Propose legacy -> target column mappings with Claude, as a small evidence-gathering agent.

For each target table (parents first), Claude receives the target table definition,
the target conventions, the key formats already decided for parent tables, and the
legacy *profile*. It can then run a limited number of read-only SQL queries against
the legacy database to test its assumptions (for example, cross-tabulating a code
column against a description column) before submitting a structured mapping for
every target column: sources, transformation rule, confidence, reasoning and risks.
Every query and result is saved as an evidence trail. Low-confidence mappings are
flagged for human review.

Run from the project root:
    python -m src.mapper                       # all four tables, with evidence queries
    python -m src.mapper --tables customer     # just one
    python -m src.mapper --no-queries          # profile only (the original approach)
    python -m src.mapper --dry-run             # build prompts, no API call
Writes data/proposed_mappings.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import duckdb
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "target_schema.json"
PROFILE_PATH = ROOT / "data" / "legacy_profile.json"
LEGACY_DB = ROOT / "data" / "legacy_bank.duckdb"
OUTPUT_PATH = ROOT / "data" / "proposed_mappings.json"
DEFAULT_MODEL = "claude-sonnet-5-5"
REVIEW_THRESHOLD = 0.8  # mappings below this confidence go to a human reviewer
QUERY_BUDGET = 8        # evidence queries allowed per target table
ROW_LIMIT = 30          # rows returned per evidence query

TRANSFORM_TYPES = {
    "direct": "copy the value unchanged",
    "cast": "change data type only (e.g. integer to text)",
    "format": "build the value from a template, e.g. add a prefix or zero-padding",
    "normalize": "clean up the value: trim, change case, strip characters",
    "parse_date": "convert text or integer dates into a DATE",
    "code_lookup": "translate legacy codes or spellings into target codes",
    "unit_conversion": "rescale a number, e.g. cents to dollars or fraction to percent",
    "split_name": "split one name field into parts",
    "derived": "computed from one or more columns with logic or arithmetic",
}
TransformType = Literal[tuple(TRANSFORM_TYPES)]  # type: ignore[valid-type]


class ColumnMapping(BaseModel):
    target_column: str = Field(description="Target column name, exactly as in the target table")
    source_columns: list[str] = Field(description="Legacy columns used, written TABLE.COLUMN. Empty only if no source exists.")
    transform_type: TransformType = Field(description="The kind of transformation needed")
    rule: str = Field(description="Precise, implementable rule covering every value variant or format seen in the data")
    confidence: float = Field(ge=0, le=1, description="Calibrated probability that this mapping and rule are correct")
    reasoning: str = Field(description="One or two sentences citing the evidence (profile statistics or query results)")
    risks: list[str] = Field(default_factory=list, description="Data quality issues a reviewer should know about")


class TableMapping(BaseModel):
    target_table: str
    source_table: str = Field(description="The legacy table that primarily feeds this target table")
    mappings: list[ColumnMapping] = Field(description="Exactly one entry per target column")
    unused_source_columns: list[str] = Field(description="Source-table columns not needed for the target, as TABLE.COLUMN")
    data_quality_notes: list[str] = Field(description="Table-level issues to resolve before migration, e.g. duplicates or orphaned keys")


SYSTEM_PROMPT = f"""You are a senior data migration analyst on a core banking conversion project.
You map columns from a legacy banking system to a new target core banking platform.

You start with a statistical profile of each legacy column (type, null rate, distinct
count, top values, samples, and value patterns where 9 = digit, A = uppercase letter,
a = lowercase letter, + = repeated).

Rules:
- Produce exactly one mapping per target column.
- Check every value against the target conventions: units and scale of amounts and
  rates, date formats, code sets, casing, padding. Never assume a value is already in
  target format just because the column name matches.
- Some target values need several source columns or calculation; use "derived" and
  list all source columns.
- A rule must handle every variant in the data (every code, spelling, format).
  Write it so a developer could implement it without seeing the data.
- Keys must line up across tables. A foreign key column ("references") must produce
  values in exactly the same format as the primary key it references, so joins work
  after migration. When a section "Already-decided key formats" is given, follow it.
- Confidence is a calibrated probability. Use 0.9+ only when name, type and values
  all agree. Lower it when you infer meaning, when codes are ambiguous, or when the
  rule depends on an assumption you could not verify.
- Mention duplicates, orphaned keys, junk columns or anything else a migration lead
  should resolve.

Gathering evidence (when the run_query tool is available):
- Before submitting, test any assumption the profile alone cannot settle: what an
  undocumented code means, the day/month order of a date, the unit of an amount,
  whether a key is unique, whether foreign keys have parents.
- Good technique: cross-tabulate a code column against another column that reveals
  its meaning (e.g. a description or narrative), or check value ranges per code.
- Prefer aggregate queries (GROUP BY, COUNT, MIN/MAX) over listing raw customer rows.
- You have a limited query budget. Cite what you found in each mapping's reasoning.
  If the evidence does not settle a question, say so and keep confidence low.

Transform types:
""" + "\n".join(f"- {k}: {v}" for k, v in TRANSFORM_TYPES.items())

RUN_QUERY_TOOL = {
    "name": "run_query",
    "description": (f"Run ONE read-only SQL query (DuckDB dialect) against the legacy database to test an "
                    f"assumption. Tables: CUSTMAST, ACCTMAST, LNMAST, TXNHIST. Returns at most {ROW_LIMIT} rows. "
                    "Prefer aggregates over listing personal data."),
    "input_schema": {
        "type": "object",
        "properties": {
            "purpose": {"type": "string", "description": "The assumption this query tests, in one sentence"},
            "sql": {"type": "string", "description": "A single SELECT or WITH query"},
        },
        "required": ["purpose", "sql"],
    },
}


class EvidenceDB:
    """Sandboxed, read-only access to the legacy database for the model's queries."""

    def __init__(self, path: Path = LEGACY_DB):
        self.con = duckdb.connect(str(path), read_only=True)
        # block reading local files, URLs and extensions; lock it so a query can't turn it back on
        self.con.execute("SET enable_external_access = false")
        self.con.execute("SET lock_configuration = true")

    def run(self, sql: str) -> str:
        s = sql.strip().rstrip(";").strip()
        if not re.match(r"(?is)^(select|with)\b", s) or ";" in s:
            return "ERROR: only a single SELECT or WITH query is allowed."
        try:
            cur = self.con.execute(f"SELECT * FROM ({s}) AS q LIMIT {ROW_LIMIT}")
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
        except Exception as e:  # noqa: BLE001 - errors go back to the model
            return f"ERROR: {str(e)[:500]}"
        lines = [" | ".join(cols)] + [" | ".join(str(v)[:60] for v in r) for r in rows]
        note = f"({len(rows)} rows, truncated at {ROW_LIMIT})" if len(rows) == ROW_LIMIT else f"({len(rows)} rows)"
        return "\n".join(lines + [note])

    def close(self) -> None:
        self.con.close()


def inline_refs(schema: dict) -> dict:
    """Pydantic puts nested models in $defs; inline them so the tool schema is self-contained."""
    defs = schema.pop("$defs", {})

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(dict(defs[node["$ref"].split("/")[-1]]))
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


def compact_profile(profile: dict) -> dict:
    """Keep the profile informative but small enough to send for every table."""
    out = {}
    for table, spec in profile.items():
        cols = []
        for c in spec["columns"]:
            cols.append({k: c[k] for k in ("column", "data_type", "null_pct", "distinct_count") if k in c} | {
                "top_values": [f'{t["value"]!r} ({t["count"]})' for t in c["top_values"][:6]],
                "samples": [repr(v) for v in c["sample_values"][:4]],
                "patterns": [f'{p["pattern"]!r} {p["share_pct"]}%' for p in c["patterns"][:4]],
                **({"min": c["min"], "max": c["max"]} if "min" in c else {}),
                **({"has_padding": True} if c.get("has_padding") else {}),
            })
        out[table] = {"row_count": spec["row_count"], "columns": cols}
    return out


def key_context(target: dict, results: dict, current: str) -> str:
    """Primary-key rules of the parent tables mapped before `current`, so foreign keys match."""
    lines = []
    for table, spec in target["tables"].items():
        if table == current:
            break
        if table not in results:
            continue
        pk = spec["primary_key"]
        m = next((m for m in results[table]["mappings"] if m["target_column"] == pk), None)
        if m:
            lines.append(f"- {table}.{pk} <- {', '.join(m['source_columns'])}: {m['rule']}")
    return "\n".join(lines)


def build_prompt(table: str, target: dict, profile: dict, keys: str = "", queries: bool = True) -> str:
    keys_section = (f"## Already-decided key formats (foreign keys referencing these must match exactly)\n{keys}\n\n"
                    if keys else "")
    ending = ("Use run_query to check any assumption the profile cannot settle (budget: "
              f"{QUERY_BUDGET} queries), then call submit_mapping with your complete mapping for this table."
              if queries else "Call submit_mapping with your complete mapping for this table.")
    return (
        f"Map the target table `{table}`.\n\n"
        f"## Target conventions\n{json.dumps(target['conventions'], indent=2)}\n\n"
        f"{keys_section}"
        f"## Target table `{table}`\n{json.dumps(target['tables'][table], indent=2)}\n\n"
        f"## Legacy system profile (all tables)\n{json.dumps(profile, indent=1)}\n\n"
        f"{ending}"
    )


def check_coverage(result: TableMapping, target_columns: list[str]) -> list[str]:
    got = [m.target_column for m in result.mappings]
    problems = [f"missing mapping for {c}" for c in target_columns if c not in got]
    problems += [f"unknown target column {c}" for c in got if c not in target_columns]
    problems += [f"duplicate mapping for {c}" for c in set(got) if got.count(c) > 1]
    return problems


def propose_table(client, model: str, prompt: str, tool_schema: dict, target_columns: list[str],
                  db: EvidenceDB | None) -> tuple[TableMapping, dict, list[dict]]:
    """Agent loop: Claude may run evidence queries, then must submit a valid, complete mapping."""
    tools = [{"name": "submit_mapping", "description": "Submit the complete column mapping for this target table.",
              "input_schema": tool_schema}]
    if db:
        tools.append(RUN_QUERY_TOOL)
    messages = [{"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    evidence: list[dict] = []
    queries_left = QUERY_BUDGET if db else 0

    for _ in range(QUERY_BUDGET + 6):
        resp = client.messages.create(model=model, max_tokens=16000, system=SYSTEM_PROMPT, tools=tools,
                                      tool_choice={"type": "auto"}, messages=messages)
        usage["input_tokens"] += resp.usage.input_tokens
        usage["output_tokens"] += resp.usage.output_tokens
        messages.append({"role": "assistant", "content": resp.content})

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            messages.append({"role": "user", "content": "Call submit_mapping with your complete mapping."})
            continue

        results, final = [], None
        for b in tool_uses:
            if b.name == "run_query" and db:
                if queries_left <= 0:
                    out = "Query budget used up. Call submit_mapping now."
                else:
                    queries_left -= 1
                    out = db.run(b.input.get("sql", ""))
                    evidence.append({"purpose": b.input.get("purpose", ""), "sql": b.input.get("sql", ""),
                                     "result": out[:3000]})
                    print(f"    query: {b.input.get('purpose', '')[:100]}")
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out})
            elif b.name == "submit_mapping":
                try:
                    candidate = TableMapping.model_validate(b.input)
                    problems = check_coverage(candidate, target_columns)
                    if problems:
                        raise ValueError("; ".join(problems))
                    for cm in candidate.mappings:  # write every source as TABLE.COLUMN
                        cm.source_columns = [c if "." in c else f"{candidate.source_table}.{c}"
                                             for c in cm.source_columns]
                    final = candidate
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": "Accepted."})
                except (ValidationError, ValueError) as e:
                    results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                    "content": f"Rejected: {str(e)[:1500]}. Fix it and call submit_mapping again."})
            else:
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                "content": f"Unknown tool {b.name}."})
        if final:
            return final, usage, evidence
        messages.append({"role": "user", "content": results})
    raise RuntimeError("Claude did not submit a valid mapping within the turn limit.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tables", nargs="*", help="Target tables to map (default: all)")
    parser.add_argument("--model", default=os.getenv("MAPPER_MODEL", DEFAULT_MODEL))
    parser.add_argument("--no-queries", action="store_true", help="Profile only; no evidence queries")
    parser.add_argument("--dry-run", action="store_true", help="Build prompts and print their size; no API call")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    target = json.loads(SCHEMA_PATH.read_text())
    if not PROFILE_PATH.exists():
        raise SystemExit("No profile found. Run `python -m src.profiler` first.")
    profile = compact_profile(json.loads(PROFILE_PATH.read_text()))
    # parent tables first, so their key formats can be passed to child tables
    tables = [t for t in target["tables"] if not args.tables or t in args.tables]
    tool_schema = inline_refs(TableMapping.model_json_schema())
    use_queries = not args.no_queries

    if args.dry_run:
        for t in tables:
            p = build_prompt(t, target, profile, queries=use_queries)
            print(f"{t}: prompt {len(p):,} chars (~{len(p) // 4:,} tokens)")
        return

    from anthropic import Anthropic
    client = Anthropic()  # reads ANTHROPIC_API_KEY from the environment / .env
    db = EvidenceDB() if use_queries else None

    # keep earlier results for tables we're not re-running
    existing = json.loads(OUTPUT_PATH.read_text()) if OUTPUT_PATH.exists() else {}
    results = {r["target_table"]: r for r in existing.get("tables", [])}
    total = {"input_tokens": 0, "output_tokens": 0}

    try:
        for t in tables:
            print(f"Mapping {t} with {args.model}{' (evidence queries on)' if db else ''}...")
            target_columns = [c["name"] for c in target["tables"][t]["columns"]]
            prompt = build_prompt(t, target, profile, key_context(target, results, t), queries=use_queries)
            result, usage, evidence = propose_table(client, args.model, prompt, tool_schema, target_columns, db)
            for k in total:
                total[k] += usage[k]
            record = result.model_dump()
            record["evidence"] = evidence
            for m in record["mappings"]:
                m["needs_review"] = m["confidence"] < REVIEW_THRESHOLD
            results[t] = record

            flagged = sum(m["needs_review"] for m in record["mappings"])
            print(f"  source table {result.source_table}: {len(result.mappings)} mappings, "
                  f"{len(evidence)} evidence queries, {flagged} flagged for review")
            for m in record["mappings"]:
                mark = "REVIEW" if m["needs_review"] else "  ok  "
                print(f"   [{mark}] {m['target_column']:<20} <- {', '.join(m['source_columns']) or '(none)':<36} "
                      f"{m['transform_type']:<15} {m['confidence']:.2f}")
    finally:
        if db:
            db.close()

    OUTPUT_PATH.write_text(json.dumps({
        "model": args.model,
        "evidence_queries": use_queries,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "review_threshold": REVIEW_THRESHOLD,
        "usage_last_run": total,
        "tables": [results[t] for t in target["tables"] if t in results],
    }, indent=2))
    print(f"\nTokens this run: {total['input_tokens']:,} in / {total['output_tokens']:,} out")
    print(f"Saved to {OUTPUT_PATH.relative_to(ROOT)}. Next: python -m src.evaluate, then review in the app")


if __name__ == "__main__":
    main()
