"""Compare the Joel stoping bonus policy (JC_202505_STOPE_REV02 + Notes for the Record) with what the bonus
system has set up (RATES / FACTORS) and actually applied (PARTICIPANTSEARN / GANGLINKEARN), on real records.
Independent of web/queries.py.

Usage: .venv\\Scripts\\python scripts\\verify_policy_vs_system.py [period ...]   (default: the latest 12 periods)
"""
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import settings  # noqa: E402

conn = pyodbc.connect(settings.odbc_connection_string())
cur = conn.cursor()

# Policy values (REV02; stoping width table as corrected by the Note for the Record of 29 April 2025).
POLICY = {
    "STOPEWIDTH RATE": [(0, 99.99, 1.65), (100, 105.99, 1.5), (106, 109.99, 1.25), (110, 119.99, 1.2), (120, 999, 1.0)],
    "ALLOCATED STOPEWIDTH RATE": [(5, 9.99, -0.15), (10, 19.99, -0.25), (20, 999, -0.3)],
    "SWEEPINGS PENALTY PERCENTAGE": [(0, 8, 0), (8.1, 10, -25), (10.1, 12, -50), (12.1, 14, -75), (14.1, 99, -100)],
    "AWOP PENALTY PERCENTAGE": [(1, 1, -50), (2, 99, -100)],
    "SAFETYREP RATE": [(1, 1, 1.1)],
    "LEDGING RATE": [(1, 999, 0.35)],
    "STEEP STOPE RATE": [(35, 999, 1.2)],
    "PHYSICAL CONDITIONS PENALTY PERCENTAGE": [(0, 89.99, -100), (90, 999, 0)],
}
ROLE_FACTORS = {"008M002": 2.0, "007M003": 2.0, "007M005": 2.0, "004M001": 1.2, "006M004": 1.5, "006M005": 1.5}


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


cur.execute("SELECT DISTINCT RTRIM(PERIOD) FROM PAYROLL ORDER BY 1")
paid = [r[0] for r in cur.fetchall()]
cur.execute("SELECT name FROM sys.tables WHERE name LIKE 'GANGLINKEARN[0-9]%'")
have = {r[0][-6:] for r in cur.fetchall()}
periods = sys.argv[1:] or [p for p in paid if p in have][-12:]
latest = periods[-1]

print(f"Periods {periods[0]}..{latest}; system settings of {latest}\n")
cur.execute("SELECT RTRIM(RATE_TYPE), RTRIM(LOW_VALUE), RTRIM(HIGH_VALUE), RTRIM(RATE) FROM RATES WHERE RTRIM(PERIOD) = ?", latest)
rates = defaultdict(list)
for t, lo, hi, r in cur.fetchall():
    rates[t].append((lo, hi, r))

print("1. Rate tables vs policy")
for t, want in POLICY.items():
    have_t = sorted((num(lo), num(hi), num(r)) for lo, hi, r in rates.get(t, []) if num(lo) is not None)
    missing = [w for w in want if not any(abs((h[0] or 0) - w[0]) < 0.01 and abs((h[2] or 0) - w[2]) < 1e-6 for h in have_t)]
    print(f"   {'OK  ' if not missing else 'DIFF'} {t}: system {have_t}" + (f"  policy rows not found: {missing}" if missing else ""))

gp = {lo: num(r) for lo, hi, r in rates.get("GANGTYPE PERCENTAGE", [])}
print(f"\n2. Participation share (GANGTYPE PERCENTAGE): {gp}")
print("   Policy: centre gully / mono winch = the average bonus of the panels (100%); equipping 70%.")
mm = [(lo, r) for lo, hi, r in rates.get("MIDMONTH PENALTY PERCENTAGE", [])]
print(f"\n3. ORM / HOD routine-visit penalty (MIDMONTH PENALTY PERCENTAGE): {mm}  — policy: 25% / 50% / 75% per visit")
for t in ("PILLAR PENALTY PERCENTAGE", "RGM RATE", "CHANNEL WIDTH FACTOR", "DOUBLE CUT RATE", "DRIVE CREW RATE", "WINZE RATE",
          "DIFFICULT WINZE RATE"):
    print(f"   {t}: {sorted(rates.get(t, []), key=lambda x: num(x[0]) or 0)}")

print("\n4. Appointment factors actually paid (EMPLOYEESUPERVISIONRATE by wage code and gang type), "
      "and the safety bonus lost to the Pivot rating")
sup = Counter()
pivot = Counter()
for p in periods:
    cur.execute(f"""SELECT RTRIM(WAGECODE), RTRIM(GANGTYPE), TRY_CAST(EMPLOYEESUPERVISIONRATE AS float), COUNT(*)
                    FROM PARTICIPANTSEARN{p} WHERE RTRIM(GANGTYPE) NOT IN ('', '0') AND TRY_CAST(EMPLOYEESUPERVISIONRATE AS float) > 1
                    GROUP BY WAGECODE, GANGTYPE, TRY_CAST(EMPLOYEESUPERVISIONRATE AS float)""")
    for wc, gt, r, n in cur.fetchall():
        sup[(wc, gt, r)] += n
    cur.execute(f"""SELECT COUNT(DISTINCT CREW) FROM GANGLINKEARN{p}
                    WHERE RTRIM(GANGTYPE) = 'STOPE BREAKING' AND TRY_CAST(CREWSAFETYPENALTYPERCENTAGE AS float) <= -100
                      AND TRY_CAST(CREWPHYSICALCONDITIONRATE AS float) < 90""")
    pivot["crews"] += cur.fetchone()[0]
for (wc, gt, r), n in sorted(sup.items()):
    pol = ROLE_FACTORS.get(wc)
    flag = "" if pol and abs(pol - r) < 1e-6 and not (r == 1.5 and gt not in ("CENTRE GULLY", "MONOWINCH")) else "  <- check"
    print(f"   {wc} {gt:<15} x{r}: {n} person-months{flag}")
print(f"   Breaking crew-months that lost the safety bonus to a Pivot rating below 90%: {pivot['crews']}")

print("\n5. Driller bonus (code BF) — not in the policy")
cur.execute(f"""SELECT ROUND(SUM(TRY_CAST(EARNINGSVALUE AS float)), 2), COUNT(DISTINCT EMPLOYEE_NO) FROM PAYROLL
               WHERE RTRIM(EARNINGSCODE) = 'BF' AND GANG NOT LIKE 'RECOVERY%' AND RTRIM(PERIOD) IN ({",".join("?" * len(periods))})""", *periods)
v, e = cur.fetchone()
print(f"   paid R {v or 0:,.2f} to {e} employees")
