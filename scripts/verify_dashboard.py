"""Reconcile the dashboard's numbers (web/queries.py) against raw SQL written independently here.

The program is scoped to the stope team crews (config.yaml scope.gang_types). For every period:
  1. Conservation: in-scope + excluded miners + excluded other == all of PAYROLL's earned bonus
     (recoveries excluded), to the cent.
  2. Scoped total: stope-team earned bonus recomputed here from raw tables, with its own gang-type
     lookup (GANGLINKEARN<P>, else PARTICIPANTSEARN<P>, else GANGLINK history), must match the app,
     total and per section.
  3. Survey m² (before the stoping-width factor) per section.
  4. The gang-type split adds up to the total; every outcome group counts every breaking crew once.

Usage: .venv\\Scripts\\python scripts\\verify_dashboard.py [period ...]   (default: all periods)
"""
import sys
from collections import defaultdict
from pathlib import Path

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import settings  # noqa: E402
from web import queries  # noqa: E402

conn = pyodbc.connect(settings.odbc_connection_string())
cur = conn.cursor()
SCOPE = set(settings.SCOPE_GANG_TYPES)
TEAM_CODES = ("KA", "BF", "RX", "71", "71C")
_history = None


def cols(table):
    cur.execute("SELECT UPPER(name) FROM sys.columns WHERE object_id = OBJECT_ID(?)", table)
    return {r[0] for r in cur.fetchall()}


def nearest(gang, p):
    """Type in the nearest month recorded in GANGLINK (ties: the later month)."""
    global _history
    if _history is None:
        _history = defaultdict(dict)
        cur.execute("SELECT UPPER(RTRIM(GANG)), RTRIM(PERIOD), MAX(RTRIM(GANGTYPE)) FROM GANGLINK GROUP BY UPPER(RTRIM(GANG)), PERIOD")
        for g, per, t in cur.fetchall():
            _history[g][per] = t
    known = _history.get(gang)
    if not known:
        return None
    idx = lambda q: int(q[:4]) * 12 + int(q[4:])  # noqa: E731
    return known[min(known, key=lambda q: (abs(idx(q) - idx(p)), -idx(q)))]


def raw_types(p):
    cur.execute(f"SELECT UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)) FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))")
    link = dict(cur.fetchall())
    cur.execute(f"SELECT UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)) FROM PARTICIPANTSEARN{p} "
                "WHERE RTRIM(GANGTYPE) NOT IN ('', '0') GROUP BY UPPER(RTRIM(GANG))")
    part = dict(cur.fetchall())
    cur.execute("SELECT UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)) FROM GANGLINK WHERE RTRIM(PERIOD) = ? GROUP BY UPPER(RTRIM(GANG))", p)
    hist = dict(cur.fetchall())
    return lambda g: link.get(g.upper()) or part.get(g.upper()) or hist.get(g.upper()) or nearest(g.upper(), p)


def raw_payroll(p):
    type_of = raw_types(p)
    cur.execute("""
        SELECT RTRIM(SECTION), RTRIM(GANG), RTRIM(EARNINGSCODE), RTRIM(EMPLOYEE_NO),
               RTRIM(EARNINGSSIGN), RTRIM(TABLENAME), CAST(EARNINGSVALUE AS decimal(18,2))
        FROM PAYROLL WHERE RTRIM(PERIOD) = ? AND GANG NOT LIKE 'RECOVERY%'""", p)
    rows = [(s, g, c, e, sign, t, float(v)) for s, g, c, e, sign, t, v in cur.fetchall()]
    home = {}     # gross gang per (employee, section, code) for Dummy corrections: the largest send
    for s, g, c, e, sign, t, v in sorted(rows, key=lambda r: -r[6]):
        if sign == "+" and g != "Dummy":
            home.setdefault((e, s, c), g)
            home.setdefault((e, s), g)
            home.setdefault((e, c), g)
            home.setdefault(e, g)
    total, scoped, sec = 0.0, 0.0, defaultdict(float)
    for s, g, c, e, sign, t, v in rows:
        total += v
        if c not in TEAM_CODES or t == "MINERSEARN":
            continue
        if g == "Dummy":
            g = home.get((e, s, c)) or home.get((e, s)) or home.get((e, c)) or home.get(e) or g
        if type_of(g) in SCOPE:
            scoped += v
            sec[s] += v
    return total, scoped, sec


def raw_m2(p):
    c = cols(f"PRODUCTIONEARN{p}")
    if "WORKPLACETOTALSTOPESQM" in c:
        extra = "MAX(ISNULL(TRY_CAST(WORKPLACEEXTRAM2 AS decimal(18,2)), 0))" if "WORKPLACEEXTRAM2" in c else "0"
        m2 = ("MAX(ISNULL(TRY_CAST(WORKPLACETOTALSTOPESQM AS decimal(18,2)), 0)) + "
              f"MAX(ISNULL(TRY_CAST(WORKPLACETOTALLEDGESQM AS decimal(18,2)), 0)) + {extra}")
    else:
        m2 = "MAX(ISNULL(TRY_CAST(WORKPLACETOTALSQM AS decimal(18,2)), 0))"
    cur.execute(f"""SELECT sec, SUM(m2) FROM (SELECT RTRIM(SECTION) sec, RTRIM(WORKPLACE) wp, {m2} m2
                    FROM PRODUCTIONEARN{p} GROUP BY SECTION, WORKPLACE) x GROUP BY sec""")
    return {s: float(v or 0) for s, v in cur.fetchall()}


def close(a, b):
    return abs(a - b) < 0.005


periods = sys.argv[1:] or queries.periods()
failures = 0
for p in periods:
    total, scoped, sec = raw_payroll(p)
    m2 = raw_m2(p)
    app = queries.kpis(queries.Filters(p, p))["current"]
    problems = []
    conserved = app["bonus"] + app["excluded_miners"] + app["excluded_other"]
    if not close(conserved, total):
        problems.append(f"conservation: app in-scope+excluded {conserved:,.2f} vs raw total {total:,.2f}")
    if not close(app["bonus"], scoped):
        problems.append(f"stope team: app {app['bonus']:,.2f} vs raw {scoped:,.2f}")
    if not close(app["m2"], sum(m2.values())):
        problems.append(f"m2: app {app['m2']:,.2f} vs raw {sum(m2.values()):,.2f}")
    for s in set(sec) | set(m2):
        a = queries.kpis(queries.Filters(p, p, [s]))["current"]
        if not close(a["bonus"], sec.get(s, 0)):
            problems.append(f"section {s}: app {a['bonus']:,.2f} vs raw {sec.get(s, 0):,.2f}")
        if not close(a["m2"], m2.get(s, 0)):
            problems.append(f"m2 {s}: app {a['m2']:,.2f} vs raw {m2.get(s, 0):,.2f}")
    analysis = queries.bonus_analysis(queries.Filters(p, p))
    by_type = sum(t["total"] for t in analysis["by_type"])
    if not close(by_type, app["bonus"]):
        problems.append(f"gang-type split {by_type:,.2f} vs stope team total {app['bonus']:,.2f}")
    comp = analysis["composition"]
    parts = sum(comp[k] for k in ("stoping", "sweepings", "midmonth", "driller", "awop", "penalty"))
    if not close(parts, comp["production"]):
        problems.append(f"calc parts {parts:,.2f} vs calc production {comp['production']:,.2f}")
    outcomes = queries.bonus_outcomes(queries.Filters(p, p))
    for c in outcomes["components"]:
        if sum(r["people"] for r in c["rows"]) != outcomes["total_people"]:
            problems.append(f"outcomes {c['component']}: crews don't add up")
    status = "OK " if not problems else "FAIL"
    failures += bool(problems)
    print(f"{status} {p} stope team={scoped:>14,.2f} (of {total:>14,.2f}; miners "
          f"{app['excluded_miners']:>12,.2f}, other {app['excluded_other']:>10,.2f}) m2={sum(m2.values()):>9,.1f}")
    for pr in problems:
        print("     ", pr)
print(f"\n{len(periods) - failures}/{len(periods)} periods reconcile to the cent")
