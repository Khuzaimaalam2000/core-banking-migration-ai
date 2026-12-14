"""Core Banking Migration Copilot: review and run the AI-assisted migration.

Run from the project root:
    python -m streamlit run app.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

from src import review

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATUS_LABEL = {
    "pending": "🟠 Needs review",
    "rejected": "🔴 Rejected",
    "edited": "🟣 Edited by reviewer",
    "approved": "🟢 Approved by reviewer",
    "auto": "⚪ Auto-approved (high confidence)",
}
PIPELINE = [
    ("profiler", "1. Profile legacy data", False),
    ("mapper", "2. Propose mappings (Claude)", True),
    ("evaluate", "Score mappings vs answer key", False),
    ("sqlgen", "3. Generate SQL (Claude)", True),
    ("migrate", "4. Run migration", False),
    ("reconcile", "5. Reconcile", False),
]

st.set_page_config(page_title="Core Banking Migration Copilot", page_icon="🏦", layout="wide")


def is_demo_mode() -> bool:
    """Public demo: no Claude calls and no review edits.

    On by default whenever no Anthropic API key is available (e.g. Streamlit Cloud),
    and can be forced either way with the DEMO_MODE environment variable or secret.
    """
    flag = os.getenv("DEMO_MODE")
    if flag is None:
        try:
            flag = st.secrets.get("DEMO_MODE")
        except Exception:  # no secrets file locally
            flag = None
    if flag is not None:
        return str(flag).strip().lower() in ("1", "true", "yes", "on")
    env_file = ROOT / ".env"
    has_key = bool(os.getenv("ANTHROPIC_API_KEY")) or (
        env_file.exists() and "ANTHROPIC_API_KEY=sk-" in env_file.read_text())
    return not has_key


DEMO = is_demo_mode()


def read_json(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def project_python() -> str:
    """The project's .venv Python, so pipeline steps have the right packages even if
    Streamlit was launched from a different (e.g. global) installation."""
    for candidate in (ROOT / ".venv" / "bin" / "python", ROOT / ".venv" / "Scripts" / "python.exe"):
        if candidate.exists():
            return str(candidate)
    return sys.executable


@st.cache_resource(show_spinner="Generating the synthetic legacy bank (first load only)...")
def ensure_synthetic_data() -> bool:
    """The DuckDB files aren't committed to git; rebuild them deterministically (seed 42) if missing."""
    if (DATA / "legacy_bank.duckdb").exists() and (DATA / "expected_target.duckdb").exists():
        return True
    r = subprocess.run([project_python(), "-m", "src.generate_legacy"], cwd=ROOT, capture_output=True, text=True)
    return r.returncode == 0


def run_step(module: str) -> None:
    with st.spinner(f"Running {module}... (Claude steps can take a few minutes)"):
        r = subprocess.run([project_python(), "-m", f"src.{module}"], cwd=ROOT, capture_output=True, text=True)
    st.session_state["last_run"] = {"module": module, "ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()}


# ---------------------------------------------------------------- sidebar
ensure_synthetic_data()
st.sidebar.title("🏦 Migration Copilot")
st.sidebar.caption("Legacy core banking → target platform, mapped by Claude, approved by humans.")
if DEMO:
    st.sidebar.info("**Demo mode.** You're viewing the results of a real run. Claude steps and review "
                    "decisions are turned off here; the migration and reconciliation can be re-run.")
    reviewer = ""
else:
    reviewer = st.sidebar.text_input("Reviewer name", key="reviewer", placeholder="Required to record decisions")
st.sidebar.divider()
st.sidebar.subheader("Pipeline")
for module, label, uses_api in PIPELINE:
    if DEMO and uses_api:
        st.sidebar.button(label, key=f"run_{module}", width="stretch", disabled=True,
                          help="Disabled in the public demo (calls the Claude API)")
        continue
    if st.sidebar.button(label, key=f"run_{module}", width="stretch",
                         help="Calls the Claude API (small cost)" if uses_api else None):
        run_step(module)
        st.rerun()
st.sidebar.caption("Step 3 is blocked until every flagged mapping has a reviewer decision.")
st.sidebar.caption("All data is synthetic. [Source code](https://github.com/Khuzaimaalam2000/core-banking-migration-ai)")

proposals = review.load_proposals()
decisions = review.load_decisions()
evaluation = read_json(DATA / "evaluation.json")
recon = read_json(DATA / "reconciliation.json")

st.title("Core Banking Migration Copilot")

last = st.session_state.get("last_run")
if last:
    (st.success if last["ok"] else st.error)(f"Last step: {last['module']} {'finished' if last['ok'] else 'failed'}")
    with st.expander("Output of last step", expanded=not last["ok"]):
        st.code(last["output"] or "(no output)", language=None)

tab_overview, tab_review, tab_recon, tab_audit = st.tabs(["Overview", "Review mappings", "Reconciliation", "Audit log"])

# ---------------------------------------------------------------- overview
with tab_overview:
    if not proposals:
        st.info("No mappings yet. Run steps 1 and 2 from the sidebar.")
    else:
        all_maps = [(t["target_table"], m) for t in proposals["tables"] for m in t["mappings"]]
        statuses = [review.status(proposals, decisions, t, m) for t, m in all_maps]
        pending = review.pending_reviews(proposals, decisions)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Target columns mapped", len(all_maps))
        c2.metric("Flagged by Claude", sum(m.get("needs_review", False) for _, m in all_maps))
        c3.metric("Waiting for review", len(pending))
        c4.metric("Evidence queries run", sum(len(t.get("evidence", [])) for t in proposals["tables"]))
        st.caption(f"Proposals generated {proposals['generated_at']} by {proposals['model']}"
                   f"{' with evidence queries' if proposals.get('evidence_queries') else ''}.")
        if pending:
            st.warning("SQL generation is blocked until these are reviewed: " + ", ".join(pending))
        else:
            st.success("All flagged mappings have been reviewed. SQL generation is unblocked.")

    if recon:
        st.subheader("Latest migration")
        a, b = recon["reconciliation"], recon["field_level"]
        c1, c2, c3 = st.columns(3)
        c1.metric("Reconciliation", "PASSED" if a["passed"] else "FAILED")
        c2.metric("Field accuracy vs answer key", f"{b['field_accuracy_pct']}%")
        c3.metric("Values compared", f"{b['fields_compared']:,}")

    if evaluation:
        s = evaluation["summary"]
        st.subheader("Mapping score vs answer key")
        st.caption("Only possible because the legacy data is synthetic and the correct mapping is known.")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Source accuracy", f"{s['source_accuracy_pct']}%")
        c2.metric("Fuzzy-matching baseline", f"{s['baseline_accuracy_pct']}%")
        c3.metric("Silent errors", s["silent_errors"])
        c4.metric("Junk columns found", s["junk_columns_identified"])

# ---------------------------------------------------------------- review
with tab_review:
    if not proposals:
        st.info("No mappings to review yet.")
    else:
        tables = [t["target_table"] for t in proposals["tables"]]
        f1, f2 = st.columns([1, 2])
        table_filter = f1.selectbox("Target table", ["All"] + tables)
        only_open = f2.checkbox("Show only mappings that need a decision", value=not DEMO)
        if DEMO:
            st.caption("Read-only in the demo. Flagged mappings show the reviewer's decision from the real run.")

        for t in proposals["tables"]:
            tname = t["target_table"]
            if table_filter not in ("All", tname):
                continue
            st.subheader(f"{tname}  ←  {t['source_table']}")
            if t.get("data_quality_notes"):
                with st.expander(f"Data quality notes from Claude ({len(t['data_quality_notes'])})"):
                    for note in t["data_quality_notes"]:
                        st.markdown(f"- {note}")
            if t.get("evidence"):
                with st.expander(f"Evidence Claude gathered ({len(t['evidence'])} queries)"):
                    for i, ev in enumerate(t["evidence"], 1):
                        st.markdown(f"**{i}. {ev['purpose']}**")
                        st.code(ev["sql"], language="sql")
                        st.code(ev["result"], language=None)

            shown = 0
            for m in t["mappings"]:
                col = m["target_column"]
                stat = review.status(proposals, decisions, tname, m)
                if only_open and stat not in ("pending", "rejected"):
                    continue
                shown += 1
                d = review.current_decision(proposals, decisions, tname, col)
                with st.expander(f"{STATUS_LABEL[stat]}  ·  {tname}.{col}  ·  confidence {m['confidence']:.2f}",
                                 expanded=stat in ("pending", "rejected")):
                    c1, c2 = st.columns(2)
                    c1.markdown(f"**Source:** `{', '.join(m['source_columns']) or '(none)'}`")
                    c2.markdown(f"**Transform:** `{m['transform_type']}`")
                    st.markdown(f"**Claude's rule:** {m['rule']}")
                    st.markdown(f"**Reasoning:** {m['reasoning']}")
                    if m.get("risks"):
                        st.markdown("**Risks:**\n" + "\n".join(f"- {r}" for r in m["risks"]))
                    if d:
                        st.info(f"{d['decision'].title()} by {d['reviewer']} at {d['timestamp']}"
                                + (f": {d['comment']}" if d.get("comment") else ""))

                    if DEMO:
                        continue
                    with st.form(key=f"form_{tname}_{col}"):
                        current_rule = d["rule"] if d and d["decision"] == "edited" else m["rule"]
                        current_src = d["source_columns"] if d and d["decision"] == "edited" else m["source_columns"]
                        new_rule = st.text_area("Rule (edit to correct it)", value=current_rule, height=110)
                        new_src = st.text_input("Source columns (comma separated, TABLE.COLUMN)",
                                                value=", ".join(current_src))
                        comment = st.text_input("Comment / evidence for your decision")
                        b1, b2, _ = st.columns([1, 1, 3])
                        approve = b1.form_submit_button("Approve", type="primary")
                        reject = b2.form_submit_button("Reject")
                    if approve or reject:
                        if not reviewer.strip():
                            st.error("Enter your name in the sidebar first.")
                        else:
                            src_list = [s.strip() for s in new_src.split(",") if s.strip()]
                            changed = new_rule.strip() != m["rule"].strip() or src_list != m["source_columns"]
                            decision = "rejected" if reject else ("edited" if changed else "approved")
                            review.record_decision(tname, col, decision, reviewer, comment,
                                                   rule=new_rule.strip() if changed else None,
                                                   source_columns=src_list if changed else None)
                            st.rerun()
            if shown == 0:
                st.caption("Nothing here needs a decision.")

# ---------------------------------------------------------------- reconciliation
with tab_recon:
    if not recon:
        st.info("No reconciliation yet. Run steps 3 to 5.")
    else:
        a, b = recon["reconciliation"], recon["field_level"]
        st.subheader("Row counts and exclusions")
        st.dataframe(pd.DataFrame([
            {"table": t, "legacy rows": r["legacy_rows"], "migrated": r["migrated_rows"],
             "excluded": r["excluded_rows"], "excluded as known issues": r["excluded_known_issues"],
             "dropped without reason": r["unexpected_exclusion_count"], "passed": r["passed"]}
            for t, r in a["tables"].items()]), hide_index=True, width="stretch")

        st.subheader("Control totals")
        st.dataframe(pd.DataFrame([
            {"check": f"{t} {c['check'].lower()}", "legacy": c["legacy"], "migrated": c["migrated"],
             "matches": c["matches"]}
            for t, r in a["tables"].items() for c in r["control_totals"]]),
            hide_index=True, width="stretch",
            column_config={"legacy": st.column_config.NumberColumn(format="%.2f"),
                           "migrated": st.column_config.NumberColumn(format="%.2f")})

        st.subheader("Referential integrity")
        st.dataframe(pd.DataFrame(a["integrity"]), hide_index=True, width="stretch")

        st.subheader("Field-level accuracy vs answer key")
        st.metric("Values correct", f"{b['field_accuracy_pct']}%",
                  help=f"{b['fields_wrong']:,} wrong out of {b['fields_compared']:,}")
        rows = []
        for t, r in b["tables"].items():
            for c in r["columns"]:
                ex = c["examples"][0] if c["examples"] else None
                rows.append({"field": f"{t}.{c['column']}", "match %": c["match_pct"], "wrong": c["mismatches"],
                             "example": f"{ex['key']}: got {ex['migrated']!r}, expected {ex['expected']!r}" if ex else ""})
        df = pd.DataFrame(rows).sort_values(["match %", "field"])
        st.dataframe(df, hide_index=True, width="stretch",
                     column_config={"match %": st.column_config.ProgressColumn(min_value=0, max_value=100,
                                                                               format="%.2f%%")})

# ---------------------------------------------------------------- audit
with tab_audit:
    log = review.load_audit()
    if not log:
        st.info("No decisions recorded yet.")
    else:
        df = pd.DataFrame(log)[["timestamp", "reviewer", "target", "decision", "model_confidence", "comment",
                                "original_rule", "rule"]]
        st.dataframe(df.iloc[::-1], hide_index=True, width="stretch")
        st.download_button("Download audit log (JSON lines)", review.AUDIT_PATH.read_text(),
                           file_name="audit_log.jsonl", mime="application/json")
