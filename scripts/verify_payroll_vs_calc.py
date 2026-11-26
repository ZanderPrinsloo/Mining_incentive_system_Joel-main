"""Reconcile PAYROLL (what was actually sent) against the frozen calc snapshots, per employee (Joel).

Independent of web/queries.py — uses pyodbc directly so app bugs can't mask data issues.

Usage: .venv\\Scripts\\python scripts\\verify_payroll_vs_calc.py 202608 202607 ... [--quiet]
"""
import sys
from collections import defaultdict
from pathlib import Path

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import settings  # noqa: E402

conn = pyodbc.connect(settings.odbc_connection_string())
cur = conn.cursor()

# (PAYROLL.TABLENAME, codes) compared with (snapshot table, snapshot column); see EARNINGSCODES.
GROUPS = {
    "PARTICIPANTSEARN.EMPLOYEESTOPETEAMBONUS": ("PARTICIPANTSEARN", ["KA"]),
    "PARTICIPANTSEARN.EMPLOYEEDRILLERFINALBONUS": ("PARTICIPANTSEARN", ["BF"]),
    "PARTICIPANTSEARN.EMPLOYEEEEQUIPPINGBONUS": ("PARTICIPANTSEARN", ["RX"]),
    "PARTICIPANTSEARN.EMPLOYEESAFETYBONUS": ("PARTICIPANTSEARN", ["71", "71C"]),
    "MINERSEARN.CONTRACTORBONUS": ("MINERSEARN", ["DR"]),
    "MINERSEARN.STORESBONUS": ("MINERSEARN", ["KA"]),
    "MINERSEARN.EQUIPPERBONUSTOPAY": ("MINERSEARN", ["RX"]),
    "MINERSEARN.EMPLOYEESAFETYBONUS": ("MINERSEARN", ["71A", "71B"]),
}
# Row kinds in PAYROLL for a period: gross (positive sends), correct (negative rows not on a RECOVERY gang),
# recovery (GANG 'RECOVERY<ref>': withholding of an earlier period's overpayment, I-Recover).
KIND_SQL = {
    "gross": "RTRIM(EARNINGSSIGN)='+' AND GANG NOT LIKE 'RECOVERY%'",
    "correct": "RTRIM(EARNINGSSIGN)='-' AND GANG NOT LIKE 'RECOVERY%'",
    "recovery": "GANG LIKE 'RECOVERY%'",
}


def payroll(period, tbl, codes, kind):
    out = defaultdict(float)
    cur.execute(f"""
        SELECT RTRIM(EMPLOYEE_NO), SUM(CAST(EARNINGSVALUE AS float))
        FROM PAYROLL WHERE RTRIM(PERIOD)=? AND RTRIM(TABLENAME)=? AND RTRIM(EARNINGSCODE) IN ({",".join("?" * len(codes))})
          AND {KIND_SQL[kind]}
        GROUP BY EMPLOYEE_NO""", period, tbl, *codes)
    for emp, v in cur.fetchall():
        out[emp] += v or 0
    return out


def snapshot(period, table, col):
    out = defaultdict(float)
    cur.execute(f"SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('{table}{period}') AND name = ?", col)
    if not cur.fetchone()[0]:
        return out
    cur.execute(f"SELECT RTRIM(EMPLOYEE_NO), SUM(TRY_CAST({col} AS float)) FROM {table}{period} GROUP BY EMPLOYEE_NO")
    for emp, v in cur.fetchall():
        out[emp] += v or 0
    return out


quiet = "--quiet" in sys.argv
for period in [a for a in sys.argv[1:] if not a.startswith("--")]:
    print(f"\n=== {period} ===")
    for key, (tbl, codes) in GROUPS.items():
        table, col = key.split(".")
        gross, corr, recov = (payroll(period, tbl, codes, k) for k in ("gross", "correct", "recovery"))
        calc = snapshot(period, table, col)
        earned = defaultdict(float)
        for d in (gross, corr):
            for e, v in d.items():
                earned[e] += v
        emps = {e for e, v in earned.items() if abs(v) > 0.005} | {e for e, v in calc.items() if abs(v) > 0.005}
        diffs = sorted(((earned.get(e, 0) - calc.get(e, 0), e) for e in emps
                        if abs(earned.get(e, 0) - calc.get(e, 0)) > 0.02), key=lambda t: -abs(t[0]))
        print(f"{key:<44} earned={sum(earned.values()):>13,.2f} calc={sum(calc.values()):>13,.2f} "
              f"recov={sum(recov.values()):>11,.2f} emps={len(emps)} mismatched={len(diffs)}")
        if not quiet:
            for d, e in diffs[:5]:
                print(f"      {e}: earned {earned.get(e, 0):,.2f} vs calc {calc.get(e, 0):,.2f} (diff {d:,.2f})")
