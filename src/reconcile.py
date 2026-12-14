"""Reconcile the migrated database against the legacy source and the answer key.

Part A: checks a real migration team would run (no answer key needed)
  1. Row counts: legacy vs migrated, and what was excluded
  2. Exclusions vs known data-quality issues: every excluded row should be a known
     duplicate or orphan. Any other excluded row is lost data.
  3. Control totals: balances, principal, outstanding and transaction amounts must
     match the legacy figures for the same rows
  4. Referential integrity: every account, loan and transaction links to a parent
Part B: field-level accuracy against expected_target.duckdb (possible because the
  data is synthetic): every value of every migrated row compared with the answer key.

Run from the project root:
    python -m src.reconcile
Writes data/reconciliation.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "target_schema.json"
LEGACY_DB = ROOT / "data" / "legacy_bank.duckdb"
EXPECTED_DB = ROOT / "data" / "expected_target.duckdb"
MIGRATED_DB = ROOT / "data" / "migrated.duckdb"
OUTPUT_PATH = ROOT / "data" / "reconciliation.json"

# How each legacy row's key appears in the target (reconciliation spec, written by humans)
LEGACY_KEYS = {
    "customer":    ("CUSTMAST", "CUST_NO",  "'CU' || CAST(CUST_NO AS VARCHAR)", "customer_id"),
    "account":     ("ACCTMAST", "ACCT_NO",  "CAST(ACCT_NO AS VARCHAR)",          "account_id"),
    "loan":        ("LNMAST",   "LN_REF",   "trim(LN_REF)",                      "loan_id"),
    "transaction": ("TXNHIST",  "TXN_SEQ",  "CAST(TXN_SEQ AS VARCHAR)",          "transaction_id"),
}

# Control totals: (label, legacy expression on migrated rows, target expression)
CONTROL_TOTALS = {
    "account": [("Balance total", "SUM(CUR_BAL_MINOR) / 100.0", "SUM(working_balance)")],
    "loan": [("Principal total", "SUM(ORIG_AMT)", "SUM(principal_amount)"),
             ("Outstanding total", "SUM(OS_AMT)", "SUM(outstanding_balance)")],
    "transaction": [("Net amount", "SUM(TXN_AMT)",
                     "SUM(CASE WHEN direction = 'CREDIT' THEN amount ELSE -amount END)"),
                    ("Gross amount", "SUM(ABS(TXN_AMT))", "SUM(amount)")],
}


def connect(migrated: Path):
    con = duckdb.connect(str(migrated), read_only=True)
    con.execute(f"ATTACH '{LEGACY_DB}' AS legacy (READ_ONLY)")
    con.execute(f"ATTACH '{EXPECTED_DB}' AS expected (READ_ONLY)")
    return con


def part_a(con, schema: dict) -> dict:
    out = {"tables": {}, "integrity": [], "passed": True}
    known = {(r[0], r[1]) for r in con.execute(
        "SELECT legacy_table, legacy_key FROM expected.known_issues").fetchall()}

    for table, (ltable, lkey, key_expr, tkey) in LEGACY_KEYS.items():
        legacy_n = con.execute(f'SELECT COUNT(*) FROM legacy."{ltable}"').fetchone()[0]
        migrated_n = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        excluded = [str(r[0]) for r in con.execute(
            f'SELECT {lkey} FROM legacy."{ltable}" WHERE {key_expr} NOT IN (SELECT {tkey} FROM "{table}")').fetchall()]
        known_here = {k for t, k in known if t == ltable}
        unexpected = sorted(set(excluded) - known_here)
        missed = sorted(known_here - set(excluded))
        extra_rows = con.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE {tkey} NOT IN (SELECT {key_expr} FROM legacy."{ltable}")').fetchone()[0]

        totals = []
        for label, legacy_expr, target_expr in CONTROL_TOTALS.get(table, []):
            lv = con.execute(f'SELECT {legacy_expr} FROM legacy."{ltable}" '
                             f'WHERE {key_expr} IN (SELECT {tkey} FROM "{table}")').fetchone()[0] or 0
            tv = con.execute(f'SELECT {target_expr} FROM "{table}"').fetchone()[0] or 0
            totals.append({"check": label, "legacy": round(float(lv), 2), "migrated": round(float(tv), 2),
                           "matches": abs(float(lv) - float(tv)) < 0.005})

        ok = not unexpected and not missed and extra_rows == 0 and all(t["matches"] for t in totals)
        out["passed"] &= ok
        out["tables"][table] = {
            "legacy_rows": legacy_n, "migrated_rows": migrated_n, "excluded_rows": len(excluded),
            "excluded_known_issues": len(set(excluded) & known_here),
            "unexpected_exclusions": unexpected[:20], "unexpected_exclusion_count": len(unexpected),
            "known_issues_not_excluded": missed[:20], "rows_not_from_legacy": extra_rows,
            "control_totals": totals, "passed": ok,
        }

    for c_table, spec in schema["tables"].items():
        for c in spec["columns"]:
            if "references" in c:
                ptable, pcol = c["references"].split(".")
                n = con.execute(f'SELECT COUNT(*) FROM "{c_table}" WHERE "{c["name"]}" NOT IN '
                                f'(SELECT "{pcol}" FROM "{ptable}")').fetchone()[0]
                out["integrity"].append({"check": f"{c_table}.{c['name']} -> {c['references']}",
                                         "orphans": n, "passed": n == 0})
                out["passed"] &= n == 0
    return out


def part_b(con, schema: dict) -> dict:
    out = {"tables": {}}
    total_fields = total_match = 0
    for table, spec in schema["tables"].items():
        pk = spec["primary_key"]
        missing = con.execute(f'SELECT COUNT(*) FROM expected."{table}" e WHERE e.{pk} NOT IN '
                              f'(SELECT {pk} FROM "{table}")').fetchone()[0]
        extra = con.execute(f'SELECT COUNT(*) FROM "{table}" m WHERE m.{pk} NOT IN '
                            f'(SELECT {pk} FROM expected."{table}")').fetchone()[0]
        matched = con.execute(f'SELECT COUNT(*) FROM "{table}" m JOIN expected."{table}" e USING ({pk})').fetchone()[0]
        cols = []
        for c in spec["columns"]:
            name = c["name"]
            if name == pk:
                continue
            same = f'm."{name}" IS NOT DISTINCT FROM e."{name}"'
            n_match = con.execute(f'SELECT COUNT(*) FILTER (WHERE {same}) FROM "{table}" m '
                                  f'JOIN expected."{table}" e USING ({pk})').fetchone()[0]
            examples = con.execute(
                f'SELECT {pk}, CAST(m."{name}" AS VARCHAR), CAST(e."{name}" AS VARCHAR) FROM "{table}" m '
                f'JOIN expected."{table}" e USING ({pk}) WHERE NOT ({same}) LIMIT 3').fetchall()
            cols.append({"column": name, "match_pct": round(100 * n_match / matched, 2) if matched else 0.0,
                         "mismatches": matched - n_match,
                         "examples": [{"key": k, "migrated": m, "expected": e} for k, m, e in examples]})
            total_fields += matched
            total_match += n_match
        out["tables"][table] = {"rows_compared": matched, "missing_rows": missing, "extra_rows": extra,
                                "columns": cols}
    out["field_accuracy_pct"] = round(100 * total_match / total_fields, 3) if total_fields else 0.0
    out["fields_compared"] = total_fields
    out["fields_wrong"] = total_fields - total_match
    return out


def money(x: float) -> str:
    return f"{x:,.2f}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=MIGRATED_DB)
    parser.add_argument("--out", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args()
    if not args.db.exists():
        raise SystemExit("No migrated database. Run `python -m src.migrate` first.")

    schema = json.loads(SCHEMA_PATH.read_text())
    con = connect(args.db)
    a, b = part_a(con, schema), part_b(con, schema)
    con.close()
    args.out.write_text(json.dumps({"reconciliation": a, "field_level": b}, indent=2))

    print("PART A: RECONCILIATION (no answer key)\n")
    print(f"{'table':<12}{'legacy':>9}{'migrated':>10}{'excluded':>10}{'known issues':>14}{'unexpected':>12}")
    for t, r in a["tables"].items():
        print(f"{t:<12}{r['legacy_rows']:>9,}{r['migrated_rows']:>10,}{r['excluded_rows']:>10,}"
              f"{r['excluded_known_issues']:>14,}{r['unexpected_exclusion_count']:>12,}")
        if r["known_issues_not_excluded"]:
            print(f"   ! known issues that were migrated anyway: {r['known_issues_not_excluded'][:5]}")
        if r["unexpected_exclusions"]:
            print(f"   ! rows dropped without a known reason, e.g. {r['unexpected_exclusions'][:5]}")
    print("\nControl totals")
    for t, r in a["tables"].items():
        for c in r["control_totals"]:
            print(f"  {'PASS' if c['matches'] else 'FAIL'}  {t + ' ' + c['check'].lower():<30}"
                  f" legacy {money(c['legacy']):>18}   migrated {money(c['migrated']):>18}")
    print("\nReferential integrity")
    for c in a["integrity"]:
        print(f"  {'PASS' if c['passed'] else 'FAIL'}  {c['check']:<45} orphans: {c['orphans']:,}")
    print(f"\nReconciliation: {'PASSED' if a['passed'] else 'FAILED'}")

    print("\nPART B: FIELD-LEVEL ACCURACY vs ANSWER KEY\n")
    for t, r in b["tables"].items():
        print(f"{t}: {r['rows_compared']:,} rows compared, {r['missing_rows']} missing, {r['extra_rows']} extra")
        for c in r["columns"]:
            if c["mismatches"]:
                ex = c["examples"][0]
                print(f"  {c['column']:<20} {c['match_pct']:>6}%  {c['mismatches']:,} wrong, e.g. "
                      f"{ex['key']}: got {ex['migrated']!r}, expected {ex['expected']!r}")
    print(f"\nField accuracy: {b['field_accuracy_pct']}% of {b['fields_compared']:,} values "
          f"({b['fields_wrong']:,} wrong)")
    print(f"Saved to {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}")


if __name__ == "__main__":
    main()
