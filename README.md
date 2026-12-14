# AI-Assisted Core Banking Migration

An agentic AI copilot for one of banking's riskiest IT projects: moving customer, account, loan and transaction data from a legacy core banking system onto a new platform.

Claude profiles the legacy data, **runs its own read-only SQL queries to test its assumptions**, proposes field mappings with calibrated confidence, and sends anything uncertain to a human reviewer. Nothing becomes migration SQL until every flagged mapping has a recorded decision. The migrated data is then reconciled the way a bank would check it: row counts, financial control totals and referential integrity.

**[Live demo](https://core-banking-migration-ai-2e96pwbeocxd2udzfvzpxg.streamlit.app/)** · **Stack:** Python, Claude API, DuckDB, Pydantic, Streamlit · All data is synthetic.

---

## Results

| | Result |
|---|---|
| Field mapping accuracy (39 target fields) | **100%**, versus **48.7%** for fuzzy column-name matching |
| Migrated values matching the answer key | **100%** of **228,310** |
| Financial reconciliation | Balances, loan principal, outstanding balances and transaction totals match legacy **to the cent** |
| Bad records | All **70** (40 duplicate customers, 30 orphaned accounts) excluded with a stated reason; **0** rows dropped without one |
| Human effort | **2** of 39 mappings flagged for review; **0** needed correcting |
| Silent errors (wrong *and* confident) | **0** |

### How each version of the agent performed

| Approach | Mapping accuracy | Values correct | What went wrong |
|---|---|---|---|
| Fuzzy column-name matching | 48.7% | – | Can't connect `date_of_birth` to `DOB`, or tell cents from dollars |
| Claude, profile only, tables mapped independently | 100% of source columns | – | Keys in child tables didn't match the parent's format, so every account would have lost its customer |
| + key formats passed from parent tables | 100% | 91.2% | Guessed undocumented transaction codes, flagged them at 0.60 confidence, and the guess was wrong for 20,147 transactions |
| **+ evidence queries (final)** | **100%** | **100%** | Cross-tabulated the codes against the transaction narratives and confirmed all five (confidence 0.92) |

## How it works

```mermaid
flowchart LR
    A[(Legacy bank<br/>4 tables, messy)] --> B[Profiler<br/>stats + value patterns]
    B --> C{{Claude mapper agent}}
    C -- read-only SQL --> Q[(Sandboxed<br/>evidence queries)]
    Q -- results --> C
    C --> D[Proposed mappings<br/>rule + confidence + evidence]
    D --> E{Confidence<br/>below 0.8?}
    E -- yes --> F[Human review<br/>approve / edit / reject]
    E -- no --> G[Approved mappings]
    F --> G
    F --> L[(Audit log)]
    G --> H{{Claude SQL writer}}
    H -- run + check, self-correct --> H
    H --> I[Migration<br/>constraints enforced]
    I --> J[Reconciliation<br/>counts, totals, integrity]
    J --> K[Field-level score<br/>vs answer key]
```

1. **Synthetic legacy bank** (`generate_legacy.py`): about 28,000 records with the problems real migrations run into. Names stored as `"REILLY, CHARLES"` or `"Melissa Suarez"`, four date formats, gender as `M`/`Male`/`1`, countries as `UAE`/`U.A.E`/`United Arab Emirates`, balances in cents but loans in dollars, interest rates as fractions, ISO numeric currency codes, a maturity date that must be calculated, a loan status derived from three columns, undocumented transaction codes, junk columns, duplicate customers and orphaned accounts. It also writes the correct answer, so every result can be scored.
2. **Profiler** (`profiler.py`): instead of whole tables, Claude starts from per-column statistics, a few sample values and value patterns (`99/99/9999`, `A+, A+`), the way a real migration tool would.
3. **Mapper agent** (`mapper.py`): maps parent tables first so foreign keys match primary keys. Claude can run up to 8 read-only SQL queries per table to settle questions the profile can't answer, then submits a validated, structured mapping for every column: sources, transformation rule, confidence, reasoning, risks. Each query and its result is saved as an evidence trail.
4. **Human review** (`review.py`, `app.py`): mappings below 0.8 confidence wait for a reviewer to approve, edit or reject. Decisions are tied to the exact proposal run they were made on and written to an append-only audit log. SQL generation refuses to run while anything is unresolved.
5. **SQL writer** (`sqlgen.py`): Claude turns the approved rules into DuckDB SQL. Each query is **executed**: errors, constraint violations and schema checks (allowed values, ISO code formats, orphaned foreign keys) go back to Claude to fix.
6. **Migration and reconciliation** (`migrate.py`, `reconcile.py`): loads the target with constraints enforced, then checks what a bank's migration team would sign off on, plus a field-by-field comparison with the answer key.

## What I learned

**Per-column accuracy isn't migration accuracy.** In an early version, every column was mapped from the right source, yet `account.customer_id` came out as `100001` while `customer.customer_id` was `CU100001`. Each table was mapped in isolation, so all 3,099 accounts would have lost their link to a customer. The fix was to map tables in dependency order and pass each parent's key format to its children. The reconciliation now checks this on every run.

**Reconciliation can pass while the data is wrong.** When the transaction codes were mislabeled, row counts, totals and referential integrity all still passed: a wrong *label* doesn't change a sum. Only review against the source of truth catches it. The model had flagged the guess and spelled out the risk ("100/200/300 may be swapped"); what was missing was a process that forces those flags to reach a human. That's why SQL generation is gated on review.

**Letting the model check its own work beats asking it to be careful.** Giving Claude a budget of read-only queries turned guesses into checked answers: transaction codes went from 0.60 to 0.92 confidence, and date order from 0.60 to 0.88, because it checked whether any day value exceeds 12. Flags for human review fell from 5 to 2. The cost was about 3× more input tokens (183k vs 56k for the full schema), which is a good trade for a one-time migration.

**Model-written SQL has to be sandboxed.** The evidence queries run on a read-only connection with file and network access disabled and locked, and only one `SELECT` per call. Attempts to read local files, delete rows or chain statements are blocked and tested.

## Governance and safety

- **Human in the loop:** confidence-based routing, an approve/edit/reject workflow, and a hard gate before any SQL is generated.
- **Auditability:** every decision is logged with reviewer, timestamp, model confidence, and the original and final rule. Every mapping keeps its evidence queries.
- **Least privilege:** the model works from statistics and its own query results (capped at 30 rows, aggregates preferred), never writes to the source, and can't reach the file system or network.
- **Explainability:** each mapping carries the reasoning and evidence behind it, and the risks a reviewer should check.

## Run it yourself

Requires Python 3.11+ and an [Anthropic API key](https://console.anthropic.com/). A full run costs well under a dollar.

```bash
git clone https://github.com/Khuzaimaalam2000/core-banking-migration-ai.git
cd core-banking-migration-ai
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # then add your ANTHROPIC_API_KEY

python -m src.generate_legacy    # build the synthetic legacy bank + answer key
python -m src.profiler           # profile the legacy columns
python -m src.mapper             # Claude proposes mappings (with evidence queries)
python -m src.evaluate           # score the mappings against the answer key
python -m streamlit run app.py   # review flagged mappings, then run steps 3–5 from the sidebar
```

Or run steps 3–5 from the terminal after reviewing: `python -m src.sqlgen`, `python -m src.migrate`, `python -m src.reconcile`.

Without an API key, the app opens in **demo mode**: it shows the results of the committed run, and the migration and reconciliation can still be re-run.

## Project structure

```
├── app.py                        Streamlit app: overview, review, reconciliation, audit log
├── schemas/
│   ├── target_schema.json        Target core banking model (tables, types, codes, foreign keys)
│   └── ground_truth_mapping.json Answer key, used only for scoring
├── src/
│   ├── generate_legacy.py        Synthetic messy legacy bank + expected target
│   ├── profiler.py               Column statistics and value patterns
│   ├── mapper.py                 Claude mapping agent with sandboxed evidence queries
│   ├── evaluate.py               Mapping score vs answer key and fuzzy-matching baseline
│   ├── review.py                 Review decisions, audit log, approved mapping set
│   ├── sqlgen.py                 Claude writes and self-corrects the migration SQL
│   ├── migrate.py                Loads the target with constraints and quality checks
│   └── reconcile.py              Reconciliation and field-level accuracy
├── data/                         Results of the latest run (DuckDB files are regenerated, not committed)
└── tests/reference_sql/          Hand-written migration used to verify the pipeline itself
```

## Limitations and next steps

- The legacy system is synthetic and simplified: 4 tables, about 28,000 records. Real cores have hundreds of tables, and code values are often documented in separate parameter tables.
- The field-level score needs an answer key, which real projects don't have; there, Part A of the reconciliation and human review carry the weight.
- Next: multiple legacy "dialects" to test generalization, sampling-based value checks for each mapping, and role-based approval (maker-checker) in the review workflow.

---

Built by **Syed Muhammad Khuzaima Alam**, MS in Management Information Systems at the University of Illinois Chicago, formerly a consultant on Temenos T24 core banking implementations.
