"""Human review of proposed mappings: decisions, audit trail, and the approved mapping set.

A reviewer approves, edits or rejects each mapping. Decisions are tied to the exact
proposal run they were made on (its generated_at timestamp): if the mapper is re-run,
old decisions no longer apply and flagged items need review again. Every decision is
also appended to an append-only audit log.

Used by the Streamlit app (app.py) and by sqlgen, which refuses to generate SQL while
any flagged or rejected mapping is unresolved.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROPOSED_PATH = ROOT / "data" / "proposed_mappings.json"
DECISIONS_PATH = ROOT / "data" / "review_decisions.json"
AUDIT_PATH = ROOT / "data" / "audit_log.jsonl"
DECISIONS = ("approved", "edited", "rejected")


def load_proposals() -> dict | None:
    return json.loads(PROPOSED_PATH.read_text()) if PROPOSED_PATH.exists() else None


def load_decisions() -> dict:
    return json.loads(DECISIONS_PATH.read_text()) if DECISIONS_PATH.exists() else {}


def load_audit() -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    return [json.loads(line) for line in AUDIT_PATH.read_text().splitlines() if line.strip()]


def current_decision(proposals: dict, decisions: dict, table: str, column: str) -> dict | None:
    """The reviewer's decision for this mapping, if it was made on the current proposal run."""
    d = decisions.get(f"{table}.{column}")
    return d if d and d.get("proposal_version") == proposals.get("generated_at") else None


def status(proposals: dict, decisions: dict, table: str, mapping: dict) -> str:
    """One of: approved, edited, rejected, pending (flagged, no decision), auto (high confidence)."""
    d = current_decision(proposals, decisions, table, mapping["target_column"])
    if d:
        return d["decision"]
    return "pending" if mapping.get("needs_review") else "auto"


def pending_reviews(proposals: dict | None = None, decisions: dict | None = None) -> list[str]:
    """Mappings that block SQL generation: flagged without a decision, or rejected."""
    proposals = proposals or load_proposals()
    decisions = decisions if decisions is not None else load_decisions()
    if not proposals:
        return []
    return [f'{t["target_table"]}.{m["target_column"]}'
            for t in proposals["tables"] for m in t["mappings"]
            if status(proposals, decisions, t["target_table"], m) in ("pending", "rejected")]


def approved_tables(proposals: dict | None = None, decisions: dict | None = None) -> dict[str, dict]:
    """The mapping set to build SQL from: proposals with reviewers' edits applied."""
    proposals = copy.deepcopy(proposals or load_proposals())
    decisions = decisions if decisions is not None else load_decisions()
    out = {}
    for t in proposals["tables"]:
        for m in t["mappings"]:
            d = current_decision(proposals, decisions, t["target_table"], m["target_column"])
            if d and d["decision"] == "edited":
                m["rule"] = d["rule"]
                m["source_columns"] = d["source_columns"]
                m["transform_type"] = d.get("transform_type", m["transform_type"])
                m["risks"] = [f"Rule edited by reviewer {d['reviewer']}: {d.get('comment') or 'no comment'}"]
            m["review_status"] = status(proposals, decisions, t["target_table"], m)
        out[t["target_table"]] = t
    return out


def record_decision(table: str, column: str, decision: str, reviewer: str, comment: str = "",
                    rule: str | None = None, source_columns: list[str] | None = None,
                    transform_type: str | None = None) -> dict:
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}")
    if not reviewer.strip():
        raise ValueError("a reviewer name is required")
    proposals = load_proposals()
    if not proposals:
        raise ValueError("no proposed mappings to review")
    t = next(t for t in proposals["tables"] if t["target_table"] == table)
    m = next(m for m in t["mappings"] if m["target_column"] == column)
    entry = {
        "target": f"{table}.{column}",
        "decision": decision,
        "reviewer": reviewer.strip(),
        "comment": comment.strip(),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "proposal_version": proposals["generated_at"],
        "model_confidence": m["confidence"],
        "original_rule": m["rule"],
        "original_source_columns": m["source_columns"],
        "rule": rule if rule is not None else m["rule"],
        "source_columns": source_columns if source_columns is not None else m["source_columns"],
        "transform_type": transform_type or m["transform_type"],
    }
    decisions = load_decisions()
    decisions[entry["target"]] = entry
    DECISIONS_PATH.write_text(json.dumps(decisions, indent=2))
    with AUDIT_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry
