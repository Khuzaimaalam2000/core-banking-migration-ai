"""Generate a synthetic, deliberately messy legacy bank database.

Creates two DuckDB files in data/:
  legacy_bank.duckdb      The messy source system: CUSTMAST, ACCTMAST, LNMAST, TXNHIST
  expected_target.duckdb  The answer key: the same data, cleanly in the target schema,
                          plus a known_issues table (duplicates, orphans) for scoring later

Run from the project root:
    python -m src.generate_legacy
    python -m src.generate_legacy --customers 500 --seed 7
"""
from __future__ import annotations

import argparse
import calendar
import json
import random
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pandas as pd
from faker import Faker

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "target_schema.json"
CUTOVER_DATE = date(2026, 11, 30)  # migration snapshot date

# iso2 -> (weight, the inconsistent ways the legacy system stores it)
COUNTRIES = {
    "US": (55, ["US", "USA", "U.S.", "United States", "united states"]),
    "PK": (10, ["PK", "PAK", "Pakistan", "pakistan"]),
    "AE": (8, ["AE", "UAE", "U.A.E", "United Arab Emirates"]),
    "SA": (6, ["SA", "KSA", "Saudi Arabia"]),
    "GB": (8, ["GB", "UK", "United Kingdom", "Great Britain"]),
    "IN": (8, ["IN", "IND", "India"]),
    "EG": (5, ["EG", "EGY", "Egypt"]),
}
# code -> (weight, ISO numeric code the legacy system sometimes uses)
CURRENCIES = {
    "USD": (55, "840"), "GBP": (12, "826"), "AED": (10, "784"),
    "PKR": (9, "586"), "SAR": (8, "682"), "EUR": (6, "978"),
}
GENDER_LEGACY = {"M": ["M", "Male", "1"], "F": ["F", "Female", "2"], "O": ["O", "X"]}
KYC_LEGACY = {"VERIFIED": "Y", "PENDING": "P", "EXPIRED": "E"}
ACCT_TYPE_LEGACY = {"CURRENT": ["CA", "01"], "SAVINGS": ["SA", "02"], "TERM_DEPOSIT": ["TD", "03"]}
ACCT_STATUS_LEGACY = {"ACTIVE": "A", "DORMANT": "D", "CLOSED": "C"}
LOAN_PROD_LEGACY = {"PERSONAL": "PL", "MORTGAGE": "HL", "AUTO": "AL"}
TXN_TYPE_LEGACY = {"TRANSFER": "100", "CASH": "200", "CARD": "300", "FEE": "400", "INTEREST": "500"}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
EMAIL_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"]

LEGACY_DDL = """
CREATE TABLE CUSTMAST (
    CUST_NO      BIGINT,       -- customer number
    CUST_NM1     VARCHAR,      -- full name, 'LAST, FIRST' or 'First Last'
    DOB          VARCHAR,      -- date of birth, mixed formats
    SEX          VARCHAR,
    NATL         VARCHAR,      -- nationality, free text
    RES_CTRY     VARCHAR,      -- residence country, free text
    EMAIL_ADDR   VARCHAR,
    PH_NO        VARCHAR,
    KYC_FLG      VARCHAR,
    OPN_DT       INTEGER,      -- YYYYMMDD
    BR_CD        INTEGER,
    OLD_CUST_REF VARCHAR,      -- unused, from a previous migration
    FILLER_01    VARCHAR,
    LST_MNT_USR  VARCHAR,      -- last maintained by (audit)
    LST_MNT_DT   INTEGER
);
CREATE TABLE ACCTMAST (
    ACCT_NO       BIGINT,
    CUST_NO       BIGINT,
    ACCT_TYP_CD   VARCHAR,
    CCY           VARCHAR,
    CUR_BAL_MINOR BIGINT,      -- balance in minor units (cents)
    OPN_DT        VARCHAR,     -- DD-MON-YYYY
    STAT_CD       VARCHAR,
    BR_CD         INTEGER,
    CHQ_BK_FLG    VARCHAR,     -- cheque book issued, not migrated
    FILLER_01     VARCHAR
);
CREATE TABLE LNMAST (
    LN_REF      VARCHAR,       -- CHAR(16), space padded
    CUST_NO     BIGINT,
    LN_PROD     VARCHAR,
    ORIG_AMT    DECIMAL(18,2),
    OS_AMT      DECIMAL(18,2),
    INT_RT      DECIMAL(9,6),  -- annual rate as a fraction (0.0725 = 7.25%)
    CCY_CD      VARCHAR,
    DISB_DT     VARCHAR,       -- YYYY-MM-DD
    TENOR_MTHS  INTEGER,
    DPD         INTEGER,       -- days past due
    WO_FLG      VARCHAR        -- written-off flag
);
CREATE TABLE TXNHIST (
    TXN_SEQ  BIGINT,
    ACCT_NO  BIGINT,
    POST_DT  INTEGER,          -- YYYYMMDD
    VAL_DT   INTEGER,          -- YYYYMMDD, may be null
    TXN_AMT  DECIMAL(18,2),    -- signed: negative = money out
    TXN_CD   VARCHAR,
    CCY      VARCHAR,
    NARR1    VARCHAR,          -- narrative, first 20 characters
    NARR2    VARCHAR           -- narrative, remainder
);
"""


# ---------------------------------------------------------------- helpers
def wchoice(rng: random.Random, table: dict) -> str:
    keys = list(table)
    return rng.choices(keys, weights=[table[k][0] for k in keys])[0]


def rand_date(rng: random.Random, start: date, end: date) -> date:
    return start + timedelta(days=rng.randint(0, max(0, (end - start).days)))


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def ymd_int(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def oracle_date(d: date) -> str:
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def messy_date(rng: random.Random, d: date) -> str:
    return d.strftime(rng.choice(["%Y-%m-%d", "%d/%m/%Y", "%Y%m%d"]))


def messy_phone(rng: random.Random, digits: str) -> str:
    a, b, c = digits[:3], digits[3:6], digits[6:]
    return rng.choice([f"({a}) {b}-{c}", f"{a}.{b}.{c}", f"+1 {a} {b} {c}", f"1-{a}-{b}-{c}", digits])


def messy_currency(rng: random.Random, code: str) -> str:
    r = rng.random()
    if r < 0.08:
        return code.lower()
    if r < 0.13:
        return CURRENCIES[code][1]
    return code


def pad(rng: random.Random, s: str, p: float = 0.1) -> str:
    return f"  {s} " if rng.random() < p else s


# ---------------------------------------------------------------- generation
def generate(n_customers: int, seed: int):
    rng = random.Random(seed)
    fake = Faker("en_US")
    Faker.seed(seed)

    legacy = {t: [] for t in ["CUSTMAST", "ACCTMAST", "LNMAST", "TXNHIST"]}
    target = {t: [] for t in ["customer", "account", "loan", "transaction"]}
    issues = []

    # ---- customers
    for i in range(n_customers):
        cust_no = 100000 + i
        gender = rng.choices(["M", "F", "O"], weights=[48, 50, 2])[0]
        first = {"M": fake.first_name_male, "F": fake.first_name_female}.get(gender, fake.first_name)()
        last = fake.last_name()
        dob = None if rng.random() < 0.01 else rand_date(rng, date(1950, 1, 1), date(2006, 12, 31))
        nat = wchoice(rng, COUNTRIES)
        res = nat if rng.random() < 0.6 else "US"
        email = None if rng.random() < 0.03 else f"{first}.{last}{rng.randint(1, 999)}@{rng.choice(EMAIL_DOMAINS)}".lower()
        phone = f"{rng.randint(201, 989)}{rng.randint(200, 999)}{rng.randint(0, 9999):04d}"
        kyc = rng.choices(list(KYC_LEGACY), weights=[80, 12, 8])[0]
        onboard = rand_date(rng, date(2005, 1, 1), date(2025, 12, 31))
        branch = rng.randint(1, 12)

        target["customer"].append({
            "customer_id": f"CU{cust_no}", "first_name": first.title(), "last_name": last.title(),
            "date_of_birth": dob, "gender": gender, "nationality": nat, "residence_country": res,
            "email": email, "phone": f"+1{phone}", "kyc_status": kyc,
            "onboarding_date": onboard, "branch_code": f"BR{branch:03d}",
        })
        name = f"{last.upper()}, {first.upper()}" if rng.random() < 0.6 else f"{first} {last}"
        kyc_code = KYC_LEGACY[kyc]
        legacy["CUSTMAST"].append({
            "CUST_NO": cust_no, "CUST_NM1": pad(rng, name),
            "DOB": messy_date(rng, dob) if dob else None,
            "SEX": rng.choice(GENDER_LEGACY[gender]),
            "NATL": rng.choice(COUNTRIES[nat][1]), "RES_CTRY": rng.choice(COUNTRIES[res][1]),
            "EMAIL_ADDR": (email.upper() if rng.random() < 0.15 else email) if email else None,
            "PH_NO": messy_phone(rng, phone),
            "KYC_FLG": pad(rng, kyc_code.lower() if rng.random() < 0.05 else kyc_code),
            "OPN_DT": ymd_int(onboard), "BR_CD": branch,
            "OLD_CUST_REF": f"X{rng.randint(10000, 99999)}" if rng.random() < 0.4 else None,
            "FILLER_01": "", "LST_MNT_USR": f"OPS{rng.randint(1, 40):03d}",
            "LST_MNT_DT": ymd_int(rand_date(rng, onboard, CUTOVER_DATE)),
        })

    # duplicate customers: same person re-keyed under a new number (2%)
    for k, orig in enumerate(rng.sample(legacy["CUSTMAST"], max(1, n_customers // 50))):
        dup = dict(orig)
        dup["CUST_NO"] = 900000 + k
        dup["OPN_DT"] = ymd_int(rand_date(rng, date(2010, 1, 1), date(2025, 12, 31)))
        dup["PH_NO"] = messy_phone(rng, "".join(ch for ch in orig["PH_NO"] if ch.isdigit())[-10:])
        legacy["CUSTMAST"].append(dup)
        issues.append({"issue_type": "DUPLICATE_CUSTOMER", "legacy_table": "CUSTMAST",
                       "legacy_key": str(dup["CUST_NO"]),
                       "note": f"Duplicate of CUST_NO {orig['CUST_NO']}; should not be migrated as a new customer"})

    # ---- accounts, loans, transactions
    acct_no, txn_seq, loan_seq = 1000000000, 50000000, 0
    for cust in target["customer"]:
        cust_no = int(cust["customer_id"][2:])
        onboard = cust["onboarding_date"]
        home_branch = int(cust["branch_code"][2:])

        for _ in range(rng.choices([1, 2, 3], weights=[55, 35, 10])[0]):
            acct_no += rng.randint(1, 50)
            cat = rng.choices(list(ACCT_TYPE_LEGACY), weights=[50, 38, 12])[0]
            ccy = wchoice(rng, CURRENCIES)
            status = rng.choices(list(ACCT_STATUS_LEGACY), weights=[85, 10, 5])[0]
            opened = rand_date(rng, onboard, min(onboard + timedelta(days=3650), date(2026, 6, 30)))
            if status == "CLOSED":
                bal = 0.0
            elif cat == "CURRENT" and rng.random() < 0.04:
                bal = -round(rng.uniform(10, 2000), 2)
            else:
                bal = round(min(rng.lognormvariate(8, 1.3), 2_000_000), 2)
            branch = home_branch if rng.random() < 0.9 else rng.randint(1, 12)

            target["account"].append({
                "account_id": str(acct_no), "customer_id": cust["customer_id"], "product_category": cat,
                "currency": ccy, "working_balance": bal, "opening_date": opened,
                "account_status": status, "branch_code": f"BR{branch:03d}",
            })
            stat = ACCT_STATUS_LEGACY[status]
            legacy["ACCTMAST"].append({
                "ACCT_NO": acct_no, "CUST_NO": cust_no, "ACCT_TYP_CD": rng.choice(ACCT_TYPE_LEGACY[cat]),
                "CCY": messy_currency(rng, ccy), "CUR_BAL_MINOR": int(round(bal * 100)),
                "OPN_DT": oracle_date(opened), "STAT_CD": stat.lower() if rng.random() < 0.05 else stat,
                "BR_CD": branch, "CHQ_BK_FLG": rng.choice(["Y", "N"]) if cat == "CURRENT" else None,
                "FILLER_01": "",
            })

            if status == "CLOSED":
                continue
            for _ in range(rng.randint(0, 15)):
                txn_seq += 1
                ttype = rng.choices(list(TXN_TYPE_LEGACY), weights=[35, 15, 40, 5, 5])[0]
                if ttype == "FEE":
                    direction, amt, narr = "DEBIT", rng.choice([5.0, 10.0, 15.0, 25.0]), "Monthly account maintenance fee"
                elif ttype == "INTEREST":
                    direction, amt, narr = "CREDIT", round(rng.uniform(0.5, 300), 2), "Interest credit for period"
                elif ttype == "CARD":
                    direction, amt = "DEBIT", round(rng.uniform(3, 900), 2)
                    narr = f"POS {fake.company()} {fake.city()}"
                elif ttype == "CASH":
                    direction = rng.choice(["DEBIT", "CREDIT"])
                    amt = float(rng.choice([20, 40, 60, 100, 200, 500, 1000]))
                    narr = f"ATM withdrawal {fake.city()}" if direction == "DEBIT" else "Cash deposit at branch counter"
                else:
                    direction = rng.choice(["DEBIT", "CREDIT"])
                    amt = round(rng.uniform(10, 15000), 2)
                    who = fake.name()
                    narr = (f"Transfer to {who} ref {rng.randint(10000, 99999)}" if direction == "DEBIT"
                            else f"Transfer from {who} ref {rng.randint(10000, 99999)}")
                booked = rand_date(rng, max(opened, date(2026, 1, 1)), CUTOVER_DATE)
                r = rng.random()
                val = booked if r < 0.85 else (booked + timedelta(days=rng.randint(1, 2)) if r < 0.95 else None)

                target["transaction"].append({
                    "transaction_id": str(txn_seq), "account_id": str(acct_no), "booking_date": booked,
                    "value_date": val or booked, "amount": amt, "direction": direction, "currency": ccy,
                    "transaction_type": ttype, "narrative": narr,
                })
                legacy["TXNHIST"].append({
                    "TXN_SEQ": txn_seq, "ACCT_NO": acct_no, "POST_DT": ymd_int(booked),
                    "VAL_DT": ymd_int(val) if val else None,
                    "TXN_AMT": -amt if direction == "DEBIT" else amt,
                    "TXN_CD": TXN_TYPE_LEGACY[ttype], "CCY": ccy,
                    "NARR1": narr[:20], "NARR2": narr[20:] or None,
                })

        # loans for ~30% of customers
        if rng.random() < 0.30:
            loan_seq += 1
            prod = rng.choices(list(LOAN_PROD_LEGACY), weights=[55, 20, 25])[0]
            if prod == "PERSONAL":
                principal, tenor, rate_rng = rng.uniform(2_000, 50_000), rng.choice(range(12, 61, 12)), (8.5, 18.0)
            elif prod == "AUTO":
                principal, tenor, rate_rng = rng.uniform(10_000, 80_000), rng.choice(range(36, 85, 12)), (4.5, 11.0)
            else:
                principal, tenor, rate_rng = rng.uniform(100_000, 900_000), rng.choice([180, 240, 300, 360]), (3.5, 7.5)
            principal = round(principal, 2)
            rate = round(rng.uniform(*rate_rng), 2)
            start = rand_date(rng, max(onboard, date(2012, 1, 1)), date(2026, 10, 31))
            maturity = add_months(start, tenor)
            r = rng.random()
            if r < 0.05:
                status, dpd = "WRITTEN_OFF", rng.randint(181, 720)
            elif maturity <= CUTOVER_DATE or r < 0.15:
                status, dpd = "CLOSED", 0
            elif r < 0.27:
                status, dpd = "OVERDUE", rng.randint(1, 180)
            else:
                status, dpd = "CURRENT", 0
            if status == "CLOSED":
                outstanding = 0.0
            else:
                elapsed = (CUTOVER_DATE.year - start.year) * 12 + CUTOVER_DATE.month - start.month
                remaining = max(0.05, 1 - elapsed / tenor)
                outstanding = round(principal * remaining * rng.uniform(0.9, 1.0), 2)
            ccy = "USD" if rng.random() < 0.8 else wchoice(rng, CURRENCIES)
            ref = f"LN{start.year}{loan_seq:06d}"

            target["loan"].append({
                "loan_id": ref, "customer_id": cust["customer_id"], "product_type": prod,
                "principal_amount": principal, "outstanding_balance": outstanding, "interest_rate": rate,
                "currency": ccy, "start_date": start, "maturity_date": maturity, "loan_status": status,
            })
            legacy["LNMAST"].append({
                "LN_REF": ref.ljust(16), "CUST_NO": cust_no, "LN_PROD": LOAN_PROD_LEGACY[prod],
                "ORIG_AMT": principal, "OS_AMT": outstanding, "INT_RT": round(rate / 100, 6),
                "CCY_CD": messy_currency(rng, ccy), "DISB_DT": start.isoformat(), "TENOR_MTHS": tenor,
                "DPD": dpd, "WO_FLG": "Y" if status == "WRITTEN_OFF" else "N",
            })

    # orphan accounts: point at customers that don't exist (1%)
    for k in range(max(1, len(target["account"]) // 100)):
        acct_no += rng.randint(1, 50)
        orphan_cust = 800000 + k
        legacy["ACCTMAST"].append({
            "ACCT_NO": acct_no, "CUST_NO": orphan_cust, "ACCT_TYP_CD": "SA", "CCY": "USD",
            "CUR_BAL_MINOR": rng.randint(0, 500_000), "OPN_DT": oracle_date(rand_date(rng, date(2008, 1, 1), date(2015, 12, 31))),
            "STAT_CD": "D", "BR_CD": rng.randint(1, 12), "CHQ_BK_FLG": None, "FILLER_01": "",
        })
        issues.append({"issue_type": "ORPHAN_ACCOUNT", "legacy_table": "ACCTMAST", "legacy_key": str(acct_no),
                       "note": f"References CUST_NO {orphan_cust}, which does not exist in CUSTMAST"})

    rng.shuffle(legacy["CUSTMAST"])  # legacy extracts are rarely sorted
    return legacy, target, issues


# ---------------------------------------------------------------- writing
def target_ddl(include_issues: bool = True) -> str:
    schema = json.loads(SCHEMA_PATH.read_text())
    stmts = []
    for table, spec in schema["tables"].items():
        cols = ",\n    ".join(
            f'{c["name"]} {c["type"]}{"" if c["nullable"] else " NOT NULL"}' for c in spec["columns"])
        stmts.append(f'CREATE TABLE "{table}" (\n    {cols},\n    PRIMARY KEY ({spec["primary_key"]})\n);')
    if include_issues:
        stmts.append("CREATE TABLE known_issues (issue_type VARCHAR, legacy_table VARCHAR, legacy_key VARCHAR, note VARCHAR);")
    return "\n".join(stmts)


def write_db(path: Path, ddl: str, tables: dict[str, list[dict]]) -> None:
    path.unlink(missing_ok=True)
    con = duckdb.connect(str(path))
    con.execute(ddl)
    for name, rows in tables.items():
        if not rows:
            continue
        df = pd.DataFrame(rows)
        df = df.astype(object).where(pd.notna(df), None)
        con.register("df_src", df)
        con.execute(f'INSERT INTO "{name}" SELECT * FROM df_src')
        con.unregister("df_src")
    con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--customers", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    legacy, target, issues = generate(args.customers, args.seed)
    write_db(args.out / "legacy_bank.duckdb", LEGACY_DDL, legacy)
    write_db(args.out / "expected_target.duckdb", target_ddl(), {**target, "known_issues": issues})

    print("Legacy system (data/legacy_bank.duckdb)")
    for t, rows in legacy.items():
        print(f"  {t:<10} {len(rows):>7,} rows")
    print("Expected target (data/expected_target.duckdb)")
    for t, rows in target.items():
        print(f"  {t:<12} {len(rows):>7,} rows")
    print(f"  known_issues {len(issues):>7,} rows")


if __name__ == "__main__":
    main()
