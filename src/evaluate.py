"""Score proposed mappings against the answer key, and against a simple baseline.

Metrics:
  - source accuracy: proposed source columns exactly match the answer key
  - transform-type agreement: same kind of transformation as the answer key
  - caught by review: wrong mappings that were flagged (confidence below threshold)
  - silent errors: wrong mappings that were NOT flagged, the dangerous ones
  - baseline: fuzzy column-name matching (RapidFuzz), given the correct source table

Run from the project root:
    python -m src.evaluate
Writes data/evaluation.json
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from rapidfuzz import fuzz

ROOT = Path(__file__).resolve().parent.parent
TRUTH_PATH = ROOT / "schemas" / "ground_truth_mapping.json"
PROFILE_PATH = ROOT / "data" / "legacy_profile.json"
PROPOSED_PATH = ROOT / "data" / "proposed_mappings.json"
OUTPUT_PATH = ROOT / "data" / "evaluation.json"


def norm(cols) -> set[str]:
    return {c.strip().upper() for c in cols}


def words(name: str) -> str:
    return re.sub(r"[_.]+", " ", name).lower().strip()


def baseline(truth: dict, profile: dict) -> dict[str, str]:
    """Best fuzzy name match for each target column, within the correct source table."""
    guesses = {}
    for m in truth["column_mappings"]:
        table, column = m["target"].split(".")
        src_table = truth["table_mappings"][table]
        candidates = [c["column"] for c in profile[src_table]["columns"]]
        best = max(candidates, key=lambda c: fuzz.WRatio(words(column), words(c)))
        guesses[m["target"]] = f"{src_table}.{best}"
    return guesses


def evaluate(truth: dict, proposed: dict, profile: dict) -> dict:
    threshold = proposed.get("review_threshold", 0.8)
    by_target = {}
    for t in proposed["tables"]:
        for m in t["mappings"]:
            m = dict(m, source_columns=[c if "." in c else f'{t["source_table"]}.{c}' for c in m["source_columns"]])
            by_target[f'{t["target_table"]}.{m["target_column"]}'] = m
    base = baseline(truth, profile)

    rows = []
    for gt in truth["column_mappings"]:
        target = gt["target"]
        p = by_target.get(target)
        accepted = [norm(gt["source"])] + [norm(alt) for alt in gt.get("also_accept", [])]
        correct = p is not None and norm(p["source_columns"]) in accepted
        rows.append({
            "target": target,
            "expected_source": gt["source"],
            "proposed_source": p["source_columns"] if p else None,
            "expected_transform": gt["transform"],
            "proposed_transform": p["transform_type"] if p else None,
            "confidence": p["confidence"] if p else None,
            "source_correct": correct,
            "transform_agrees": bool(p) and p["transform_type"] == gt["transform"],
            "flagged": p is None or p["confidence"] < threshold,
            "baseline_source": base[target],
            "baseline_correct": base[target].upper() in norm(gt["source"]) and len(gt["source"]) == 1,
        })

    n = len(rows)
    wrong = [r for r in rows if not r["source_correct"]]
    proposed_unused = {c.upper() for t in proposed["tables"] for c in t.get("unused_source_columns", [])}
    truth_unused = norm(truth["unmapped_legacy_columns"])
    summary = {
        "model": proposed.get("model"),
        "columns_scored": n,
        "source_accuracy_pct": round(100 * (n - len(wrong)) / n, 1),
        "transform_agreement_pct": round(100 * sum(r["transform_agrees"] for r in rows) / n, 1),
        "errors": len(wrong),
        "errors_caught_by_review": sum(r["flagged"] for r in wrong),
        "silent_errors": sum(not r["flagged"] for r in wrong),
        "correct_but_flagged": sum(r["flagged"] and r["source_correct"] for r in rows),
        "baseline_accuracy_pct": round(100 * sum(r["baseline_correct"] for r in rows) / n, 1),
        "junk_columns_identified": f"{len(truth_unused & proposed_unused)}/{len(truth_unused)}",
    }
    return {"summary": summary, "columns": rows}


def main() -> None:
    if not PROPOSED_PATH.exists():
        raise SystemExit("No proposed mappings found. Run `python -m src.mapper` first.")
    truth = json.loads(TRUTH_PATH.read_text())
    result = evaluate(truth, json.loads(PROPOSED_PATH.read_text()), json.loads(PROFILE_PATH.read_text()))
    OUTPUT_PATH.write_text(json.dumps(result, indent=2))

    for r in result["columns"]:
        mark = "ok   " if r["source_correct"] else "WRONG"
        flag = "flagged" if r["flagged"] else ""
        extra = "" if r["source_correct"] else f"  expected {', '.join(r['expected_source'])}, got {', '.join(r['proposed_source'] or ['(none)'])}"
        tf = "" if r["transform_agrees"] else f"  [transform {r['proposed_transform']} vs {r['expected_transform']}]"
        print(f"{mark} {r['target']:<30} {flag:<8}{extra}{tf}")

    s = result["summary"]
    print(f"\nModel: {s['model']}")
    print(f"Source mapping accuracy:   {s['source_accuracy_pct']}%  (baseline fuzzy matching: {s['baseline_accuracy_pct']}%)")
    print(f"Transform type agreement:  {s['transform_agreement_pct']}%")
    print(f"Errors: {s['errors']}  caught by review: {s['errors_caught_by_review']}  silent: {s['silent_errors']}")
    print(f"Correct but flagged (extra review work): {s['correct_but_flagged']}")
    print(f"Junk columns identified: {s['junk_columns_identified']}")
    print(f"Saved to {OUTPUT_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
