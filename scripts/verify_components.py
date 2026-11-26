"""Check, per record and per period, that the calc engine's paid totals equal the sum of their parts (Joel).

Each identity is tested on every record of every period that has the columns; the report shows how many
periods reconcile on every record.

Usage: .venv\\Scripts\\python scripts\\verify_components.py [--verbose]
"""
import sys
from pathlib import Path

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import settings  # noqa: E402

conn = pyodbc.connect(settings.odbc_connection_string())
cur = conn.cursor()

# label: (total column, [part columns], extra WHERE, multiply parts by this column)
CHECKS = {
    "KA = production + AWOP + penalty (stope team, not equipping)":
        ("EMPLOYEESTOPETEAMBONUS", ["EMPLOYEEPRODUCTIONBONUS", "EMPLOYEEAWOPPENALTY", "EMPLOYEEPENALTY"],
         "RTRIM(GANGTYPE) NOT IN ('EQUIPPING', '0', '')", None),
    "RX = production + AWOP + penalty (equipping crews linked to a panel)":
        ("EMPLOYEEEEQUIPPINGBONUS", ["EMPLOYEEPRODUCTIONBONUS", "EMPLOYEEAWOPPENALTY", "EMPLOYEEPENALTY"],
         "RTRIM(GANGTYPE) = 'EQUIPPING' AND RTRIM(SECTION) <> 'S_AVG'", None),
    "RX = equipping production + AWOP + penalty (section-average equipping, S_AVG)":
        ("EMPLOYEEEEQUIPPINGBONUS", ["EQUIPPINGPRODUCTIONBONUS", "EQUIPPINGAWOPPENALTY", "EQUIPPINGPENALTY"],
         "RTRIM(GANGTYPE) = 'EQUIPPING' AND RTRIM(SECTION) = 'S_AVG'", None),
    "production = stoping (net of sweepings / ORM penalties) x safety-rep rate":
        ("EMPLOYEEPRODUCTIONBONUS", ["EMPLOYEESTOPINGBONUS"], "RTRIM(GANGTYPE) NOT IN ('0', '')", "EMPLOYEESAFETYREPRATE"),
    "safety = pre-safety + safety AWOP penalty (not S_AVG)":
        ("EMPLOYEESAFETYBONUS", ["EMPLOYEEPRESAFETYBONUS", "EMPLOYEESAFETYAWOPPENALTY"],
         "RTRIM(GANGTYPE) NOT IN ('0', '') AND RTRIM(SECTION) <> 'S_AVG'", None),
    "safety = equipping pre-safety + AWOP (S_AVG)":
        ("EMPLOYEESAFETYBONUS", ["EQUIPPINGPRESAFETYBONUS", "EQUIPPINGSAFETYAWOPPENALTY"],
         "RTRIM(GANGTYPE) = 'EQUIPPING' AND RTRIM(SECTION) = 'S_AVG'", None),
}

cur.execute("SELECT name FROM sys.tables WHERE name LIKE 'PARTICIPANTSEARN[0-9]%' ORDER BY name")
periods = [r[0][-6:] for r in cur.fetchall()]

for label, (total, parts, where, mult) in CHECKS.items():
    print(f"\n{label}")
    bad_periods = checked = 0
    need = parts + [total] + ([mult] if mult else [])
    for p in periods:
        cur.execute(f"SELECT COUNT(*) FROM sys.columns WHERE object_id=OBJECT_ID('PARTICIPANTSEARN{p}') AND name IN ({','.join('?' * len(need))})", *need)
        if cur.fetchone()[0] != len(need):
            continue
        checked += 1
        s = " + ".join(f"ISNULL(TRY_CAST({c} AS float),0)" for c in parts)
        if mult:
            s = f"({s}) * ISNULL(TRY_CAST({mult} AS float),1)"
        cur.execute(f"""
            SELECT COUNT(*), SUM(CASE WHEN ABS(ISNULL(TRY_CAST({total} AS float),0) - ({s})) > 0.015 THEN 1 ELSE 0 END),
                   SUM(ISNULL(TRY_CAST({total} AS float),0)), SUM({s})
            FROM PARTICIPANTSEARN{p} WHERE ({where}) AND (ISNULL(TRY_CAST({total} AS float),0) <> 0 OR ({s}) <> 0)""")
        n, bad, t, c = cur.fetchone()
        if bad:
            bad_periods += 1
            if "--verbose" in sys.argv or bad_periods <= 3:
                print(f"  {p}: {bad}/{n} records differ  total={t or 0:,.2f} parts={c or 0:,.2f}")
    print(f"  {checked - bad_periods}/{checked} periods reconcile on every record")
